"""Core-owned, bounded semantic edits and retained transaction recovery.

This slice supports bounded presentation and fixture-local edits. Workspace
composition topology operations are pure candidates for a reviewed design
revision, never an implicit change of an accepted Brief. It does not execute
Application commands, alter resource schemas, or provide distributed authorship.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import itertools
import json
import re
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from jsonschema import Draft202012Validator, ValidationError

from adaos.services.artifact_pipeline.storage import atomic_write_bytes, atomic_write_json, mutation_lock
from .errors import PrototypeBriefUnavailable, SemanticBaselineDrift
from .interface_locales import INTERFACE_LOCALES
from .semantic_prototype import compile_semantic_prototype, validate_semantic_prototype
from .semantic_ui import _operation_root
from .workflow import BuilderWorkflowError, BuilderWorkflowService, _LOCK

SCHEMA = "adaos.builder.semantic_graph_change.v1"
JOURNAL_SCHEMA = "adaos.builder.semantic_graph_transaction.v1"
REDUCER = "semantic_graph.labels.v1"
BOUNDED_REDUCER = "semantic_graph.bounded.v1"
INSPECTION_SELECTION = "surface.inspection.selection.set"
INSPECTION_PROPERTY = "fixture.initial_selection_ref"
MOMENT_MEMBER_ORDER = "activity.moment.members.reorder"
MOMENT_ADVICE_COPY = "activity.moment.advice.set"
REVIEWED_ACTIVITY_OPERATIONS = frozenset({MOMENT_MEMBER_ORDER, MOMENT_ADVICE_COPY})
WORKSPACE_LAYOUT_OPERATIONS = frozenset({
    "workspace.group.members.reorder", "workspace.mode.regions.set", "workspace.initial_mode.set",
    *REVIEWED_ACTIVITY_OPERATIONS,
})
_BASELINE_COMPILE_CACHE: dict[tuple[str, str, str, str, str | None], dict[str, Any]] = {}


def supports_field_order(document: Mapping[str, Any], view: Mapping[str, Any]) -> bool:
    """Do not reinterpret implicit relationship display identity as layout."""
    return (view.get("role") == "collection" and view.get("presentation") == "table"
            and len(view.get("field_refs", [])) >= 2
            and not any(item["to_resource_ref"] == view["resource_ref"] and not item.get("label_field_refs")
                        for item in document.get("relationships", [])))


def _view(document: Mapping[str, Any], ref: str) -> dict[str, Any]:
    kind, _, identity = ref.partition(":")
    candidates = [item for item in document["views"] if kind == "view" and item["id"] == identity]
    if len(candidates) != 1:
        raise BuilderWorkflowError(f"semantic view ref must resolve exactly once: {ref}")
    return candidates[0]


def scope_filter(document, ref, field_ref):
    view = _view(document, ref)
    matches = [item for item in view.get('scope_filters', []) if item['field_ref'] == field_ref]
    if view['role'] != 'collection' or view.get('presentation') != 'table' or len(matches) != 1:
        raise BuilderWorkflowError('scope edit requires one existing permanent table filter')
    return matches[0]


def scope_values(document, view):
    """Bound this operation to declared fixture values, never widen to no scope."""
    resource = next(item for item in document['resources'] if item['id'] == view['resource_ref'])
    return {item['field_ref']: [row.get(item['field_ref'], row.get(item['field_ref'].rsplit('.', 1)[-1]))
            for row in resource.get('records', [])] for item in view.get('scope_filters', [])}


def scope_property(field_ref):
    return 'scope_filters.' + field_ref + '.value'


def scope_value_equal(left, right):
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right  # JSON Schema has one number type, not Python int/float.
    return type(left) is type(right) and left == right


def _command(document, ref):
    kind, _, identity = ref.partition(':')
    matches = [item for item in document['commands'] if kind == 'command' and item['id'] == identity]
    if len(matches) != 1:
        raise BuilderWorkflowError('command ref must resolve exactly once')
    return matches[0]


def guard_condition(document, ref):
    condition = (_command(document, ref).get('guard') or {}).get('when')
    if not isinstance(condition, dict) or set(condition) != {'field_ref', 'operator', 'value'} or condition['operator'] != 'equals':
        raise BuilderWorkflowError('guard value edit requires an existing simple equals predicate')
    return condition


def guard_values(document, ref):
    command = _command(document, ref)
    condition = guard_condition(document, ref)
    view = _view(document, 'view:' + command['view_ref'])
    resource = next(item for item in document['resources'] if item['id'] == view['resource_ref'])
    field = next(item for item in resource['fields'] if item['id'] == condition['field_ref'])
    values = [item['value'] for item in field.get('options', [])] or [item.get(field['id']) for item in resource['records']]
    values.append(condition['value'])
    return [value for index, value in enumerate(values) if value not in (None, '') and
        not any(scope_value_equal(value, other) for other in values[:index])]


def fixture_surface(document: Mapping[str, Any], ref: str) -> dict[str, Any]:
    kind, _, identity = ref.partition(":")
    from .semantic_surfaces import document_workspace_contract
    mappings = document_workspace_contract(document)["surface_mappings"]
    matches = [surface for surface in document.get("capability_surfaces", [])
               if kind == "surface" and surface["id"] == identity
               and surface.get("binding_mode") == "fixture" and surface["capability_ref"] in mappings]
    if len(matches) != 1:
        raise BuilderWorkflowError("semantic surface ref must resolve to an admitted fixture surface")
    return matches[0]


def inspection_surface(document: Mapping[str, Any], ref: str) -> dict[str, Any]:
    surface = fixture_surface(document, ref)
    if surface["capability_ref"] != "ui.list":
        raise BuilderWorkflowError("inspection edit requires an admitted fixture inspection")
    return surface


def inspection_values(document: Mapping[str, Any], ref: str) -> list[str | None]:
    surface = inspection_surface(document, ref)
    return [None, *[item["id"] for item in surface["fixture"]["items"] if item["eligible"]]]


def label_property(ref: str) -> str:
    return "title" if ref.startswith(("view:", "surface:")) else "label"


def operation_property(operation: Mapping[str, Any]) -> str:
    kind = operation["kind"]
    if kind == "label.set":
        return label_property(operation["ref"]) + "." + operation["locale"]
    if kind == "command.guard.value.set":
        return "guard.when.value"
    if kind == "view.scope.value.set":
        return scope_property(operation["field_ref"])
    if kind == INSPECTION_SELECTION:
        return INSPECTION_PROPERTY
    if kind == "workspace.group.members.reorder":
        return "members"
    if kind == "workspace.mode.regions.set":
        return "region_refs"
    if kind == "workspace.initial_mode.set":
        return "mode_switcher.initial_mode"
    if kind == MOMENT_MEMBER_ORDER:
        return operation["role"] + "_refs"
    if kind == MOMENT_ADVICE_COPY:
        return "advice." + operation["locale"]
    return "field_refs"


def operation_write_set(ops: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Derive actual property writes from checked operations, never caller claims."""
    rows = []
    for item in ops:
        kind = item["kind"]
        value_key = {"label.set": "text", MOMENT_ADVICE_COPY: "text", "view.fields.reorder": "field_refs",
                     "workspace.group.members.reorder": "member_refs", MOMENT_MEMBER_ORDER: "member_refs",
                     "workspace.mode.regions.set": "region_refs"}.get(kind, "value")
        row = {"seq": item["seq"], "kind": kind, "ref": item["ref"],
               "property": operation_property(item), "before": copy.deepcopy(item["expected"]),
               "after": copy.deepcopy(item[value_key])}
        if kind == INSPECTION_SELECTION:
            # The representative proof is a deterministic consequence of the
            # same local selection, never a separate model-supplied write.
            row["derived_properties"] = ["proof.selected_ref"]
        rows.append(row)
    return rows


def digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _contract() -> dict[str, Any]:
    return json.loads((Path(__file__).resolve().parents[2] / "abi/builder.semantic_graph_change.v1.schema.json").read_text(encoding="utf-8"))


def _read(path: Path) -> dict[str, Any]:
    if path.stat().st_size > 2 * 1024 * 1024:
        raise BuilderWorkflowError("semantic artifact exceeds the bounded slice")
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise BuilderWorkflowError("semantic artifact must be an object")
    return value


def _label(document: Mapping[str, Any], ref: str) -> dict[str, Any]:
    kind, _, identity = ref.partition(":")
    if kind == "view":
        candidates = [item["title"] for item in document["views"] if item["id"] == identity]
    elif kind == "surface":
        candidates = [fixture_surface(document, ref)["title"]]
    elif kind == "field":
        candidates = [field["label"] for resource in document["resources"] for field in resource["fields"]
                      if (field['id'] if str(field['id']).startswith(f"{resource['id']}.")
                          else f"{resource['id']}.{field['id']}") == identity]
    else:
        candidates = []
    if len(candidates) != 1:
        raise BuilderWorkflowError(f"semantic label ref must resolve exactly once: {ref}")
    return candidates[0]


def _text_nodes(value: Any):
    if isinstance(value, Mapping):
        if "key" in value and any(locale in value for locale in ("en", "ru")):
            yield value
        for child in value.values():
            yield from _text_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _text_nodes(child)


def reduce_semantic_graph(graph: Mapping[str, Any], ops: Sequence[Mapping[str, Any]], *,
                          write_refs: Sequence[str], brief: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Pure ordered reduction over the canonical graph representation."""
    from .semantic_graph_model import (
        canonicalize_semantic_graph,
        semantic_graph_diff,
        semantic_graph_receipt,
        semantic_graph_to_document,
        validate_semantic_graph,
    )

    validate_semantic_graph(graph, brief=brief)
    original = copy.deepcopy(dict(graph))
    result = copy.deepcopy(dict(graph))
    schema = _contract()
    validator = Draft202012Validator({"$schema": schema["$schema"], "$defs": schema["$defs"], "$ref": "#/$defs/op"})
    if not ops or len(ops) > 16 or not write_refs or len(write_refs) > 16:
        raise BuilderWorkflowError("bounded semantic operation count required")
    inverse = []
    for seq, operation in enumerate(ops, 1):
        document = semantic_graph_to_document(result, brief=brief)
        nodes = {item["ref"]: item for item in result["nodes"]}
        try:
            validator.validate(dict(operation))
        except ValidationError as exc:
            raise BuilderWorkflowError(f"invalid semantic operation: {exc.message}") from exc
        if operation["seq"] != seq:
            raise BuilderWorkflowError("semantic operation sequence must be contiguous")
        if operation["ref"] not in write_refs:
            raise BuilderWorkflowError("semantic operation is outside the admitted write scope")
        kind = operation["kind"]
        if kind == INSPECTION_SELECTION:
            surface = inspection_surface(document, operation["ref"])
            current = surface["fixture"]["initial_selection_ref"]
            if current != operation["expected"]:
                raise BuilderWorkflowError("semantic inspection precondition failed")
            value = operation["value"]
            if value not in inspection_values(document, operation["ref"]):
                raise BuilderWorkflowError("inspection selection must retain an eligible exact fixture identity")
            inverse.append({**operation, "expected": value, "value": current})
            target = nodes[operation["ref"]]["payload"]
            target["fixture"]["initial_selection_ref"] = value
            target["proof"]["selected_ref"] = value
            result = canonicalize_semantic_graph(result, brief=brief)
            continue
        if kind in WORKSPACE_LAYOUT_OPERATIONS:
            # Pure graph edits preserve all owner payloads. A modified accepted
            # design is validated/reviewed through the full candidate path
            # before it can become the current Prototype.
            node = nodes.get(operation["ref"])
            if not node:
                raise BuilderWorkflowError("workspace graph ref must resolve exactly once")
            target = node["payload"]
            if kind == MOMENT_MEMBER_ORDER:
                if node["kind"] != "activity_moment":
                    raise BuilderWorkflowError("activity order requires an existing moment")
                role = operation_property(operation)
                order = list(target[role])
                if order != operation["expected"]:
                    raise BuilderWorkflowError("semantic moment order precondition failed")
                if set(order) != set(operation["member_refs"]):
                    raise BuilderWorkflowError("moment reorder must preserve exactly the members of the same role")
                inverse.append({**operation, "expected": list(operation["member_refs"]), "member_refs": order})
                target[role] = list(operation["member_refs"])
            elif kind == MOMENT_ADVICE_COPY:
                from .activity_advice_revision import update_advice
                if node["kind"] != "activity_moment":
                    raise BuilderWorkflowError("tip edit requires an existing moment")
                prior = update_advice(target, operation)
                inverse.append({**operation, "expected": operation["text"], "text": prior})
            elif kind == "workspace.group.members.reorder":
                if node["kind"] != "workspace_group":
                    raise BuilderWorkflowError("workspace edit requires an existing group")
                members = {member["ref"]: member for member in target["members"]}
                order = list(members)
                if order != operation["expected"]:
                    raise BuilderWorkflowError("semantic group order precondition failed")
                if set(order) != set(operation["member_refs"]):
                    raise BuilderWorkflowError("group reorder must preserve exactly the existing members and slots")
                inverse.append({**operation, "expected": list(operation["member_refs"]), "member_refs": order})
                target["members"] = [members[ref] for ref in operation["member_refs"]]
            elif kind == "workspace.mode.regions.set":
                if node["kind"] != "workspace_mode":
                    raise BuilderWorkflowError("workspace edit requires an existing mode")
                current = list(target["region_refs"])
                if current != operation["expected"]:
                    raise BuilderWorkflowError("semantic mode region precondition failed")
                inverse.append({**operation, "expected": list(operation["region_refs"]), "region_refs": current})
                target["region_refs"] = list(operation["region_refs"])
            else:
                if node["kind"] != "workspace_composition" or target.get("mode_switcher") is None:
                    raise BuilderWorkflowError("workspace edit requires an existing mode switcher")
                current = target["mode_switcher"]["initial_mode"]
                if current != operation["expected"]:
                    raise BuilderWorkflowError("semantic initial mode precondition failed")
                inverse.append({**operation, "expected": operation["value"], "value": current})
                target["mode_switcher"]["initial_mode"] = operation["value"]
            result = canonicalize_semantic_graph(result, brief=brief)
            continue
        if operation['kind'] == 'command.guard.value.set':
            condition = guard_condition(document, operation['ref'])
            if digest(condition['value']) != digest(operation['expected']):
                raise BuilderWorkflowError('semantic guard precondition failed')
            matching = [value for value in guard_values(document, operation['ref']) if scope_value_equal(value, operation['value'])]
            if not matching:
                raise BuilderWorkflowError('guard value must remain within its declared typed domain')
            value = matching[0]
            inverse.append({**operation, 'expected': copy.deepcopy(value), 'value': copy.deepcopy(condition['value'])})
            nodes[operation['ref']]['payload']['guard']['when']['value'] = copy.deepcopy(value)
            result = canonicalize_semantic_graph(result, brief=brief)
            continue
        if operation['kind'] == 'view.scope.value.set':
            view = _view(document, operation['ref'])
            scoped = scope_filter(document, operation['ref'], operation['field_ref'])
            if digest(scoped['value']) != digest(operation['expected']):
                raise BuilderWorkflowError('semantic scope precondition failed')
            values = scope_values(document, view)[operation['field_ref']]
            matching = [value for value in values if scope_value_equal(value, operation['value'])]
            if operation['value'] in (None, '') or not matching:
                raise BuilderWorkflowError('scope value must preserve a declared, typed fixture boundary')
            value = matching[0]
            inverse.append({**operation, 'expected': copy.deepcopy(value), 'value': copy.deepcopy(scoped['value'])})
            target = next(item for item in nodes[operation['ref']]['payload']['scope_filters']
                          if item['field_ref'] == operation['field_ref'])
            target['value'] = copy.deepcopy(value)
            result = canonicalize_semantic_graph(result, brief=brief)
            continue
        if operation["kind"] == "view.fields.reorder":
            view = _view(document, operation["ref"])
            if view.get("role") != "collection" or view.get("presentation") != "table":
                raise BuilderWorkflowError("column reordering requires an existing table collection view")
            if not supports_field_order(document, view):
                raise BuilderWorkflowError("column reordering requires explicit relationship display fields for a lookup target")
            if view["field_refs"] != operation["expected"]:
                raise BuilderWorkflowError("semantic field order precondition failed")
            if set(view["field_refs"]) != set(operation["field_refs"]):
                raise BuilderWorkflowError("column reordering must preserve exactly the existing field refs")
            inverse.append({**operation, "expected": copy.deepcopy(operation["field_refs"]),
                            "field_refs": copy.deepcopy(view["field_refs"])})
            nodes[operation['ref']]['payload']["field_refs"] = list(operation["field_refs"])
            result = canonicalize_semantic_graph(result, brief=brief)
            continue
        label = _label(document, operation["ref"])
        if any(node is not label and node.get("key") == label["key"] for node in _text_nodes(document)):
            raise BuilderWorkflowError("shared locale key prevents an isolated semantic label edit")
        locale = operation["locale"]
        if locale not in label or label[locale] != operation["expected"]:
            raise BuilderWorkflowError("semantic label precondition failed")
        if not operation["text"].strip():
            raise BuilderWorkflowError("semantic label cannot be blank")
        inverse.append({**operation, "expected": operation["text"], "text": label[locale]})
        property_name = label_property(operation["ref"])
        if operation["ref"] not in nodes or property_name not in nodes[operation["ref"]]["payload"]:
            raise BuilderWorkflowError("semantic graph label node is missing")
        nodes[operation["ref"]]["payload"][property_name][locale] = operation["text"]
        result = canonicalize_semantic_graph(result, brief=brief)

    document = semantic_graph_to_document(result, brief=brief)
    validate_semantic_prototype(document, brief=brief)
    graph_diff = semantic_graph_diff(original, result, brief=brief)
    if set(graph_diff["write_refs"]) - set(write_refs):
        raise BuilderWorkflowError("semantic graph reduction changed nodes outside the admitted write scope")
    inverse = [{**operation, "seq": seq} for seq, operation in enumerate(reversed(inverse), 1)]
    return {"semantic_graph": result, "semantic_document": document,
            "semantic_digest": digest(document), "inverse_ops": inverse,
            "write_set": operation_write_set(ops), "graph_diff": graph_diff,
            "semantic_graph_receipt": semantic_graph_receipt(result),
            "reducer": BOUNDED_REDUCER if any(item["kind"] != "label.set" for item in ops) else REDUCER}


def reduce_graph(document: Mapping[str, Any], ops: Sequence[Mapping[str, Any]], *,
                 write_refs: Sequence[str], brief: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Compatibility entry point backed by the canonical graph reducer."""
    from .semantic_graph_model import semantic_document_to_graph

    if document.get("schema") != "adaos.webui.semantic.v2":
        raise BuilderWorkflowError("semantic graph reduction requires semantic v2")
    # Preserve the established operation-specific failure before canonical
    # graph admission.  A malformed candidate cannot use this to mutate; it
    # only receives the same bounded diagnostic as the pre-graph reducer.
    for operation in ops:
        if operation.get("kind") == "view.fields.reorder":
            view = _view(document, operation.get("ref", ""))
            if view.get("role") != "collection" or view.get("presentation") != "table":
                raise BuilderWorkflowError(
                    "column reordering requires an existing table collection view"
                )
    return reduce_semantic_graph(
        semantic_document_to_graph(document, brief=brief), ops, write_refs=write_refs, brief=brief
    )


def _runtime_projection(webui: Mapping[str, Any]) -> dict[str, Any]:
    """Compare executable UI across the supported authoring representations."""
    from adaos.services.interface_deprecations import migrate_deprecated_interfaces
    owner = str(webui["ui"]["application"]["desktop"]["pageSchema"]["id"])
    value, _migration = migrate_deprecated_interfaces(webui, owner=owner)

    def externalize(value):
        if isinstance(value, list):
            return [externalize(item) for item in value]
        if not isinstance(value, Mapping):
            return value
        if value.get("type") == "item.details" and isinstance(value.get("inputs"), Mapping):
            inputs = value["inputs"]
            if (isinstance(inputs.get("fields"), list) and inputs["fields"]
                    and inputs.get("emptyText") == "No details available." and "emptyText_i18n" not in inputs):
                # Legacy Builder persisted this default after semantic compilation.
                value = {**value, "inputs": {key: item for key, item in inputs.items() if key != "emptyText"}}
        return {key: item["key"] if (
            key.endswith("_i18n") and isinstance(item, Mapping)
            and set(item) == {"key", "fallback"}
            and isinstance(item["key"], str) and item["key"]
            and item["fallback"] == value.get(key[:-5],
                value.get('title') if key == 'label_i18n' else None)
        ) else externalize(item) for key, item in value.items()}

    value = externalize(value)
    ui = value["ui"]
    ui.pop("version", None)
    if ui.get("manifest") == "webui.json":
        # Legacy revision restore adds a pointer to the very document being compared.
        ui.pop("manifest")
    app = ui["application"]
    page = app["desktop"]["pageSchema"]
    metadata = page["meta"]["builder"]
    for key in ("ui_revision", "proto", "scenario_id", "process_constraints", "automation_requirements"):
        metadata.pop(key, None)
    resources = app.get("resources", {})
    for identity, resource in list(resources.items()):
        locale = resource.get("locale")
        if locale in INTERFACE_LOCALES and resource == {
            "kind": "data", "role": "i18n", "locale": locale,
            "path": f"assets/i18n/{locale}.json", "mime": "application/json", "delivery": "core",
        } and identity == f"{page['id']}.i18n.{locale}":
            resources.pop(identity)
    if not resources:
        app.pop("resources", None)
    return value


def _scenario_root(project_ref: str, runtime_root: Path | None) -> Path | None:
    if not re.fullmatch(r"(?:project|scenario):[A-Za-z0-9_.-]{1,160}", project_ref):
        return None
    object_id = project_ref.partition(":")[2]
    if runtime_root is None:
        from adaos.sdk.core._ctx import require_ctx
        try:
            ctx = require_ctx('builder.semantic_baseline')
        except RuntimeError:
            return None
        if not all(callable(getattr(ctx.paths, name, None)) for name in (
            'dev_skills_dir', 'dev_scenarios_dir', 'workspace_dir', 'dev_projects_dir')):
            return None
        try:
            runtime_root = BuilderWorkflowService.from_context().project_root('scenario', object_id)
        except FileNotFoundError:
            return None
    root = Path(runtime_root)
    return root if root.name == object_id else None


def _scenario_title_projection(project_ref: str, runtime_root: Path | None, page: Mapping[str, Any]):
    """Bind host title metadata only to the canonical selected scenario manifest."""
    root = _scenario_root(project_ref, runtime_root)
    if root is None:
        return None
    object_id = root.name
    path = root / 'scenario.yaml'
    if not path.is_file() or path.is_symlink():
        return None
    if path.stat().st_size > 2 * 1024 * 1024:
        raise BuilderWorkflowError('scenario manifest exceeds the bounded slice')
    import yaml
    manifest = yaml.safe_load(path.read_text(encoding='utf-8-sig'))
    if (not isinstance(manifest, Mapping) or manifest.get('id') != object_id
        or manifest.get('title') != page.get('title')):
        return None
    binding = manifest.get('title_i18n')
    if (not isinstance(binding, Mapping) or set(binding) != {'key', 'fallback'}
        or binding.get('key') != f'scenario.{object_id}.title'
        or not isinstance(binding.get('fallback'), str) or not binding['fallback']):
        return None
    return dict(binding)


def _retained_baseline_brief(document: Mapping[str, Any], source_ref: str, runtime_root: Path | None,
                            compilation_refs: Sequence[str]) -> dict[str, Any] | None:
    """Recover the exact authority behind typed deferrals in a legacy revision."""
    if all(str(item.get("requirement_ref", "")).startswith(("job:", "residual:"))
           for item in document.get("automation_requirements") or []):
        return None
    root = _scenario_root(source_ref, runtime_root)
    from .generation_origin import verify_origin
    from .task_spec import verify_identity
    if root is not None:
        owning_refs = {f"scenario:{root.name}", f"project:{root.name}", *filter(None, compilation_refs)}
        journal = root / "llm_jobs"
        for path in journal.glob("generation-plan-*.json") if not journal.is_symlink() else ():
            if path.is_symlink() or not re.fullmatch(r"generation-plan-[0-9a-f]{24}\.json", path.name):
                continue
            try:
                record = _read(path)
                brief, task, plan = (record[key] for key in ("brief", "task_spec", "generation_plan"))
                if (record.get("schema") != "adaos.builder.generation_admission.v1"
                        or brief.get("brief_id") != document["brief_ref"]
                        or brief.get("digest") != document["brief_digest"]
                        or task["scope"]["project_ref"] not in owning_refs
                        or task.get("interpretation_status") != "admitted"
                        or task.get("brief_digest") != brief["digest"]
                        or plan.get("brief_ref") != brief["brief_id"] or plan.get("brief_digest") != brief["digest"]
                        or plan.get("task_spec_ref") != task["task_spec_id"] or plan.get("task_spec_digest") != task["digest"]
                        or plan.get("generation_plan_id") != "generation-plan:" + path.stem.removeprefix("generation-plan-")):
                    continue
                verify_identity(brief, id_key="brief_id", prefix="brief:")
                origin = record.get("execution_origin")
                if origin is not None:
                    verify_origin(origin, plan, task=task)
                else:
                    if plan.get("execution_origin_required"):
                        continue
                    verify_identity(task, id_key="task_spec_id", prefix="task:")
                    verify_identity(plan, id_key="generation_plan_id", prefix="generation-plan:")
                return brief
            except (OSError, KeyError, TypeError, AttributeError, ValueError, BuilderWorkflowError):
                continue
    raise PrototypeBriefUnavailable(brief_ref=document.get("brief_ref"), brief_digest=document.get("brief_digest"))


def verify_baseline(document: Mapping[str, Any], webui: Mapping[str, Any], *, project_ref: str,
                    runtime_root: Path | None = None, accepted_brief: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Compare the effective UI with recompilation under its admitted profile."""
    from adaos.services.ui_component_contracts import component_contract_for_webui
    from .semantic_request_scope import current_target

    source_ref = project_ref
    compilation_refs = (project_ref,)
    if not project_ref and (selected := current_target()):
        from .authoring_scope import resolve_authoring_scope

        workflow = BuilderWorkflowService.from_context()
        scope = resolve_authoring_scope(workflow, selected)
        if scope["object_type"] != "scenario":
            raise BuilderWorkflowError("Prototype baseline requires a selected scenario")
        scenario_id = scope["object_id"]
        source_ref = f"scenario:{scenario_id}"
        runtime_root = workflow.project_root("scenario", scenario_id)
        owner = workflow._owner_project_manifest("scenario", scenario_id)
        # Older addressed Builder sessions rehydrate from scenario artifacts and
        # omit the logical Project ref. Reproduce the retained source in its
        # possible namespaces without accepting another project's presentation.
        compilation_refs = (source_ref, "")
        if owner is not None:
            compilation_refs = (f"project:{owner['id']}", *compilation_refs)
    with component_contract_for_webui(webui) as projection:
        result = _verify_baseline_profile(document, webui, source_ref=source_ref, runtime_root=runtime_root,
                                          compilation_refs=compilation_refs, accepted_brief=accepted_brief)
        return {**result, "component_contract": projection["provenance"]}


def _verify_baseline_profile(document: Mapping[str, Any], webui: Mapping[str, Any], *, source_ref: str,
                             runtime_root: Path | None, compilation_refs: Sequence[str],
                             accepted_brief: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if document.get("schema") != "adaos.webui.semantic.v2":
        raise BuilderWorkflowError("semantic baseline requires v2 source")
    from .semantic_admission import compiler_digest
    source_digest = digest(document)
    implementation_digest = compiler_digest()
    actual = _runtime_projection(webui)
    if accepted_brief is not None:
        from .task_spec import verify_identity

        verify_identity(accepted_brief, id_key="brief_id", prefix="brief:")
        if (accepted_brief["brief_id"], accepted_brief["digest"]) != (document.get("brief_ref"), document.get("brief_digest")):
            raise SemanticBaselineDrift("The accepted Prototype Brief belongs to another semantic source")
        brief = accepted_brief
    else:
        brief = _retained_baseline_brief(document, source_ref, runtime_root, compilation_refs)
    locales = tuple(locale for locale in INTERFACE_LOCALES if locale in document["title"])
    for project_ref, locale in itertools.product(compilation_refs, locales):
        key = (project_ref, source_digest, implementation_digest, locale, brief.get("digest") if brief else None)
        with _LOCK:
            compiled = _BASELINE_COMPILE_CACHE.get(key)
            if compiled is None:
                compiled = compile_semantic_prototype(document, brief=brief, project_ref=project_ref, primary_locale=locale)
                if len(_BASELINE_COMPILE_CACHE) >= 32:
                    _BASELINE_COMPILE_CACHE.pop(next(iter(_BASELINE_COMPILE_CACHE)))
                _BASELINE_COMPILE_CACHE[key] = copy.deepcopy(compiled)
            else:
                compiled = copy.deepcopy(compiled)
        if compiled["semantic_digest"] != source_digest:
            raise BuilderWorkflowError("semantic baseline source is not canonical; explicit normalization is required")
        if _runtime_projection(compiled["webui"]) == actual:
            return {"compiled": compiled, "primary_locale": locale, "semantic_digest": source_digest,
                    "brief": brief, "compilation_ref": project_ref}
        projected = copy.deepcopy(compiled["webui"])
        page = projected["ui"]["application"]["desktop"]["pageSchema"]
        actual_title = webui['ui']['application']['desktop']['pageSchema'].get('title_i18n')
        title_binding = (_scenario_title_projection(source_ref, runtime_root, page)
            if isinstance(actual_title, Mapping)
            and actual_title.get('key') == f"scenario.{source_ref.partition(':')[2]}.title" else None)
        if title_binding:
            page["title_i18n"] = title_binding
            if _runtime_projection(projected) == actual:
                return {"compiled": compiled, "primary_locale": locale, "semantic_digest": source_digest,
                        "brief": brief, "compilation_ref": project_ref}
    raise SemanticBaselineDrift("semantic baseline drift: effective UI differs from compiled source")


def _bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


@dataclass(slots=True)
class SemanticGraphService:
    workflow: BuilderWorkflowService

    @classmethod
    def from_context(cls):
        return cls(BuilderWorkflowService.from_context())

    @staticmethod
    def _file(root: Path, name: str) -> Path:
        if not (name in {"semantic.webui.json", "webui.json", "scenario.json", "ui_revisions/current.txt"}
                or name in {f"assets/i18n/{locale}.json" for locale in INTERFACE_LOCALES}
                or re.fullmatch(r"ui_revisions/[0-9]{3,6}\.json", name)):
            raise BuilderWorkflowError("unsupported semantic transaction artifact path")
        target = (root / name).resolve()
        if not target.is_relative_to(root.resolve()):
            raise BuilderWorkflowError("semantic artifact escapes project ownership")
        return target

    def verify_locale_assets(self, root: Path, baseline: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        """Check required projections before proposing or applying any edit."""
        values = {}
        for locale, expected in baseline["compiled"]["locale_dictionaries"].items():
            path = self._file(root, f"assets/i18n/{locale}.json")
            if not path.is_file():
                raise BuilderWorkflowError("semantic baseline drift: required locale dictionary is missing")
            existing = _read(path)
            if any(existing.get(key) != text for key, text in expected.items()):
                raise BuilderWorkflowError("semantic baseline drift: locale dictionary differs")
            values[locale] = existing
        return values

    def _working_edit_baseline(self, root, revision, document, webui, *, allow_continuation):
        project_ref = f"project:{root.name}"
        try:
            baseline = verify_baseline(document, webui, project_ref=project_ref, runtime_root=root)
        except SemanticBaselineDrift:
            if not allow_continuation:
                raise
            recovered = self._reconciled_edit_baseline(root, revision, document, webui)
            if recovered is None:
                raise
            return recovered
        return baseline, self.verify_locale_assets(root, baseline)

    def _reconciled_edit_baseline(self, root, revision, document, webui):
        from .semantic_continuation import implementation_digest, read_locales, recover_baseline

        locales = read_locales(self, root)
        baseline = recover_baseline(
            self, root=root, revision=revision, document=document, working=webui, locales=locales,
        )
        if baseline is None:
            return None
        return {**baseline, "implementation_base_digest": implementation_digest(webui, locales)}, locales

    def _restore(self, root: Path, files: Mapping[str, Any]) -> None:
        for name, encoded in files.items():
            path = self._file(root, name)
            if encoded is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, base64.b64decode(encoded, validate=True))

    def _commit_working_edit(self, root, object_id, path, request, result, after_files, *,
                             actor, metadata, base_artifacts=None):
        before_files = {name: base64.b64encode(self._file(root, name).read_bytes()).decode("ascii")
                        if self._file(root, name).is_file() else None for name in after_files}
        for name, expected in (base_artifacts or {}).items():
            saved = before_files[name]
            if (digest(json.loads(base64.b64decode(saved))) if saved is not None else None) != expected:
                raise SemanticBaselineDrift("The working interface changed before the Prototype edit was recorded")
        journal = {"schema": JOURNAL_SCHEMA, "status": "prepared", "request": request,
                   "request_digest": digest(request), "result": result, "before_files": before_files,
                   "after_files": {name: base64.b64encode(raw).decode("ascii") for name, raw in after_files.items()}}
        if len(_bytes(journal)) > 2 * 1024 * 1024:
            raise BuilderWorkflowError("Prototype transaction journal exceeds bounded capacity")
        atomic_write_json(path, journal)
        try:
            self._restore(root, journal["after_files"])
            self.workflow.transition("scenario", object_id, "prototype_revision_recorded", actor=actor,
                                     expected_generation=request["expected_generation"], metadata=metadata)
            journal["status"] = "committed"
            atomic_write_json(path, journal)
        except Exception:
            self._recover(root, object_id)
            raise
        return result

    def _recover(self, root: Path, object_id: str) -> None:
        from .publication_semantic_edits import NATIVE_JOURNAL, reconcile_journal

        for path in sorted(_operation_root(self.workflow, f"scenario:{object_id}").glob("*.json")):
            journal = _read(path)
            if journal.get("schema") != JOURNAL_SCHEMA or journal.get("status") != "prepared":
                continue
            current = self.workflow.lifecycle_state("scenario", object_id)
            if journal.get("authority") == NATIVE_JOURNAL:
                reconcile_journal(self.workflow, object_id, path, journal, current)
                continue
            request = journal["request"]
            if request["project_ref"] != f"scenario:{object_id}" or digest(request) != journal["request_digest"]:
                raise BuilderWorkflowError("semantic transaction recovery identity mismatch")
            if (current.get("prototype") or {}).get("publication_ref"):
                # The same numerical revision can now belong to a native
                # publication. A pre-cutover journal cannot restore a DEV
                # mirror or claim this revision as its own completed operation.
                journal["status"] = "aborted"
                atomic_write_json(path, journal)
                continue
            if (current.get("change") or {}).get("change_id") != request["change_id"]:
                raise BuilderWorkflowError("pending semantic transaction has a conflicting Change")
            canonical = self.workflow._read_state("scenario", object_id).get("workflow", {})
            head = (canonical.get("prototype") or {}).get("head_revision")
            generation = canonical.get("generation", 0)
            for name, before in journal["before_files"].items():
                target = self._file(root, name)
                present = base64.b64encode(target.read_bytes()).decode("ascii") if target.is_file() else None
                if present not in (before, journal["after_files"][name]):
                    raise BuilderWorkflowError("semantic transaction recovery found conflicting artifact bytes")
            if head == journal["result"]["revision"] and generation == request["expected_generation"] + 1:
                self._restore(root, journal["after_files"])
                journal["status"] = "committed"
                atomic_write_json(path, journal)
            elif generation == request["expected_generation"]:
                self._restore(root, journal["before_files"])
                journal["status"] = "aborted"
                atomic_write_json(path, journal)
            else:
                raise BuilderWorkflowError("pending semantic transaction has a conflicting revision")

    def inspect(self, *, project_ref: str) -> dict[str, Any]:
        """On-demand source/ref/write-set inspection; never recovers or selects UI."""
        from .authoring_scope import AuthoringScopeRejected, verify_frozen_authoring_scope
        from .publication_edit_basis import PublicationEditBasis
        from .publication_semantic_edits import read_current_edit
        from .semantic_inspector import semantic_refs, dependency_refs, write_rows
        if not re.fullmatch(r"(scenario|skill):[A-Za-z0-9_.-]{1,160}", project_ref):
            raise BuilderWorkflowError("semantic inspector requires an addressed scenario or skill")
        kind, _, object_id = project_ref.partition(":")
        if kind == "skill":
            from .modal_sources import inspect_skill_modals

            root = self.workflow.project_root(kind, object_id)
            path = self._file(root, "webui.json")
            return inspect_skill_modals(_read(path) if path.is_file() else {}, project_ref=project_ref)
        root = self.workflow.project_root("scenario", object_id)
        packet = {"schema": "adaos.builder.semantic_inspector.v1", "project_ref": project_ref,
                  "status": "source_missing", "refs": [], "write_set": [], "read_refs": [],
                  "dependency_refs": [], "admitted_write_refs": [], "transaction": None,
                  "read_scope": "full_semantic_source_and_effective_compiled_ui",
                  "inventory_scope": "resources_fields_views_relationships_commands",
                  "supported_operations": ["label.set", "view.fields.reorder", "view.scope.value.set", "command.guard.value.set"],
                  "supported_operations_text": "label.set, view.fields.reorder, view.scope.value.set, command.guard.value.set"}
        with _LOCK:
            stage = "source_verification"
            try:
                reconciled = False
                published = PublicationEditBasis.current(self.workflow, object_id, observe_history=True)
                scope_changed = False
                if published is not None:
                    document, revision = published.document, published.revision
                    brief = published.brief
                    packet.update(source_authority="immutable_prototype_publication", publication_ref=published.publication_ref)
                    if published.source_scope is not None:
                        try:
                            verify_frozen_authoring_scope(self.workflow, published.source_scope)
                        except AuthoringScopeRejected as exc:
                            scope_changed = True
                            packet.update(block_reason="prototype_authoring_scope_changed", block_detail=str(exc),
                                          supported_operations=[], supported_operations_text="")
                else:
                    if not self._file(root, "semantic.webui.json").is_file():
                        from .current_webui import inspect_current

                        projection = inspect_current(self, root, object_id)
                        if projection:
                            return {**packet, **projection}
                        packet["status_label"] = "Semantic source is missing"
                        return packet
                    document = _read(self._file(root, "semantic.webui.json"))
                    revision = self.workflow.current_prototype_revision("scenario", object_id)
                    webui = _read(self._file(root, "webui.json"))
                    from .current_webui import inspect_current
                    from .semantic_source_migration import plan_for_working_source, read_committed_migration

                    migrated = read_committed_migration(self, root, webui, project_ref)
                    if migrated:
                        current = inspect_current(self, root, object_id)
                        if current is None:
                            raise BuilderWorkflowError("The migrated executable is unavailable")
                        return {**packet, **current, "source_migration_ref": migrated["receipt_id"],
                                "block_detail": "Completed source migration " + migrated["receipt_id"]}
                    if migration := plan_for_working_source(self, root, webui, project_ref):
                        return {**packet, "status": "blocked", "status_label": "Source migration available",
                                "block_reason": "semantic_source_migration_available",
                                "source_migration_ref": migration[1]["receipt_id"],
                                "block_detail": "The retained selection links can be normalized during a confirmed Prototype edit."}
                    try:
                        baseline = verify_baseline(document, webui, project_ref=f"project:{object_id}", runtime_root=root)
                    except SemanticBaselineDrift:
                        recovered = self._reconciled_edit_baseline(root, revision, document, webui)
                        if recovered is None:
                            raise
                        baseline, _ = recovered
                        reconciled = True
                    else:
                        stage = "locale_verification"
                        self.verify_locale_assets(root, baseline)
                    brief = baseline["brief"]
                stage = "reference_inventory"
                refs = semantic_refs(document, brief=brief)
                if reconciled:
                    packet.update(supported_operations=["label.set"], supported_operations_text="label.set")
                    for node in refs:
                        properties = [name for name in node["supported_writes"] if name.startswith(("label.", "title."))]
                        node.update(supported_writes=properties, writes_text=", ".join(properties))
                packet.update(status="verified", source_revision=revision, base_hash=digest(document),
                              refs=refs, ref_count=len(refs), read_refs=sorted(item["ref"] for item in refs))
                if scope_changed:
                    packet["status_label"] = "Verified source. Authoring scope requires reconciliation"
                    for node in refs:
                        node.update(supported_writes=[], writes_text="")
                    return packet
                if any(item["kind"] == "surface" for item in refs):
                    packet["inventory_scope"] = "resources_fields_views_relationships_commands_surfaces"
                    if any(INSPECTION_PROPERTY in item["supported_writes"] for item in refs):
                        packet["supported_operations"].append(INSPECTION_SELECTION)
                        packet["supported_operations_text"] += ", " + INSPECTION_SELECTION
                path = self._file(root, f"ui_revisions/{revision}.json") if published is None else None
                retained = _read(path) if path is not None and path.is_file() else {}
                receipt = retained.get("semantic_transaction") or {}
                verified = None
                if published is not None:
                    stage = "transaction_verification"
                    verified = read_current_edit(self.workflow, published)
                if receipt:
                    stage = "transaction_verification"
                    patch = retained.get("patch") or {}
                    journal_path = _operation_root(self.workflow, project_ref) / (digest([patch.get("change_id"), receipt.get("transaction_id")])[7:] + ".json")
                    journal = _read(journal_path)
                    request = journal["request"]
                    if (journal.get("schema") != JOURNAL_SCHEMA or journal.get("status") != "committed"
                            or journal.get("request_digest") != digest(request) or journal.get("result") != receipt
                            or request["project_ref"] != project_ref or receipt["revision"] != revision
                            or receipt["semantic_digest"] != digest(document)):
                        raise BuilderWorkflowError("semantic receipt is not a committed exact source transaction")
                    Draft202012Validator(_contract()).validate(request)
                    encoded_base = (journal.get("before_files") or {}).get("semantic.webui.json")
                    if not isinstance(encoded_base, str):
                        raise BuilderWorkflowError("semantic receipt has no retained immutable base")
                    try:
                        base_document = json.loads(base64.b64decode(encoded_base, validate=True).decode("utf-8-sig"))
                    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
                        raise BuilderWorkflowError("semantic receipt base is invalid") from exc
                    if not isinstance(base_document, dict) or digest(base_document) != request["base_hash"]:
                        raise BuilderWorkflowError("semantic receipt base does not match its admitted digest")
                    replayed = reduce_graph(base_document, request["ops"], write_refs=request["write_refs"], brief=brief)
                    if (replayed["semantic_digest"] != receipt["semantic_digest"]
                            or replayed["inverse_ops"] != receipt["inverse_ops"]
                            or receipt.get("write_set", replayed["write_set"]) != replayed["write_set"]
                            or receipt.get("semantic_graph_digest", replayed["semantic_graph_receipt"]["graph_digest"])
                                != replayed["semantic_graph_receipt"]["graph_digest"]
                            or receipt.get("semantic_graph_diff", replayed["graph_diff"]) != replayed["graph_diff"]
                            or receipt["write_refs"] != request["write_refs"]):
                        raise BuilderWorkflowError("semantic receipt does not replay to its retained result")
                    verified = {"request": request, "result": receipt, "status": journal["status"]}
                if verified:
                    request, receipt = verified["request"], verified["result"]
                    if len(request["ops"]) == 1 and request["ops"][0]["kind"] in REVIEWED_ACTIVITY_OPERATIONS:
                        from .activity_advice_revision import advice_descriptor
                        from .activity_order_revision import order_descriptor
                        op = request["ops"][0]
                        describe = order_descriptor if op["kind"] == MOMENT_MEMBER_ORDER else advice_descriptor
                        descriptor = describe(document, op, visible_refs=packet["read_refs"])
                        refs.append(descriptor)
                        packet.update(ref_count=len(refs), read_refs=sorted([*packet["read_refs"], descriptor["ref"]]))
                    stage = "dependency_closure"
                    transaction = {"transaction_id": request["transaction_id"], "change_id": request["change_id"],
                                   "source_revision": request["source_revision"], "revision": revision,
                                   "base_hash": request["base_hash"], "semantic_digest": receipt["semantic_digest"],
                                   "reducer": receipt["reducer"], "status": verified["status"]}
                    if published is not None:
                        transaction.update(base_publication_ref=request["base_publication_ref"], publication_ref=published.publication_ref)
                    if "design_revision" in receipt:
                        transaction["design_revision"] = receipt["design_revision"]
                    packet.update(transaction=transaction,
                                  write_set=write_rows(request["ops"]),
                                  admitted_write_refs=list(request["write_refs"]),
                                  dependency_refs=dependency_refs(refs, list(request["write_refs"])))
                    # The current source is not the transaction's immutable base.
                    # Keep both identities explicit rather than labelling old writes
                    # as a proposal against the current revision.
                    packet["transaction_id"] = request["transaction_id"]
                    packet["transaction_source_revision"] = request["source_revision"]
                packet["write_count"] = len(packet["write_set"])
                packet["status_label"] = "Verified for label edits after Automation" if reconciled else "Verified source"
                return packet
            except PrototypeBriefUnavailable as exc:
                from .current_webui import inspect_current

                try:
                    projection = inspect_current(self, root, object_id, diagnostic={
                        "code": "prototype_brief_unavailable", "brief_ref": exc.brief_ref, "brief_digest": exc.brief_digest,
                    })
                except (BuilderWorkflowError, OSError, ValueError, KeyError, TypeError):
                    projection = None
                if projection is not None:
                    return {**packet, **projection}
                packet.update(status="blocked", status_label="Prototype source cannot be verified",
                              block_reason="prototype_brief_unavailable", block_detail=str(exc))
                return packet
            except (BuilderWorkflowError, OSError, ValueError, KeyError, TypeError, ValidationError) as exc:
                packet.update(status="blocked", status_label="Source or receipt verification failed",
                              block_reason=stage, block_detail=str(exc)[:240] if isinstance(exc, BuilderWorkflowError) else type(exc).__name__,
                              refs=[], write_set=[], ref_count=0, write_count=0,
                              read_refs=[], dependency_refs=[], admitted_write_refs=[], transaction=None)
                return packet

    def prepare_label_request(self, *, project_ref: str, instruction: str,
                              source_message_id: str, expected_revision: str | None = None) -> dict[str, Any]:
        from .semantic_label_requests import parse_request
        if parse_request(instruction) is None:
            return {"status": "not_applicable"}
        return self.prepare_request(project_ref=project_ref, instruction=instruction,
                                    source_message_id=source_message_id, expected_revision=expected_revision)

    def prepare_request(self, *, project_ref: str, instruction: str,
                        source_message_id: str, expected_revision: str | None = None) -> dict[str, Any]:
        """Read-only admission packet, or the exact retained request for a retry.

        Caller intake may update the workflow generation but must not change the
        admitted source/revision/write set. apply still verifies the entire base.
        """
        from .publication_edit_basis import PublicationEditBasis
        from .publication_semantic_edits import read_current_edit
        from .semantic_edit_requests import parse_request, plan
        parsed = parse_request(instruction)
        if parsed is None:
            return {"status": "not_applicable"}
        if not re.fullmatch(r"scenario:[A-Za-z0-9_.-]{1,160}", project_ref):
            raise BuilderWorkflowError("semantic edit request requires a scenario ref")
        origin = {"instruction": instruction.strip(), "source_message_id": source_message_id}
        if not source_message_id.strip() or len(source_message_id) > 240 or len(origin["instruction"]) > 1000:
            raise BuilderWorkflowError("semantic edit request requires bounded source message identity")
        object_id = project_ref.partition(":")[2]
        root = self.workflow.project_root("scenario", object_id)
        operation_root = _operation_root(self.workflow, project_ref)
        with _LOCK, mutation_lock(operation_root / ".mutation.lock"):
            state = self.workflow.prototype_edit_context("scenario", object_id)
            change_id = (state.get("change") or {}).get("change_id")
            if not change_id or not state["capabilities"].get("can_edit_prototype"):
                raise BuilderWorkflowError("semantic edit request requires an active editable Change")
            self._recover(root, object_id)
            state = self.workflow.prototype_edit_context("scenario", object_id)
            prefix = "label-request-" if parsed["kind"] == "rename" or parsed.get("undo_family") == "labels" else "semantic-request-"
            transaction_id = prefix + digest([project_ref, source_message_id])[7:39]
            path = operation_root / (digest([change_id, transaction_id])[7:] + ".json")
            if path.is_file():
                journal = _read(path)
                if journal["request"].get("source_request") != origin:
                    raise BuilderWorkflowError("source message identity conflicts with retained label request")
                if journal["status"] != "committed":
                    raise BuilderWorkflowError("uncommitted semantic request requires explicit recovery")
                if expected_revision and expected_revision != journal["request"]["source_revision"]:
                    raise BuilderWorkflowError("semantic retry revision conflicts with retained request")
                return {"status": "planned", "request": journal["request"], "replayed": True}
            published = PublicationEditBasis.current(self.workflow, object_id)
            revision = published.revision if published is not None else self.workflow.current_prototype_revision("scenario", object_id)
            if expected_revision and expected_revision != revision:
                raise BuilderWorkflowError("stale label request revision")
            implementation_base = None
            if published is not None:
                document = published.document
                brief = published.brief
            else:
                document = _read(self._file(root, "semantic.webui.json"))
                baseline, _ = self._working_edit_baseline(
                    root, revision, document, _read(self._file(root, "webui.json")),
                    allow_continuation=parsed["kind"] == "rename" or parsed.get("undo_family") == "labels",
                )
                brief = baseline["brief"]
                implementation_base = baseline.get("implementation_base_digest")
            if parsed["kind"] == "undo":
                if published is not None:
                    native = read_current_edit(self.workflow, published)
                    if native is None or native["request"]["change_id"] != change_id:
                        return {"status": "clarification_required", "reason": "no_exact_inverse_in_active_change"}
                    previous = native["result"]
                else:
                    retained = _read(self._file(root, f"ui_revisions/{revision}.json"))
                    previous = retained.get("semantic_transaction") or {}
                    if previous.get("semantic_digest") != digest(document) or not previous.get("inverse_ops"):
                        raise BuilderWorkflowError("current revision has no exact semantic inverse")
                    patch = retained.get("patch") or {}
                    previous_path = operation_root / (digest([patch.get("change_id"), previous.get("transaction_id")])[7:] + ".json")
                    journal = _read(previous_path)
                    if journal["status"] != "committed" or patch.get("change_id") != change_id:
                        raise BuilderWorkflowError("undo requires a committed label operation in the active Change")
                    if journal["result"] != previous or previous.get("revision") != revision:
                        raise BuilderWorkflowError("undo revision differs from its exact retained transaction")
                family = parsed.get("undo_family")
                kinds = {item["kind"] for item in previous["inverse_ops"]}
                if ((family == "labels" and kinds != {"label.set"})
                        or (family == "columns" and kinds != {"view.fields.reorder"})):
                    if published is not None:
                        return {"status": "clarification_required", "reason": "latest_edit_has_another_family"}
                    raise BuilderWorkflowError("undo request does not match the last semantic operation family")
                reduced = reduce_graph(document, previous["inverse_ops"], write_refs=previous["write_refs"], brief=brief)
                planned = {"status": "planned", "ops": previous["inverse_ops"], "write_refs": previous["write_refs"],
                           "semantic_digest": reduced["semantic_digest"]}
            else:
                planned = plan(document, parsed, brief=brief)
            if planned["status"] != "planned":
                return planned
            request = {"schema": SCHEMA, "project_ref": project_ref, "change_id": change_id,
                       "transaction_id": transaction_id, "source_revision": revision, "base_hash": digest(document),
                       "expected_generation": state["generation"], "write_refs": planned["write_refs"],
                       "ops": planned["ops"], "source_request": origin}
            if published is not None:
                request["base_publication_ref"] = published.publication_ref
            if implementation_base:
                request["implementation_base_digest"] = implementation_base
            Draft202012Validator(_contract()).validate(request)
            return {"status": "planned", "request": request, "replayed": False}

    def apply(self, request: Mapping[str, Any], *, execution_metrics: Mapping[str, Any] | None = None) -> dict[str, Any]:
        value = copy.deepcopy(dict(request))
        from .publication_semantic_edits import (
            NATIVE_JOURNAL, apply_publication_edit, observe_committed_replay,
            validate_journal, validate_prepared_result, write_receipt_address,
        )
        from .run_observability import validate_execution_metrics
        metrics = validate_execution_metrics(execution_metrics)
        try:
            Draft202012Validator(_contract()).validate(value)
        except ValidationError as exc:
            raise BuilderWorkflowError(f"invalid semantic transaction: {exc.message}") from exc
        if any(op["kind"] in WORKSPACE_LAYOUT_OPERATIONS for op in value["ops"]):
            if not (len(value["ops"]) == 1 and value["ops"][0]["kind"] in REVIEWED_ACTIVITY_OPERATIONS
                    and "admission" in value and "base_publication_ref" in value):
                raise BuilderWorkflowError("workspace composition changes require a reviewed accepted design")
        if any(op["ref"].startswith("surface:") for op in value["ops"]) and "admission" not in value:
            raise BuilderWorkflowError("fixture surface edits require an explicit Core-issued property admission")
        object_id = value["project_ref"].partition(":")[2]
        root = self.workflow.project_root("scenario", object_id)
        operation_root = _operation_root(self.workflow, value["project_ref"])
        implementation_base = value.get("implementation_base_digest")
        source_admission = nullcontext()
        if implementation_base:
            from adaos.services.development_source_admission import source_write_admission
            if "base_publication_ref" in value or any(item["kind"] != "label.set" for item in value["ops"]):
                raise SemanticBaselineDrift("The requested change needs a separate review of its implementation effects")
            source_admission = source_write_admission(self.workflow.dev_projects_root)
        with source_admission, _LOCK, mutation_lock(operation_root / ".mutation.lock"):
            projection = self.workflow.prototype_edit_context("scenario", object_id)
            if (projection.get("change") or {}).get("change_id") != value["change_id"] or not projection["capabilities"].get("can_edit_prototype"):
                raise BuilderWorkflowError("semantic transaction requires its active editable Change")
            path = operation_root / (digest([value["change_id"], value["transaction_id"]])[7:] + ".json")
            committed = (observe_committed_replay(self.workflow, object_id, path, value)
                         if "base_publication_ref" in value else None)
            if 'admission' in value:
                from .semantic_admission import SemanticAdmissionService
                SemanticAdmissionService(self).verify_request(value, require_current_compiler=committed is None)
            if committed is not None:
                # The compiler can change while a previously accepted response
                # is being reconciled. This branch only reports an owner-proven
                # effect; it cannot rebase or create an effect with old scope.
                write_receipt_address(operation_root, committed)
                return {**committed["result"], "replayed": True}
            self._recover(root, object_id)
            projection = self.workflow.prototype_edit_context("scenario", object_id)
            if path.is_file():
                journal = _read(path)
                if journal.get("request_digest") != digest(value):
                    raise BuilderWorkflowError("semantic transaction identity conflicts with retained payload")
                if journal.get("authority") == NATIVE_JOURNAL:
                    validate_journal(journal, value["project_ref"])
                if journal["status"] == "committed":
                    if journal.get("authority") == NATIVE_JOURNAL:
                        validate_prepared_result(self.workflow, journal)
                    return {**journal["result"], "replayed": True}
                if journal.get("authority") != NATIVE_JOURNAL or journal["status"] != "prepared":
                    raise BuilderWorkflowError("aborted semantic transaction requires a new explicit identity")
            if "base_publication_ref" in value:
                return apply_publication_edit(self.workflow, object_id, value, path=path, gate=projection, metrics=metrics)
            if self.workflow._committed_prototype_publication("scenario", object_id, include_snapshot=False) is not None:
                raise BuilderWorkflowError("Immutable Prototype requires its exact publication-bound request")
            if projection["generation"] != value["expected_generation"] or self.workflow.current_prototype_revision("scenario", object_id) != value["source_revision"]:
                raise BuilderWorkflowError("stale semantic transaction base or workflow generation")
            document = _read(self._file(root, "semantic.webui.json"))
            if digest(document) != value["base_hash"]:
                raise BuilderWorkflowError("semantic transaction base hash mismatch")
            before_ui = _read(self._file(root, "webui.json"))
            baseline, locale_assets = self._working_edit_baseline(
                root, value["source_revision"], document, before_ui, allow_continuation=bool(implementation_base),
            )
            if baseline.get("implementation_base_digest") != implementation_base:
                raise SemanticBaselineDrift("The checked implementation changed after the edit was prepared")
            brief = baseline["brief"]
            reduced = reduce_graph(document, value["ops"], write_refs=value["write_refs"], brief=brief)
            from adaos.services.ui_component_contracts import component_contract_for_webui
            with component_contract_for_webui(before_ui):
                compiled = compile_semantic_prototype(
                    reduced["semantic_document"], brief=brief, project_ref=baseline["compilation_ref"],
                    primary_locale=baseline["primary_locale"],
                )
            if compiled["semantic_digest"] != reduced["semantic_digest"]:
                raise BuilderWorkflowError("semantic operation changes compiler normalization outside the admitted write set")
            if implementation_base:
                from .semantic_continuation import reconcile_labels
                after_ui, dictionaries = reconcile_labels(baseline, compiled, before_ui, locale_assets)
            else:
                after_ui = copy.deepcopy(compiled["webui"])
                dictionaries = {locale: {**locale_assets[locale], **messages}
                                for locale, messages in compiled["locale_dictionaries"].items()}
            before_page = before_ui["ui"]["application"]["desktop"]["pageSchema"]
            after_page = after_ui["ui"]["application"]["desktop"]["pageSchema"]
            for key in ("process_constraints", "automation_requirements", "scenario_id"):
                if key in before_page["meta"]["builder"]:
                    after_page["meta"]["builder"][key] = copy.deepcopy(before_page["meta"]["builder"][key])
            revision_dir = root / "ui_revisions"
            known = [int(p.stem) for p in revision_dir.glob("*.json") if p.stem.isdigit()]
            revision = f"{max([int(value['source_revision']), *known]) + 1:03d}"
            if len(revision) > 6:
                raise BuilderWorkflowError("semantic revision capacity exceeded")
            after_page["meta"]["builder"].update(ui_revision=revision, proto=revision)
            if "version" in before_ui["ui"]:
                after_ui["ui"]["version"] = before_ui["ui"]["version"]
            after_files = {"semantic.webui.json": _bytes(reduced["semantic_document"]),
                           "ui_revisions/current.txt": (revision + "\n").encode("utf-8")}
            for locale, messages in dictionaries.items():
                name = f"assets/i18n/{locale}.json"
                if not implementation_base or messages != locale_assets[locale]:
                    after_files[name] = _bytes(messages)
            if not implementation_base:
                scenario = _read(self._file(root, "scenario.json"))
                scenario["ui"] = {"manifest": "webui.json"}
                after_files["scenario.json"] = _bytes(scenario)
                app_resources = copy.deepcopy(before_ui["ui"]["application"].get("resources", {}))
                for locale in dictionaries:
                    app_resources[f"{after_page['id']}.i18n.{locale}"] = {
                        "kind": "data", "role": "i18n", "locale": locale, "path": f"assets/i18n/{locale}.json",
                        "mime": "application/json", "delivery": "core"}
                after_ui["ui"]["application"]["resources"] = app_resources
            after_files["webui.json"] = _bytes(after_ui)
            result = {"ok": True, "revision": revision, "revision_ref": f"ui_revision:{revision}",
                      "source_revision": value["source_revision"], "base_hash": value["base_hash"],
                      "semantic_digest": reduced["semantic_digest"], "artifact_digest": digest(after_ui),
                      "semantic_graph_digest": reduced["semantic_graph_receipt"]["graph_digest"],
                      "semantic_graph_diff": reduced["graph_diff"],
                      "inverse_ops": reduced["inverse_ops"], "write_refs": value["write_refs"],
                      "transaction_id": value["transaction_id"], "reducer": reduced["reducer"],
                      "model_calls": metrics.get('llm_calls', 0) if metrics else 0,
                      "write_set": reduced["write_set"]}
            if "source_request" in value:
                result["source_request"] = copy.deepcopy(value["source_request"])
            if implementation_base:
                from .semantic_continuation import SCHEMA as RECONCILIATION_SCHEMA, implementation_digest
                from .semantic_graph_model import semantic_graph_dependency_closure

                graph = reduced["semantic_graph"]
                result["reconciliation"] = {
                    "schema": RECONCILIATION_SCHEMA,
                    **{key: baseline[key] for key in ("automation_task_id", "accepted_prototype_revision",
                        "prototype_acceptance_digest", "compilation_ref", "primary_locale")},
                    "semantic_base_digest": value["base_hash"],
                    "semantic_result_digest": result["semantic_digest"],
                    "implementation_base_digest": implementation_base,
                    "implementation_result_digest": implementation_digest(after_ui, dictionaries),
                    "authoring_webui_digest": digest(compiled["webui"]),
                    "affected_refs": semantic_graph_dependency_closure(graph, value["write_refs"], brief=brief, reverse=True),
                    "verified_effect": "compiler_owned_labels_only",
                }
            after_files[f"ui_revisions/{revision}.json"] = _bytes({
                "schema": "adaos.builder.ui_revision.v1", "revision": revision, "scenario_id": object_id,
                "change_id": value["change_id"],
                "patch": {"operation": "semantic_graph", "id": value["transaction_id"], "change_id": value["change_id"]},
                "before_webui": before_ui, "after_webui": after_ui, "semantic_transaction": result,
                "source_map": compiled["source_map"], "requirement_runtime_map": compiled["requirement_runtime_map"]})
            return self._commit_working_edit(root, object_id, path, value, result, after_files,
                actor="builder.semantic_graph", metadata={
                    "revision": revision, "change_id": value["change_id"], "run_id": value["transaction_id"],
                    "input_refs": [f"ui_revision:{value['source_revision']}"], "output_refs": [f"ui_revision:{revision}"],
                    **({"prototype_acceptance_required": True} if implementation_base else {}),
                    "evidence_refs": [f"semantic_graph_transaction:{value['transaction_id']}"],
                    "execution_metrics": metrics or {"source": "core.semantic_graph", "llm_calls": 0, "repair_attempts": 0,
                        "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
                        "cost_usd": 0, "cost_basis": "zero_model",
                        "source_refs": [f"semantic_graph_transaction:{value['transaction_id']}"]}})
