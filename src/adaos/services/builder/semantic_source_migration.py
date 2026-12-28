"""Migrate retained authoring syntax while preserving an adapted executable."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import json

from adaos.services.contract_evolution.records import digest, seal, validate

from .errors import BuilderWorkflowError


_RULE = "semantic_v2.selection_filter_defaults.v1"
_DEFAULTS = {"effect": "filter", "empty_selection": "show_all"}
_MARKER = "semantic_source_migration"


def selection_filter_defaults(link):
    for key, value in _DEFAULTS.items():
        link.setdefault(key, value)


def migrate_selection_filters(document, *, project_ref, brief=None):
    """Set historical defaults only on retained v2 selection links."""
    if document.get("schema") != "adaos.webui.semantic.v2" or not isinstance(document.get("views"), list):
        return None
    updated = deepcopy(document)
    paths = []
    for index, view in enumerate(updated["views"]):
        if not isinstance(view, dict) or not isinstance(link := view.get("selection_filter"), dict):
            continue
        for field in _DEFAULTS.keys() - link.keys():
            paths.append(f"$.views[{index}].selection_filter.{field}")
        selection_filter_defaults(link)
    if not paths:
        return None

    from .semantic_prototype import validate_semantic_prototype

    validate_semantic_prototype(updated, brief=brief)
    abi = Path(__file__).resolve().parents[2] / "abi" / "webui.semantic.v2.schema.json"
    target_contract = digest(json.loads(abi.read_bytes()))
    recipe = {"ref": "migrator:" + _RULE, "default_values": _DEFAULTS}
    receipt = seal(
        "adaos.contract_migration_receipt.v1", owner_ref=project_ref,
        source_digest=digest(document), effective_digest=digest(updated),
        contract_before_digest=digest(recipe), contract_after_digest=target_contract,
        migrators=[{"ref": recipe["ref"], "digest": digest(recipe), "target_contract_digest": target_contract}],
        transformed_paths=sorted(paths), unresolved=[], validated=True, write_back="explicit_change_required",
    )
    return updated, receipt


def _metadata(webui):
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    return ((page.get("meta") or {}).get("builder") or {})


def plan_for_working_source(service, root, webui, project_ref, *, check_compilation=False):
    """Require exact old provenance before normalizing a working source."""
    from .semantic_graph import _read, _retained_baseline_brief

    path = service._file(root, "semantic.webui.json")
    if not path.is_file() or not (marker := _metadata(webui).get("semantic_digest")):
        return None
    source = _read(path)
    if marker != digest(source):
        return None
    if not any(isinstance(view, dict) and isinstance(link := view.get("selection_filter"), dict)
               and _DEFAULTS.keys() - link.keys() for view in source.get("views", [])):
        return None
    brief = _retained_baseline_brief(source, project_ref, root, (project_ref,))
    plan = migrate_selection_filters(source, project_ref=project_ref, brief=brief)
    if plan and check_compilation:
        from .semantic_prototype import compile_semantic_prototype

        compile_semantic_prototype(plan[0], brief=brief, project_ref=project_ref)
    return plan


def stamp_working_source(webui, *, change_id, transaction_id, receipt):
    """Mark the executable as a working presentation with a retained authoring lineage."""
    builder = _metadata(webui)
    if builder.pop("semantic_digest") != receipt["source_digest"]:
        raise BuilderWorkflowError("The executable no longer references the migrated source")
    builder[_MARKER] = {"change_id": change_id, "transaction_id": transaction_id, "receipt_id": receipt["receipt_id"]}


def read_committed_migration(service, root, webui, project_ref):
    """Resolve migration evidence from the owned transaction, never from a UI claim alone."""
    from .semantic_graph import JOURNAL_SCHEMA, _operation_root, _read

    pointer = _metadata(webui).get(_MARKER)
    if pointer is None:
        return None
    if (not isinstance(pointer, dict) or set(pointer) != {"change_id", "transaction_id", "receipt_id"}
            or not all(isinstance(value, str) and value for value in pointer.values())):
        raise BuilderWorkflowError("Invalid semantic source migration address")
    path = _operation_root(service.workflow, project_ref) / (
        digest([pointer["change_id"], pointer["transaction_id"]])[7:] + ".json"
    )
    entry = _read(path)
    request = entry["request"]
    if (entry.get("schema") != JOURNAL_SCHEMA or entry.get("status") != "committed"
            or entry.get("request_digest") != digest(request) or request.get("project_ref") != project_ref
            or request.get("change_id") != pointer["change_id"] or request.get("transaction_id") != pointer["transaction_id"]):
        raise BuilderWorkflowError("Semantic source migration does not belong to this transaction")
    receipt = validate(entry["result"]["source_basis"]["migration"])
    if (not receipt["validated"] or receipt["unresolved"] or receipt["owner_ref"] != project_ref
            or receipt["receipt_id"] != pointer["receipt_id"] or receipt["source_digest"] != request["semantic_source_digest"]
            or receipt["effective_digest"] != digest(_read(service._file(root, "semantic.webui.json")))):
        raise BuilderWorkflowError("The working semantic source no longer matches its migration receipt")
    return receipt
