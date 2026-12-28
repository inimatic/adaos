"""Verify an Automation lineage and replay compiler-owned presentation edits on it."""

from __future__ import annotations

import copy
import json
from collections import Counter

from .errors import PrototypeBriefUnavailable, SemanticBaselineDrift
from .interface_locales import INTERFACE_LOCALES
from .semantic_graph import _read, _retained_baseline_brief, digest, verify_baseline


SCHEMA = "adaos.builder.semantic_reconciliation.v1"


def continue_reviewed_label(submission):
    """Apply a confirmed, exact label edit through the existing graph transaction."""
    from adaos.sdk.core.authoring import _authoring_context, _require_authoring_access
    from .semantic_graph import SemanticGraphService
    from .semantic_label_requests import parse_request

    parsed = parse_request(submission["input_text"])
    if not parsed or parsed["kind"] not in {"rename", "undo"}:
        return None
    with _authoring_context("builder.prototype.continue_implementation_label", effect="mutate"):
        _require_authoring_access(effect="mutate")
        graph = SemanticGraphService.from_context()
        identity = submission["project_ref"].partition(":")[2]
        if graph.workflow._committed_prototype_publication("scenario", identity, include_snapshot=False):
            return None
        gate = graph.workflow.prototype_edit_context("scenario", identity)
        change_id = (gate.get("change") or {}).get("change_id")
        if (submission["change_ref"] != "change:" + str(change_id)
                or not gate["capabilities"]["can_edit_prototype"]):
            return None
        root = graph.workflow.project_root("scenario", identity)
        if not graph._file(root, "semantic.webui.json").is_file():
            return None
        planned = graph.prepare_request(
            project_ref=submission["project_ref"], instruction=submission["input_text"],
            source_message_id=submission["source_message_id"], expected_revision=submission["prototype_revision"],
        )
        request = planned.get("request") or {}
        if not request.get("implementation_base_digest"):
            return None
        if request["change_id"] != change_id:
            raise SemanticBaselineDrift("The confirmed edit belongs to another Change")
        result = graph.apply(request)
    return {
        "ok": True, "status": "applied", "scenario_id": identity,
        "ui_revision": {"revision": result["revision"]},
        "patch": {"status": "applied", "revision": result["revision"]},
        "reconciliation": result["reconciliation"], "model_calls": 0,
    }


def _builder_metadata(webui):
    return webui["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"]


def implementation_digest(webui, locales):
    return digest({"webui": webui, "locale_dictionaries": locales})


def read_locales(service, root):
    return {
        locale: _read(path)
        for locale in INTERFACE_LOCALES
        if (path := service._file(root, f"assets/i18n/{locale}.json")).is_file()
    }


def _widget_actions(widgets):
    for widget in widgets:
        yield from widget.get("actions") or ()
        yield from _widget_actions(widget.get("children") or ())


def _operation_dispatch(webui, widget_id, operation_id):
    application = webui["ui"]["application"]
    widgets = application["desktop"]["pageSchema"]["widgets"]
    actions = [
        action for widget in widgets if widget.get("id") == widget_id for action in (widget.get("actions") or ())
        if action.get("on", "").split(":")[-1] == operation_id
    ]
    modals = application.get("modals", {})
    pending = list(actions)
    visited = set()
    referenced = {}
    while pending:
        action = pending.pop()
        pending.extend(action.get("followups") or ())
        if action.get("type") == "navigateModal":
            modal_id = (action.get("params") or {}).get("modalId")
            if modal_id and modal_id not in visited:
                visited.add(modal_id)
                schema = (modals.get(modal_id) or {}).get("schema") or {}
                referenced[modal_id] = list(_widget_actions(schema.get("widgets", ())))
                pending.extend(referenced[modal_id])
    return actions, referenced


def _changed_workspace_commands(baseline, previous, current, document):
    """Identify changed dispatch chains where the compiler supplied a stable anchor."""
    browsing = (document.get("layout", {}).get("workspace") or {}).get("browsing") or {}
    shortcuts = {
        row["operation_ref"]: row["shortcut"] for bar in browsing.get("command_bars", ())
        for row in bar["buttons"] if row.get("shortcut")
    }
    source_map = baseline["compiled"]["source_map"]
    names = []
    prefix = "ui.application.desktop.pageSchema.widgets.@"
    for operation in browsing.get("operations", ()):
        identity = operation["id"]
        anchors = source_map.get(f"operation:{identity}", ())
        if not any(
            _operation_dispatch(previous, path.removeprefix(prefix), identity)
            != _operation_dispatch(current, path.removeprefix(prefix), identity)
            for path in anchors if path.startswith(prefix) and "." not in path.removeprefix(prefix)
        ):
            continue
        title = operation["label"]
        shortcut = shortcuts.get(identity)
        names.append({locale: f"{label} ({shortcut})" if shortcut else label for locale, label in title.items()})
    return names


def _retained_lineage(workflow, object_id, root, revision, document, working, *, authoring=None):
    from .accepted_prototype_source import read_accepted_source
    from .automation import BuilderAutomationService
    from .automation_sources import accepted_revision_snapshot, retained_automation_ui
    from .prototype_acceptance import admit_prototype_acceptance

    snapshot_root = workflow.automation_snapshot_root("scenario", object_id)
    if not (snapshot_root / "snapshot.json").is_file():
        return None
    automation = BuilderAutomationService.from_context()
    basis = retained_automation_ui(
        state_dir=workflow.state_dir, runs_root=automation.runs_root, factory=automation.factory,
        object_type="scenario", object_id=object_id,
    )
    if basis is None:
        return None
    acceptance = basis["acceptance"]
    if acceptance.get("revision") != revision or acceptance.get("decision") != "accepted":
        return None
    retained = accepted_revision_snapshot(workflow, object_id, acceptance)
    if retained is None or (basis["revision_snapshot"] is not None and basis["revision_snapshot"] != retained):
        return None
    try:
        admit_prototype_acceptance(
            acceptance, expected_project_ref="scenario:" + object_id,
            expected_change_id=retained["change_id"], expected_revision=revision,
            expected_webui_digest=acceptance["webui_digest"],
        )
    except ValueError as error:
        raise SemanticBaselineDrift("The retained Automation acceptance needs reconciliation") from error
    baseline = authoring
    if baseline is None:
        evidence = read_accepted_source(workflow, "scenario", object_id, acceptance) or {}
        semantic = evidence.get("semantic_source") or {}
        brief = semantic.get("brief") if semantic.get("document") == document else None
        baseline = verify_baseline(document, retained["after_webui"], project_ref="project:" + object_id,
                                   runtime_root=root, accepted_brief=brief)
    implemented = json.loads(basis["webui_bytes"])
    if implemented != working:
        _report_changed_implementation(baseline, implemented, working, document)
    return {
        **baseline, "automation_task_id": basis["task_id"], "accepted_prototype_revision": revision,
        "prototype_acceptance_digest": acceptance["digest"],
    }


def _report_changed_implementation(baseline, expected, working, document):
    try:
        commands = _changed_workspace_commands(baseline, expected, working, document)
    except (AttributeError, KeyError, TypeError):
        commands = ()
    raise SemanticBaselineDrift("The working WebUI differs from the retained implementation", commands=commands)


def recover_baseline(service, *, root, revision, document, working, locales):
    """Resolve the exact retained base or a committed continuation of that base."""
    from .semantic_graph import JOURNAL_SCHEMA
    from .semantic_ui import _operation_root

    if not revision or not revision.isdigit() or len(revision) > 6:
        return None
    object_id = root.name
    snapshot = service._file(root, f"ui_revisions/{revision}.json")
    retained = _read(snapshot) if snapshot.is_file() else {}
    transaction = retained.get("semantic_transaction") or {}
    receipt = transaction.get("reconciliation")
    if not receipt:
        return _retained_lineage(service.workflow, object_id, root, revision, document, working)
    request_path = _operation_root(service.workflow, "scenario:" + object_id) / (
        digest([(retained.get("patch") or {}).get("change_id"), transaction.get("transaction_id")])[7:] + ".json"
    )
    if not request_path.is_file():
        return None
    journal = _read(request_path)
    if (journal.get("schema") != JOURNAL_SCHEMA or journal.get("status") != "committed"
            or journal.get("result") != transaction or journal.get("request_digest") != digest(journal.get("request"))
            or (journal.get("request") or {}).get("project_ref") != "scenario:" + object_id
            or receipt.get("schema") != SCHEMA or transaction.get("revision") != revision
            or receipt.get("semantic_result_digest") != digest(document)):
        return None
    prior_webui = retained.get("after_webui")
    if not isinstance(prior_webui, dict) or digest(prior_webui) != transaction.get("artifact_digest"):
        return None
    from adaos.services.ui_component_contracts import component_contract_for_webui
    from .semantic_prototype import compile_semantic_prototype

    project_ref = receipt["compilation_ref"]
    try:
        brief = _retained_baseline_brief(document, "scenario:" + object_id, root, (project_ref,))
    except PrototypeBriefUnavailable:
        from .accepted_prototype_source import read_accepted_source
        from .automation import BuilderAutomationService
        from .automation_sources import retained_automation_ui

        automation = BuilderAutomationService.from_context()
        retained = retained_automation_ui(
            state_dir=service.workflow.state_dir, runs_root=automation.runs_root, factory=automation.factory,
            object_type="scenario", object_id=object_id,
        )
        if (retained is None or retained["task_id"] != receipt["automation_task_id"]
                or retained["acceptance"]["digest"] != receipt["prototype_acceptance_digest"]):
            raise
        evidence = read_accepted_source(service.workflow, "scenario", object_id, retained["acceptance"]) or {}
        brief = (evidence.get("semantic_source") or {}).get("brief")
        if brief is None:
            raise
    with component_contract_for_webui(prior_webui):
        compiled = compile_semantic_prototype(
            document, brief=brief, project_ref=project_ref, primary_locale=receipt["primary_locale"],
        )
    if (compiled["semantic_digest"] != digest(document)
            or digest(compiled["webui"]) != receipt["authoring_webui_digest"]):
        return None
    baseline = {
        "compiled": compiled, "brief": brief, "compilation_ref": project_ref,
        "primary_locale": receipt["primary_locale"], "semantic_digest": compiled["semantic_digest"],
        "automation_task_id": receipt["automation_task_id"],
        "accepted_prototype_revision": receipt["accepted_prototype_revision"],
        "prototype_acceptance_digest": receipt["prototype_acceptance_digest"],
    }
    if receipt["implementation_result_digest"] == implementation_digest(working, locales):
        return baseline
    successor = _retained_lineage(service.workflow, object_id, root, revision, document, working, authoring=baseline)
    if successor is not None:
        return successor
    _report_changed_implementation(baseline, prior_webui, working, document)


def _localization_sites(value, keys, path=()):
    if isinstance(value, dict):
        for prop, child in value.items():
            if prop.endswith("_i18n"):
                key = child.get("key") if isinstance(child, dict) else child
                if isinstance(key, str) and key in keys:
                    yield (*path, prop), key, value
            yield from _localization_sites(child, keys, (*path, prop))
    elif isinstance(value, list):
        identities = [
            next(((key, child[key]) for key in ("id", "key") if isinstance(child.get(key), str)), None)
            if isinstance(child, dict) else None for child in value
        ]
        counts = Counter(identities)
        for index, (identity, child) in enumerate(zip(identities, value, strict=True)):
            address = identity if identity is not None and counts[identity] == 1 else index
            yield from _localization_sites(child, keys, (*path, address))


def _localized_delta(before, after, actual):
    if before.keys() != after.keys():
        raise SemanticBaselineDrift("The candidate changes the set of authored locales")
    candidate = copy.deepcopy(actual)
    changes = {}
    for locale, dictionary in before.items():
        if dictionary.keys() != after[locale].keys():
            raise SemanticBaselineDrift("The candidate changes the set of authored localization keys")
        for key, old in dictionary.items():
            new = after[locale][key]
            if old == new:
                continue
            if actual.get(locale, {}).get(key) != old:
                raise SemanticBaselineDrift(f"The implementation has its own text for {key} ({locale})")
            changes.setdefault(key, set()).add((old, new))
            candidate[locale][key] = new
    return changes, candidate


def reconcile_labels(baseline, compiled, working, locales):
    """Rebase a checked label edit and prove that only compiler-owned text changed."""
    previous = baseline["compiled"]
    before_source = copy.deepcopy(previous["webui"])
    candidate = copy.deepcopy(working)
    changes, dictionaries = _localized_delta(
        previous["locale_dictionaries"], compiled["locale_dictionaries"], locales,
    )
    before_sites = {path: (key, node) for path, key, node in _localization_sites(before_source, changes)}
    after_sites = {path: (key, node) for path, key, node in _localization_sites(compiled["webui"], changes)}
    actual_sites = {path: (key, node) for path, key, node in _localization_sites(candidate, changes)}
    expected_sites = {path: key for path, (key, _) in before_sites.items()}
    if (set(expected_sites.values()) != changes.keys()
            or expected_sites != {path: key for path, (key, _) in after_sites.items()}
            or expected_sites != {path: key for path, (key, _) in actual_sites.items()}):
        raise SemanticBaselineDrift("The edited text has different uses in the implementation")
    for path, (key, before) in before_sites.items():
        prop = path[-1]
        label = prop.removesuffix("_i18n")
        after = after_sites[path][1]
        actual = actual_sites[path][1]
        if (label not in {"label", "title"} or not isinstance(before.get(label), str)
                or before[label] != actual.get(label) or not isinstance(after.get(label), str)):
            raise SemanticBaselineDrift(f"The implementation uses {key} outside the checked label")
        if before[label] == after[label]:
            continue
        if (before[label], after[label]) not in changes[key]:
            raise SemanticBaselineDrift(f"The visible label for {key} has a different expected value")
        for target in (before, actual):
            binding = target[prop]
            if isinstance(binding, dict) and "fallback" in binding:
                if binding["fallback"] != target[label]:
                    raise SemanticBaselineDrift(f"The fallback for {key} has a different expected value")
                binding["fallback"] = after[label]
            target[label] = after[label]
    for webui in (before_source, candidate):
        metadata = _builder_metadata(webui)
        if metadata.get("semantic_digest") != baseline["semantic_digest"]:
            raise SemanticBaselineDrift("The implementation no longer points to the checked semantic revision")
        metadata["semantic_digest"] = compiled["semantic_digest"]
    if before_source != compiled["webui"]:
        raise SemanticBaselineDrift("The compiler produced changes beyond the checked labels")
    return candidate, dictionaries
