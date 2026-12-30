"""Seal the accepted Core Prototype into Automation's isolated source snapshot."""
from __future__ import annotations

import json
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

from adaos.services.artifact_pipeline.storage import mutation_lock
from adaos.services.resources.prototype import prototype_webui_digest
from adaos.services.skill_factory_sources import _copy_source_tree, capture_source_snapshot, source_tree_digest


def accepted_automation_form_contract(workflow, object_type, object_id, acceptance, source_root):
    from .automation_form_contract import compile_form_contract
    from .prototype_history import PrototypeHistoryService

    if (object_type != "scenario" or not isinstance(acceptance, dict)
            or acceptance.get("schema") != "adaos.builder.prototype_acceptance.v1"
            or acceptance.get("decision") != "accepted"):
        return None
    try:
        webui = json.loads((Path(source_root) / "webui.json").read_bytes())
    except FileNotFoundError:
        webui = None
    if webui is None or prototype_webui_digest(webui) != acceptance.get("webui_digest"):
        snapshot = PrototypeHistoryService(workflow).read(object_type, object_id, acceptance["revision"])
        webui = snapshot["after_webui"]
    return compile_form_contract(webui, scenario_id=object_id, acceptance=acceptance)


def accepted_legacy_revision_snapshot(source_root, acceptance):
    """Retain exact legacy design evidence that normal source capture excludes."""
    if not isinstance(acceptance, dict) or acceptance.get("decision") != "accepted":
        return None
    revision = str(acceptance.get("revision") or "")
    if not revision.isdigit():
        return None
    try:
        value = json.loads((Path(source_root) / "ui_revisions" / f"{revision}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(value, dict) or value.get("schema") != "adaos.builder.ui_revision.v1"
            or str(value.get("revision")) != revision
            or value.get("scenario_id") != Path(source_root).name
            or value.get("change_id") != acceptance.get("change_id")
            or not isinstance(value.get("after_webui"), dict)
            or prototype_webui_digest(value["after_webui"]) != acceptance.get("webui_digest")):
        return None
    return {key: value[key] for key in ("schema", "revision", "scenario_id", "change_id", "after_webui")}


def accepted_revision_snapshot(workflow, scenario_id, acceptance):
    """Prefer the accepted executable over the display revision's historical copy."""
    from .accepted_prototype_source import read_accepted_source

    if not isinstance(acceptance, dict) or acceptance.get("decision") != "accepted":
        return None
    project_type, _, project_id = str(acceptance.get("project_ref") or "").partition(":")
    if project_type != "project":
        project_type, project_id = "scenario", scenario_id
    value = read_accepted_source(workflow, project_type, project_id, acceptance)
    if value is not None:
        if value["scenario_id"] != scenario_id:
            raise ValueError("Accepted source belongs to another scenario")
        return {
            "schema": "adaos.builder.ui_revision.v1", "scenario_id": scenario_id,
            "revision": acceptance["revision"], "change_id": acceptance["change_id"],
            "after_webui": value["after_webui"],
        }
    return accepted_legacy_revision_snapshot(workflow.dev_scenarios_root / scenario_id, acceptance)


def materialized_automation_matches_acceptance(*, state_dir, runs_root, factory, object_type, object_id, acceptance):
    """Recognize a trusted implemented base from this accepted design lineage."""
    if object_type != 'scenario' or not isinstance(acceptance, dict):
        return False
    basis = retained_automation_ui(state_dir=state_dir, runs_root=runs_root, factory=factory,
                                   object_type=object_type, object_id=object_id)
    if basis is None or not acceptance.get('revision') or not acceptance.get('webui_digest'):
        return False
    return all(basis["acceptance"].get(key) == acceptance[key] for key in ('revision', 'webui_digest'))


def retained_automation_ui(*, state_dir, runs_root, factory, object_type, object_id):
    """Read WebUI and its accepted design from the same completed Automation task."""
    from .automation_snapshot import snapshot_lock_path

    if object_type != "scenario":
        return None
    root = Path(state_dir) / 'builder/workflow_snapshots' / object_type / object_id / 'automation'
    if not (root / "snapshot.json").is_file():
        return None
    try:
        with mutation_lock(snapshot_lock_path(root)):
            snapshot = json.loads((root / 'snapshot.json').read_text(encoding='utf-8'))
            task_id = snapshot['task_id']
            if (snapshot.get('schema') != 'adaos.builder.automation_snapshot.v2'
                    or snapshot.get('object_type') != object_type or snapshot.get('object_id') != object_id
                    or not isinstance(task_id, str) or not task_id or task_id in {'.', '..'}
                    or Path(task_id).name != task_id):
                return None
            webui_path = root / 'webui.json'
            if webui_path.is_symlink() or webui_path.stat().st_size > 32 * 1024 * 1024:
                return None
            raw = webui_path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != snapshot['file_digests']['webui.json']:
                return None
        assignment = json.loads((Path(runs_root) / task_id / 'input/assignment.json').read_text(encoding='utf-8'))
        prior = assignment['realize_request']['artifacts']['prototype_acceptance']
        if (factory.read_task(task_id).get('status') != 'completed'
                or assignment.get('target', {}).get('type') != object_type
                or assignment.get('target', {}).get('id') != object_id
                or not isinstance(prior, dict)):
            return None
        return {
            "task_id": task_id, "webui_bytes": raw, "acceptance": prior,
            "revision_snapshot": assignment['realize_request']['artifacts'].get('accepted_prototype_revision_snapshot'),
        }
    except (OSError, ValueError, KeyError, TypeError):
        return None


def capture_automation_sources(*, workflow, object_type, object_id, acceptance,
                               state_dir, artifacts, attachments, created_at, preserve_materialized_source=False,
                               observation_profile=None, observation_scope=None):
    artifacts = list(artifacts)
    publication = (workflow._committed_prototype_publication(object_type, object_id)
                   if object_type == "scenario" and acceptance
                   and acceptance.get("decision") == "accepted" else None)
    if publication is None:
        if observation_profile is not None:
            raise ValueError("Workspace observation binding requires an admitted semantic Prototype publication")
        return capture_source_snapshot(state_dir=state_dir, artifacts=artifacts,
                                       attachments=attachments, created_at=created_at)
    compiled = publication["compiled"]
    webui = compiled["webui"]
    if (publication["seed"]["revision"] != acceptance.get("revision")
            or prototype_webui_digest(webui) != acceptance.get("webui_digest")):
        raise ValueError("Core Prototype source differs from the accepted revision")
    matches = [(index, path) for index, (kind, identity, path) in enumerate(artifacts)
               if kind == object_type and identity == object_id]
    bound = None
    if observation_profile is not None:
        if observation_scope is None:
            raise ValueError("Workspace observation binding lacks its admitted owner scope")
        from .workspace_owner_bindings import bind_workspace_observations
        bound = bind_workspace_observations(publication, acceptance=acceptance, profile=observation_profile,
                                           state_dir=state_dir, scope=observation_scope, retain_existing=preserve_materialized_source)
    if preserve_materialized_source:
        # The same design has already become implemented DEV source. Later
        # repairs must start from that mutable source, preserving user edits.
        # A changed owner port cannot silently be rebound over that source.
        if len(matches) == 1:
            receipt_path = Path(matches[0][1]) / "workspace.owner-bindings.json"
            if receipt_path.is_file() or bound is not None:
                try:
                    prior = json.loads(receipt_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise ValueError("Retained workspace binding receipt is unavailable") from exc
                from adaos.domain.artifact_release import canonical_payload_digest
                supplied = prior.get("digest")
                current = bound["receipt"] if bound else {}
                if (supplied != canonical_payload_digest({key: value for key, value in prior.items() if key != "digest"}) or not bound
                        or any(prior.get(key) != current.get(key) for key in
                               ("schema", "profile_digest", "semantic_digest", "prototype_acceptance_digest"))):
                    raise ValueError("Changed workspace owner binding requires a reviewed source transition")
                from .workspace_owner_bindings import verify_workspace_observation_realization
                verify_workspace_observation_realization(Path(matches[0][1]), receipt=prior, reference_webui=bound["webui"])
        return capture_source_snapshot(state_dir=state_dir, artifacts=artifacts,
                                       attachments=attachments, created_at=created_at)
    if bound:
        webui = bound["webui"]
    if len(matches) != 1:
        raise ValueError("Core Prototype requires exactly one owning source artifact")
    staging_root = Path(state_dir) / "builder" / "source_staging"
    staging_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=staging_root, prefix="accepted-prototype-") as temporary:
        index, source = matches[0]
        original_digest = source_tree_digest(source, excluded_dirs=frozenset({'artifacts'}))
        target = Path(temporary) / "scenario"
        _copy_source_tree(source, target, excluded_dirs=frozenset({"artifacts"}))

        def write(relative, value):
            destination = (target / relative).resolve()
            if not destination.is_relative_to(target.resolve()):
                raise ValueError("Core Prototype resource escapes its source artifact")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

        write("webui.json", webui)
        write("semantic.webui.json", publication["document"])
        if bound:
            write("workspace.owner-bindings.json", bound["receipt"])
        else:
            (target / "workspace.owner-bindings.json").unlink(missing_ok=True)
        dictionaries = (bound["locale_dictionaries"] if bound else compiled.get("locale_dictionaries")) or {}
        declared_locales = set()
        for definition in webui.get("ui", {}).get("application", {}).get("resources", {}).values():
            if definition.get("role") != "i18n":
                continue
            locale = definition.get("locale")
            if locale not in dictionaries:
                raise ValueError("Core Prototype source is missing a declared locale")
            write(definition["path"], dictionaries[locale])
            declared_locales.add(locale)
        for locale, dictionary in dictionaries.items():
            if locale not in declared_locales:
                write(f"assets/i18n/{locale}.json", dictionary)
        artifacts[index] = (object_type, object_id, target)
        return capture_source_snapshot(state_dir=state_dir, artifacts=artifacts,
                                       attachments=attachments, created_at=created_at,
                                       activation_source_digests={f'scenarios/{object_id}': original_digest})
