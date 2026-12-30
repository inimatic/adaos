"""Validate and compile Builder semantic Prototype documents."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError

from adaos.services.ui_audio_timeline import audio_timeline_field_schema, is_audio_timeline
from adaos.services.ui_capabilities import validate_webui_capabilities

from .prototype_context import prototype_requirement_inventory, prototype_process_constraints
from .prototype_stage import automation_obligations, automation_requirement_refs, PROTOTYPE_STAGE_CONTRACT
from .prototype_contracts import STATE_PROOF_RULES, STATE_EVALUATION_POLICY
from .workflow import BuilderWorkflowError
from .semantic_presentations import (
    apply_table_presentation, compile_presentations, legacy_view, presentation_findings, view_extras,
)
from .semantic_query_scope import compile_query_scopes, legacy_state, scope_findings, scoped_predicates
from .semantic_related_preconditions import (
    compile_related_preconditions, project_related_command_availability, related_precondition_findings,
    related_precondition_provider_profile, retained_related_precondition_findings,
)
from .semantic_selection import compile_selection_filters, selection_findings
from .interface_locales import INTERFACE_LOCALES, locale_code
from .semantic_source_migration import selection_filter_defaults


FILTER_VALUE_TYPES = frozenset({"boolean", "choice", "date", "number", "short_text"})
SEMANTIC_PROTOTYPE_SCHEMA = "adaos.webui.semantic.v1"
SEMANTIC_PROTOTYPE_CANDIDATE_SCHEMA = (
    "adaos.builder.semantic_prototype_candidate.v1"
)
SEMANTIC_PROTOTYPE_V2_SCHEMA = "adaos.webui.semantic.v2"
SEMANTIC_PROTOTYPE_CANDIDATE_V2_SCHEMA = (
    "adaos.builder.semantic_prototype_candidate.v2"
)
SEMANTIC_COMPILE_RESULT_SCHEMA = "adaos.builder.semantic_compile_result.v1"
_ABI_ROOT = Path(__file__).resolve().parents[2] / "abi"
from adaos.services.ui_component_contracts import (
    load_component_contract, lowering_receipt, project_component_contract, semantic_realization_choices,
)
from adaos.services.webui_interaction import webui_interaction_identity



@lru_cache(maxsize=8)
def _validator(filename: str = "webui.semantic.v1.schema.json") -> Draft202012Validator:
    value = json.loads((_ABI_ROOT / filename).read_text(encoding="utf-8"))
    return Draft202012Validator(value)


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


def _runtime_resource_type(
    resource_id: str,
    project_ref: str | None,
    runtime_scope_ref: str | None = None,
) -> str:
    if runtime_scope_ref is not None and (
        not project_ref
        or not isinstance(runtime_scope_ref, str)
        or not re.fullmatch(r"prototype-publication:[a-f0-9]{24}", runtime_scope_ref)
    ):
        _fail("runtime_scope_ref requires a Project namespace and a Core publication reference")
    if not project_ref:
        return f"prototype.{resource_id}"
    kind, separator, identifier = str(project_ref).strip().partition(":")
    if not separator or not kind or not identifier:
        _fail("project_ref must be a typed reference")
    scope = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{kind}.{identifier}").strip(".-")
    if runtime_scope_ref is not None:
        scope += ".publication." + runtime_scope_ref.partition(":")[2]
    if not scope:
        _fail("project_ref does not provide a runtime resource namespace")
    if len(scope) > 120:
        suffix = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]
        scope = f"{scope[:103].rstrip('.-')}-{suffix}"
    return f"prototype.{scope}.{resource_id}"


def _fail(detail: str) -> None:
    raise BuilderWorkflowError(f"invalid semantic Prototype: {detail}")


class SemanticPrototypeValidationError(BuilderWorkflowError):
    """Semantic validation failure with model-actionable structured findings."""

    def __init__(self, findings: Sequence[Mapping[str, Any]]) -> None:
        self.findings = [copy.deepcopy(dict(item)) for item in findings]
        detail = "; ".join(str(item.get("detail") or "") for item in self.findings)
        super().__init__(f"invalid semantic Prototype: {detail}")


def _requirement_contract_findings(
    value: Mapping[str, Any], *, brief: Mapping[str, Any]
) -> list[dict[str, Any]]:
    binding_refs = [
        str(item.get("requirement_ref") or "")
        for item in value.get("requirement_bindings") or []
        if isinstance(item, Mapping)
    ]
    gap_refs = [
        str(item.get("requirement_ref") or "")
        for item in value.get("capability_gaps") or []
        if isinstance(item, Mapping)
    ]
    bound = {item for item in binding_refs if item}
    gaps = {item for item in gap_refs if item}
    required = _brief_requirement_ids(brief)
    findings: list[dict[str, Any]] = []
    eligible_automation_refs = automation_requirement_refs(brief)
    for index, obligation in enumerate(value.get("automation_requirements") or []):
        reference = str(obligation.get("requirement_ref") or "")
        if reference not in eligible_automation_refs:
            findings.append({
                "code": "requirement.automation_reference_ineligible",
                "gate": "G7", "owner": "candidate",
                "path": f"$.automation_requirements[{index}].requirement_ref",
                "requirement_refs": [reference],
                "detail": (
                    f"automation requirement {reference!r} must reference an accepted "
                    "job or residual requirement, not a UI operation. Preserve the "
                    "operation's prototype binding; defer the related business job. "
                    f"Eligible refs: {sorted(eligible_automation_refs)}"
                ),
            })

    overlap = sorted(bound & gaps)
    if overlap:
        findings.append(
            {
                "code": "requirement.binding_and_gap",
                "path": "$.requirement_bindings|$.capability_gaps",
                "requirement_refs": overlap,
                "detail": f"requirements cannot be both bound and capability gaps: {overlap}",
            }
        )
    missing = sorted(required - bound - gaps)
    if missing:
        findings.append(
            {
                "code": "requirement.coverage_missing",
                "path": "$.requirement_bindings|$.capability_gaps",
                "requirement_refs": missing,
                "detail": (
                    "accepted requirements have no semantic binding or gap: "
                    f"{missing}"
                ),
            }
        )
    process_refs = {item["id"] for item in prototype_process_constraints(brief)}
    unexpected = sorted((bound | gaps) - required - process_refs)
    if unexpected:
        findings.append(
            {
                "code": "requirement.reference_unknown",
                "path": "$.requirement_bindings[*].requirement_ref",
                "requirement_refs": unexpected,
                "detail": (
                    "semantic document references unknown requirements: "
                    f"{unexpected}"
                ),
            }
        )
    duplicate_gaps = sorted(
        {item for item in gap_refs if item and gap_refs.count(item) > 1}
    )
    if duplicate_gaps:
        findings.append(
            {
                "code": "requirement.gap_duplicate",
                "path": "$.capability_gaps",
                "requirement_refs": duplicate_gaps,
                "detail": f"duplicate capability gaps: {duplicate_gaps}",
            }
        )
    return findings


def _unique(
    values: Sequence[Mapping[str, Any]], label: str
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in values:
        identifier = str(item.get("id") or "")
        if identifier in result:
            _fail(f"duplicate {label} id {identifier!r}")
        result[identifier] = dict(item)
    return result


def _state_predicate_matches(
    record: Mapping[str, Any], predicate: Mapping[str, Any]
) -> bool:
    actual = record.get(str(predicate["field_ref"]))
    compare_field_ref = predicate.get("compare_field_ref")
    expected = (
        record.get(str(compare_field_ref))
        if compare_field_ref is not None
        else predicate.get("value")
    )
    operator = str(predicate["operator"])
    if operator == "eq":
        return actual == expected
    if operator == "neq":
        return actual != expected
    if actual is None or expected is None:
        return False
    try:
        if operator == "lt":
            return actual < expected
        if operator == "lte":
            return actual <= expected
        if operator == "gt":
            return actual > expected
        if operator == "gte":
            return actual >= expected
    except TypeError:
        return False
    return False


def _matching_state_records(
    records: Sequence[Mapping[str, Any]], predicates: Sequence[Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    return [
        record
        for record in records
        if all(_state_predicate_matches(record, predicate) for predicate in predicates)
    ]


def _field_value_is_valid(field: Mapping[str, Any], field_value: Any) -> bool:
    kind = str(field["value_type"])
    if kind == "audio_timeline":
        return is_audio_timeline(field_value)
    if kind == "attachment" and field.get("multiple"):
        valid = isinstance(field_value, list) and all(
            isinstance(item, str) for item in field_value
        )
        if valid and field.get("max_items") is not None:
            valid = len(field_value) <= int(field["max_items"])
        return valid
    if kind in {"short_text", "long_text", "date", "attachment"}:
        return isinstance(field_value, str)
    if kind == "boolean":
        return isinstance(field_value, bool)
    if kind == "number":
        return isinstance(field_value, (int, float)) and not isinstance(
            field_value, bool
        )
    if kind == "multi_choice":
        option_values = {option["value"] for option in field.get("options") or []}
        return (
            isinstance(field_value, list)
            and len(field_value) == len(set(field_value))
            and all(item in option_values for item in field_value)
        )
    return any(
        option["value"] == field_value for option in field.get("options") or []
    )


def _relationship_field_types_compatible(
    from_field: Mapping[str, Any], to_field: Mapping[str, Any] | None
) -> bool:
    target = (
        to_field
        if to_field is not None
        else {"value_type": "short_text", "options": []}
    )
    if str(from_field["value_type"]) == str(target["value_type"]):
        return True
    if str(from_field["value_type"]) != "choice":
        return False
    return all(
        _field_value_is_valid(target, option["value"])
        for option in from_field.get("options") or []
    )


def _candidate_choice_value(
    field: Mapping[str, Any], value: Any
) -> tuple[Any, bool]:
    options = [
        dict(item)
        for item in field.get("options") or []
        if isinstance(item, Mapping)
    ]
    if any(option.get("value") == value for option in options):
        return value, False
    if not isinstance(value, str):
        return value, False
    token = value.strip().casefold()
    matches = [
        option.get("value")
        for option in options
        if any(
            isinstance(option.get("label"), Mapping)
            and str(option["label"].get(locale) or "").strip().casefold() == token
            for locale in INTERFACE_LOCALES
        )
    ]
    if len(matches) != 1:
        # Some strict structured-output backends have emitted a valid enum
        # token followed by JSON grammar punctuation inside the string value
        # (for example ``offline}}]},{``). Recover only when one declared
        # string option is an exact prefix and the complete suffix is structural
        # punctuation. This cannot turn ordinary prose or an unknown value into
        # authority-bearing data.
        stripped = value.strip()
        structural_matches = [
            option.get("value")
            for option in options
            if isinstance(option.get("value"), str)
            and stripped.startswith(option["value"])
            and re.fullmatch(
                r"[\[\]{}(),:\"']{3,}", stripped[len(option["value"]) :]
            )
        ]
        if len(structural_matches) != 1:
            return value, False
        return structural_matches[0], True
    return matches[0], True


def _normalize_candidate_fixture_values(
    *,
    fields: Sequence[Mapping[str, Any]],
    records: Sequence[dict[str, Any]],
    path: str,
    normalizations: list[dict[str, str]],
) -> None:
    for record_index, record in enumerate(records):
        values = list(record.get("values") or [])
        for field_index, field in enumerate(fields):
            if field_index >= len(values):
                continue
            kind = str(field.get("value_type") or "")
            original = values[field_index]
            normalization_kind = "localized_choice_value"
            if kind in {"attachments", "multi_choice"} and isinstance(original, str):
                try:
                    decoded = json.loads(original)
                except ValueError:
                    decoded = None
                if not isinstance(decoded, list) or not all(isinstance(item, str) for item in decoded):
                    continue
                values[field_index] = decoded
                normalizations.append({
                    "kind": "typed_json_array",
                    "from": json.dumps(original, ensure_ascii=False),
                    "to": json.dumps(decoded, ensure_ascii=False),
                    "target": f"{path}[{record_index}].values[{field_index}]",
                })
                original = decoded
            if kind == "choice":
                normalized, changed = _candidate_choice_value(field, original)
            elif kind == "multi_choice" and isinstance(original, list):
                normalized_values: list[Any] = []
                changed = False
                for item in original:
                    normalized_item, item_changed = _candidate_choice_value(field, item)
                    normalized_values.append(normalized_item)
                    changed = changed or item_changed
                normalized = normalized_values
            elif kind in {"number", "boolean"} and isinstance(original, str):
                if original.strip() == "" and not field.get("required"):
                    normalized = None
                else:
                    try:
                        normalized = json.loads(original)
                    except ValueError:
                        continue
                    if kind == "number" and not (isinstance(normalized, (int, float)) and not isinstance(normalized, bool) and math.isfinite(normalized)):
                        continue
                    if kind == "boolean" and not isinstance(normalized, bool):
                        continue
                changed = True
                normalization_kind = "typed_json_scalar"
            else:
                continue
            if not changed:
                continue
            values[field_index] = normalized
            normalizations.append(
                {
                    "kind": normalization_kind,
                    "from": json.dumps(original, ensure_ascii=False),
                    "to": json.dumps(normalized, ensure_ascii=False),
                    "target": f"{path}[{record_index}].values[{field_index}]",
                }
            )
        record["values"] = values


def _normalize_candidate_state_predicate_values(
    *,
    fields: Sequence[Mapping[str, Any]],
    states: Sequence[dict[str, Any]],
    path: str,
    normalizations: list[dict[str, str]],
) -> None:
    """Normalize typed state literals with the same rules as fixture values."""

    by_id = {str(field.get("id") or ""): field for field in fields}
    for state_index, state in enumerate(states):
        for predicate_index, predicate in enumerate(state.get("filters") or []):
            operand = predicate.get("operand")
            if not isinstance(operand, dict) or operand.get("kind") != "value":
                continue
            field = by_id.get(str(predicate.get("field_ref") or ""))
            if field is None:
                continue
            original = operand.get("value")
            kind = str(field.get("value_type") or "")
            changed = False
            normalized = original
            normalization_kind = "localized_choice_value"
            if kind == "choice":
                normalized, changed = _candidate_choice_value(field, original)
                if changed and isinstance(original, str) and isinstance(normalized, str):
                    suffix = original.strip()[len(normalized) :]
                    if suffix and re.fullmatch(r"[\[\]{}(),:\"']{3,}", suffix):
                        normalization_kind = "structured_output_scalar_suffix"
            elif kind in {"number", "boolean"} and isinstance(original, str):
                try:
                    normalized = json.loads(original)
                except ValueError:
                    continue
                if kind == "number" and not (
                    isinstance(normalized, (int, float))
                    and not isinstance(normalized, bool)
                    and math.isfinite(normalized)
                ):
                    continue
                if kind == "boolean" and not isinstance(normalized, bool):
                    continue
                changed = True
                normalization_kind = "typed_json_scalar"
            if not changed:
                continue
            operand["value"] = normalized
            normalizations.append(
                {
                    "kind": normalization_kind,
                    "from": json.dumps(original, ensure_ascii=False),
                    "to": json.dumps(normalized, ensure_ascii=False),
                    "target": (
                        f"{path}[{state_index}].filters[{predicate_index}]"
                        ".operand.value"
                    ),
                }
            )


def _brief_requirement_ids(brief: Mapping[str, Any]) -> set[str]:
    return {item["id"] for item in prototype_requirement_inventory(brief)}


def _semantic_refs(
    *,
    resource_id: str,
    fields: Mapping[str, Any],
    views: Mapping[str, Any],
    queries: Mapping[str, Any],
    commands: Mapping[str, Any],
    states: Mapping[str, Any],
) -> set[str]:
    return {
        f"resource:{resource_id}",
        *(f"field:{identifier}" for identifier in fields),
        *(f"view:{identifier}" for identifier in views),
        *(f"query:{identifier}" for identifier in queries),
        *(f"command:{identifier}" for identifier in commands),
        *(f"state:{identifier}" for identifier in states),
    }


def _validate_semantic_prototype_v1(
    value: Mapping[str, Any],
    *,
    brief: Mapping[str, Any] | None = None,
    require_primary: bool = True,
    record_state_ids: frozenset[str] = frozenset(),
    lookup_only: bool = False,
) -> dict[str, Any]:
    """Validate schema, references, and accepted-requirement coverage."""

    document = copy.deepcopy(dict(value))
    try:
        if lookup_only:
            schema = copy.deepcopy(_validator().schema)
            schema["properties"]["views"]["minItems"] = 0
            Draft202012Validator(schema).validate(document)
            if require_primary or document["views"] or document["commands"] or document["representative_states"]:
                _fail("lookup-only validation requires an internal resource slice without views or commands")
        else:
            _validator().validate(document)
    except ValidationError as exc:
        path = ".".join(str(item) for item in exc.absolute_path)
        suffix = f" at {path}" if path else ""
        _fail(f"{exc.message}{suffix}")

    resource = dict(document["resource"])
    fields = _unique(resource["fields"], "field")
    condition = resource.get("read_only_when")
    if isinstance(condition, Mapping):
        if condition["field_ref"] not in fields:
            _fail("resource read_only_when references an unknown field")
        if condition["operator"] in {"equals", "not_equals"}:
            if "value" not in condition or (condition["value"] is not None and not _field_value_is_valid(fields[condition["field_ref"]], condition["value"])):
                _fail("resource read_only_when comparison requires a typed field value")
    views = _unique(document["views"], "view")
    query_controls: dict[str, dict[str, Any]] = {}
    for view in views.values():
        search_controls = [
            control
            for control in view.get("query_controls") or []
            if control.get("kind") == "search"
        ]
        if len(search_controls) > 1:
            _fail(f"collection view {view['id']!r} has more than one search control")
        filter_fields: set[str] = set()
        for control in view.get("query_controls") or []:
            identifier = str(control.get("id") or "")
            if identifier in query_controls:
                _fail(f"duplicate query control id {identifier!r}")
            if control.get("kind") == "filter":
                field_ref = str(control.get("field_ref") or "")
                if field_ref in filter_fields:
                    _fail(
                        f"collection view {view['id']!r} has duplicate filter for "
                        f"field {field_ref!r}"
                    )
                filter_fields.add(field_ref)
            query_controls[identifier] = dict(control)
    commands = _unique(document["commands"], "command")
    states = _unique(document["representative_states"], "state")
    region_roles = {str(view["region_role"]) for view in views.values()}
    if require_primary and "primary" not in region_roles:
        _fail("semantic Prototype requires at least one view in the primary region")

    for field in fields.values():
        if field["id"] == "id" and (field["editable"] or field["value_type"] != "short_text"):
            _fail("the explicit id field is read-only string record metadata; use a business field for editable identifiers")
        if field["value_type"] == "audio_timeline" and field["editable"]:
            _fail("An audio_timeline field is read-only playback data")
        options = field.get("options")
        if field["value_type"] in {"choice", "multi_choice"} and not options:
            _fail(f"choice field {field['id']!r} requires options")
        if field["value_type"] not in {"choice", "multi_choice"} and options:
            _fail(f"non-choice field {field['id']!r} cannot declare options")
        if field.get("multiple") and field["value_type"] != "attachment":
            _fail(f"non-attachment field {field['id']!r} cannot be multiple")
        if field.get("max_items") is not None and not field.get("multiple"):
            _fail(f"field {field['id']!r} requires multiple=true with max_items")
        if field.get("display_format") == "markdown" and field["value_type"] != "long_text":
            _fail("markdown display requires a long_text field")
        condition = field.get("visible_when")
        if isinstance(condition, Mapping):
            if condition["field_ref"] not in fields:
                _fail(
                    f"field {field['id']!r} references unknown visibility field "
                    f"{condition['field_ref']!r}"
                )
            if (
                condition["operator"] in {"equals", "not_equals"}
                and "value" not in condition
            ):
                _fail(f"field {field['id']!r} visibility comparison requires value")

    record_ids: set[str] = set()
    allowed_record_keys = {"id", "revision", *fields}
    identity_field_refs = [
        str(item) for item in resource.get("identity_field_refs") or []
    ]
    unknown_identity_fields = sorted(set(identity_field_refs) - {"id"} - set(fields))
    if unknown_identity_fields:
        _fail(f"resource identity references unknown fields {unknown_identity_fields}")
    for index, record in enumerate(resource["records"]):
        identity_values = [record.get(field_id) for field_id in identity_field_refs]
        if any(value in (None, "") for value in identity_values):
            _fail(
                f"resource record {index} requires identity fields {identity_field_refs}"
            )
        record_id = "::".join(str(value).strip() for value in identity_values)
        if not record_id:
            _fail(f"resource record {index} requires a stable id")
        if record_id in record_ids:
            _fail(f"duplicate resource record id {record_id!r}")
        record_ids.add(record_id)
        unknown_keys = sorted(set(record) - allowed_record_keys)
        if unknown_keys:
            _fail(f"resource record {record_id!r} has unknown fields {unknown_keys}")
        for field_id, field in fields.items():
            if field_id not in record or record[field_id] is None:
                continue
            field_value = record[field_id]
            kind = str(field["value_type"])
            if not _field_value_is_valid(field, field_value):
                _fail(
                    f"resource record {record_id!r} has invalid {kind} value for "
                    f"field {field_id!r}"
                )

    for view in views.values():
        unknown_fields = sorted(set(view["field_refs"]) - set(fields))
        if unknown_fields:
            _fail(f"view {view['id']!r} references unknown fields {unknown_fields}")
        if any(fields[field_id]["value_type"] == "audio_timeline" for field_id in view["field_refs"]):
            _fail("Bind audio_timeline through media.timeline_field_ref, outside the visible field list")
        filter_value = view.get("filter")
        if (
            isinstance(filter_value, Mapping)
            and filter_value["field_ref"] not in fields
        ):
            _fail(
                f"view {view['id']!r} references unknown filter field "
                f"{filter_value['field_ref']!r}"
            )
        if view["role"] == "editor" and not any(
            fields[field_id]["editable"] for field_id in view["field_refs"]
        ):
            transitions = [command for command in commands.values() if command["view_ref"] == view["id"]]
            if not transitions or any(command["input_field_refs"] or not (
                command.get("fixed_values") or command["kind"] == "delete"
            ) for command in transitions):
                _fail(f"editor view {view['id']!r} has no editable fields or fixed transition commands")
        for control in view.get("query_controls") or []:
            query_id = str(control["id"])
            if view["role"] != "collection":
                _fail(f"query control {query_id!r} must belong to a collection view")
            if control["kind"] == "filter" or control.get("field_ref") is not None:
                field_ref = str(control["field_ref"])
                if field_ref not in fields:
                    _fail(
                        f"query control {query_id!r} references unknown field "
                        f"{field_ref!r}"
                    )
                if fields[field_ref]["value_type"] not in FILTER_VALUE_TYPES:
                    _fail(
                        f"filter query control {query_id!r} requires a boolean, "
                        "choice, date, number, or short_text field"
                    )

    for state in states.values():
        state_id = str(state["id"])
        view_ref = str(state["view_ref"])
        allowed_roles = {"collection", "details", "editor"} if state_id in record_state_ids else {"collection"}
        if view_ref not in views or views[view_ref]["role"] not in allowed_roles:
            _fail(
                f"representative state {state_id!r} requires a collection view_ref"
            )
        filters = [dict(item) for item in state.get("filters") or []]
        unknown_state_fields = sorted(
            {
                field_ref
                for predicate in filters
                for field_ref in (
                    str(predicate["field_ref"]),
                    str(predicate.get("compare_field_ref") or ""),
                )
                if field_ref and field_ref not in fields
            }
        )
        if unknown_state_fields:
            _fail(
                f"representative state {state_id!r} filters unknown fields "
                f"{unknown_state_fields}"
            )
        for predicate in filters:
            field_ref = str(predicate["field_ref"])
            operator = str(predicate["operator"])
            expected_value = predicate.get("value")
            field = fields[field_ref]
            compare_field_ref = str(predicate.get("compare_field_ref") or "")
            compare_field = fields.get(compare_field_ref)
            if field["value_type"] == "multi_choice":
                _fail(
                    f"representative state {state_id!r} cannot predicate on "
                    f"multi_choice field {field_ref!r}"
                )
            if compare_field is not None and (
                compare_field["value_type"] != field["value_type"]
            ):
                _fail(
                    f"representative state {state_id!r} compares incompatible "
                    f"fields {field_ref!r} and {compare_field_ref!r}"
                )
            if operator in {"lt", "lte", "gt", "gte"} and field[
                "value_type"
            ] not in {"date", "number"}:
                _fail(
                    f"representative state {state_id!r} uses range operator "
                    f"{operator!r} on non-orderable field {field_ref!r}"
                )
            if (
                compare_field is None
                and field["value_type"] == "choice"
                and operator in {"eq", "neq"}
                and not any(
                option["value"] == expected_value for option in field.get("options") or []
                )
            ):
                _fail(
                    f"representative state {state_id!r} has invalid choice filter "
                    f"for field {field_ref!r}"
                )
        minimum = int(state["min_items"])
        maximum = (
            int(state["max_items"])
            if state.get("max_items") is not None
            else None
        )
        if maximum is not None and maximum < minimum:
            _fail(
                f"representative state {state_id!r} max_items is below min_items"
            )
        if filters and minimum == 0 and maximum != 0:
            _fail(
                f"filtered representative state {state_id!r} with min_items=0 "
                "requires max_items=0"
            )
        empty_fixture = minimum == 0 and maximum == 0
        if empty_fixture and not isinstance(views[view_ref].get("empty_state"), Mapping):
            _fail(
                f"representative state {state_id!r} requires an empty_state "
                f"on collection view {view_ref!r}"
            )
        matching_records = (
            []
            if empty_fixture and not filters
            else _matching_state_records(resource["records"], filters)
        )
        count = len(matching_records)
        if count < minimum or (maximum is not None and count > maximum):
            expected_range = (
                f">={minimum}" if maximum is None else f"{minimum}..{maximum}"
            )
            _fail(
                f"representative state {state_id!r} expected {expected_range} "
                f"matching records but found {count}"
            )

    for command in commands.values():
        if command["view_ref"] not in views:
            _fail(
                f"command {command['id']!r} references unknown view {command['view_ref']!r}"
            )
        if views[command["view_ref"]]["role"] != "editor":
            _fail(f"command {command['id']!r} must be owned by an editor view")
        unknown_fields = sorted(set(command["input_field_refs"]) - set(fields))
        if unknown_fields:
            _fail(
                f"command {command['id']!r} references unknown fields {unknown_fields}"
            )
        unknown_fixed_fields = sorted(
            set(command.get("fixed_values") or {}) - set(fields)
        )
        if unknown_fixed_fields:
            _fail(
                f"command {command['id']!r} sets unknown fields {unknown_fixed_fields}"
            )
        guard = command.get("guard")
        if isinstance(guard, Mapping):
            guard_fields = {
                str(guard["when"]["field_ref"]),
                *(str(item) for item in guard["require_nonempty"]),
            }
            unknown_guard_fields = sorted(guard_fields - set(fields))
            if unknown_guard_fields:
                _fail(
                    f"command {command['id']!r} guard references unknown fields "
                    f"{unknown_guard_fields}"
                )
            if (
                guard["when"]["operator"] in {"equals", "not_equals"}
                and "value" not in guard["when"]
            ):
                _fail(f"command {command['id']!r} guard comparison requires value")

    refs = _semantic_refs(
        resource_id=str(resource["id"]),
        fields=fields,
        views=views,
        queries=query_controls,
        commands=commands,
        states=states,
    )
    bindings: dict[str, set[str]] = {}
    for binding in document["requirement_bindings"]:
        requirement_ref = str(binding["requirement_ref"])
        if requirement_ref in bindings:
            _fail(f"duplicate requirement binding {requirement_ref!r}")
        semantic_refs = {str(item) for item in binding["semantic_refs"]}
        unknown_refs = sorted(semantic_refs - refs)
        if unknown_refs:
            _fail(f"requirement {requirement_ref!r} has unresolved refs {unknown_refs}")
        bindings[requirement_ref] = semantic_refs

    gaps = {str(item["requirement_ref"]) for item in document["capability_gaps"]}
    overlap = sorted(set(bindings) & gaps)
    if overlap:
        _fail(f"requirements cannot be both bound and capability gaps: {overlap}")
    if brief is not None:
        if document["brief_ref"] != brief.get("brief_id"):
            _fail("brief_ref does not match the supplied Prototype Brief")
        if document["brief_digest"] != brief.get("digest"):
            _fail("brief_digest does not match the supplied Prototype Brief")
        required = _brief_requirement_ids(brief)
        missing = sorted(required - set(bindings) - gaps)
        # Old candidates may carry irrelevant visual bindings for process clauses.
        # Retain their provenance without requiring new candidates to fabricate them.
        process_refs = {item["id"] for item in prototype_process_constraints(brief)}
        unexpected = sorted((set(bindings) | gaps) - required - process_refs)
        if missing:
            _fail(f"accepted requirements have no semantic binding or gap: {missing}")
        if unexpected:
            _fail(f"semantic document references unknown requirements: {unexpected}")
        for operation in brief.get("operations") or []:
            if not isinstance(operation, Mapping):
                continue
            operation_id = str(operation.get("id") or "")
            operation_kind = str(operation.get("kind") or "")
            from .operation_contract import query_kind_for_operation
            query_kind = query_kind_for_operation(operation_kind)
            if query_kind is None or operation_id in gaps:
                continue
            matching_queries = {
                f"query:{query_id}"
                for query_id, control in query_controls.items()
                if control["kind"] == query_kind
            }
            if not bindings.get(operation_id, set()) & matching_queries:
                _fail(
                    f"{operation_kind} requirement {operation_id!r} must bind a "
                    f"{operation_kind} query control"
                )
        collection_requirements = {
            str(item["id"]): dict(item)
            for item in brief.get("collection_requirements") or []
            if isinstance(item, Mapping) and str(item.get("id") or "")
        }
        collection_views = {
            f"view:{view['id']}"
            for view in views.values()
            if view["role"] == "collection"
        }
        editor_views = {
            f"view:{view['id']}" for view in views.values() if view["role"] == "editor"
        }
        resource_ref = f"resource:{resource['id']}"
        for requirement_id, requirement in collection_requirements.items():
            if requirement_id in gaps:
                continue
            bound = bindings.get(requirement_id, set())
            if resource_ref not in bound or not (bound & collection_views):
                _fail(
                    f"collection requirement {requirement_id!r} must bind the item "
                    "resource and a collection view"
                )
            if requirement.get("interaction") == "capture_each":
                bound_editors = bound & editor_views
                if not bound_editors:
                    _fail(
                        f"capture_each requirement {requirement_id!r} must bind an editor view"
                    )

    return document


def semantic_prototype_contract(*, version: str = "v1") -> dict[str, Any]:
    """Return the immutable model-facing semantic document contract."""

    filename = "webui.semantic.v2.schema.json" if version == "v2" else "webui.semantic.v1.schema.json"
    return copy.deepcopy(_validator(filename).schema)


def semantic_prototype_candidate_contract(*, version: str = "v1") -> dict[str, Any]:
    """Return the strict, bounded provider-output contract."""

    filename = (
        "builder.semantic_prototype_candidate.v2.schema.json"
        if version == "v2"
        else "builder.semantic_prototype_candidate.v1.schema.json"
    )
    contract = copy.deepcopy(_validator(filename).schema)
    if version == "v2":
        document_selection = _validator("webui.semantic.v2.schema.json").schema["$defs"]["selectionPolicy"]
        if contract["$defs"]["selectionPolicy"] != document_selection:
            raise BuilderWorkflowError("The candidate and semantic document selection contracts have diverged")
    return contract


from .semantic_schema_bounds import PROVIDER_OMITTED_ASSERTIONS as _PROVIDER_OMITTED_ASSERTIONS, provider_schema_bounds


def semantic_prototype_provider_contract(*, version: str = "v1", locales: Sequence[str] = ("en", "ru"), brief: Mapping[str, Any] | None = None, _view_variants: bool = True, _strict_objects: bool = True, requirement_mode: str = "explicit", _workspace_candidate: bool = False, _workspace_candidate_untitled: bool = False, _workspace_candidate_nested: bool = False, _surface_candidate_refs: set[str] | None = None, _activity_candidate: Mapping[str, Any] | None = None, _record_copy_candidate: bool = False, related_record_preconditions: bool = False, review_details: bool = False) -> dict[str, Any]:
    """Return the candidate schema projected to the provider strict subset."""

    if requirement_mode not in {"explicit", "owner_local", "total"}:
        raise ValueError("Unknown requirement evidence output mode")
    if requirement_mode in {"owner_local", "total"} and (version != "v2" or brief is None):
        raise ValueError("Bound evidence output requires an admitted v2 Brief")
    contract = semantic_prototype_candidate_contract(version=version)
    if _strict_objects:
        timeline = contract["$defs"]["audioTimelineValue"]
        base_fields = [*timeline["required"], "markers"]
        file_clock = ("media_start_ms", "media_end_ms")
        variants = []
        # Strict providers require every declared field. Keep the legacy
        # shape and represent paired file offsets without dependentRequired.
        for extra_fields in ((), ("breaks",), file_clock, (*file_clock, "breaks")):
            fields = [*base_fields, *extra_fields]
            variants.append({
                "type": "object",
                "additionalProperties": False,
                "required": fields,
                "properties": {name: timeline["properties"][name] for name in fields},
            })
        contract["$defs"]["audioTimelineValue"] = {"anyOf": variants}
        if version == "v2":
            contract["$defs"]["media"]["required"].append("timeline_field_ref")
    if version=='v2':
        # Ordinary creation/evolution cannot opt into fixed-point reuse. The
        # pipeline supplies that separate grammar only after exact admission.
        contract['required']=contract.pop('anyOf')[0]['required']
        contract['properties'].pop('preserve_baseline')
    if version=='v2' and requirement_mode!='total':
        contract['properties'].pop('coverage_map', None)
    resource_schema = contract["$defs"]["resource"] if version == "v2" else contract["properties"]["resource"]
    resource_schema["required"].append("read_only_when")
    contract["$defs"]["field"]["required"].extend(
        ["help_text", "placeholder"]
    )
    requested_locales = list(dict.fromkeys(locales))
    if not requested_locales or set(requested_locales) - set(INTERFACE_LOCALES):
        raise ValueError("Prototype locales must be supported interface languages")
    text_schema = contract["$defs"]["localizedText"]
    text_schema.pop("anyOf", None)
    text_schema["required"] = requested_locales
    text_schema["properties"] = {locale: text_schema["properties"][locale] for locale in requested_locales}
    if version == "v2":
        from .semantic_workspace import workspace_provider_profile
        from .semantic_activity import activity_provider_profile
        from .semantic_surfaces import surface_provider_profile
        from .semantic_record_copy import record_copy_profile
        related_precondition_provider_profile(contract, enabled=related_record_preconditions, strict=_strict_objects)
        record_copy = _record_copy_candidate or record_copy_profile(brief)
        if not (record_copy or review_details):
            # Older exact candidate wires keep their original fields and
            # definition closure; selected-record copy is explicitly opt-in.
            contract["$defs"]["view"]["properties"].pop("record_title")
            contract["$defs"].pop("recordTitleMessage")
        if not record_copy:
            contract["$defs"]["sourceTransitionCommand"]["properties"].pop("presentation_label")
        elif _strict_objects:
            contract["$defs"]["sourceTransitionCommand"]["required"].append("presentation_label")
        workspace_provider_profile(contract, brief, requested_locales, candidate_workspace=_workspace_candidate,
                                   candidate_untitled_groups=_workspace_candidate_untitled,
                                   candidate_nested_groups=_workspace_candidate_nested, strict=_strict_objects)
        activity_provider_profile(contract, brief, requested_locales, candidate_activity=_activity_candidate)
        surface_provider_profile(contract, brief, requested_locales, candidate_refs=_surface_candidate_refs)
        # Bounded repair uses the unpartitioned view grammar, but still sends
        # a strict provider schema. Optional authoring properties must be
        # explicit there just as they are in ordinary generation.
        if _strict_objects:
            from .semantic_construction import OWNER_SCHEMAS
            for name in OWNER_SCHEMAS:
                if name in contract["$defs"]:
                    contract["$defs"][name]["required"].append("fulfills")
            contract["$defs"]["selectionPolicy"]["required"].append("scope")
            contract["$defs"]["layoutRegion"]["required"].append("placement")
            display = contract["$defs"]["fieldDisplay"]
            plain_display = copy.deepcopy(display)
            plain_display["properties"].pop("table")
            display["required"].append("table")
            contract["$defs"]["plainFieldDisplay"] = plain_display
            contract["$defs"]["fieldDisplay"] = {"anyOf": [
                {"$ref": "#/$defs/plainFieldDisplay"}, display,
            ]}
        if requirement_mode in {"owner_local", "total"}:
            contract["properties"]["requirement_bindings"]["maxItems"] = 0
        transitions = (brief or {}).get("task_contract", {}).get("transitions", [])
        if transitions and len({row["requirement_id"] for row in transitions}) == len(transitions):
            contract["$defs"]["sourceTransitionCommand"]["properties"]["transition_ref"] = {
                "type": "string", "enum": sorted({row["requirement_id"] for row in transitions})}
            if requirement_mode in {"owner_local", "total"}:
                contract["$defs"]["sourceTransitionCommand"]["properties"]["kind"] = {
                    "type": "string", "enum": ["source_transition_context"]}
                source_ids = {row["requirement_id"] for row in transitions}
                other_mutations = [row for row in brief["task_contract"]["requirements"]
                    if row.get("status") == "active" and row.get("operation") in
                    {"create", "update", "transition", "assign", "delete", "archive", "other"}
                    and row["id"] not in source_ids]
                capture = any(row.get("interaction") == "capture_each" for row in brief.get("collection_requirements", []))
                if not other_mutations and not capture and len(source_ids) == len(transitions):
                    # These admitted effects have one constructive spelling;
                    # do not ask for a duplicate hand-written ABI command too.
                    contract["properties"]["commands"]["items"] = {"$ref": "#/$defs/sourceTransitionCommand"}
        else:
            # No free-standing construction can manufacture source authority.
            contract["properties"]["commands"]["items"] = {"$ref": "#/$defs/command"}
            del contract["$defs"]["sourceTransitionCommand"]
        contract["required"].append("automation_requirements")
        contract["$defs"]["relationship"]["required"].append("label_field_refs")
        contract["$defs"]["selectionFilter"]["required"].append("source_field_ref")
        contract["$defs"]["presentationOptions"]["required"].append("order_field_ref")
        contract["$defs"]["view"]["required"].append("surface")
        surface_choice = semantic_realization_choices()["mappings"]["editor.surface"]
        contract["$defs"]["view"]["properties"]["surface"].update({
            "type": ["string", "null"],
            "enum": [*surface_choice["alternatives"], None],
        })
        contract["$defs"]["view"]["required"].append("media")
        if _strict_objects:
            contract["$defs"]["view"]["required"].append("preview_actions")
        contract["$defs"]["view"]["required"].extend(["compact_presentation", "presentation_options", "field_display", "section", "scope_filters", "selection", "initial_selection_id", "selection_filter", "activation_source_view_ref"])
        contract["$defs"]["command"]["required"].append("exposure")
        if _strict_objects:
            contract["$defs"]["commandExposure"]["required"].append("collection_view_ref")
        from .semantic_details import DETAIL_PROPERTIES, detail_choice_provider_profile
        detail_choice_provider_profile(contract, enabled=review_details, strict=_strict_objects)
        if _view_variants:
            # Record projections cannot use collection presentations or query links.
            # Keep retained authoring/patch shapes compatible; constrain fresh output.
            from .semantic_view_contract import selection_variants
            contract['$defs']['selectionPolicy'] = {'anyOf': list(selection_variants(contract['$defs']['selectionPolicy']))}
            collection = copy.deepcopy(contract["$defs"]["view"])
            collection["properties"]["role"] = {"type": "string", "enum": ["collection"]}
            collection["properties"]["surface"] = {"type": "string", "enum": ["inline"]}
            collection["properties"]["activation_source_view_ref"] = {"type": "null"}
            collection["properties"].pop("record_title", None)
            collection["properties"].pop("draft_selection_field_ref")
            for key in DETAIL_PROPERTIES:
                collection["properties"].pop(key, None)
            collection["properties"]["presentation"] = copy.deepcopy(
                collection["properties"]["presentation"]["anyOf"][0]
            )
            record = copy.deepcopy(contract["$defs"]["view"])
            for name in ("presentation", "compact_presentation", "presentation_options", "selection", "initial_selection_id", "selection_filter", "filter", "empty_state"):
                record["properties"][name] = {"type": "null"}
            for name in ("query_controls", "field_display", "scope_filters", "preview_actions"):
                record["properties"][name] = {"type": "array", "items": {"type": "null"}, "maxItems": 0}
            details = copy.deepcopy(record)
            details["properties"]["role"] = {"type": "string", "enum": ["details"]}
            details["properties"]["surface"] = {"type": "string", "enum": ["inline"]}
            details["properties"].pop("draft_selection_field_ref")
            if (record_copy or review_details) and _strict_objects:
                details["required"].append("record_title")
            if review_details and _strict_objects:
                details["required"].extend(DETAIL_PROPERTIES)
            editor = copy.deepcopy(record)
            editor["properties"]["role"] = {"type": "string", "enum": ["editor"]}
            editor["properties"]["activation_source_view_ref"] = {"type": "null"}
            editor["properties"].pop("record_title", None)
            for key in DETAIL_PROPERTIES:
                editor["properties"].pop(key, None)
            editor['properties']['media'] = {'type': 'null'}
            selection_editor = copy.deepcopy(editor)
            selection_editor["properties"]["draft_selection_field_ref"] = {"$ref": "#/$defs/id"}
            selection_editor["required"].append("draft_selection_field_ref")
            editor["properties"].pop("draft_selection_field_ref")
            from .semantic_view_contract import collection_variants
            contract["$defs"]["view"] = {"anyOf": [
                *collection_variants(collection, contract['$defs']), details, selection_editor, editor]}
        elif _strict_objects:
            contract["$defs"]["view"]["properties"].pop("draft_selection_field_ref")
            if review_details:
                contract["$defs"]["view"]["required"].extend(DETAIL_PROPERTIES)
        if brief is not None:
            from .prototype_context import prototype_model_requirement_inventory
            inventory = prototype_model_requirement_inventory(brief)
            allowed_claims = [item["id"] for item in inventory]
            if allowed_claims:
                contract["$defs"]["fulfills"]["items"] = {"type": "string", "enum": allowed_claims}
            else:
                contract["$defs"]["fulfills"]["maxItems"] = 0
            capacity = semantic_prototype_candidate_contract(version="v2")["properties"]["requirement_bindings"]["maxItems"]
            canonical_count = len(prototype_requirement_inventory(brief))
            if canonical_count > capacity:
                _fail(f"Prototype Brief has {canonical_count} evidence references, exceeding the single-request capacity {capacity}; split the Change before generation")
            for name, allowed in (
                ("requirementBinding", [item["id"] for item in inventory]),
                ("capabilityGap", [item["id"] for item in inventory]),
                ("automationRequirement", sorted(automation_requirement_refs(brief))),
            ):
                if allowed:
                    contract["$defs"][name]["properties"]["requirement_ref"] = {"type": "string", "enum": allowed}
                else:
                    field = {"requirementBinding": "requirement_bindings", "capabilityGap": "capability_gaps",
                             "automationRequirement": "automation_requirements"}[name]
                    contract["properties"][field]["maxItems"] = 0
    if version=='v2' and brief is not None:
        from .task_realization import constrain_task_provider_contract
        constrain_task_provider_contract(contract,brief)
        if requirement_mode=='total':
            from .semantic_construction import total_coverage_provider_contract
            total_coverage_provider_contract(contract,brief)
        from .semantic_surfaces import restrict_functional_only_provider
        restrict_functional_only_provider(contract, brief)
        from .activity_design_proposal import project_candidate_layout_contract
        project_candidate_layout_contract(contract,brief)
    schema_map_keys = {"$defs", "definitions", "properties"}
    schema_list_keys = {"allOf", "anyOf", "oneOf", "prefixItems"}
    schema_value_keys = {
        "additionalProperties",
        "contains",
        "else",
        "if",
        "items",
        "not",
        "propertyNames",
        "then",
    }

    def project(node: Any) -> None:
        if isinstance(node, dict):
            for keyword in _PROVIDER_OMITTED_ASSERTIONS:
                if keyword == "maxItems" and node.get(keyword) == 0:
                    continue
                node.pop(keyword, None)
            if "$ref" in node:
                # Provider references cannot carry JSON Schema annotations.
                # Keep their prose in the authoring ABI and generation guidance.
                for keyword in ("description", "title", "$comment", "default", "examples"):
                    node.pop(keyword, None)
                if set(node) != {"$ref"}:
                    _fail("provider schema reference has unsupported assertion siblings")
                ref = node["$ref"]
                if ref.startswith("#/$defs/") and ref.removeprefix("#/$defs/") not in contract["$defs"]:
                    _fail(f"provider schema has an unresolved definition: {ref}")
            # A JSON Schema enum/const can imply its type, but the strict
            # provider dialect requires an explicit type at each such leaf.
            # Preserve the exact admitted values; do not widen a literal or
            # remove its assertion to obtain a provider-compatible shape.
            # Workspace layout and functional-surface proof discriminators
            # deliberately use the more concise Core schema spelling.
            if "type" not in node and ("const" in node or "enum" in node):
                values = [node["const"]] if "const" in node else node["enum"]
                scalar_types = {str: "string", bool: "boolean", int: "integer", float: "number", type(None): "null"}
                if not values or any(type(value) not in scalar_types for value in values):
                    _fail("provider enum/const needs an explicit scalar type")
                types = {scalar_types[type(value)] for value in values}
                if "number" in types:
                    types.discard("integer")
                node["type"] = next(iter(types)) if len(types) == 1 else sorted(types)
            for key, child in node.items():
                if key in schema_map_keys and isinstance(child, dict):
                    for property_schema in child.values():
                        project(property_schema)
                elif key in schema_list_keys and isinstance(child, list):
                    for branch in child:
                        project(branch)
                elif key in schema_value_keys and isinstance(child, dict):
                    project(child)

    project(contract)
    return contract


def semantic_prototype_generation_guidance() -> dict[str, Any]:
    from .semantic_construction import source_transition_guidance
    contract = semantic_prototype_candidate_contract(version="v2")
    # The shared legacy authoring kernel must not grow with every family.
    # Workspace-specific omitted assertions travel in the selected C2 units,
    # sealed with the accepted Brief, rather than in all resource tasks.
    from .semantic_surfaces import SURFACE_DEFINITIONS
    from .semantic_workspace import BROWSING_DEFINITIONS, WORKSPACE_DEFINITIONS
    from .semantic_activity import ACTIVITY_DEFINITIONS
    guidance_schema = copy.deepcopy(contract)
    guidance_schema.pop("if", None)
    guidance_schema.pop("else", None)
    guidance_schema["properties"]["capability_surfaces"]["maxItems"] = 8
    for name in (*SURFACE_DEFINITIONS, *WORKSPACE_DEFINITIONS, *BROWSING_DEFINITIONS, *ACTIVITY_DEFINITIONS):
        guidance_schema["$defs"].pop(name, None)
    constraints = provider_schema_bounds(guidance_schema)
    return {
        "contract": SEMANTIC_PROTOTYPE_CANDIDATE_V2_SCHEMA,
        "stage": copy.deepcopy(PROTOTYPE_STAGE_CONTRACT),
        "limits": {
            key: {name: value for name, value in descriptor.items() if name in {"minItems", "maxItems"}}
            for key, descriptor in guidance_schema["properties"].items() if descriptor.get("type") == "array"
        },
        "records_per_resource": contract["$defs"]["resource"]["properties"]["records"]["maxItems"],
        "authoring_constraints": constraints,
        "interaction_choices": semantic_realization_choices(),
        "fixture_values": {
            "id": "Record id is implicit read-only string metadata; do not add an id field unless it is needed for display. If declared, it must be noneditable short_text and match record.id. It is not a business field to rename or edit.",
            "number": "JSON number, e.g. 12.5, not the string \"12.5\"; optional missing values use null",
            "attachment": "one string reference, or null when optional; never an array",
            "attachments": "array of string references, [] when empty; never a scalar string",
            "multi_choice": "unique array of option.value; never labels",
            "choice": "one option.value; never a translated label. An unassigned value is null only when required=false; do not put null into a required field or invent an undeclared choice value.",
            "record_order": "values follow fields order exactly; include each field once",
        },
        "relationships": contract["$defs"]["relationship"]["properties"]["to_field_ref"]["description"],
        "layout_regions": {
            "legacy_string": {"allowed_view_region_roles": sorted(_LEGACY_REGION_ROLES),
                "main_content": "primary", "secondary_content": "supporting",
                "forbidden_role_confusion": "detail, main, collection and editor are NOT legacy region IDs. View role does not choose region_role. A details/editor view can use supporting; at least one view must use primary.",
                "witness": {"layout": "flow", "views": [
                    {"id": "items", "role": "collection", "region_role": "primary"},
                    {"id": "item_editor", "role": "editor", "region_role": "supporting"}]}},
            "explicit_object": {
                "view_region_role": "Exact declared layout.regions[].id, NOT its role. IDs and roles are different namespaces.",
                "allowed_region_roles": copy.deepcopy(contract["$defs"]["layoutRegion"]["properties"]["role"]["enum"]),
                "primary_region": "Exactly ONE region whose role is main OR collection; it must contain a view or surface. Other regions use non-primary roles from allowed_region_roles; secondary is not a role.",
                "placement": {
                    "rule": "Role describes purpose. placement.band determines geometry: top and bottom span the workbench, and body places a region alongside the panes. wide describes presentation inside the band. With placement=null, toolbar goes to top, commands and status go to bottom, and all other roles go to body.",
                    "order": "Within one band, a smaller explicit order comes first. Top and bottom regions remain visible on compact screens with compact=stack. Compact peer members belong in body.",
                    "witness": {"role": "utility", "wide": "stack", "compact": "stack", "placement": {"band": "bottom", "order": 20}},
                    "outcome": "This utility occupies a full-width band beneath the panes. Without placement it becomes another body column.",
                },
            },
            "repair_preservation": "Do not change layout or activation links when repairing an unrelated validation error.",
        },
        "construction": {
            "total_evidence": "If the output schema requires coverage_map, each exact requirement property is mandatory. Use status=bound, first_target and additional_targets for real semantic owners; field targets require resource_ref as well as id. kind=section selects an exact declared section.id and Core expands its actual member views; kind=view requires an actual views[].id, never a section or region ID. Or use status=gap with code/detail. All fulfills and legacy requirement_bindings/capability_gaps must be empty in that mode. Core lowers the explicit map to existing bindings/gaps, never invents targets or repairs missing keys. A filled slot does not prove content, source ownership, behavior or browser acceptance.",
            "owner_local_claims": "Only when this call's schema enables nonempty fulfills (not coverage_map mode), it is available on every evidence-bearing element: resource, field, view, query control, command, relationship, representative state and capability surface. Use only this call's admitted requirement refs; [] means no local claim. For one requirement implemented by SEVERAL elements, repeat that SAME requirement ref in fulfills on EACH actual element. Core merges the references by requirement. A section requirement belongs on each actual view containing that requested section; visible disclosure belongs on the actual view carrying that title/text, not an invented content view. Keep every array whose schema has maxItems=0 empty. Legacy explicit bindings are otherwise supported. Claims still undergo full acceptance: binding an element is not proof of correctness.",
            "source_transition": source_transition_guidance(),
        },
        "modeling": "Use separate resources for independently editable repeated concepts, including links; a fixed vocabulary may use choice options. Field IDs are unique within their resource; Core owner-qualifies repeated names. A field binding with a repeated name needs one owning resource/view/command or the resource.field ID. Each independently browsed resource needs a collection for record selection; details alone cannot select a record. Transient create input belongs to the create editor of the persisted target resource: do not invent an editor-only resource such as draft unless the request also browses those records. A resource used only by another editor's relationship selector may omit views; declare safe target label_field_refs. Relationship inputs must be editable when creating or changing links. Do not flatten repeated records into numbered fields or long text. Use two to four records per populated resource, fewer when sufficient; no empty placeholder records.",
        "coverage": "Cover every Brief required_reference. One requirement ref can appear in fulfills on multiple actual elements when their combined evidence implements it; Core produces one merged binding. For legacy explicit bindings, every semantic_ref names an actually declared element: resource:<resource.id>, view:<view.id>, field:<field.id>, query:<query_control.id>, command:<command.id>, relationship:<relationship.id>, state:<representative_state.id>, surface:<capability_surface.id>. document_id, section.id and record.id are not resource/view IDs. Never invent an element to stand for an authoring/process instruction. Bind each independent state requirement to exactly one distinct state proof. Bind local mutations to their command. Ownership edges command -> view -> resource are resolved by Core; for collection requirements Core also includes the unique owned collection/editor. If several views share a role, claim the intended view. A relationship assignment may create a link or update a foreign key. Claim search/filter requirements on their actual query controls. Search field_ref names the one field whose values are searched; null retains legacy whole-record search. A filter operation requires kind=filter, not kind=search. Automation defers only a job or residual reference from the inventory, with a visible view/state claim; its related local operation remains executable. Do not defer an operation reference or use a resource alone as visible disclosure.",
        "query_filters": {"field_types": sorted(FILTER_VALUE_TYPES), "operator": "equality",
                          "placement": "query_controls, filter and empty_state belong to collection views only. Details and editors have query_controls=[] and filter=null; put search on their owning collection. Equality filters accept only field_types, not long_text, markdown or array fields. For search restricted to one field, set field_ref to that declared field; Core searches its values and excludes keys, IDs and unrelated fields. field_ref=null preserves legacy whole-record JSON search including metadata; do not use null when the task names a specific search field."},
        "command_ownership": "Every command belongs to one editor view, while command.exposure declares where the user invokes it. exposure.collection_view_ref names the EXACT same-resource collection for a row/header opener, including a technical modal editor's origin. Null is safe only with one collection; multiple views of one resource never imply the first collection. A source_transition_context targeting a collection derives this ref; targeting an existing editor during evolution must retain the exact ref. Use collection_header for create, row_action for explicit record edit/action, and editor_danger for destructive commands that share an editor with the record update. Never turn row selection into edit unless row_activation explicitly requests it. Editable inputs must be included in both the editor's field_refs and the command's input_field_refs. Stored-state locks remain provider-enforced; Core also hides a row opener when the not_equals record-lock eligibility is false.",
        "view_roles": "A collection browses repeated records and owns its presentation, query controls, empty state, explicit selection policy and selection links. Details projects fields from one selected record of the SAME resource. When a row opens details, set details.activation_source_view_ref to that collection and set its selection.row_activation=open_details; the selection marker still changes selection without opening details. Collections/editors use activation_source_view_ref=null. An editor owns commands and their inputs. Details/editor have presentation=null, compact_presentation=null, presentation_options=null, selection=null, selection_filter=null, filter=null, empty_state=null and query_controls=[], field_display=[], scope_filters=[]. Use a collection for selectable or grouped summaries.",
        "revision_scope": "When current_semantic is supplied, treat it as the baseline: preserve unrelated resources, records, relationships, views, commands, IDs, executable flows and requirement evidence. Change or remove an existing element only when the current request requires it. A revision is not permission to redesign the whole application.",
        "selection_links": "For every collection declare selection={mode,indicator,row_activation}. Charts do not select records: use mode=none, indicator=none, row_activation=none and initial_selection_id=null; they cannot drive selection_filter. For single-record selection use single/radio/select when a row only selects; use single/radio/open_details plus a same-resource details.activation_source_view_ref when a row also reveals details. The radio marker always selects without opening details. For grouped selection in a table use multiple/checkbox/select. Selection filters require a single-record source. Edit/delete remain explicit command exposures. When selecting a row changes another collection, set the target selection_filter with field_ref, source_view_ref, source_field_ref (null means id), effect and empty_selection. Use effect=emphasize with empty_selection=show_all for a global TABLE child pool whose related rows should be highlighted without disappearing; other presentation targets support effect=filter only. With effect=filter, use empty_selection=show_all for a directory or empty_selection=hide for dependent information such as an exact previous edition. Both endpoints must match one declared singular relationship. Links are acyclic and Core owns their state.",
        "selection_scope": "Set selection.scope=view for collections of the same resource that maintain independent selection and initial records, such as the two panels of a file manager. Use scope=resource or null for a shared cursor. Tables with multiple/checkbox/select support checkbox selection, Ctrl/Meta toggle, and Shift range. Keep group selection explicit when the brief requests it. Linked details and editor exposures name their owning collection by view reference. Disclose a separate limitation if another interaction requires single selection.",
        "deferred_computations": "When a requested computation or rule is deferred, show plausible representative OUTPUT values and their meaning in an inspectable view. A description or raw inputs alone do not illustrate the requested result. Clearly disclose that these values are fixtures, not live calculations. Do not build data concepts used only by future Automation.",
        "command_guards": "Guards reference fields of the command's own editor resource only. A predicate over several related records is not a single-record field guard; preserve such business rules for Automation with visible representative outcomes.",
        "record_lifecycle": "When creation is requested, expose a create command reachable on an empty collection with no selected record. An update command requires an existing record and cannot satisfy first save. Demonstration records remain fixtures. Show the empty collection and first save on the same resource when the Brief requests that state.",
        "form_guidance": "Use localized field.help_text for persistent guidance and field.placeholder for non-submitted examples. When scale or format is not obvious, include a realistic example such as a host name, IP address, secret reference, image tag, CPU count, or memory size. Examples are guidance, never default values.",
        "field_validation": "An unconditionally mandatory input uses field.required=true, editable=true and belongs to the editor's field_refs and command.input_field_refs. This compiles to executable local form validation; conditional guards are for conditional obligations, not a substitute for required. Bind a validation requirement to the field and its editor/command, even if the Brief calls it a representative state. An invalid UNSAVED form is not a stored record state: never add empty/invalid records or a field_predicate fixture to demonstrate rejection. The browser must exercise invalid submit and cancel; structural bindings alone are not behavioral acceptance.",
        "state_proofs": copy.deepcopy(STATE_PROOF_RULES),
        "state_rules": STATE_EVALUATION_POLICY + " States are test cases of the same UI, not separate resources. Every independent state requirement from the Brief must bind exactly one distinct state proof; binding only a view or field is not state evidence. collection_empty runs that collection with an empty response fixture; keep its normal populated records and declare empty_state. Never clone a resource or add a separate Samples collection just to demonstrate emptiness. Other proofs count normal fixtures satisfying ALL predicates. States do not inherit other states' filters; view.filter is a user-controlled value, not a fixed base predicate. query_empty needs a reachable combination of equality filters with zero matches; choice values must be declared options. Before returning or repairing query_empty, count fixture records satisfying ALL predicates. Replacing an invalid choice literal with a declared option is not a repair when that option matches a fixture. If every option of the existing choice filter matches, add a visible filterable scalar field and query control with an exact typed absent value, or use a reachable multi-filter combination that has zero matches. Do not change query_empty into collection_empty. Predicate fields must be visible. An illustrative result is not a business computation. Choose proofs relevant to the request, not one of each kind.",
        "interactions": "Reuse local CRUD, live relationship selectors, query controls, confirmation and field guards. Commands belong to an editor; selection/details require a collection, but lookup-only resources need no standalone view. Foreign-key collections need a reachable selection_filter when the workflow requires inspecting one selected item's linked records: use effect=filter to narrow a contextual child collection, or effect=emphasize to retain a global pool and mark related rows. A raw list of foreign IDs does not provide that workflow. resource.read_only_when locks matching stored records against update/delete in the UI and local provider, independently of draft edits. Do not generate implementation code for these primitives. Details-only fields provide on-demand disclosure; markdown fields render sanitized formatted text and are edited as plain Markdown source.",
        "external_action_previews": "Collection views may declare preview_actions with id, localized label/description, primary and requirement_ref. These are invokable Prototype-only external action reviews, never local resource commands or production effects. Each requirement_ref must match an automation_requirements entry with reason=external_integration. At most two primary actions per collection; others open through More. Use separate scoped collections when different record kinds have different actions. Automation must replace these previews with real reviewed commands. Do not report an external action as a platform gap merely because its production integration is deferred; retain the exact obligation and demonstrate its review. Editors/details use preview_actions=[].",
        "media": "A filename field alone never renders media. Use view.media on details for an actual image/video/audio viewer: source_field_ref, optional kind_field_ref (values image/video/audio), optional poster_field_ref. A collection cover must be an image; mixed-media collections should set poster_field_ref to a cover-image field. Built-in fixture references: sample://image, sample://video, sample://document (downloadable text), sample://unavailable. Do not invent local paths for files that do not exist. attachment/attachments fields capture real local bytes, store references and render download links in details; documents do not require mediaKey or an image viewer. Loading/error are native viewer states, not mandatory collection state predicates; do not invent statuses or a proof for native loading. For a seekable audio waveform use media.timeline_field_ref to bind a read-only audio_timeline field outside field_refs. Its value has start_ms, end_ms, real normalized peaks and markers on the same absolute clock. Use an empty markers array in a fixture with no marked ranges. "
                 "When the source is a whole recording, add media_start_ms and media_end_ms on the file clock for the visible interval. A timeline may have empty peaks while those peaks are being prepared. For an authorized MP3 or WAV use the exact tool attachment with playback=range so the native player can fetch byte ranges.",
        "ux_recommendations": {
            "collection_presentations": "Use list plus presentation_options.draggable=true and order_field_ref for a user-ordered flat collection backed by one editable numeric rank field; filtered, grouped and paginated collections are not reorderable. Use board for lanes of a choice field; board dragging persists moves between lanes, not ordering inside a lane. List/card/board titles use the first projected short_text or long_text field in field_refs (id fallback), not a field-name heuristic. Put the intended card title before other text fields; this view-role choice does not impose an ordering on another table. Use tree for nullable parent record ids, accordion for expandable groups, chart for one numeric point per record (group_field_ref=x, value_field_ref=y). Include rank/lane/group/x/y fields in field_refs; a chart has only x and y. Charts do not calculate aggregates. Plain lists/tables/cards remain valid choices. For a dense CRUD collection that should stay tabular on wide screens and become labeled cards only on narrow screens, use presentation=table with compact_presentation=cards. These are capabilities, not a mandatory checklist. When interface_context.region_content_budgets is present, treat wide_inner_width_px as the real content box, keep tables within max_table_columns, choose only collection_presentations listed for that region, and keep forms within form_columns.",
            "sections": "Plan the requested content partitions before filling views. view.section is a visibility partition, NOT a resource or application category. If the user requests separate views of the same records, give each requested tab its own section.id and title while reusing resource_ref. Views with the SAME section.id are visible TOGETHER; null is visible across ALL tabs. Put contextual details and editor openers in the appropriate section unless intentionally shared. Settings contain real local resources/commands, not automatically implemented external effects; even a single settings record currently needs a collection for selection plus its editor. Do not invent additional sections just to fill the screen.",
            "query_toolbar": "Each collection's query_controls compile into one compact responsive search/filter toolbar with disclosure, active values and reset. Do not create separate resources or views for filter widgets.",
            "text": "Text wraps by default in list/card metadata and table cells. field_display can request wrap or truncate and alignment per visible field on lists, cards, tables and accordions. A table field display can set width_px, compact_visibility=hide and sortable. To show a type icon before a name, attach table.leading_icon to the visible name field and bind the icon, optional tooltip and theme tone to read-only record fields. Keep these decoration fields out of field_refs.",
            "query_scope": "scope_filters define permanent equality constraints for a collection, not user filter defaults. They survive reset. Use them when a tab must always show only a subset. Query controls narrow that scope on other fields; never reuse its field for a resettable filter. Representative states count records inside the permanent scope. A section title alone does not filter records.",
            "editor_inputs": "Only fields consumed by this editor's command input_field_refs are writable here. Other listed fields are read-only context; fixed_values are not editable inputs. A field may be writable in one editor and read-only in another.",
            "layout": "A legacy layout string remains valid for simple flow/split/grid/focus-detail screens. For a workspace, use the explicit layout object and name each region. Sizes are usable inline pixels after the application shell: choose min/preferred/max from the content that must fit, keep one main region flexible with grow>0, and ensure fixed preferred widths leave that main region at least 480px at the target wide viewport. region_role references the exact region id. Use compact drawer/sheet/route for secondary panes that cannot remain alongside main content.",
            "editor_surface": "Set editor surface=null to delegate an equivalent default. Use surface=modal for a short focused create/edit task, side_sheet for an overlay while surrounding context remains visible, and inline for a persistent work area. An explicit wide supporting pane or in-place selected detail requires surface=inline: side_sheet/modal is an overlay and does not satisfy that request. Collections and details stay inline. The compiler owns openers, selection, form hydration, save/error and dismissal. No surface is mandatory unless the requested interaction names or entails it.",
            "progressive_disclosure": "Keep the main screen focused on the user's primary job. Put secondary fields in details and consider an on-demand editor instead of showing every form at once. Do not add hypothetical features or multiply views only to look complete.",
        },
    }


def _validate_candidate_bounds(candidate: Mapping[str, Any]) -> None:
    # Provider projection omits these keywords; Core still enforces authoring limits.
    errors = _validator("builder.semantic_prototype_candidate.v2.schema.json").iter_errors(candidate)
    findings = [
        {"code": "semantic.candidate_bounds", "path": "$" + "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in error.absolute_path),
         "detail": f"{error.validator}={error.validator_value}, actual length={len(error.instance)}"}
        for error in errors if error.validator in {"minItems", "maxItems", "maxLength", "uniqueItems"}
    ]
    for resource_index, resource in enumerate(candidate.get("resources") or []):
        field_ids = [field["id"] for field in resource["fields"]]
        for record_index, record in enumerate(resource["records"]):
            if len(record["values"]) != len(field_ids):
                findings.append({"code": "semantic.record_arity", "path": f"$.resources[{resource_index}].records[{record_index}].values",
                                 "expected_field_refs": field_ids,
                                 "detail": f"resource {resource['id']!r} record {record_index} has {len(record['values'])} values for {len(field_ids)} fields; expected order: {field_ids}"})
    if findings:
        raise SemanticPrototypeValidationError(findings)


def _field_entries(
    entries: Sequence[Mapping[str, Any]], *, owner: str
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for entry in entries:
        field_ref = str(entry.get("field_ref") or "")
        if field_ref in result:
            _fail(f"{owner} repeats field {field_ref!r}")
        result[field_ref] = copy.deepcopy(entry.get("value"))
    return result


def _canonical_candidate_identifier(value: Any, *, namespace: str) -> str:
    raw = str(value or "").strip()
    canonical = re.sub(r"[^A-Za-z0-9_.-]+", ".", raw)
    canonical = re.sub(r"[.]+", ".", canonical).strip(".-")
    if not canonical:
        canonical = namespace
    if not canonical[0].isalpha() or not canonical[0].isascii():
        canonical = f"{namespace}.{canonical}"
    return canonical


def _runtime_state_identifier(value: Any, *, fallback: str) -> str:
    raw = str(value or "").strip()
    canonical = re.sub(r"[^A-Za-z0-9_]+", "_", raw).strip("_")
    if not canonical:
        canonical = fallback
    if not canonical[0].isalpha() or not canonical[0].isascii():
        canonical = f"{fallback}_{canonical}"
    return canonical


def _candidate_identifier_map(
    values: Sequence[Any],
    *,
    namespace: str,
    normalizations: list[dict[str, str]],
    targets: Sequence[str],
) -> dict[str, str]:
    result: dict[str, str] = {}
    owners: dict[str, str] = {}
    for raw_value, target in zip(values, targets, strict=True):
        raw = str(raw_value or "").strip()
        canonical = _canonical_candidate_identifier(raw, namespace=namespace)
        previous = owners.get(canonical)
        if previous is not None and previous != raw:
            _fail(
                f"candidate {namespace} identifiers {previous!r} and {raw!r} "
                f"normalize to the same id {canonical!r}"
            )
        owners[canonical] = raw
        result[raw] = canonical
        if canonical != raw:
            normalizations.append(
                {
                    "kind": "candidate_identifier",
                    "namespace": namespace,
                    "from": raw,
                    "to": canonical,
                    "target": target,
                }
            )
    return result


def _mapped_candidate_ref(
    value: Any,
    *,
    namespace: str,
    identifiers: Mapping[str, str],
    normalizations: list[dict[str, str]],
    target: str,
) -> str:
    raw = str(value or "").strip()
    canonical = identifiers.get(raw)
    if canonical is None:
        canonical = _canonical_candidate_identifier(raw, namespace=namespace)
    if canonical != raw:
        normalizations.append(
            {
                "kind": "candidate_reference",
                "namespace": namespace,
                "from": raw,
                "to": canonical,
                "target": target,
            }
        )
    return canonical


def _candidate_localized_text(value: Mapping[str, Any], *, key: str) -> dict[str, str]:
    return {
        "key": _canonical_candidate_identifier(key, namespace="text"),
        **{locale: str(value[locale]) for locale in INTERFACE_LOCALES if locale in value},
    }


def _materialize_candidate_localization_keys(candidate: dict[str, Any]) -> None:
    document_id = str(candidate["document_id"])
    candidate["title"] = _candidate_localized_text(
        candidate["title"], key=f"prototype.{document_id}.title"
    )

    resource = candidate["resource"]
    resource_id = str(resource["id"])
    resource["item_label"] = _candidate_localized_text(
        resource["item_label"], key=f"resource.{resource_id}.item"
    )
    for field in resource["fields"]:
        field_id = str(field["id"])
        field["label"] = _candidate_localized_text(
            field["label"], key=f"field.{field_id}.label"
        )
        for guidance_key in ("help_text", "placeholder"):
            if isinstance(field.get(guidance_key), Mapping):
                field[guidance_key] = _candidate_localized_text(
                    field[guidance_key],
                    key=f"field.{field_id}.{guidance_key}",
                )
        option_keys: set[str] = set()
        for option in field.get("options") or []:
            option_id = _canonical_candidate_identifier(
                option.get("value"), namespace="option"
            )
            raw_value = str(option.get("value"))
            if raw_value != option_id:
                # Lossy ASCII slugs must not collapse distinct Unicode values.
                option_id += "." + hashlib.sha256(raw_value.encode("utf-8")).hexdigest()[:16]
            option_key = f"field.{field_id}.option.{option_id}"
            if option_key in option_keys:
                _fail(
                    f"candidate field {field_id!r} has option values with the "
                    f"same localization key {option_key!r}"
                )
            option_keys.add(option_key)
            option["label"] = _candidate_localized_text(
                option["label"], key=option_key
            )

    for view in candidate["views"]:
        view_id = str(view["id"])
        view["title"] = _candidate_localized_text(
            view["title"], key=f"view.{view_id}.title"
        )
        for control in view["query_controls"]:
            control_id = str(control["id"])
            control["label"] = _candidate_localized_text(
                control["label"], key=f"query.{control_id}.label"
            )
        empty_state = view.get("empty_state")
        if isinstance(empty_state, dict):
            empty_state["title"] = _candidate_localized_text(
                empty_state["title"], key=f"view.{view_id}.empty.title"
            )
            if isinstance(empty_state.get("detail"), dict):
                empty_state["detail"] = _candidate_localized_text(
                    empty_state["detail"], key=f"view.{view_id}.empty.detail"
                )

    for command in candidate["commands"]:
        command_id = str(command["id"])
        command["label"] = _candidate_localized_text(
            command["label"], key=f"command.{command_id}.label"
        )
        if isinstance(command.get("confirmation"), dict):
            command["confirmation"] = _candidate_localized_text(
                command["confirmation"], key=f"command.{command_id}.confirmation"
            )

    for state in candidate["representative_states"]:
        state_id = str(state["id"])
        state["label"] = _candidate_localized_text(
            state["label"], key=f"state.{state_id}.label"
        )


def _canonicalize_semantic_prototype_candidate(
    value: Mapping[str, Any],
    *, field_id_overrides: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    candidate = copy.deepcopy(dict(value))
    candidate["resource"].setdefault("read_only_when", None)
    for field in candidate["resource"].get("fields") or []:
        field.setdefault("help_text", None)
        field.setdefault("placeholder", None)
    try:
        Draft202012Validator(semantic_prototype_provider_contract(locales=_text_locales(candidate["title"]), _strict_objects=False)).validate(
            candidate
        )
    except ValidationError as exc:
        path = ".".join(str(item) for item in exc.absolute_path)
        suffix = f" at {path}" if path else ""
        _fail(f"{exc.message}{suffix}")

    normalizations: list[dict[str, str]] = []
    resource = candidate["resource"]
    fields = resource["fields"]
    records = resource["records"]
    views = candidate["views"]
    commands = candidate["commands"]
    states = candidate["representative_states"]

    document_ids = _candidate_identifier_map(
        [candidate["document_id"]],
        namespace="prototype",
        normalizations=normalizations,
        targets=["$.document_id"],
    )
    resource_ids = _candidate_identifier_map(
        [resource["id"]],
        namespace="resource",
        normalizations=normalizations,
        targets=["$.resource.id"],
    )
    field_ids = _candidate_identifier_map(
        [field["id"] for field in fields],
        namespace="field",
        normalizations=normalizations,
        targets=[f"$.resource.fields[{index}].id" for index in range(len(fields))],
    )
    for index, field in enumerate(fields):
        raw_id = str(field["id"]).strip()
        qualified = (field_id_overrides or {}).get(raw_id, field_ids[raw_id])
        if qualified != field_ids[raw_id]:
            normalizations.append({"kind": "field_owner_namespace", "from": field_ids[raw_id],
                                   "to": qualified, "resource": str(resource["id"]),
                                   "target": f"$.resource.fields[{index}].id"})
            field_ids[raw_id] = qualified
    field_ids = _candidate_field_reference_ids(str(resource["id"]), field_ids)
    record_ids = _candidate_identifier_map(
        [record["id"] for record in records],
        namespace="record",
        normalizations=normalizations,
        targets=[f"$.resource.records[{index}].id" for index in range(len(records))],
    )
    view_ids = _candidate_identifier_map(
        [view["id"] for view in views],
        namespace="view",
        normalizations=normalizations,
        targets=[f"$.views[{index}].id" for index in range(len(views))],
    )
    query_entries = [
        (control, f"$.views[{view_index}].query_controls[{control_index}]")
        for view_index, view in enumerate(views)
        for control_index, control in enumerate(view["query_controls"])
    ]
    query_ids = _candidate_identifier_map(
        [control["id"] for control, _ in query_entries],
        namespace="query",
        normalizations=normalizations,
        targets=[f"{path}.id" for _, path in query_entries],
    )
    command_ids = _candidate_identifier_map(
        [command["id"] for command in commands],
        namespace="command",
        normalizations=normalizations,
        targets=[f"$.commands[{index}].id" for index in range(len(commands))],
    )
    state_ids = _candidate_identifier_map(
        [state["id"] for state in states],
        namespace="state",
        normalizations=normalizations,
        targets=[
            f"$.representative_states[{index}].id" for index in range(len(states))
        ],
    )

    candidate["document_id"] = document_ids[str(candidate["document_id"]).strip()]
    resource["id"] = resource_ids[str(resource["id"]).strip()]
    if isinstance(resource.get("read_only_when"), dict):
        resource["read_only_when"]["field_ref"] = _mapped_candidate_ref(
            resource["read_only_when"]["field_ref"], namespace="field", identifiers=field_ids,
            normalizations=normalizations, target="$.resource.read_only_when.field_ref",
        )
    for index, field in enumerate(fields):
        field["id"] = field_ids[str(field["id"]).strip()]
        condition = field.get("visible_when")
        if isinstance(condition, dict):
            condition["field_ref"] = _mapped_candidate_ref(
                condition["field_ref"],
                namespace="field",
                identifiers=field_ids,
                normalizations=normalizations,
                target=f"$.resource.fields[{index}].visible_when.field_ref",
            )
    identity_index = next((index for index, field in enumerate(fields) if field["id"] == "id"), None)
    identity_findings = []
    for index, record in enumerate(records):
        original_id = str(record["id"])
        record["id"] = record_ids[original_id.strip()]
        if identity_index is not None and identity_index < len(record["values"]):
            declared = record["values"][identity_index]
            if declared not in (None, original_id, original_id.strip(), record["id"]):
                identity_findings.append({"code": "semantic.record_identity_mismatch",
                                          "path": f"$.resource.records[{index}].values[{identity_index}]",
                                          "detail": f"resource {resource['id']!r} record {index} id value {declared!r} does not match fixture id {original_id!r}"})
            elif declared != record["id"]:
                record["values"][identity_index] = record["id"]
                normalizations.append({"kind": "record_identity_value", "from": str(declared),
                                       "to": record["id"], "target": f"$.resource.records[{index}].values[{identity_index}]"})
    if identity_findings:
        raise SemanticPrototypeValidationError(identity_findings)
    _normalize_candidate_fixture_values(
        fields=fields,
        records=records,
        path="$.resource.records",
        normalizations=normalizations,
    )

    runtime_state_ids: dict[str, str] = {}
    runtime_state_owners: dict[str, str] = {}
    for view_index, view in enumerate(views):
        view["id"] = view_ids[str(view["id"]).strip()]
        view["field_refs"] = [
            _mapped_candidate_ref(
                field_ref,
                namespace="field",
                identifiers=field_ids,
                normalizations=normalizations,
                target=f"$.views[{view_index}].field_refs[{field_index}]",
            )
            for field_index, field_ref in enumerate(view["field_refs"])
        ]
        view_filter = view.get("filter")
        if isinstance(view_filter, dict):
            view_filter["field_ref"] = _mapped_candidate_ref(
                view_filter["field_ref"],
                namespace="field",
                identifiers=field_ids,
                normalizations=normalizations,
                target=f"$.views[{view_index}].filter.field_ref",
            )
            raw_state_ref = str(view_filter["state_ref"] or "").strip()
            canonical_state_ref = runtime_state_ids.setdefault(
                raw_state_ref,
                _runtime_state_identifier(raw_state_ref, fallback="query_state"),
            )
            previous_state_ref = runtime_state_owners.get(canonical_state_ref)
            if previous_state_ref is not None and previous_state_ref != raw_state_ref:
                _fail(
                    f"candidate query_state identifiers {previous_state_ref!r} and "
                    f"{raw_state_ref!r} normalize to the same id "
                    f"{canonical_state_ref!r}"
                )
            runtime_state_owners[canonical_state_ref] = raw_state_ref
            if canonical_state_ref != raw_state_ref:
                normalizations.append(
                    {
                        "kind": "candidate_reference",
                        "namespace": "query_state",
                        "from": raw_state_ref,
                        "to": canonical_state_ref,
                        "target": f"$.views[{view_index}].filter.state_ref",
                    }
                )
            view_filter["state_ref"] = canonical_state_ref
        if view.get("activation_source_view_ref") is not None:
            view["activation_source_view_ref"] = _mapped_candidate_ref(
                view["activation_source_view_ref"],
                namespace="view",
                identifiers=view_ids,
                normalizations=normalizations,
                target=f"$.views[{view_index}].activation_source_view_ref",
            )
        for control_index, control in enumerate(view["query_controls"]):
            control["id"] = query_ids[str(control["id"]).strip()]
            if control.get("field_ref") is not None:
                control["field_ref"] = _mapped_candidate_ref(
                    control["field_ref"],
                    namespace="field",
                    identifiers=field_ids,
                    normalizations=normalizations,
                    target=(
                        f"$.views[{view_index}].query_controls[{control_index}].field_ref"
                    ),
                )

    for command_index, command in enumerate(commands):
        command["id"] = command_ids[str(command["id"]).strip()]
        command["view_ref"] = _mapped_candidate_ref(
            command["view_ref"],
            namespace="view",
            identifiers=view_ids,
            normalizations=normalizations,
            target=f"$.commands[{command_index}].view_ref",
        )
        command["input_field_refs"] = [
            _mapped_candidate_ref(
                field_ref,
                namespace="field",
                identifiers=field_ids,
                normalizations=normalizations,
                target=f"$.commands[{command_index}].input_field_refs[{field_index}]",
            )
            for field_index, field_ref in enumerate(command["input_field_refs"])
        ]
        for entry_index, entry in enumerate(command["fixed_values"]):
            entry["field_ref"] = _mapped_candidate_ref(
                entry["field_ref"],
                namespace="field",
                identifiers=field_ids,
                normalizations=normalizations,
                target=(
                    f"$.commands[{command_index}].fixed_values[{entry_index}].field_ref"
                ),
            )
        guard = command.get("guard")
        if isinstance(guard, dict):
            guard["when"]["field_ref"] = _mapped_candidate_ref(
                guard["when"]["field_ref"],
                namespace="field",
                identifiers=field_ids,
                normalizations=normalizations,
                target=f"$.commands[{command_index}].guard.when.field_ref",
            )
            guard["require_nonempty"] = [
                _mapped_candidate_ref(
                    field_ref,
                    namespace="field",
                    identifiers=field_ids,
                    normalizations=normalizations,
                    target=(
                        f"$.commands[{command_index}].guard.require_nonempty[{field_index}]"
                    ),
                )
                for field_index, field_ref in enumerate(guard["require_nonempty"])
            ]

    for state_index, state in enumerate(states):
        state["id"] = state_ids[str(state["id"]).strip()]
        state["view_ref"] = _mapped_candidate_ref(
            state["view_ref"],
            namespace="view",
            identifiers=view_ids,
            normalizations=normalizations,
            target=f"$.representative_states[{state_index}].view_ref",
        )
        for filter_index, predicate in enumerate(state["filters"]):
            predicate["field_ref"] = _mapped_candidate_ref(
                predicate["field_ref"],
                namespace="field",
                identifiers=field_ids,
                normalizations=normalizations,
                target=(
                    f"$.representative_states[{state_index}].filters[{filter_index}].field_ref"
                ),
            )
            operand = predicate["operand"]
            if operand["kind"] == "field" and operand.get("field_ref") is not None:
                operand["field_ref"] = _mapped_candidate_ref(
                    operand["field_ref"],
                    namespace="field",
                    identifiers=field_ids,
                    normalizations=normalizations,
                    target=(
                        f"$.representative_states[{state_index}].filters[{filter_index}].operand.field_ref"
                    ),
                )

    _normalize_candidate_state_predicate_values(
        fields=fields,
        states=states,
        path="$.representative_states",
        normalizations=normalizations,
    )

    if identity_index is not None:
        _normalize_relationship_identity_literals(
            resource=resource, field_ref="id", target_ids=record_ids,
            commands=commands, states=states, normalizations=normalizations,
        )

    semantic_namespaces = {
        "resource": resource_ids,
        "field": field_ids,
        "view": view_ids,
        "query": query_ids,
        "command": command_ids,
        "state": state_ids,
    }
    for binding_index, binding in enumerate(candidate["requirement_bindings"]):
        normalized_refs: list[str] = []
        for ref_index, raw_ref in enumerate(binding["semantic_refs"]):
            semantic_kind = str(raw_ref["kind"])
            raw_identifier = str(raw_ref["id"] or "").strip()
            identifiers = semantic_namespaces[semantic_kind]
            identifier_candidates = (raw_identifier, f"{semantic_kind}:{raw_identifier}")
            canonical_identifier = next(
                (
                    identifiers[item]
                    for item in identifier_candidates
                    if item in identifiers
                ),
                _canonical_candidate_identifier(
                    raw_identifier,
                    namespace=semantic_kind,
                ),
            )
            canonical_ref = f"{semantic_kind}:{canonical_identifier}"
            source_ref = f"{semantic_kind}:{raw_identifier}"
            if canonical_ref != source_ref:
                normalizations.append(
                    {
                        "kind": "candidate_semantic_reference",
                        "namespace": semantic_kind,
                        "from": source_ref,
                        "to": canonical_ref,
                        "target": (
                            f"$.requirement_bindings[{binding_index}].semantic_refs[{ref_index}]"
                        ),
                    }
                )
            normalized_refs.append(canonical_ref)
        binding["semantic_refs"] = normalized_refs

    merged_bindings: list[dict[str, Any]] = []
    bindings_by_requirement: dict[str, dict[str, Any]] = {}
    for binding_index, binding in enumerate(candidate["requirement_bindings"]):
        requirement_ref = str(binding["requirement_ref"])
        existing = bindings_by_requirement.get(requirement_ref)
        if existing is None:
            existing = copy.deepcopy(dict(binding))
            bindings_by_requirement[requirement_ref] = existing
            merged_bindings.append(existing)
            continue
        existing_refs = set(existing["semantic_refs"])
        for semantic_ref in binding["semantic_refs"]:
            if semantic_ref not in existing_refs:
                existing["semantic_refs"].append(semantic_ref)
                existing_refs.add(semantic_ref)
        normalizations.append(
            {
                "kind": "duplicate_requirement_binding",
                "from": f"$.requirement_bindings[{binding_index}]",
                "to": requirement_ref,
                "target": "$.requirement_bindings",
            }
        )
    candidate["requirement_bindings"] = merged_bindings

    _materialize_candidate_localization_keys(candidate)
    return candidate, normalizations


def _lower_semantic_prototype_candidate(
    value: Mapping[str, Any],
    *,
    brief: Mapping[str, Any],
) -> dict[str, Any]:
    candidate = copy.deepcopy(dict(value))
    candidate["schema"] = SEMANTIC_PROTOTYPE_SCHEMA
    candidate["brief_ref"] = str(brief.get("brief_id") or "")
    candidate["brief_digest"] = str(brief.get("digest") or "")
    if not candidate["brief_ref"] or not candidate["brief_digest"]:
        _fail("candidate lowering requires an authoritative Prototype Brief")
    candidate["layout"] = {"pattern": candidate["layout"]}
    resource = dict(candidate["resource"])
    if resource.get("read_only_when") is None:
        resource.pop("read_only_when", None)
    resource["identity_field_refs"] = ["id"]
    resource["fields"] = []
    for raw_field in candidate["resource"]["fields"]:
        field = dict(raw_field)
        if field["value_type"] == "markdown":
            field["value_type"] = "long_text"
            field["display_format"] = "markdown"
        if field["value_type"] == "attachments":
            field["value_type"] = "attachment"
            field["multiple"] = True
        if not field.get("options"):
            field.pop("options", None)
        if field.get("visible_when") is None:
            field.pop("visible_when", None)
        for guidance_key in ("help_text", "placeholder"):
            if field.get(guidance_key) is None:
                field.pop(guidance_key, None)
        resource["fields"].append(field)
    field_ids = [str(field["id"]) for field in resource["fields"]]
    resource["records"] = []
    for index, record in enumerate(candidate["resource"]["records"]):
        values = list(record["values"])
        if len(values) != len(field_ids):
            _fail(
                f"resource record {index} has {len(values)} values for "
                f"{len(field_ids)} fields"
            )
        record_id = str(record["id"])
        lowered_record = dict(zip(field_ids, copy.deepcopy(values), strict=True))
        declared_id = lowered_record.get("id")
        if declared_id is not None and str(declared_id) != record_id:
            _fail(
                f"resource record {index} id value {declared_id!r} does not "
                f"match fixture id {record_id!r}"
            )
        lowered_record["id"] = record_id
        resource["records"].append(lowered_record)
    candidate["resource"] = resource

    views: list[dict[str, Any]] = []
    for raw_view in candidate["views"]:
        view = dict(raw_view)
        role = str(view["role"])
        presentation = view.get("presentation")
        if role == "collection" and presentation not in {"list", "table", "cards"}:
            _fail(f"collection view {view['id']!r} requires a presentation")
        if role != "collection" and presentation is not None:
            _fail(f"{role} view {view['id']!r} presentation must be null")
        if view.get("presentation") is None:
            view.pop("presentation", None)
        if view.get("filter") is None:
            view.pop("filter", None)
        controls: list[dict[str, Any]] = []
        for raw_control in view.get("query_controls") or []:
            control = dict(raw_control)
            if control.get("field_ref") is None:
                control.pop("field_ref", None)
            controls.append(control)
        if controls:
            view["query_controls"] = controls
        else:
            view.pop("query_controls", None)
        if view.get("empty_state") is None:
            view.pop("empty_state", None)
        elif view["empty_state"].get("detail") is None:
            view["empty_state"].pop("detail", None)
        views.append(view)
    candidate["views"] = views

    commands: list[dict[str, Any]] = []
    for raw_command in candidate["commands"]:
        command = dict(raw_command)
        if command.get("confirmation") is None:
            command.pop("confirmation", None)
        fixed_values = _field_entries(
            command.get("fixed_values") or [],
            owner=f"command {command['id']!r} fixed_values",
        )
        if fixed_values:
            command["fixed_values"] = fixed_values
        else:
            command.pop("fixed_values", None)
        if command.get("guard") is None or not command["guard"].get(
            "require_nonempty"
        ):
            command.pop("guard", None)
        commands.append(command)
    candidate["commands"] = commands

    for state in candidate["representative_states"]:
        normalized_filters: list[dict[str, Any]] = []
        for raw_predicate in state["filters"]:
            predicate = dict(raw_predicate)
            operand = dict(predicate.pop("operand"))
            if operand["kind"] == "field":
                compare_field_ref = operand.get("field_ref")
                if compare_field_ref is None:
                    _fail(
                        f"representative state {state['id']!r} field operand "
                        "requires field_ref"
                    )
                predicate["compare_field_ref"] = compare_field_ref
            else:
                if operand.get("field_ref") is not None:
                    _fail(
                        f"representative state {state['id']!r} value operand "
                        "requires field_ref=null"
                    )
                predicate["value"] = copy.deepcopy(operand.get("value"))
            normalized_filters.append(predicate)
        state["filters"] = normalized_filters
        if state.get("max_items") is None:
            state.pop("max_items", None)
    return candidate


def _normalize_semantic_prototype_candidate_v1(
    value: Mapping[str, Any], *, brief: Mapping[str, Any]
) -> dict[str, Any]:
    """Lower a strict provider candidate into the canonical semantic ABI."""

    candidate, _ = _canonicalize_semantic_prototype_candidate(value)
    return _validate_semantic_prototype_v1(
        _lower_semantic_prototype_candidate(candidate, brief=brief), brief=brief
    )


_LEGACY_REGION_ROLES = frozenset({"primary", "supporting", "actions"})


def _legacy_layout_pattern(layout: Any) -> str:
    pattern = str(layout.get("pattern") if isinstance(layout, Mapping) else layout)
    return "split" if pattern == "workbench" else pattern


def _provider_legacy_view(view: Mapping[str, Any]) -> dict[str, Any]:
    result = legacy_view(view)
    result.pop("fulfills", None)
    for control in result.get("query_controls") or []:
        control.pop("fulfills", None)
    if str(result.get("region_role") or "") not in _LEGACY_REGION_ROLES:
        result["region_role"] = "primary"
    return result


def _runtime_layout_v2(
    document: Mapping[str, Any], *, region_roles: set[str]
) -> dict[str, Any]:
    semantic_layout = document["layout"]
    semantic_pattern = str(semantic_layout["pattern"])
    runtime_pattern = {
        "flow": "document",
        "split": "workbench",
        "grid": "dashboard",
        "focus_detail": "collection-detail",
        "workbench": "workbench",
    }[semantic_pattern]
    views = [view for view in document.get("views") or [] if isinstance(view, Mapping)]
    multiple_selection = any((view.get("selection") or {}).get("mode") == "multiple" for view in views)
    primary_is_collection = any(
        str(view.get("region_role") or "") == "primary"
        and str(view.get("role") or "") == "collection"
        for view in views
    )
    has_open_detail = any(
        str(view.get("role") or "") == "collection"
        and str((view.get("selection") or {}).get("row_activation") or "")
        == "open_details"
        for view in views
    ) and any(
        str(view.get("role") or "") == "details"
        and bool(view.get("activation_source_view_ref"))
        for view in views
    )
    explicit_regions = semantic_layout.get("regions") or []
    has_primary = "primary" in region_roles
    if explicit_regions:
        runtime_regions = []
        for region in explicit_regions:
            size = {
                runtime_key: region[source_key]
                for source_key, runtime_key in (
                    ("min_px", "minPx"),
                    ("preferred_px", "preferredPx"),
                    ("max_px", "maxPx"),
                    ("grow", "grow"),
                )
                if region.get(source_key) is not None
            }
            runtime_regions.append(
                {
                    "id": str(region["id"]),
                    "role": str(region["role"]),
                    "priority": int(region["priority"]),
                    "scroll": str(region["scroll"]),
                    "presentation": {
                        "wide": str(region["wide"]),
                        "compact": str(region["compact"]),
                    },
                    **({"placement": copy.deepcopy(region["placement"])} if region.get("placement") else {}),
                    **({"size": size} if size else {}),
                }
            )
        primary_is_collection = any(
            region["role"] == "collection"
            and any(str(view.get("region_role") or "") == region["id"] for view in views)
            for region in runtime_regions
        )
        has_open_detail = any(
            str(view.get("role") or "") == "collection"
            and str((view.get("selection") or {}).get("row_activation") or "") == "open_details"
            for view in views
        ) and any(
            str(view.get("role") or "") == "details"
            and bool(view.get("activation_source_view_ref"))
            for view in views
        )
        has_context = any(region["role"] in {"detail", "inspector", "utility"} for region in runtime_regions)
        # A semantic focus/detail preference need not declare the runtime
        # collection/detail recipe. Preserve authored region roles and choose
        # a compatible recipe instead of manufacturing or renaming panes.
        explicit_roles = {region["role"] for region in runtime_regions}
        if runtime_pattern == "collection-detail" and not {"collection", "detail"}.issubset(explicit_roles):
            runtime_pattern = (
                "workbench" if len(runtime_regions) > 1
                else "collection" if "collection" in explicit_roles
                else "document"
            )
        return {
            "version": 2,
            "pattern": runtime_pattern,
            "density": str(semantic_layout.get("density") or "comfortable"),
            "contentWidth": {
                "wide": "bounded",
            }.get(str(semantic_layout.get("content_width") or "fluid"), str(semantic_layout.get("content_width") or "fluid")),
            "scroll": str(semantic_layout.get("scroll") or "page"),
            "regions": runtime_regions,
            "interaction": {
                "selection": "multiple" if multiple_selection else "single" if primary_is_collection else "none",
                "rowActivation": "open-detail" if has_open_detail else "select" if primary_is_collection else "none",
                "detail": "inline" if has_context else "modal",
                "filters": "disclosure",
                "actions": "adaptive",
            },
        }
    if runtime_pattern == "workbench" and primary_is_collection and "supporting" in region_roles:
        runtime_pattern = "collection-detail"
    elif not has_primary:
        runtime_pattern = "workbench" if len(region_roles) > 1 else "document"
    elif runtime_pattern == "collection-detail" and "supporting" not in region_roles:
        runtime_pattern = "collection" if primary_is_collection else "document"
    primary_role = "collection" if runtime_pattern in {"collection", "collection-detail"} else "main"
    role_map = {
        "primary": primary_role,
        "supporting": "detail",
        "actions": "commands",
    }
    regions = [
        {
            "id": region_role,
            "role": role_map[region_role],
            "priority": {"primary": 100, "supporting": 70, "actions": 90}[region_role],
            "scroll": "region" if region_role == "supporting" else "page",
            "presentation": {
                "wide": "pane",
                "compact": "sheet" if region_role == "supporting" else "pane" if region_role == "actions" else "stack",
            },
            **(
                {"size": {"minPx": 220, "preferredPx": 360, "maxPx": 600}}
                if region_role == "supporting"
                else {}
            ),
        }
        for region_role in ("primary", "supporting", "actions")
        if region_role in region_roles
    ]
    if regions and not has_primary:
        regions[0]["role"] = "main"
        regions[0]["priority"] = 100
        regions[0]["scroll"] = "page"
        regions[0]["presentation"] = {"wide": "pane", "compact": "stack"}
    has_supporting = "supporting" in region_roles
    return {
        "version": 2,
        "pattern": runtime_pattern,
        "density": "comfortable",
        "contentWidth": "fluid",
        "scroll": "regions" if has_supporting else "page",
        "regions": regions,
        "interaction": {
            "selection": "multiple" if multiple_selection else "single" if primary_is_collection else "none",
            "rowActivation": "open-detail" if has_open_detail else "select" if primary_is_collection else "none",
            "detail": "inline" if has_supporting else "modal",
            "filters": "disclosure",
            "actions": "adaptive",
        },
    }


def _compile_semantic_prototype_candidate_v1(
    value: Mapping[str, Any],
    *,
    brief: Mapping[str, Any],
    project_ref: str | None = None,
    runtime_scope_ref: str | None = None,
) -> dict[str, Any]:
    """Validate, lower, and compile one strict provider candidate."""

    candidate, normalizations = _canonicalize_semantic_prototype_candidate(value)
    requirement_findings = _requirement_contract_findings(candidate, brief=brief)
    try:
        semantic_document = _lower_semantic_prototype_candidate(candidate, brief=brief)
        normalizations.append(
            {
                "kind": "authoritative_brief_provenance",
                "from": "Prototype Brief",
                "to": str(semantic_document["brief_ref"]),
                "target": "$.brief_ref|$.brief_digest",
            }
        )
        result = _compile_semantic_prototype_v1(
            semantic_document,
            brief=brief,
            project_ref=project_ref,
            runtime_scope_ref=runtime_scope_ref,
        )
    except BuilderWorkflowError as exc:
        prefix = "invalid semantic Prototype: "
        detail = str(exc)
        if detail.startswith(prefix):
            detail = detail[len(prefix) :]
        matching_finding = next(
            (
                item
                for item in requirement_findings
                if str(item.get("detail") or "") == detail
            ),
            None,
        )
        findings = [
            copy.deepcopy(matching_finding)
            if matching_finding is not None
            else {
                "code": "semantic.compiler_contract_invalid" if detail.startswith("compiled WebUI") else "semantic.validation_failed",
                "path": "$",
                "detail": detail,
            }
        ]
        findings.extend(
            item
            for item in requirement_findings
            if str(item.get("detail") or "") != detail
        )
        raise SemanticPrototypeValidationError(findings) from exc
    if requirement_findings:
        raise SemanticPrototypeValidationError(requirement_findings)
    result["semantic_document"] = semantic_document
    result["normalizations"] = normalizations
    return result


def _localized(
    value: Mapping[str, Any], dictionaries: dict[str, dict[str, str]]
) -> tuple[str, dict[str, str]]:
    key = str(value["key"])
    locales = tuple(locale for locale in dictionaries if locale in value)
    if not locales:
        _fail(f"text {key!r} has no requested locale")
    for locale in locales:
        dictionaries[locale][key] = str(value[locale])
    fallback = str(value[locales[0]])
    return fallback, {"key": key, "fallback": fallback}


def _brief_primary_locale(brief: Mapping[str, Any] | None) -> str | None:
    constraints = (
        brief.get("constraints")
        if isinstance(brief, Mapping)
        and isinstance(brief.get("constraints"), Mapping)
        else {}
    )
    return locale_code(constraints.get("locale"))


def _text_locales(
    value: Mapping[str, Any], *, primary_locale: str | None = None
) -> tuple[str, ...]:
    supported = [locale for locale in INTERFACE_LOCALES if locale in value]
    primary = str(primary_locale or "").strip().lower()
    if primary in supported:
        supported.remove(primary)
        supported.insert(0, primary)
    return tuple(supported)


def _choice_display(field: Mapping[str, Any], dictionaries: dict[str, dict[str, str]]) -> dict[str, Any]:
    if field["value_type"] not in {"choice", "multi_choice"}:
        return {}
    prefix = f"value.{field['id']}."
    labels: dict[str, str] = {}
    for option in field.get("options") or []:
        fallback_locale = next((locale for locale in dictionaries if locale in option["label"]), None)
        if fallback_locale:
            labels[str(option["value"])] = str(option["label"][fallback_locale])
        for locale in dictionaries:
            if locale in option["label"]:
                dictionaries[locale][prefix + str(option["value"])] = str(option["label"][locale])
    return {"valueI18nPrefix": prefix, "valueLabels": labels}


def _nonempty_expression(ref: str, fields: Mapping[str, Any]) -> str:
    if fields.get(ref, {}).get("value_type") in {"number", "boolean"}:
        return f"$state.{ref} != null"
    return f"$state.{ref} != null && $state.{ref}.length > 0"


def _condition_expression(condition: Mapping[str, Any], fields: Mapping[str, Any]) -> str:
    ref = str(condition["field_ref"])
    operator = str(condition["operator"])
    value = condition.get("value")
    if operator == "nonempty":
        return f"({_nonempty_expression(ref, fields)})"
    if operator == "empty":
        return f"!({_nonempty_expression(ref, fields)})"
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    token = "===" if operator == "equals" else "!=="
    return f"$state.{ref} {token} {encoded}"


def _guard_expression(guard: Mapping[str, Any], fields: Mapping[str, Any]) -> str:
    when = dict(guard["when"])
    requirement = " && ".join(
        _nonempty_expression(field_ref, fields)
        for field_ref in guard["require_nonempty"]
    )
    condition = _condition_expression(when, fields)
    if when["operator"] == "equals":
        inverse = _condition_expression({**when, "operator": "not_equals"}, fields)
    elif when["operator"] == "not_equals":
        inverse = _condition_expression({**when, "operator": "equals"}, fields)
    elif when["operator"] == "nonempty":
        inverse = _condition_expression({**when, "operator": "empty"}, fields)
    else:
        inverse = _condition_expression({**when, "operator": "nonempty"}, fields)
    return f"{inverse} || ({condition} && {requirement})"


def _prototype_command_policies(commands: Sequence[Mapping[str, Any]], resource: Mapping[str, Any], *, required=False) -> dict[str, Any]:
    if not required and not any(command.get("guard") for command in commands):
        return {}
    required = {field["id"] for field in resource["fields"] if field["required"]}
    return {str(command["id"]): {**{key: copy.deepcopy(command[key]) for key in
            ("kind", "input_field_refs", "fixed_values", "guard") if key in command},
            'fixed_values': copy.deepcopy(command.get('fixed_values') or {}),
            'guard_draft_field_refs': sorted({ref for peer in commands if peer['view_ref'] == command['view_ref']
                for ref in peer['input_field_refs'] if ref not in peer.get('fixed_values', {})
                and any(field['id'] == ref and field['editable'] for field in resource['fields'])}),
            "required_field_refs": sorted(required & set(command["input_field_refs"]))}
            for command in commands}


def _prototype_record_schema(resource: Mapping[str, Any]) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "id": {"type": "string", "minLength": 1},
        "revision": {"type": "integer", "minimum": 1},
    }
    for field in resource["fields"]:
        kind = field["value_type"]
        if kind == "audio_timeline":
            properties[field["id"]] = audio_timeline_field_schema()
            continue
        scalar = "number" if kind == "number" else "boolean" if kind == "boolean" else "string"
        descriptor: dict[str, Any] = {"type": [scalar, "null"]}
        if kind == "multi_choice" or (kind == "attachment" and field.get("multiple")):
            descriptor = {"type": ["array", "null"], "items": {"type": "string"}}
        if kind == "attachment":
            (descriptor["items"] if field.get("multiple") else descriptor)["format"] = "adaos-attachment"
        if kind in {"choice", "multi_choice"} and field.get("options"):
            choices = [option["value"] for option in field["options"]]
            if kind == "multi_choice":
                descriptor["items"] = {"enum": choices}
                descriptor["uniqueItems"] = True
            else:
                descriptor = {"enum": [*choices, None]}
        properties[field["id"]] = descriptor
    # Required input is a form constraint; persistence also admits incomplete drafts.
    return {"type": "object", "properties": properties, "required": ["id", "revision"],
            "additionalProperties": False}


def _compile_semantic_prototype_v1(
    value: Mapping[str, Any],
    *,
    brief: Mapping[str, Any] | None = None,
    project_ref: str | None = None,
    runtime_scope_ref: str | None = None,
    require_primary: bool = True,
    record_state_ids: frozenset[str] = frozenset(),
    primary_locale: str | None = None,
) -> dict[str, Any]:
    """Compile a validated semantic document into canonical Prototype artifacts."""
    field_types = load_component_contract()["field_types"]

    document = _validate_semantic_prototype_v1(
        value, brief=brief, require_primary=require_primary, record_state_ids=record_state_ids
    )
    resolved_primary_locale = primary_locale or _brief_primary_locale(brief)
    dictionaries: dict[str, dict[str, str]] = {
        locale: {}
        for locale in _text_locales(
            document["title"], primary_locale=resolved_primary_locale
        )
    }
    resource = dict(document["resource"])
    fields = {str(item["id"]): dict(item) for item in resource["fields"]}
    views = {str(item["id"]): item for item in document["views"]}
    commands = {str(item["id"]): dict(item) for item in document["commands"]}
    region_roles = {str(view["region_role"]) for view in document["views"]}
    resource_type = _runtime_resource_type(str(resource["id"]), project_ref, runtime_scope_ref)
    selection_namespace = _runtime_state_identifier(
        resource["id"], fallback="resource"
    )
    selection_ref = f"selected_{selection_namespace}_id"
    initial_state: dict[str, Any] = {selection_ref: ""}
    widgets: list[dict[str, Any]] = []
    source_map: dict[str, list[str]] = {
        f"resource:{resource['id']}": [
            "ui.application.desktop.pageSchema.widgets[*].dataSource.resourceType"
        ]
    }
    prototype_records = []
    for record in resource["records"]:
        runtime_record = copy.deepcopy(dict(record))
        runtime_record["id"] = "::".join(
            str(record[field_id]).strip()
            for field_id in resource["identity_field_refs"]
        )
        prototype_records.append(runtime_record)

    title, title_i18n = _localized(document["title"], dictionaries)
    item_label, _item_label_i18n = _localized(resource["item_label"], dictionaries)
    del item_label

    for view in document["views"]:
        view_id = str(view["id"])
        role = str(view["role"])
        view_title, view_title_i18n = _localized(view["title"], dictionaries)
        widget: dict[str, Any] = {
            "id": view_id,
            "area": str(view["region_role"]),
            "title": view_title,
            "title_i18n": view_title_i18n,
            "dataSource": {
                "kind": "resourceQuery",
                "resourceType": resource_type,
                "query": {},
            },
        }
        for control in view.get("query_controls") or []:
            query_id = str(control["id"])
            state_ref = "query_" + re.sub(r"[^A-Za-z0-9_]+", "_", query_id)
            initial_state.setdefault(state_ref, "")
            query_label, query_label_i18n = _localized(
                control["label"], dictionaries
            )
            query_widget: dict[str, Any] = {
                "id": f"query-{query_id}",
                "area": str(view["region_role"]),
                "title": query_label,
                "title_i18n": query_label_i18n,
                "actions": [
                    {
                        "id": f"set-{query_id}",
                        "on": "change",
                        "type": "updateState",
                        "params": {state_ref: "$event.value"},
                    }
                ],
            }
            if control["kind"] == "search":
                query_widget.update(
                    {
                        "type": "input.text",
                        "inputs": {
                            "label": query_label,
                            "label_i18n": query_label_i18n,
                            "inputType": "search",
                            "initialValue": "",
                            "clearable": True,
                        },
                    }
                )
                widget["dataSource"]["query"]["search"] = f"$state.{state_ref}"
                if control.get("field_ref"):
                    widget["dataSource"]["query"]["search_fields"] = [control["field_ref"]]
            elif fields[str(control["field_ref"])]["value_type"] in {
                "boolean",
                "choice",
            }:
                field = fields[str(control["field_ref"])]
                all_label, all_label_i18n = _localized(
                    {
                        "key": f"{control['label']['key']}.all",
                        "en": "All",
                        "ru": "Все",
                    },
                    dictionaries,
                )
                options = [
                    {
                        "value": "",
                        "label": all_label,
                        "label_i18n": all_label_i18n,
                    }
                ]
                field_options = list(field.get("options") or [])
                if field["value_type"] == "boolean":
                    field_options = [
                        {
                            "value": True,
                            "label": {
                                "key": f"{control['label']['key']}.yes",
                                "en": "Yes",
                                "ru": "Да",
                            },
                        },
                        {
                            "value": False,
                            "label": {
                                "key": f"{control['label']['key']}.no",
                                "en": "No",
                                "ru": "Нет",
                            },
                        },
                    ]
                for option in field_options:
                    option_label, option_label_i18n = _localized(
                        option["label"], dictionaries
                    )
                    options.append(
                        {
                            "value": option["value"],
                            "label": option_label,
                            "label_i18n": option_label_i18n,
                        }
                    )
                query_widget.update(
                    {
                        "type": "input.selector",
                        "inputs": {
                            "label": query_label,
                            "label_i18n": query_label_i18n,
                            "defaultValue": f"$state.{state_ref}",
                            "options": options,
                            "optionValuePath": "value",
                            "optionLabelPath": "label",
                            "searchable": len(options) > 8,
                        },
                    }
                )
                widget["dataSource"]["query"].setdefault("filters", {})[
                    str(control["field_ref"])
                ] = f"$state.{state_ref}"
            else:
                input_type = (
                    fields[str(control["field_ref"])]["value_type"]
                    if fields[str(control["field_ref"])]["value_type"] in {"date", "number"}
                    else "text"
                )
                query_widget.update(
                    {
                        "type": "input.text",
                        "inputs": {
                            "label": query_label,
                            "label_i18n": query_label_i18n,
                            "inputType": input_type,
                            "initialValue": "",
                            "clearable": True,
                        },
                    }
                )
                widget["dataSource"]["query"].setdefault("filters", {})[
                    str(control["field_ref"])
                ] = f"$state.{state_ref}"
            widgets.append(query_widget)
            source_map[f"query:{query_id}"] = [
                f"ui.application.desktop.pageSchema.widgets.@query-{query_id}"
            ]
        filter_value = view.get("filter")
        if isinstance(filter_value, Mapping):
            state_ref = str(filter_value["state_ref"])
            initial_state.setdefault(state_ref, "")
            widget["dataSource"]["query"].setdefault("filters", {})[
                str(filter_value["field_ref"])
            ] = f"$state.{state_ref}"
        if role == "collection":
            presentation = str(view.get("presentation") or "list")
            if presentation == "table":
                widget["type"] = "ui.table"
                widget["inputs"] = {"columns": []}
                for column_index, field_id in enumerate(view["field_refs"]):
                    label, label_i18n = _localized(
                        fields[field_id]["label"], dictionaries
                    )
                    widget["inputs"]["columns"].append(
                        {
                            "key": field_id,
                            "label": label,
                            "label_i18n": label_i18n,
                            **_choice_display(fields[field_id], dictionaries),
                            **({"kind": fields[field_id]["value_type"]} if fields[field_id]["value_type"] in {"date", "number", "boolean"} else {}),
                        }
                    )
                    source_map.setdefault(f"field:{field_id}", []).append(
                        f"ui.application.desktop.pageSchema.widgets.@{view_id}.inputs.columns.{column_index}"
                    )
            else:
                widget["type"] = "ui.list"
                title_key = next(
                    (
                        field_id
                        for field_id in view["field_refs"]
                        if fields[field_id]["value_type"]
                        in {"short_text", "long_text"}
                    ),
                    "id",
                )
                widget["inputs"] = {
                    "variant": presentation,
                    "itemIdKey": "id",
                    "titleKey": title_key,
                    "meta": [],
                }
                if title_key != "id":
                    source_map.setdefault(f"field:{title_key}", []).append(
                        f"ui.application.desktop.pageSchema.widgets.@{view_id}.inputs.titleKey"
                    )
                for field_id in view["field_refs"]:
                    if field_id == title_key:
                        continue
                    label, label_i18n = _localized(
                        fields[field_id]["label"], dictionaries
                    )
                    value_type = str(fields[field_id]["value_type"])
                    meta = {
                        "key": field_id,
                        "label": label,
                        "label_i18n": label_i18n,
                        "kind": (
                            "badge"
                            if value_type == "choice"
                            else "boolean"
                            if value_type == "boolean"
                            else "text"
                        ),
                    }
                    meta_index = len(widget["inputs"]["meta"])
                    meta.update(_choice_display(fields[field_id], dictionaries))
                    widget["inputs"]["meta"].append(meta)
                    source_map.setdefault(f"field:{field_id}", []).append(
                        f"ui.application.desktop.pageSchema.widgets.@{view_id}.inputs.meta.{meta_index}"
                    )
            widget["actions"] = [
                {
                    "id": f"select-{view_id}",
                    "on": "select",
                    "type": "updateState",
                    "params": {selection_ref: "$event.id"},
                }
            ]
            empty_state = view.get("empty_state")
            if isinstance(empty_state, Mapping):
                empty_title, empty_title_i18n = _localized(
                    empty_state["title"], dictionaries
                )
                rendered_empty: dict[str, Any] = {
                    "title": empty_title,
                    "title_i18n": empty_title_i18n,
                }
                if isinstance(empty_state.get("detail"), Mapping):
                    detail, detail_i18n = _localized(
                        empty_state["detail"], dictionaries
                    )
                    rendered_empty.update(
                        {"subtitle": detail, "subtitle_i18n": detail_i18n}
                    )
                if presentation == "table":
                    widget["inputs"]["emptyText"] = rendered_empty["title"]
                    widget["inputs"]["emptyText_i18n"] = rendered_empty[
                        "title_i18n"
                    ]
                else:
                    widget["inputs"]["emptyState"] = rendered_empty
        elif role == "details":
            widget["type"] = "item.details"
            widget["selectedStateKey"] = selection_ref
            widget["inputs"] = {"fields": []}
            widget["dataSource"]["query"]["filters"] = {"id": f"$state.{selection_ref}"}
            for field_id in view["field_refs"]:
                label, label_i18n = _localized(fields[field_id]["label"], dictionaries)
                widget["inputs"]["fields"].append(
                    {"id": field_id, "label": label, "label_i18n": label_i18n, **({"kind": "attachment"} if fields[field_id]["value_type"] == "attachment" else {"kind": "markdown"} if fields[field_id].get("display_format") == "markdown" else {}), **_choice_display(fields[field_id], dictionaries)}
                )
                source_map.setdefault(f"field:{field_id}", []).append(
                    f"ui.application.desktop.pageSchema.widgets.@{view_id}.inputs.fields.@{field_id}"
                )
        else:
            widget["type"] = "ui.form"
            widget["inputs"] = {"layout": "responsiveGrid", "fields": [], "buttons": [], "selectedStateKey": selection_ref}
            if resource.get("read_only_when"):
                widget["inputs"]["readOnlyIf"] = _condition_expression(resource["read_only_when"], fields)
            widget["dataSource"]["query"]["filters"] = {"id": f"$state.{selection_ref}"}
            owned_commands = [command for command in commands.values() if command["view_ref"] == view_id]
            editable_inputs = {ref for command in owned_commands for ref in command["input_field_refs"]
                               if ref not in command.get("fixed_values", {})}
            for field_id in view["field_refs"]:
                field = fields[field_id]
                read_only = not field["editable"] or field_id not in editable_inputs
                label, label_i18n = _localized(field["label"], dictionaries)
                rendered_field: dict[str, Any] = {
                    "id": field_id,
                    "title": label,
                    "title_i18n": label_i18n,
                    "type": field_types[str(field["value_type"])],
                    "required": bool(field["required"]) and not read_only,
                }
                for semantic_key, runtime_key in (
                    ("help_text", "helpText"),
                    ("placeholder", "placeholder"),
                ):
                    if isinstance(field.get(semantic_key), Mapping):
                        guidance, guidance_i18n = _localized(
                            field[semantic_key], dictionaries
                        )
                        rendered_field[runtime_key] = guidance
                        rendered_field[f"{runtime_key}_i18n"] = guidance_i18n
                if read_only:
                    rendered_field["readOnly"] = True
                    fixed = [command.get("fixed_values", {}).get(field_id) for command in owned_commands]
                    if fixed and fixed[0] is not None and all(value == fixed[0] for value in fixed):
                        rendered_field["defaultValue"] = copy.deepcopy(fixed[0])
                if field.get("multiple"):
                    rendered_field["multiple"] = True
                    if field.get("max_items") is not None:
                        rendered_field["maxFiles"] = int(field["max_items"])
                if field["value_type"] == "attachment":
                    rendered_field["fileStorage"] = "prototype"
                if field.get("options"):
                    rendered_field["options"] = []
                    for option in field["options"]:
                        option_label, option_i18n = _localized(
                            option["label"], dictionaries
                        )
                        rendered_field["options"].append(
                            {
                                "value": option["value"],
                                "label": option_label,
                                "label_i18n": option_i18n,
                            }
                        )
                if isinstance(field.get("visible_when"), Mapping):
                    rendered_field["visibleIf"] = _condition_expression(
                        field["visible_when"], fields
                    )
                widget["inputs"]["fields"].append(rendered_field)
                source_map.setdefault(f"field:{field_id}", []).append(
                    f"ui.application.desktop.pageSchema.widgets.@{view_id}.inputs.fields.@{field_id}"
                )

            actions: list[dict[str, Any]] = []
            for command_id, command in commands.items():
                if command["view_ref"] != view_id:
                    continue
                label, label_i18n = _localized(command["label"], dictionaries)
                button: dict[str, Any] = {
                    "id": command_id,
                    "label": label,
                    "label_i18n": label_i18n,
                    "kind": "primary"
                    if command["kind"] == "transition"
                    else "secondary",
                }
                action: dict[str, Any] = {
                    "id": command_id,
                    "on": "submit",
                    "type": "resourceOperation",
                    "target": resource_type,
                    "params": {
                        "operation_id": "update"
                        if command["kind"] == "transition"
                        else command["kind"],
                        "context": {"prototype_command_id": command_id,
                            **({'guard_draft': '$event.values'} if command.get('guard') else {})},
                        "payload": {
                            field_id: f"$event.values.{field_id}"
                            for field_id in command["input_field_refs"]
                        },
                    },
                }
                confirmation = command.get("confirmation")
                if not isinstance(confirmation, Mapping) and command["kind"] in {
                    "transition",
                    "delete",
                }:
                    confirmation = {
                        "key": f"{command['label']['key']}.confirmation",
                        **({"en": f"Confirm {command['label']['en']}?"} if "en" in command["label"] else {}),
                        **({"ru": f"Подтвердить «{command['label']['ru']}»?"} if "ru" in command["label"] else {}),
                    }
                if isinstance(confirmation, Mapping):
                    confirmation_message, confirmation_message_i18n = _localized(
                        confirmation, dictionaries
                    )
                    action["confirmation"] = {
                        "message": confirmation_message,
                        "message_i18n": confirmation_message_i18n,
                        "confirmLabel": label,
                        "confirmLabel_i18n": label_i18n,
                    }
                action["params"]["payload"].update(
                    copy.deepcopy(dict(command.get("fixed_values") or {}))
                )
                if command["kind"] != "create":
                    action["params"]["record_id"] = f"$state.{selection_ref}"
                    action["params"]["expected_revision"] = "$event.record.revision"
                if command["kind"] == "delete":
                    action["params"].pop("payload", None)
                if isinstance(command.get("guard"), Mapping):
                    expression = _guard_expression(command["guard"], fields)
                    button["enabledIf"] = expression
                    action["enabledIf"] = expression
                selection_condition = f"$state.{selection_ref} {'===' if command['kind'] == 'create' else '!=='} ''"
                for target in (button, action):
                    target["enabledIf"] = (
                        f"({selection_condition}) && ({target['enabledIf']})"
                        if target.get("enabledIf") else selection_condition
                    )
                widget["inputs"]["buttons"].append(button)
                actions.append(action)
            if actions:
                widget["actions"] = actions

        widgets.append(widget)
        source_map[f"view:{view_id}"] = [
            f"ui.application.desktop.pageSchema.widgets.@{view_id}"
        ]
        for command_id, command in commands.items():
            if command["view_ref"] != view_id:
                continue
            source_map[f"command:{command_id}"] = [
                f"ui.application.desktop.pageSchema.widgets.@{view_id}.actions.@{command_id}"
            ]

    representative_state_checks: list[dict[str, Any]] = []
    for state in document["representative_states"]:
        filters = [dict(item) for item in state.get("filters") or []]
        minimum = int(state["min_items"])
        maximum = (
            int(state["max_items"])
            if state.get("max_items") is not None
            else None
        )
        empty_fixture = not filters and minimum == 0 and maximum == 0
        matching_records = (
            []
            if empty_fixture
            else _matching_state_records(prototype_records, filters)
        )
        state_id = str(state["id"])
        view_ref = str(state["view_ref"])
        source_map[f"state:{state_id}"] = [
            (
                f"ui.application.desktop.pageSchema.widgets.@{view_ref}.inputs.{'emptyText' if views[view_ref].get('presentation') == 'table' else 'emptyState'}"
                if empty_fixture
                else f"ui.application.desktop.pageSchema.widgets.@{view_ref}"
            )
        ]
        representative_state_checks.append(
            {
                "state_id": state_id,
                "view_ref": view_ref,
                "filters": filters,
                "matching_record_ids": [record["id"] for record in matching_records],
                "matching_record_count": len(matching_records),
                "min_items": minimum,
                "max_items": maximum,
                "fixture_mode": "empty" if empty_fixture else "selected_record" if views[view_ref]["role"] != "collection" else "filtered_records",
                "ok": True,
            }
        )

    page_schema = {
        "id": str(document["document_id"]),
        "title": title,
        "title_i18n": title_i18n,
        "layout": _runtime_layout_v2(document, region_roles=region_roles),
        "widgets": widgets,
        "initialState": initial_state,
        "meta": {
            "builder": {
                "semantic_source": SEMANTIC_PROTOTYPE_SCHEMA,
                "semantic_digest": _digest(document),
                "brief_ref": document["brief_ref"],
                "capability_gaps": copy.deepcopy(document["capability_gaps"]),
                "prototype_record_schemas": {resource_type: _prototype_record_schema(resource)},
                "prototype_resource_policies": {resource_type: {
                    **({"read_only_when": resource["read_only_when"]} if resource.get("read_only_when") else {}),
                    **({"commands": _prototype_command_policies(document["commands"], resource)} if _prototype_command_policies(document["commands"], resource) else {}),
                }} if resource.get("read_only_when") or _prototype_command_policies(document["commands"], resource) else {},
            }
        },
    }
    webui = {
        "schema": "adaos.webui.v1",
        "generated_by": "builder.semantic_compiler.v1",
        "ui": {"application": {"desktop": {"pageSchema": page_schema}}},
    }
    try:
        _validator("webui.v1.schema.json").validate(webui)
    except ValidationError as exc:
        path = ".".join(str(item) for item in exc.absolute_path)
        suffix = f" at {path}" if path else ""
        _fail(f"compiled WebUI is invalid{suffix}: {exc.message}")
    validation = validate_webui_capabilities(webui)
    if not validation.get("ok"):
        _fail(
            "compiled WebUI failed capability validation: "
            + json.dumps(validation.get("findings") or [], ensure_ascii=False)
        )

    views_by_ref = {f"view:{view['id']}": view for view in document["views"]}
    queries_by_view = {
        str(view["id"]): [
            f"query:{control['id']}" for control in view.get("query_controls") or []
        ]
        for view in document["views"]
    }
    binding_expansions: dict[str, list[str]] = {}
    requirement_map: dict[str, list[str]] = {}
    for item in document["requirement_bindings"]:
        requirement_ref = str(item["requirement_ref"])
        explicit_refs = {str(ref) for ref in item["semantic_refs"]}
        expanded_refs = set(explicit_refs)
        for semantic_ref in explicit_refs:
            view = views_by_ref.get(semantic_ref)
            if view is None:
                continue
            expanded_refs.update(f"field:{field_id}" for field_id in view["field_refs"])
            expanded_refs.update(queries_by_view.get(str(view["id"]), []))
            expanded_refs.update(
                f"command:{command_id}"
                for command_id, command in commands.items()
                if command["view_ref"] == view["id"]
            )
        derived_refs = sorted(expanded_refs - explicit_refs)
        if derived_refs:
            binding_expansions[requirement_ref] = derived_refs
        requirement_map[requirement_ref] = sorted(
            {
                runtime_ref
                for semantic_ref in expanded_refs
                for runtime_ref in source_map.get(semantic_ref, [])
            }
        )
    unresolved_runtime = sorted(
        requirement_ref
        for requirement_ref, runtime_refs in requirement_map.items()
        if not runtime_refs
    )
    if unresolved_runtime:
        _fail(f"requirements compile to no runtime nodes: {unresolved_runtime}")

    return {
        "schema": SEMANTIC_COMPILE_RESULT_SCHEMA,
        "semantic_digest": _digest(document),
        "webui": webui,
        "locale_dictionaries": dictionaries,
        "prototype_records": prototype_records,
        "representative_state_checks": representative_state_checks,
        "source_map": source_map,
        "requirement_runtime_map": requirement_map,
        "binding_expansions": binding_expansions,
        "component_contract": project_component_contract()["provenance"],
        "capability_gaps": copy.deepcopy(document["capability_gaps"]),
        "validation": validation,
    }


def _unique_v2_ids(values: Sequence[Mapping[str, Any]], label: str) -> None:
    seen: set[str] = set()
    for item in values:
        identifier = str(item.get("id") or "")
        if identifier in seen:
            _fail(f"duplicate {label} id {identifier!r}")
        seen.add(identifier)


def _candidate_v2_field_namespaces(
    resources: Sequence[Mapping[str, Any]],
    *,
    retained_resources: Sequence[Mapping[str, Any]] = (),
) -> dict[str, dict[str, str]]:
    retained_owners = {field["id"]: resource["id"] for resource in retained_resources
                       for field in resource["fields"]}
    local_maps: dict[str, dict[str, str]] = {}
    counts: dict[str, int] = {}
    for resource in resources:
        _unique_v2_ids(resource["fields"], "resource-local field")
        mapping = _candidate_identifier_map(
            [field["id"] for field in resource["fields"]], namespace="field", normalizations=[],
            targets=[""] * len(resource["fields"]),
        )
        local_maps[resource["id"]] = mapping
        for value in mapping.values():
            counts[value] = counts.get(value, 0) + 1
    for owner, mapping in local_maps.items():
        canonical_owner = _canonical_candidate_identifier(owner, namespace="resource")
        for key, value in mapping.items():
            if counts[value] <= 1 or value == "id":
                continue
            if value == "revision":
                _fail(f"field {value!r} conflicts with record metadata; use an explicit business field name")
            # Adding a scoped field must preserve storage keys already owned by a retained resource.
            if retained_owners.get(value) != canonical_owner:
                mapping[key] = f"{canonical_owner}.{value}"
    _unique_v2_ids([{"id": value} for mapping in local_maps.values() for value in mapping.values() if value != "id"], "qualified field")
    return local_maps


def _candidate_field_reference_ids(owner: str, declarations: Mapping[str, str]) -> dict[str, str]:
    """Resolve local, canonical and owner-qualified spellings without renaming data."""
    result: dict[str, str] = {}
    canonical_owner = _canonical_candidate_identifier(owner, namespace="resource")
    for raw, canonical in declarations.items():
        local = _canonical_candidate_identifier(raw, namespace="field")
        for alias in {raw, canonical, f"{owner}.{raw}", f"{canonical_owner}.{local}"}:
            previous = result.get(alias)
            if previous is not None and previous != canonical:
                _fail(f"ambiguous field alias {alias!r} in resource {owner!r}: {previous!r}, {canonical!r}")
            result[alias] = canonical
    return result


def _normalize_relationship_identity_literals(
    *, resource: dict[str, Any], field_ref: str, target_ids: Mapping[str, str],
    commands: Sequence[dict[str, Any]], states: Sequence[dict[str, Any]],
    normalizations: list[dict[str, str]],
    views: Sequence[dict[str, Any]] = (),
) -> None:
    # Record identity normalization must preserve every typed use of the foreign key.
    def normalize(container: dict[str, Any], path: str) -> None:
        original = container.get("value")
        normalized = target_ids.get(original) if isinstance(original, str) else None
        if normalized is not None and normalized != original:
            container["value"] = normalized
            normalizations.append({"kind": "relationship_identity_value", "from": original,
                                   "to": normalized, "target": path})

    for field_index, field in enumerate(resource["fields"]):
        path = f"$.resources.@{resource['id']}.fields[{field_index}]"
        if field["id"] == field_ref:
            for option_index, option in enumerate(field.get("options") or []):
                normalize(option, f"{path}.options[{option_index}].value")
        condition = field.get("visible_when")
        if condition and condition.get("field_ref") == field_ref:
            normalize(condition, f"{path}.visible_when.value")
    for index, command in enumerate(commands):
        for entry_index, entry in enumerate(command.get("fixed_values") or []):
            if entry["field_ref"] == field_ref:
                normalize(entry, f"$.commands[{index}].fixed_values[{entry_index}].value")
        condition = (command.get("guard") or {}).get("when")
        if condition and condition.get("field_ref") == field_ref:
            normalize(condition, f"$.commands[{index}].guard.when.value")
    condition = resource.get("read_only_when")
    if condition and condition.get("field_ref") == field_ref:
        normalize(condition, f"$.resources.@{resource['id']}.read_only_when.value")
    for index, state in enumerate(states):
        for predicate_index, predicate in enumerate(state["filters"]):
            operand = predicate["operand"]
            if predicate["field_ref"] == field_ref and operand["kind"] == "value":
                normalize(operand, f"$.representative_states[{index}].filters[{predicate_index}].operand.value")
    for index, view in enumerate(views):
        if view.get('resource_ref') != resource['id']:
            continue
        for filter_index, predicate in enumerate(view.get('scope_filters') or []):
            if predicate['field_ref'] == field_ref:
                normalize(predicate, f'$.views[{index}].scope_filters[{filter_index}].value')


def _merge_candidate_automation_requirements(
    candidate: dict[str, Any],
) -> list[dict[str, str]]:
    """Merge repetitions only within an explicitly declared authority boundary.

    A Brief requirement can contain both a business rule and an integration.
    Preserve those as distinct pending obligations; Core must not choose one
    or collapse their acceptance checks. Same-pair detail merging is lossless.
    """

    merged: list[dict[str, Any]] = []
    by_requirement: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
    normalizations: list[dict[str, str]] = []
    for source_index, raw_item in enumerate(candidate.get("automation_requirements") or []):
        item = copy.deepcopy(dict(raw_item))
        requirement_ref = str(item["requirement_ref"])
        identity = (requirement_ref, str(item["reason"]))
        existing_entry = by_requirement.get(identity)
        if existing_entry is None:
            target_index = len(merged)
            merged.append(item)
            by_requirement[identity] = (target_index, item)
            continue

        target_index, existing = existing_entry
        for locale, text in item["disclosure"].items():
            previous = str(existing["disclosure"].get(locale) or "").strip()
            addition = str(text).strip()
            if addition and addition not in previous:
                combined = "\n\n".join(value for value in (previous, addition) if value)
                if len(combined) > 500:
                    _fail(
                        f"merged automation disclosure for {requirement_ref!r} "
                        f"exceeds the locale limit for {locale!r}"
                    )
                existing["disclosure"][locale] = combined

        previous_acceptance = str(existing["acceptance"]).strip()
        addition_acceptance = str(item["acceptance"]).strip()
        if addition_acceptance and addition_acceptance not in previous_acceptance:
            combined_acceptance = "\n\n".join(
                value for value in (previous_acceptance, addition_acceptance) if value
            )
            if len(combined_acceptance) > 1000:
                _fail(
                    f"merged automation acceptance for {requirement_ref!r} "
                    "exceeds the contract limit"
                )
            existing["acceptance"] = combined_acceptance

        normalizations.append(
            {
                "kind": "duplicate_automation_requirement_merged",
                "from": f"$.automation_requirements[{source_index}]",
                "to": f"$.automation_requirements[{target_index}]",
                "target": requirement_ref,
            }
        )

    candidate["automation_requirements"] = merged
    return normalizations


def _canonicalize_semantic_prototype_candidate_v2(
    value: Mapping[str, Any],
    *,
    retained_resources: Sequence[Mapping[str, Any]] = (),
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    candidate = copy.deepcopy(dict(value))
    normalizations: list[dict[str, str]] = []
    candidate.setdefault("automation_requirements", [])
    candidate.setdefault("capability_surfaces", [])
    layout_regions = {
        str(region.get("id") or ""): region
        for region in (
            candidate.get("layout", {}).get("regions") or []
            if isinstance(candidate.get("layout"), Mapping)
            else []
        )
        if isinstance(region, Mapping)
    }
    for relationship in candidate.get("relationships") or []:
        relationship.setdefault("label_field_refs", [])
    for resource_index, resource in enumerate(candidate.get("resources") or []):
        resource.setdefault("read_only_when", None)
        for field_index, field in enumerate(resource.get("fields") or []):
            field.setdefault("help_text", None)
            field.setdefault("placeholder", None)
            for property_name in ("help_text", "placeholder"):
                localized = field.get(property_name)
                if not isinstance(localized, dict):
                    continue
                if any(str(text or "").strip() for text in localized.values()):
                    continue
                field[property_name] = None
                normalizations.append(
                    {
                        "kind": "empty_optional_localized_text",
                        "from": json.dumps(
                            localized,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        "to": "None",
                        "target": (
                            f"$.resources[{resource_index}].fields[{field_index}]"
                            f".{property_name}"
                        ),
                    }
                )
    realization_choices = semantic_realization_choices()
    for view_index, view in enumerate(candidate.get("views") or []):
        if isinstance(view, dict):
            # Legacy flow has exactly one main region.  The newer explicit
            # layout vocabulary calls its role "main"; accepting that alias
            # here is a lossless spelling repair, not a layout redesign.
            if candidate.get("layout") == "flow" and view.get("region_role") == "main":
                view["region_role"] = "primary"
                normalizations.append({
                    "kind": "legacy_flow_region_alias",
                    "from": "main",
                    "to": "primary",
                    "target": f"$.views[{view_index}].region_role",
                })
            if view.get("surface") is None:
                choice = realization_choices["mappings"]["editor.surface"]
                view["surface"] = choice["default"] if view.get("role") == "editor" else "inline"
                if view.get("role") == "editor":
                    normalizations.append({
                        "kind": "editor_surface_default",
                        "target": f"$.views[{view_index}].surface",
                        "to": view["surface"],
                        "contract_version": realization_choices["version"],
                        "source_digest": realization_choices["source_digest"],
                    })
            if view.get("role") == "collection" and view.get("presentation") is None:
                choice = realization_choices["mappings"]["collection.presentation"]
                view["presentation"] = choice["default"]
                normalizations.append({
                    "kind": "view_presentation_for_role",
                    "target": f"$.views.@{view.get('id')}.presentation",
                    "from": "None",
                    "to": view["presentation"],
                    "contract_version": realization_choices["version"],
                    "source_digest": realization_choices["source_digest"],
                })
            view.setdefault("compact_presentation", None)
            view.setdefault("presentation_options", None)
            view.setdefault("field_display", [])
            view.setdefault("section", None)
            view.setdefault("scope_filters", [])
            section = view.get("section")
            region = layout_regions.get(str(view.get("region_role") or ""), {})
            if (
                view.get("role") == "editor"
                and view.get("surface") in {"modal", "side_sheet"}
                and isinstance(section, Mapping)
                and section.get("kind") == "tab"
                and region.get("wide") == "pane"
                and region.get("role") in {"detail", "inspector"}
            ):
                original_surface = str(view["surface"])
                view["surface"] = "inline"
                normalizations.append(
                    {
                        "kind": "tabbed_pane_editor_surface",
                        "from": original_surface,
                        "to": "inline",
                        "target": f"$.views[{view_index}].surface",
                    }
                )
            if view.get("role") == "collection":
                view.setdefault(
                    "selection",
                    {
                        "mode": "none" if view.get("presentation") == "chart" else "single",
                        "indicator": "none" if view.get("presentation") == "chart" else "radio",
                        "row_activation": "none" if view.get("presentation") == "chart" else "select",
                    },
                )
                selection = view.get("selection")
                if (
                    isinstance(selection, dict)
                    and selection.get("mode") == "single"
                    and selection.get("row_activation") == "none"
                ):
                    selection["row_activation"] = "select"
                    normalizations.append(
                        {
                            "kind": "selection_policy_consistency",
                            "from": "none",
                            "to": "select",
                            "target": (
                                f"$.views[{view_index}].selection.row_activation"
                            ),
                        }
                    )
            else:
                view.setdefault("selection", None)
            view.setdefault("initial_selection_id", None)
            view.setdefault("selection_filter", None)
            view.setdefault("activation_source_view_ref", None)
            view.setdefault("media", None)
            if view.get("selection_filter"):
                view["selection_filter"].setdefault("source_field_ref", None)
                selection_filter_defaults(view["selection_filter"])
    for command_index, command in enumerate(candidate.get("commands") or []):
        if not isinstance(command, dict):
            continue
        kind = str(command.get("kind") or "")
        command.setdefault(
            "exposure",
            {
                "placement": "collection_header" if kind == "create" else "row_action",
                "presentation": "button" if kind == "create" else "icon",
            },
        )
        exposure = command.get("exposure")
        if isinstance(exposure, dict):
            placement = str(exposure.get("placement") or "")
            canonical_placement = (
                "collection_header"
                if kind == "create" and placement != "details_action"
                else "row_action"
                if placement == "collection_header"
                or (placement == "editor_danger" and kind != "delete")
                else placement
            )
            if canonical_placement != placement:
                exposure["placement"] = canonical_placement
                normalizations.append(
                    {
                        "kind": "command_exposure_for_kind",
                        "from": placement,
                        "to": canonical_placement,
                        "target": f"$.commands[{command_index}].exposure.placement",
                    }
                )
    from .semantic_details import uses_detail_choices
    from .semantic_workspace import has_nested_workspace_groups, has_untitled_workspace_groups
    candidate_layout = candidate.get("layout")
    candidate_workspace = candidate_layout.get("workspace") if isinstance(candidate_layout, Mapping) else None
    try:
        Draft202012Validator(
            semantic_prototype_provider_contract(version="v2", locales=_text_locales(candidate["title"]), _view_variants=False, _strict_objects=False,
                _workspace_candidate=isinstance(candidate_layout, Mapping) and "workspace" in candidate_layout,
                _workspace_candidate_untitled=has_untitled_workspace_groups(candidate_workspace),
                _workspace_candidate_nested=has_nested_workspace_groups(candidate_workspace),
                _activity_candidate=candidate_layout.get("activity") if isinstance(candidate_layout, Mapping) else None,
                related_record_preconditions=any("related_record_precondition" in row
                                                 for row in candidate.get("commands") or []),
                _record_copy_candidate=any(isinstance(view, Mapping) and "record_title" in view for view in candidate.get("views") or []),
                review_details=uses_detail_choices(candidate),
                _surface_candidate_refs={str(surface.get("capability_ref")) for surface in candidate.get("capability_surfaces") or [] if isinstance(surface, Mapping)})
        ).validate(candidate)
    except ValidationError as exc:
        path = ".".join(str(item) for item in exc.absolute_path)
        suffix = f" at {path}" if path else ""
        _fail(f"{exc.message}{suffix}")

    normalizations.extend(_merge_candidate_automation_requirements(candidate))
    resources = [dict(item) for item in candidate.get("resources") or []]
    _validate_candidate_bounds(candidate)
    if not resources and not candidate.get("capability_surfaces"):
        _fail("candidate requires at least one resource or admitted functional surface")
    _unique_v2_ids(resources, "resource")
    from .semantic_owner_references import owner_reference_findings, collection_owner_findings
    owner_findings = owner_reference_findings(candidate)
    if owner_findings:
        # Missing collections are independently knowable when all view owners
        # resolve. Do not suggest a new collection if fixing a view owner could
        # itself restore the existing collection to its resource.
        if not any(row['path'].startswith('$.views[') for row in owner_findings):
            owner_findings.extend(collection_owner_findings(candidate))
        raise SemanticPrototypeValidationError(owner_findings)
    field_ids_by_resource = _candidate_v2_field_namespaces(resources, retained_resources=retained_resources)
    field_refs_by_resource = {
        owner: _candidate_field_reference_ids(owner, mapping)
        for owner, mapping in field_ids_by_resource.items()
    }
    raw_views = [dict(item) for item in candidate.get("views") or []]
    raw_surfaces = [dict(item) for item in candidate.get("capability_surfaces") or []]
    raw_commands = [dict(item) for item in candidate.get("commands") or []]
    raw_states = [dict(item) for item in candidate.get("representative_states") or []]
    normalized_resources: list[dict[str, Any]] = []
    normalized_views: list[dict[str, Any]] = []
    normalized_surfaces: list[dict[str, Any]] = []
    normalized_commands: list[dict[str, Any]] = []
    normalized_states: list[dict[str, Any]] = []
    resource_ids: dict[str, str] = {}
    field_ids: dict[str, str] = {}
    view_ids: dict[str, str] = {}
    query_ids: dict[str, str] = {}
    command_ids: dict[str, str] = {}
    state_ids: dict[str, str] = {}
    surface_ids: dict[str, str] = {}
    record_ids_by_resource: dict[str, dict[str, str]] = {}

    for resource_index, resource in enumerate(resources):
        raw_resource_id = str(resource.get("id") or "")
        resource_views = [
            item
            for item in raw_views
            if str(item.get("resource_ref") or "") == raw_resource_id
        ]
        raw_view_id_set = {str(item.get("id") or "") for item in resource_views}
        resource_commands = [
            item
            for item in raw_commands
            if str(item.get("view_ref") or "") in raw_view_id_set
        ]
        resource_states = [
            item
            for item in raw_states
            if str(item.get("view_ref") or "") in raw_view_id_set
        ]
        legacy_resource = {key: copy.deepcopy(item) for key, item in resource.items() if key != "fulfills"}
        for field in legacy_resource.get("fields") or []:
            field.pop("fulfills", None)
        v1_candidate = {
            "schema": SEMANTIC_PROTOTYPE_CANDIDATE_SCHEMA,
            "document_id": candidate["document_id"],
            "title": copy.deepcopy(candidate["title"]),
            "layout": _legacy_layout_pattern(candidate["layout"]),
            "resource": legacy_resource,
            "views": [_provider_legacy_view(item) for item in resource_views],
            "commands": [
                {
                    key: copy.deepcopy(item_value)
                    for key, item_value in item.items()
                    if key not in {"exposure", "fulfills", "related_record_precondition"}
                }
                for item in resource_commands
            ],
            "representative_states": [
                {key: copy.deepcopy(item_value) for key, item_value in item.items() if key not in {"proof", "fulfills"}}
                for item in resource_states
            ],
            "requirement_bindings": [],
            "capability_gaps": [],
        }
        normalized, slice_normalizations = _canonicalize_semantic_prototype_candidate(
            v1_candidate, field_id_overrides=field_ids_by_resource[raw_resource_id],
        )
        normalizations.extend(slice_normalizations)
        normalized_resource = dict(normalized["resource"])
        normalized_resource_id = str(normalized_resource["id"])
        resource_ids[raw_resource_id] = normalized_resource_id
        for raw_field, normalized_field in zip(
            resource.get("fields") or [],
            normalized_resource.get("fields") or [],
            strict=True,
        ):
            field_ids[str(raw_field.get("id") or "")] = str(
                normalized_field["id"]
            )
        normalized_resources.append(normalized_resource)
        record_ids_by_resource[normalized_resource_id] = {
            str(raw_record.get("id") or ""): str(normalized_record["id"])
            for raw_record, normalized_record in zip(
                resource.get("records") or [],
                normalized_resource.get("records") or [],
                strict=True,
            )
        }

        for raw_view, normalized_view in zip(
            resource_views, normalized["views"], strict=True
        ):
            normalized_view = dict(normalized_view)
            role = str(normalized_view["role"])
            presentation = normalized_view.get("presentation")
            expected_presentation = (
                presentation if role == "collection" and presentation else "list"
            )
            if role != "collection":
                expected_presentation = None
            if presentation != expected_presentation:
                normalizations.append(
                    {
                        "kind": "view_presentation_for_role",
                        "from": str(presentation),
                        "to": str(expected_presentation),
                        "target": f"$.views.@{raw_view.get('id')}.presentation",
                    }
                )
                normalized_view["presentation"] = expected_presentation
            normalized_view["resource_ref"] = normalized_resource_id
            normalized_view["surface"] = raw_view.get("surface", "inline")
            if "preview_actions" in raw_view:
                normalized_view["preview_actions"] = [
                    {**copy.deepcopy(action),
                     "id": _canonical_candidate_identifier(action["id"], namespace="action"),
                     "label": _candidate_localized_text(action["label"], key=f"preview.{normalized_view['id']}.{action['id']}.label"),
                     "description": _candidate_localized_text(action["description"], key=f"preview.{normalized_view['id']}.{action['id']}.description")}
                    for action in raw_view["preview_actions"]
                ]
            normalized_view["compact_presentation"] = raw_view.get(
                "compact_presentation"
            )
            normalized_view["media"] = {
                key: field_refs_by_resource[raw_resource_id].get(str(ref), _canonical_candidate_identifier(ref, namespace="field")) if ref else None
                for key, ref in raw_view["media"].items()
            } if raw_view.get("media") else None
            normalized_view["presentation_options"] = {
                key: (field_refs_by_resource[raw_resource_id].get(str(ref), str(ref)) if ref else None)
                if key.endswith("_field_ref") else ref
                for key, ref in raw_view["presentation_options"].items()
            } if raw_view.get("presentation_options") else None
            normalized_view["field_display"] = [
                {**copy.deepcopy(entry), "field_ref": field_refs_by_resource[raw_resource_id].get(entry["field_ref"], entry["field_ref"])}
                for entry in raw_view.get("field_display") or []
            ]
            for entry in normalized_view["field_display"]:
                icon = (entry.get("table") or {}).get("leading_icon") or {}
                for key, ref in icon.items():
                    if ref is not None:
                        icon[key] = field_refs_by_resource[raw_resource_id].get(ref, ref)
            normalized_view["scope_filters"] = [
                {**entry, "field_ref": field_refs_by_resource[raw_resource_id].get(entry["field_ref"], entry["field_ref"])}
                for entry in raw_view.get("scope_filters") or []
            ]
            normalized_view["selection"] = copy.deepcopy(raw_view.get("selection"))
            raw_initial_selection = raw_view.get("initial_selection_id")
            normalized_view["initial_selection_id"] = (
                record_ids_by_resource[normalized_resource_id].get(
                    str(raw_initial_selection),
                    str(raw_initial_selection),
                )
                if raw_initial_selection
                else None
            )
            normalized_view["region_role"] = str(raw_view["region_role"])
            if raw_view.get("detail_presentation") is not None:
                normalized_view["detail_presentation"] = raw_view["detail_presentation"]
            if raw_view.get("initially_open") is True:
                normalized_view["initially_open"] = True
            if anchor := raw_view.get("decision_after_field_ref"):
                normalized_view["decision_after_field_ref"] = field_refs_by_resource[raw_resource_id].get(anchor, anchor)
            if field_ref := raw_view.get("draft_selection_field_ref"):
                normalized_view["draft_selection_field_ref"] = field_refs_by_resource[raw_resource_id].get(field_ref, field_ref)
            if supporting := raw_view.get("supporting_field_refs"):
                fields = field_refs_by_resource[raw_resource_id]
                normalized_view["supporting_field_refs"] = [fields.get(field, field) for field in supporting]
            if raw_view.get("record_title"):
                message = raw_view["record_title"]
                normalized_view["record_title"] = {"key": f"view.{normalized_view['id']}.record_title",
                    "translations": copy.deepcopy(message["translations"]),
                    "parameters": [{**row,"field_ref":field_refs_by_resource[raw_resource_id].get(row["field_ref"],row["field_ref"])}
                                   for row in message["parameters"]]}
            normalized_view["activation_source_view_ref"] = (
                _canonical_candidate_identifier(
                    raw_view["activation_source_view_ref"], namespace="view"
                )
                if raw_view.get("activation_source_view_ref")
                else None
            )
            link = raw_view.get("selection_filter")
            normalized_view["selection_filter"] = {
                "field_ref": field_refs_by_resource[raw_resource_id].get(link["field_ref"], link["field_ref"]),
                "source_view_ref": _canonical_candidate_identifier(link["source_view_ref"], namespace="view"),
                "effect": link["effect"],
                "empty_selection": link["empty_selection"],
            } if link else None
            if link and "source_field_ref" in link:
                source_view = next((item for item in raw_views if item.get("id") == link["source_view_ref"]), {})
                source_fields = field_refs_by_resource.get(source_view.get("resource_ref"), {})
                normalized_view["selection_filter"]["source_field_ref"] = source_fields.get(
                    link["source_field_ref"], link["source_field_ref"]
                )
            section = raw_view.get("section")
            normalized_view["section"] = {
                "id": _canonical_candidate_identifier(section["id"], namespace="section"),
                "kind": section["kind"],
                "title": _candidate_localized_text(section["title"], key="section." + _canonical_candidate_identifier(section["id"], namespace="section")),
            } if section else None
            if raw_view.get("presentation") in {"board", "tree", "chart", "accordion"} and role == "collection":
                normalized_view["presentation"] = raw_view["presentation"]
            view_ids[str(raw_view.get("id") or "")] = str(normalized_view["id"])
            for raw_control, normalized_control in zip(
                raw_view.get("query_controls") or [],
                normalized_view.get("query_controls") or [],
                strict=True,
            ):
                query_ids[str(raw_control.get("id") or "")] = str(
                    normalized_control["id"]
                )
            normalized_views.append(normalized_view)

        for raw_command, normalized_command in zip(
            resource_commands, normalized["commands"], strict=True
        ):
            command_ids[str(raw_command.get("id") or "")] = str(
                normalized_command["id"]
            )
            exposure = copy.deepcopy(raw_command["exposure"])
            if "details_view_ref" in exposure:
                exposure["details_view_ref"] = _canonical_candidate_identifier(exposure["details_view_ref"], namespace="view")
            normalized_command = {**normalized_command, "exposure": exposure}
            related = raw_command.get("related_record_precondition")
            if related is not None:
                normalized_command["related_record_precondition"] = copy.deepcopy(related)
            normalized_commands.append(normalized_command)

        for raw_state, normalized_state in zip(
            resource_states, normalized["representative_states"], strict=True
        ):
            normalized_state = dict(normalized_state)
            proof = copy.deepcopy(dict(raw_state["proof"]))
            proof["visible_field_refs"] = [
                field_refs_by_resource[raw_resource_id].get(
                    str(field_ref),
                    _canonical_candidate_identifier(field_ref, namespace="field"),
                )
                for field_ref in proof.get("visible_field_refs") or []
            ]
            normalized_state["proof"] = proof
            state_ids[str(raw_state.get("id") or "")] = str(normalized_state["id"])
            normalized_states.append(normalized_state)

        if resource_index:
            normalizations[:] = [
                item
                for item in normalizations
                if not (
                    item.get("target") == "$.document_id"
                    and item.get("kind") == "candidate_identifier"
                )
            ]

    for surface in raw_surfaces:
        raw_surface_id = str(surface["id"])
        surface_id = _canonical_candidate_identifier(raw_surface_id, namespace="surface")
        if surface_id in surface_ids.values():
            _fail(f"duplicate capability surface id {surface_id!r}")
        surface_ids[raw_surface_id] = surface_id
        normalized_surfaces.append(
            {
                **copy.deepcopy(surface),
                "id": surface_id,
                "title": _candidate_localized_text(
                    surface["title"], key=f"surface.{surface_id}.title"
                ),
            }
        )

    from .semantic_result_viewer import normalize_result_refs

    normalize_result_refs(normalized_surfaces, surface_ids)
    assigned_view_ids = {
        str(item.get("id") or "")
        for resource in resources
        for item in raw_views
        if str(item.get("resource_ref") or "") == str(resource.get("id") or "")
    }
    unassigned_views = sorted(
        str(item.get("id") or "")
        for item in raw_views
        if str(item.get("id") or "") not in assigned_view_ids
    )
    if unassigned_views:
        _fail(f"views reference unknown resources: {unassigned_views}")
    assigned_command_ids = {
        str(item.get("id") or "") for item in raw_commands if str(item.get("view_ref") or "") in view_ids
    }
    unassigned_commands = sorted(
        str(item.get("id") or "")
        for item in raw_commands
        if str(item.get("id") or "") not in assigned_command_ids
    )
    if unassigned_commands:
        _fail(f"commands reference unknown views: {unassigned_commands}")
    assigned_state_ids = {
        str(item.get("id") or "") for item in raw_states if str(item.get("view_ref") or "") in view_ids
    }
    unassigned_states = sorted(
        str(item.get("id") or "")
        for item in raw_states
        if str(item.get("id") or "") not in assigned_state_ids
    )
    if unassigned_states:
        _fail(f"representative states reference unknown views: {unassigned_states}")

    for values, label in (
        (normalized_resources, "resource"),
        ([field for resource in normalized_resources for field in resource["fields"] if field["id"] != "id"], "field"),
        (normalized_views, "view"),
        ([control for view in normalized_views for control in view.get("query_controls") or []], "query control"),
        (normalized_commands, "command"),
        (normalized_states, "representative state"),
    ):
        _unique_v2_ids(values, label)

    relationship_ids = _candidate_identifier_map(
        [item.get("id") for item in candidate.get("relationships") or []],
        namespace="relationship",
        normalizations=normalizations,
        targets=[
            f"$.relationships[{index}].id"
            for index in range(len(candidate.get("relationships") or []))
        ],
    )
    normalized_relationships: list[dict[str, Any]] = []
    raw_relationship_targets = {}
    for relationship in candidate.get("relationships") or []:
        normalized_relationship = copy.deepcopy(dict(relationship))
        normalized_relationship["id"] = relationship_ids[str(relationship["id"])]
        raw_relationship_targets[relationship["id"]] = relationship["to_resource_ref"]
        if "label_field_refs" in relationship:
            normalized_relationship["label_field_refs"] = [
                field_refs_by_resource.get(relationship["to_resource_ref"], {}).get(str(ref), _canonical_candidate_identifier(ref, namespace="field"))
                for ref in relationship["label_field_refs"]
            ]
        for key, namespace in (
            ("from_resource_ref", resource_ids),
            ("to_resource_ref", resource_ids),
            ("from_field_ref", field_refs_by_resource.get(relationship["from_resource_ref"], {})),
            ("to_field_ref", field_refs_by_resource.get(relationship["to_resource_ref"], {})),
        ):
            raw_ref = str(relationship[key])
            normalized_relationship[key] = namespace.get(
                raw_ref,
                _canonical_candidate_identifier(raw_ref, namespace=key),
            )
        resources_by_id = {item["id"]: item for item in normalized_resources}
        reference_findings = []
        for side in ("from", "to"):
            resource_id = normalized_relationship[f"{side}_resource_ref"]
            field_id = normalized_relationship[f"{side}_field_ref"]
            resource = resources_by_id.get(resource_id)
            if (resource and str(relationship[f"{side}_field_ref"]) == f"{relationship[f'{side}_resource_ref']}.id"
                    and not any(field["id"] == field_id for field in resource["fields"])):
                normalized_relationship[f"{side}_field_ref"] = "id"
                normalizations.append({"kind": "qualified_record_identity", "from": field_id, "to": "id",
                                       "target": f"$.relationships[{len(normalized_relationships)}].{side}_field_ref"})
                field_id = "id"
            field_exists = resource is not None and (
                field_id == "id"
                or any(field["id"] == field_id for field in resource["fields"])
            )
            if resource is None or not field_exists:
                key = f"{side}_{'resource' if resource is None else 'field'}_ref"
                reference_findings.append({
                    "code": "semantic.relationship_reference_missing",
                    "path": f"$.relationships[{len(normalized_relationships)}].{key}",
                    "detail": f"relationship {normalized_relationship['id']} references missing {key}: {normalized_relationship[key]}",
                })
        if reference_findings:
            raise SemanticPrototypeValidationError(reference_findings)
        reference = _foreign_key_relationship(normalized_relationship)
        from_resource_id, to_resource_id = reference["from_resource_ref"], reference["to_resource_ref"]
        from_field_id, to_field_id = reference["from_field_ref"], reference["to_field_ref"]
        identity_target_key = "from_field_ref" if normalized_relationship["cardinality"] == "one_to_many" else "to_field_ref"
        from_resource = resources_by_id[from_resource_id]
        to_resource = resources_by_id[to_resource_id]
        target_id_map = record_ids_by_resource.get(to_resource_id, {})
        target_ids = {
            **target_id_map,
            **{value: value for value in target_id_map.values()},
        }
        from_field_index = next((
            index
            for index, field in enumerate(from_resource.get("fields") or [])
            if str(field.get("id") or "") == from_field_id
        ), None)
        source_values = [
            value
            for record in from_resource.get("records") or []
            if (value := record["id"] if from_field_index is None else record["values"][from_field_index]) not in (None, "")
        ]
        if to_field_id == "id":
            target_values = [
                record["id"] for record in to_resource.get("records") or []
            ]
        else:
            to_field_index = next(
                index
                for index, field in enumerate(to_resource.get("fields") or [])
                if str(field.get("id") or "") == to_field_id
            )
            target_values = [
                record["values"][to_field_index]
                for record in to_resource.get("records") or []
                if record["values"][to_field_index] not in (None, "")
            ]
        references_target_ids = bool(source_values) and all(
            isinstance(item, str) and item in target_ids for item in source_values
        )
        references_declared_field = bool(source_values) and all(
            item in target_values for item in source_values
        )
        if references_target_ids and not references_declared_field:
            if to_field_id != "id":
                normalizations.append(
                    {
                        "kind": "relationship_identity_target",
                        "from": to_field_id,
                        "to": "id",
                        "target": (
                            f"$.relationships[{len(normalized_relationships)}]"
                            f".{identity_target_key}"
                        ),
                    }
                )
                normalized_relationship[identity_target_key] = "id"
        if normalized_relationship[identity_target_key] == "id":
            for record_index, record in enumerate(
                from_resource.get("records") or []
            ):
                original = record["id"] if from_field_index is None else record["values"][from_field_index]
                normalized_id = target_ids.get(original) if isinstance(original, str) else None
                if normalized_id is None or normalized_id == original:
                    continue
                if from_field_index is None:
                    record["id"] = normalized_id
                else:
                    record["values"][from_field_index] = normalized_id
                normalizations.append(
                    {
                        "kind": "relationship_identity_value",
                        "from": str(original),
                        "to": normalized_id,
                        "target": (
                            f"$.resources.@{from_resource_id}.records"
                            f"[{record_index}].{from_field_id}"
                        ),
                    }
                )
            _normalize_relationship_identity_literals(
                resource=from_resource, field_ref=from_field_id, target_ids=target_ids,
                commands=normalized_commands, states=normalized_states,
                normalizations=normalizations, views=normalized_views,
            )
        normalized_relationships.append(normalized_relationship)
    _unique_v2_ids(normalized_relationships, "relationship")

    from .semantic_workspace import normalize_workspace_members, workspace_refs
    from .semantic_activity import normalize_activity_members, activity_refs
    from .workspace_browsing import normalize_browsing
    normalize_workspace_members(candidate.get("layout"), view_ids, surface_ids)
    normalize_activity_members(candidate.get("layout"), view_ids, surface_ids)
    normalize_browsing(candidate, view_ids, field_refs_by_resource)
    for command in normalized_commands:
        related = command.get("related_record_precondition")
        if related is None:
            continue
        relationship_ref = related["relationship_ref"]
        field_ref = related["target_field_ref"]
        target_fields = field_refs_by_resource.get(raw_relationship_targets.get(relationship_ref), {})
        related["relationship_ref"] = relationship_ids.get(relationship_ref, relationship_ref)
        related["target_field_ref"] = target_fields.get(field_ref, field_ref)

    semantic_namespaces = {
        "resource": resource_ids,
        "relationship": relationship_ids,
        "field": field_ids,
        "view": view_ids,
        "query": query_ids,
        "surface": surface_ids,
        "command": command_ids,
        "state": state_ids,
        **workspace_refs(candidate["layout"] if isinstance(candidate["layout"], Mapping) else {}),
        **activity_refs(candidate["layout"] if isinstance(candidate["layout"], Mapping) else {}),
    }
    merged_bindings: list[dict[str, Any]] = []
    bindings_by_requirement: dict[str, dict[str, Any]] = {}
    owners_by_ref = {("resource", resource["id"]): resource["id"] for resource in resources}
    owners_by_ref.update({("view", view["id"]): view["resource_ref"] for view in raw_views})
    owners_by_ref.update({("query", control["id"]): view["resource_ref"]
                         for view in raw_views for control in view.get("query_controls") or []})
    for kind, items in (("command", raw_commands), ("state", raw_states)):
        owners_by_ref.update({(kind, item["id"]): owners_by_ref.get(("view", item["view_ref"])) for item in items})
    for binding in candidate.get("requirement_bindings") or []:
        normalized_refs: list[str] = []
        binding_owners = {owners_by_ref.get((ref["kind"], ref["id"].removeprefix(f"{ref['kind']}:")))
                          for ref in binding.get("semantic_refs") or []} - {None}
        for raw_ref in binding.get("semantic_refs") or []:
            kind = str(raw_ref["kind"])
            raw_identifier = str(raw_ref["id"])
            if kind == "field":
                local_id = raw_identifier.removeprefix("field:").strip()
                matches = {owner: mapping[local_id] for owner, mapping in field_refs_by_resource.items() if local_id in mapping}
                if matches:
                    scoped = list(matches.values()) if len(matches) == 1 else [value for owner, value in matches.items() if owner in binding_owners]
                    if len(scoped) != 1:
                        _fail(f"ambiguous field reference {raw_identifier!r} in requirement {binding['requirement_ref']!r}; use an owner-qualified field id or one owning resource/view/command")
                    if local_id != scoped[0]:
                        normalizations.append({"kind": "candidate_reference", "namespace": "field",
                                               "from": local_id, "to": scoped[0],
                                               "target": f"$.requirement_bindings[{len(merged_bindings)}].semantic_refs[{len(normalized_refs)}]"})
                    normalized_refs.append(f"field:{scoped[0]}")
                    continue
            identifiers = semantic_namespaces[kind]
            canonical_identifier = identifiers.get(
                raw_identifier,
                identifiers.get(
                    raw_identifier.removeprefix(f"{kind}:"),
                    _canonical_candidate_identifier(raw_identifier, namespace=kind),
                ),
            )
            normalized_refs.append(f"{kind}:{canonical_identifier}")
        requirement_ref = str(binding["requirement_ref"])
        existing = bindings_by_requirement.get(requirement_ref)
        if existing is None:
            existing = {
                "requirement_ref": requirement_ref,
                "semantic_refs": list(dict.fromkeys(normalized_refs)),
            }
            bindings_by_requirement[requirement_ref] = existing
            merged_bindings.append(existing)
        else:
            existing["semantic_refs"] = list(
                dict.fromkeys([*existing["semantic_refs"], *normalized_refs])
            )

    capability_gaps = copy.deepcopy(candidate.get("capability_gaps") or [])
    gap_requirements = {
        str(item.get("requirement_ref") or "")
        for item in capability_gaps
        if isinstance(item, Mapping)
    }
    retained_bindings: list[dict[str, Any]] = []
    for binding_index, binding in enumerate(merged_bindings):
        requirement_ref = str(binding["requirement_ref"])
        if requirement_ref not in gap_requirements:
            retained_bindings.append(binding)
            continue
        normalizations.append(
            {
                "kind": "capability_gap_precedence",
                "from": f"$.requirement_bindings[{binding_index}]",
                "to": requirement_ref,
                "target": "$.capability_gaps",
            }
        )

    document_id = _canonical_candidate_identifier(
        candidate["document_id"], namespace="prototype"
    )
    title = _candidate_localized_text(
        candidate["title"], key=f"prototype.{document_id}.title"
    )
    return (
        {
            "schema": SEMANTIC_PROTOTYPE_CANDIDATE_V2_SCHEMA,
            "document_id": document_id,
            "title": title,
            "layout": candidate["layout"],
            "resources": normalized_resources,
            "relationships": normalized_relationships,
            "views": normalized_views,
            "capability_surfaces": normalized_surfaces,
            "commands": normalized_commands,
            "representative_states": normalized_states,
            "requirement_bindings": retained_bindings,
            "capability_gaps": capability_gaps,
            "automation_requirements": copy.deepcopy(candidate["automation_requirements"]),
        },
        normalizations,
    )


def _apply_interface_region_content_budgets(
    candidate: dict[str, Any], *, brief: Mapping[str, Any]
) -> list[dict[str, str]]:
    interface_context = brief.get("interface_context")
    if not isinstance(interface_context, Mapping):
        return []
    budgets = {
        str(item["region_ref"]): item
        for item in interface_context.get("region_content_budgets") or []
        if isinstance(item, Mapping)
    }
    normalizations: list[dict[str, str]] = []
    for view_index, view in enumerate(candidate.get("views") or []):
        if view.get("role") != "collection":
            continue
        budget = budgets.get(str(view.get("region_role") or ""))
        if budget is None:
            continue
        presentation = str(view.get("presentation") or "list")
        accepted = [str(item) for item in budget["collection_presentations"]]
        table_overflow = (
            presentation == "table"
            and len(view.get("field_refs") or []) > int(budget["max_table_columns"])
        )
        if presentation in accepted and not table_overflow:
            continue
        fallback = next(
            (item for item in accepted if item in {"cards", "list"}), None
        )
        if fallback is None:
            continue
        view["presentation"] = fallback
        if view.get("compact_presentation") is not None:
            view["compact_presentation"] = None
        normalizations.append(
            {
                "kind": "region_content_budget_presentation",
                "from": presentation,
                "to": fallback,
                "target": f"$.views[{view_index}].presentation",
            }
        )
    return normalizations


def _normalize_v2_explicit_view_intent(
    candidate: dict[str, Any],
) -> list[dict[str, str]]:
    """Close redundant view declarations without inventing product behavior.

    A details view already names the collection that opens it, and a state proof
    already names the fields it promises to show.  Completing the reciprocal
    declarations is lossless and avoids a full model repair of an otherwise
    valid document.
    """

    normalizations: list[dict[str, str]] = []
    views = {
        str(item.get("id") or ""): item
        for item in candidate.get("views") or []
        if isinstance(item, dict)
    }
    resources = {
        str(item.get("id") or ""): item
        for item in candidate.get("resources") or []
        if isinstance(item, Mapping)
    }

    for detail in views.values():
        source_id = str(detail.get("activation_source_view_ref") or "")
        if detail.get("role") != "details" or not source_id:
            continue
        source = views.get(source_id)
        if (
            not isinstance(source, dict)
            or source.get("role") != "collection"
            or source.get("resource_ref") != detail.get("resource_ref")
        ):
            continue
        selection = source.get("selection")
        if not isinstance(selection, dict) or selection.get("mode") != "single":
            continue
        previous = str(selection.get("row_activation") or "")
        if previous not in {"select", "none"}:
            continue
        selection["row_activation"] = "open_details"
        normalizations.append(
            {
                "kind": "details_activation_pair",
                "from": previous,
                "to": "open_details",
                "target": f"$.views.@{source_id}.selection.row_activation",
            }
        )

    for state in candidate.get("representative_states") or []:
        if not isinstance(state, Mapping):
            continue
        view_id = str(state.get("view_ref") or "")
        view = views.get(view_id)
        proof = state.get("proof")
        if not isinstance(view, dict) or not isinstance(proof, Mapping):
            continue
        resource = resources.get(str(view.get("resource_ref") or ""), {})
        declared_fields = {
            str(item.get("id") or "")
            for item in resource.get("fields") or []
            if isinstance(item, Mapping)
        }
        visible = view.setdefault("field_refs", [])
        visible_set = {str(item) for item in visible}
        for field_ref in proof.get("visible_field_refs") or []:
            field_id = str(field_ref)
            if field_id not in declared_fields or field_id in visible_set:
                continue
            visible.append(field_id)
            visible_set.add(field_id)
            normalizations.append(
                {
                    "kind": "state_proof_visible_field",
                    "from": f"state:{state.get('id')}",
                    "to": f"field:{field_id}",
                    "target": f"$.views.@{view_id}.field_refs",
                }
            )

    for view in views.values():
        media = view.get("media")
        if (
            view.get("role") != "collection"
            or view.get("presentation") != "table"
            or not isinstance(media, Mapping)
        ):
            continue
        visible_ref = str(
            media.get("poster_field_ref") or media.get("source_field_ref") or ""
        )
        fields = view.setdefault("field_refs", [])
        if not visible_ref or visible_ref in fields:
            continue
        resource = resources.get(str(view.get("resource_ref") or ""), {})
        if visible_ref not in {
            str(item.get("id") or "")
            for item in resource.get("fields") or []
            if isinstance(item, Mapping)
        }:
            continue
        fields.append(visible_ref)
        normalizations.append(
            {
                "kind": "media_cover_visible_field",
                "from": f"media:{view.get('id')}",
                "to": f"field:{visible_ref}",
                "target": f"$.views.@{view.get('id')}.field_refs",
            }
        )
    return normalizations


def _lower_semantic_prototype_candidate_v2(
    value: Mapping[str, Any], *, brief: Mapping[str, Any]
) -> dict[str, Any]:
    candidate = copy.deepcopy(dict(value))
    lowered_resources: list[dict[str, Any]] = []
    lowered_views: list[dict[str, Any]] = []
    lowered_commands: list[dict[str, Any]] = []
    lowered_states: list[dict[str, Any]] = []
    for resource in candidate["resources"]:
        resource_id = str(resource["id"])
        views = [
            item
            for item in candidate["views"]
            if str(item["resource_ref"]) == resource_id
        ]
        view_ids = {str(item["id"]) for item in views}
        commands = [
            item for item in candidate["commands"] if str(item["view_ref"]) in view_ids
        ]
        states = [
            item
            for item in candidate["representative_states"]
            if str(item["view_ref"]) in view_ids
        ]
        lowered = _lower_semantic_prototype_candidate(
            {
                "schema": SEMANTIC_PROTOTYPE_CANDIDATE_SCHEMA,
                "document_id": candidate["document_id"],
                "title": copy.deepcopy(candidate["title"]),
                "layout": _legacy_layout_pattern(candidate["layout"]),
                "resource": copy.deepcopy(resource),
                "views": [_provider_legacy_view(item) for item in views],
                "commands": [
                    {key: copy.deepcopy(item_value) for key, item_value in item.items()
                     if key not in {"exposure", "related_record_precondition"}}
                    for item in commands
                ],
                "representative_states": [
                    {key: copy.deepcopy(item_value) for key, item_value in item.items() if key != "proof"}
                    for item in states
                ],
                "requirement_bindings": [],
                "capability_gaps": [],
            },
            brief=brief,
        )
        lowered_resources.append(dict(lowered["resource"]))
        for original, view in zip(views, lowered["views"], strict=True):
            lowered_views.append({
                **dict(view),
                "resource_ref": resource_id,
                "region_role": str(original["region_role"]),
                **view_extras(original),
            })
        for original, command in zip(commands, lowered["commands"], strict=True):
            lowered_commands.append(
                {**dict(command), "exposure": copy.deepcopy(original["exposure"]),
                 **({"related_record_precondition": copy.deepcopy(original["related_record_precondition"])}
                    if original.get("related_record_precondition") is not None else {})}
            )
        for original, state in zip(states, lowered["representative_states"], strict=True):
            lowered_states.append(
                {**dict(state), "proof": copy.deepcopy(dict(original["proof"]))}
            )
    return {
        "schema": SEMANTIC_PROTOTYPE_V2_SCHEMA,
        "document_id": candidate["document_id"],
        "brief_ref": str(brief.get("brief_id") or ""),
        "brief_digest": str(brief.get("digest") or ""),
        "title": copy.deepcopy(candidate["title"]),
        "layout": (
            copy.deepcopy(candidate["layout"])
            if isinstance(candidate["layout"], Mapping)
            else {"pattern": candidate["layout"]}
        ),
        "resources": lowered_resources,
        "relationships": copy.deepcopy(candidate["relationships"]),
        "views": lowered_views,
        "capability_surfaces": copy.deepcopy(candidate["capability_surfaces"]),
        "commands": lowered_commands,
        "representative_states": lowered_states,
        "requirement_bindings": copy.deepcopy(candidate["requirement_bindings"]),
        "capability_gaps": copy.deepcopy(candidate["capability_gaps"]),
        "automation_requirements": [
            {key: copy.deepcopy(item[key]) for key in ("requirement_ref", "reason", "disclosure", "acceptance", "statement")}
            for item in automation_obligations(candidate, brief)
        ],
    }


def _state_proof_findings(
    state: Mapping[str, Any], view: Mapping[str, Any], *, index: int
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    state_id = str(state["id"])

    def add(code: str, detail: str) -> None:
        findings.append({
            "code": code,
            "path": f"$.representative_states[{index}].proof",
            "semantic_refs": [f"state:{state_id}", f"view:{view['id']}"],
            "detail": f"representative state {state_id!r} {detail}",
        })

    proof = state["proof"]
    visible_fields = set(proof["visible_field_refs"])
    rendered_fields = set(view["field_refs"])
    if view["role"] == "details" and view.get("media"):
        rendered_fields.update(ref for key, ref in view["media"].items()
                               if key in {"source_field_ref", "poster_field_ref"} and ref)
    hidden = sorted(visible_fields - rendered_fields)
    if hidden:
        add("semantic.state_proof_hidden", f"claims fields not visible in view {view['id']!r}: {hidden}")
    filters = state.get("filters") or []
    predicate_fields = {
        str(field) for predicate in filters
        for field in (predicate["field_ref"], predicate.get("compare_field_ref"))
        if field
    }
    kind = str(proof["kind"])
    rule = STATE_PROOF_RULES[kind]
    if view["role"] not in rule["view_roles"]:
        add("semantic.state_view_role_invalid", f"{kind} proof requires a view with role in {rule['view_roles']}")
    if ((rule["filters"] == "none" and filters)
        or (rule["filters"] == "required" and not filters)
        or int(state["min_items"]) < rule["min_items"]
        or ("max_items" in rule and (
            state.get("max_items") != rule["max_items"]
            or state["min_items"] != rule["min_items"]
        ))):
        add("semantic.state_proof_invalid", f"{kind} proof requires {rule}")
    if rule.get("visible_predicates"):
        missing = sorted(predicate_fields - visible_fields)
        if missing:
            add("semantic.state_proof_hidden", f"does not expose predicate fields {missing}")
    if rule.get("query_controls"):
        controls = {
            str(control["field_ref"]) for control in view.get("query_controls") or []
            if control["kind"] == "filter"
        }
        # A master-detail selection is an executable equality constraint too.
        # Requiring a second toolbar filter for the same field is contradictory:
        # semantic_selection explicitly rejects that overlap.  Treat the
        # selected source record as the reachable control for query-empty
        # evidence so a linked collection can prove an empty result without an
        # impossible duplicate filter.
        selection_filter = view.get("selection_filter")
        if selection_filter and selection_filter.get("field_ref"):
            controls.add(str(selection_filter["field_ref"]))
        if not predicate_fields.issubset(controls) or any(
            item["operator"] != "eq" or item.get("compare_field_ref") for item in filters
        ):
            add("semantic.state_query_unreachable", "query_empty requires matching equality filter controls")
    if rule.get("empty_state") and not view.get("empty_state"):
        add("semantic.state_empty_view_missing", f"requires an explicit empty_state on view {view['id']!r}")
    return findings


def _lookup_only_resource_ids(document: Mapping[str, Any]) -> set[str]:
    views = document.get("views") or []
    resources = {item["id"]: item for item in document.get("resources") or []}
    result: set[str] = set()
    for relation in document.get("relationships") or []:
        relation = _foreign_key_relationship(relation)
        source_id, target_id = relation["from_resource_ref"], relation["to_resource_ref"]
        if any(view.get("resource_ref") == target_id for view in views):
            continue
        field_id = relation["from_field_ref"]
        source = resources.get(source_id, {})
        if not any(field["id"] == field_id and field["editable"] for field in source.get("fields") or []):
            continue
        editors = {view["id"] for view in views if view.get("resource_ref") == source_id
                   and view["role"] == "editor" and field_id in view["field_refs"]}
        if any(command["view_ref"] in editors and field_id in command.get("input_field_refs", [])
               for command in document.get("commands") or []):
            result.add(target_id)
    return result


def _layout_reference_findings(document):
    layout = document.get("layout", {})
    regions = layout.get("regions") or []
    allowed = {row["id"] for row in regions} if regions else _LEGACY_REGION_ROLES
    findings = []
    if any(region.get("placement") for region in regions):
        from adaos.services.webui_layout import placement_findings

        def report(code, path, detail):
            findings.append({"code": code.replace("ui.layout.", "semantic.layout_"), "path": path, "detail": detail})

        placement_findings(_runtime_layout_v2(document, region_roles=allowed), report=report, path="$.layout")
    for group in ("views", "capability_surfaces"):
        for index, item in enumerate(document.get(group) or []):
            if item["region_role"] in allowed:
                continue
            detail = (f"{group} {item['id']!r} targets unknown layout regions: {item['region_role']!r}; "
                      + ("use the exact declared region id" if regions else "without explicit regions use primary, supporting or actions"))
            findings.append({"code": "semantic.layout_region_unknown", "path": f"$.{group}[{index}].region_role",
                "detail": detail, "semantic_refs": [f"{'view' if group == 'views' else 'surface'}:{item['id']}"]})
    return findings


def _semantic_v2_model_findings(
    document: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Collect independent model-correctable defects before fail-fast compile."""

    findings: list[dict[str, Any]] = _layout_reference_findings(document)
    from .semantic_workspace import workspace_layout_findings, workspace_semantic_refs
    from .semantic_activity import activity_layout_findings, activity_semantic_refs
    from .workspace_browsing import browsing_findings
    layout_owners = {
        **{f"view:{item['id']}": item for item in document.get("views") or []},
        **{f"surface:{item['id']}": item for item in document.get("capability_surfaces") or []},
    }
    findings.extend(workspace_layout_findings(document["layout"], layout_owners))
    findings.extend(activity_layout_findings(document["layout"], layout_owners, list(document.get("commands") or [])))
    findings.extend(browsing_findings(document))
    from .semantic_surfaces import surface_fixture_findings
    findings.extend(surface_fixture_findings(document))
    findings.extend(related_precondition_findings(document, valid_value=_field_value_is_valid))
    resources = {
        str(item.get("id") or ""): dict(item)
        for item in document.get("resources") or []
        if isinstance(item, Mapping)
    }
    views = {
        str(item.get("id") or ""): dict(item)
        for item in document.get("views") or []
        if isinstance(item, Mapping)
    }
    views_by_resource = {
        resource_id: [
            view
            for view in views.values()
            if str(view.get("resource_ref") or "") == resource_id
        ]
        for resource_id in resources
    }
    known_refs = {
        *workspace_semantic_refs(document["layout"]),
        *activity_semantic_refs(document["layout"]),
        *(f"resource:{key}" for key in resources),
        *(f"view:{key}" for key in views),
        *(
            f"surface:{item['id']}"
            for item in document.get("capability_surfaces") or []
        ),
        *(f"field:{field['id']}" for resource in resources.values() for field in resource["fields"]),
        *(f"query:{control['id']}" for view in views.values() for control in view.get("query_controls") or []),
        *(f"{kind}:{item['id']}" for kind, key in (("relationship", "relationships"), ("command", "commands"), ("state", "representative_states"))
          for item in document.get(key) or []),
    }
    for index, binding in enumerate(document.get("requirement_bindings") or []):
        unknown = sorted(set(binding["semantic_refs"]) - known_refs)
        if unknown:
            findings.append({"code": "semantic.binding_reference_missing",
                             "path": f"$.requirement_bindings[{index}].semantic_refs",
                             "requirement_refs": [binding["requirement_ref"]],
                             'unknown_semantic_refs': unknown,
                             "detail": f"requirement {binding['requirement_ref']!r} has unresolved refs {unknown}"})
    for view_index, view in enumerate(views.values()):
        if view.get("role") != "collection" and view.get("query_controls"):
            findings.append({"code": "semantic.query_view_role", "path": f"$.views[{view_index}].query_controls",
                             "semantic_refs": [f"view:{view['id']}"],
                             "detail": f"query controls in {view['id']!r} must belong to its collection, not a {view['role']} view"})
    from .semantic_owner_references import collection_owner_findings
    findings.extend(collection_owner_findings(document))
    lookup_only = _lookup_only_resource_ids(document)
    for resource_index, (resource_id, resource) in enumerate(resources.items()):
        resource_views = views_by_resource[resource_id]
        if not resource_views and resource_id not in lookup_only:
            findings.append(
                {
                    "code": "semantic.resource_view_missing",
                    "path": f"$.resources[{resource_index}]",
                    "semantic_refs": [f"resource:{resource_id}"],
                    "detail": f"resource {resource_id!r} has no inspectable view",
                }
            )
        fields = {
            str(item.get("id") or ""): dict(item)
            for item in resource.get("fields") or []
            if isinstance(item, Mapping)
        }
        for record_index, record in enumerate(resource.get("records") or []):
            if not isinstance(record, Mapping):
                continue
            record_id = str(record.get("id") or record_index)
            for field_id, field in fields.items():
                if field_id not in record or record[field_id] is None:
                    continue
                if _field_value_is_valid(field, record[field_id]):
                    continue
                findings.append(
                    {
                        "code": "semantic.record_value_invalid",
                        "path": (
                            f"$.resources[{resource_index}].records"
                            f"[{record_index}].{field_id}"
                        ),
                        "semantic_refs": [
                            f"resource:{resource_id}",
                            f"field:{field_id}",
                        ],
                        "detail": (
                            f"resource record {record_id!r} has invalid "
                            f"{field['value_type']} value for field {field_id!r}"
                        ),
                    }
                )

    for command_index, command in enumerate(document.get("commands") or []):
        if not isinstance(command, Mapping):
            continue
        command_id = str(command.get("id") or command_index)
        view_ref = str(command.get("view_ref") or "")
        view = views.get(view_ref)
        if view is None:
            findings.append(
                {
                    "code": "semantic.command_view_missing",
                    "path": f"$.commands[{command_index}].view_ref",
                    "semantic_refs": [f"command:{command_id}"],
                    "detail": (
                        f"command {command_id!r} references unknown view "
                        f"{view_ref!r}"
                    ),
                }
            )
            continue
        if str(view.get("role") or "") != "editor":
            findings.append(
                {
                    "code": "semantic.command_editor_required",
                    "path": f"$.commands[{command_index}].view_ref",
                    "semantic_refs": [
                        f"command:{command_id}",
                        f"view:{view_ref}",
                    ],
                    "detail": (
                        f"command {command_id!r} must be owned by an editor view"
                    ),
                }
            )
        resource = resources.get(str(view.get("resource_ref") or ""))
        exposure = command.get("exposure") or {}
        placement = str(exposure.get("placement") or "")
        kind = str(command.get("kind") or "")
        exposure_error = ""
        collection_ref = exposure.get("collection_view_ref")
        if collection_ref is not None:
            target = views.get(collection_ref)
            if not target or target.get("role") != "collection" or target.get("resource_ref") != view.get("resource_ref"):
                exposure_error = "collection_view_ref must identify a declared collection of the command's resource"
        if not exposure_error and placement == "collection_header" and kind != "create":
            exposure_error = "collection_header is reserved for create commands"
        elif placement == "row_action" and kind == "create":
            exposure_error = "create commands belong in collection_header, not a record row"
        elif placement == "editor_danger" and kind != "delete":
            exposure_error = "editor_danger is reserved for delete commands"
        elif placement == "editor_danger" and not any(
            other is not command
            and other.get("view_ref") == view_ref
            and (other.get("exposure") or {}).get("placement") in {"collection_header", "row_action", "details_action"}
            for other in document.get("commands") or []
        ):
            exposure_error = "a modal editor_danger command needs a sibling command that opens the same editor"
        if exposure_error:
            findings.append({
                "code": "semantic.command_exposure_invalid",
                "path": f"$.commands[{command_index}].exposure",
                "semantic_refs": [f"command:{command_id}", f"view:{view_ref}"],
                "detail": f"command {command_id!r}: {exposure_error}",
            })
        if resource:
            local_fields = {field["id"] for field in resource["fields"]}
            guard = command.get("guard") or {}
            referenced = set(command.get("input_field_refs") or []) | set(command.get("fixed_values") or {})
            if guard:
                referenced |= {guard["when"]["field_ref"], *guard["require_nonempty"]}
            unknown = sorted(referenced - local_fields)
            if unknown:
                findings.append({"code": "semantic.command_field_missing", "path": f"$.commands[{command_index}]",
                                 "semantic_refs": [f"command:{command_id}", f"view:{view_ref}"],
                                 "detail": f"command {command_id!r} references fields outside its editor resource: {unknown}"})

    for relationship_index, relationship in enumerate(
        document.get("relationships") or []
    ):
        if not isinstance(relationship, Mapping):
            continue
        relationship = _foreign_key_relationship(relationship)
        relationship_id = str(relationship.get("id") or relationship_index)
        from_resource = resources.get(
            str(relationship.get("from_resource_ref") or "")
        )
        to_resource = resources.get(str(relationship.get("to_resource_ref") or ""))
        if from_resource is None or to_resource is None:
            continue
        from_field = str(relationship.get("from_field_ref") or "")
        to_field = str(relationship.get("to_field_ref") or "")
        from_field_definition = next(
            (
                item
                for item in from_resource.get("fields") or []
                if str(item.get("id") or "") == from_field
            ),
            None,
        )
        to_field_definition = next(
            (
                item
                for item in to_resource.get("fields") or []
                if str(item.get("id") or "") == to_field
            ),
            None,
        )
        if from_field_definition is not None and not (
            _relationship_field_types_compatible(
                from_field_definition, to_field_definition
            )
        ):
            findings.append(
                {
                    "code": "semantic.relationship_type_incompatible",
                    "path": f"$.relationships[{relationship_index}]",
                    "semantic_refs": [f"relationship:{relationship_id}"],
                    "detail": (
                        f"relationship {relationship_id!r} connects incompatible "
                        f"fields {from_field!r} and {to_field!r}"
                    ),
                }
            )
        target_values = [
            record.get(to_field)
            for record in to_resource.get("records") or []
            if isinstance(record, Mapping) and record.get(to_field) not in (None, "")
        ]
        missing_values = list(
            dict.fromkeys(
                str(record[from_field])
                for record in from_resource.get("records") or []
                if isinstance(record, Mapping)
                and record.get(from_field) not in (None, "")
                and record.get(from_field) not in target_values
            )
        )
        if missing_values:
            findings.append(
                {
                    "code": "semantic.relationship_target_missing",
                    "path": f"$.relationships[{relationship_index}]",
                    "semantic_refs": [f"relationship:{relationship_id}"],
                    "detail": (
                        f"relationship {relationship_id!r} has source values with no "
                        f"target {to_field!r}: {missing_values}"
                    ),
                }
            )
        for detail in _relationship_cardinality_errors(relationship, from_resource, to_resource):
            findings.append({"code": "semantic.relationship_cardinality_invalid",
                             "path": f"$.relationships[{relationship_index}]",
                             "semantic_refs": [f"relationship:{relationship_id}"], "detail": detail})

    for state_index, state in enumerate(document.get("representative_states") or []):
        if not isinstance(state, Mapping):
            continue
        state_id = str(state.get("id") or state_index)
        view = views.get(str(state.get("view_ref") or ""))
        if view is None:
            findings.append({
                "code": "semantic.state_view_missing",
                "path": f"$.representative_states[{state_index}].view_ref",
                "semantic_refs": [f"state:{state_id}"],
                "detail": f"representative state {state_id!r} references unknown view {state.get('view_ref')!r}",
            })
            continue
        resource = resources.get(str(view.get("resource_ref") or ""))
        if resource is None:
            continue
        filters = [
            dict(item)
            for item in state.get("filters") or []
            if isinstance(item, Mapping)
        ]
        fields = {str(field["id"]): field for field in resource["fields"]}
        for predicate_index, predicate in enumerate(filters):
            field = fields.get(str(predicate["field_ref"]))
            other_ref = predicate.get("compare_field_ref")
            other = fields.get(str(other_ref)) if other_ref else None
            detail = ""
            if field is None or (other_ref and other is None):
                detail = "predicate references a field absent from this resource"
            elif field["value_type"] == "multi_choice":
                detail = "predicates on multi_choice fields are unsupported"
            elif other and other["value_type"] != field["value_type"]:
                detail = "predicate compares incompatible field types"
            elif predicate["operator"] in {"lt", "lte", "gt", "gte"} and field["value_type"] not in {"date", "number"}:
                detail = "range predicate requires a date or number field"
            elif not other and not _field_value_is_valid(field, predicate.get("value")):
                if field["value_type"] == "choice":
                    allowed = [option["value"] for option in field.get("options") or []]
                    detail = (
                        "predicate literal must match an exact option.value; "
                        f"allowed values are {allowed!r}"
                    )
                else:
                    detail = (
                        "predicate literal must match the field type and exact "
                        "option.value"
                    )
            if detail:
                findings.append({
                    "code": "semantic.state_predicate_invalid",
                    "path": f"$.representative_states[{state_index}].filters[{predicate_index}]",
                    "semantic_refs": [f"state:{state_id}", f"view:{state['view_ref']}"],
                    "detail": f"state {state_id!r}, field {predicate['field_ref']!r}: {detail}",
                })
        minimum = int(state.get("min_items") or 0)
        maximum = (
            int(state["max_items"])
            if state.get("max_items") is not None
            else None
        )
        empty_fixture = not filters and minimum == 0 and maximum == 0
        matching_records = (
            []
            if empty_fixture
            else _matching_state_records(resource.get("records") or [], scoped_predicates(state, view))
        )
        count = len(matching_records)
        if count < minimum or (maximum is not None and count > maximum):
            expected_range = (
                f">={minimum}" if maximum is None else f"{minimum}..{maximum}"
            )
            findings.append(
                {
                    "code": "semantic.state_fixture_mismatch",
                    "path": f"$.representative_states[{state_index}]",
                    "semantic_refs": [
                        f"state:{state_id}",
                        f"view:{state.get('view_ref')}",
                    ],
                    "detail": (
                        f"representative state {state_id!r} expected "
                        f"{expected_range} matching records but found {count}"
                    ),
                }
            )
        findings.extend(_state_proof_findings(state, view, index=state_index))
    return findings


def _layout_without_default_placement(layout: Mapping[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(dict(layout))
    for region in normalized.get("regions") or []:
        if isinstance(region, dict) and region.get("placement") is None:
            region.pop("placement", None)
    workspace = normalized.get("workspace") or {}
    if workspace.get("browsing") is None:
        workspace.pop("browsing", None)
    return normalized


def _validate_semantic_prototype_v2(
    value: Mapping[str, Any], *, brief: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    document = copy.deepcopy(dict(value))
    document.setdefault("capability_surfaces", [])
    try:
        _validator("webui.semantic.v2.schema.json").validate(document)
    except ValidationError as exc:
        path = ".".join(str(item) for item in exc.absolute_path)
        suffix = f" at {path}" if path else ""
        _fail(f"{exc.message}{suffix}")
    document["layout"] = _layout_without_default_placement(document["layout"])

    related_findings = related_precondition_findings(document, valid_value=_field_value_is_valid)
    if related_findings:
        raise SemanticPrototypeValidationError(related_findings)

    interface_context = (
        brief.get("interface_context")
        if isinstance(brief, Mapping)
        and isinstance(brief.get("interface_context"), Mapping)
        else None
    )
    if interface_context is not None:
        expected_layout = interface_context.get("layout")
        if isinstance(expected_layout, Mapping) and document["layout"] != _layout_without_default_placement(expected_layout):
            _fail(
                "semantic layout must match the accepted Prototype interface context"
            )
        expected_selection = interface_context.get("initial_selection")
        if isinstance(expected_selection, Mapping):
            resource_ref = str(expected_selection["resource_ref"])
            record_id = str(expected_selection["record_id"])
            matching_views = [
                view
                for view in document["views"]
                if str(view.get("resource_ref") or "") == resource_ref
                and str(view.get("role") or "") == "collection"
                and str(view.get("initial_selection_id") or "") == record_id
            ]
            if not matching_views:
                _fail(
                    "semantic initial selection must match the accepted Prototype "
                    f"interface context ({resource_ref}:{record_id})"
                )
        accepted_capabilities = {
            str(item) for item in interface_context.get("capability_refs") or []
        }
        declared_capabilities = {
            str(item["capability_ref"])
            for item in document["capability_surfaces"]
        }
        undeclared = sorted(declared_capabilities - accepted_capabilities)
        if accepted_capabilities and undeclared:
            _fail(
                "semantic capability surfaces are outside the accepted Prototype "
                f"interface context: {undeclared}"
            )
        from .semantic_surfaces import admitted_fixture_surface_refs
        admitted_fixtures = admitted_fixture_surface_refs(brief)
        fixture_caps = {surface["capability_ref"] for surface in document["capability_surfaces"]
                        if surface.get("binding_mode") == "fixture"}
        if fixture_caps - admitted_fixtures:
            _fail("semantic fixture surfaces require the accepted functional workspace profile")
        if set(interface_context.get("functional_surface_refs") or []) - fixture_caps:
            _fail("semantic capability surfaces must include the explicitly accepted functional surfaces")
        if interface_context.get("functional_only") and any(document.get(name) for name in (
                "resources", "views", "commands", "relationships", "representative_states")):
            _fail("semantic resource content is outside the accepted functional-only workspace profile")
        if "visual.sitePreview" in accepted_capabilities and "visual.sitePreview" not in declared_capabilities:
            _fail(
                "semantic capability surfaces must include visual.sitePreview from the "
                "accepted Prototype interface context"
            )

    _normalize_v2_ownership(document, brief=brief)

    resources = _unique(document["resources"], "resource")
    relationships = _unique(document["relationships"], "relationship")
    views = _unique(document["views"], "view")
    from .semantic_action_previews import validate_action_previews
    validate_action_previews(document)
    surfaces = _unique(document["capability_surfaces"], "capability surface")
    if not resources and not surfaces:
        _fail("semantic Prototype requires a resource view or admitted functional surface")
    from .semantic_surfaces import surface_fixture_findings
    surface_findings = surface_fixture_findings(document)
    if interface_context and interface_context.get("authority") == "admitted_prototype_design":
        from .activity_design_proposal import planned_surface_findings, planned_view_findings
        surface_findings += planned_surface_findings(document, interface_context)
        surface_findings += planned_view_findings(document, interface_context)
    if surface_findings:
        raise SemanticPrototypeValidationError(surface_findings)
    commands = _unique(document["commands"], "command")
    states = _unique(document["representative_states"], "state")
    from .semantic_workspace import workspace_layout_findings, workspace_semantic_refs
    from .semantic_activity import activity_layout_findings, activity_semantic_refs
    from .workspace_browsing import browsing_findings
    layout_owners = {
        **{f"view:{key}": value for key, value in views.items()},
        **{f"surface:{key}": value for key, value in surfaces.items()},
    }
    workspace_findings = workspace_layout_findings(document["layout"], layout_owners) + activity_layout_findings(document["layout"], layout_owners, list(commands.values()))
    workspace_findings.extend(browsing_findings(document))
    if workspace_findings:
        raise SemanticPrototypeValidationError(workspace_findings)
    from .semantic_record_copy import record_title_findings
    from .semantic_details import detail_choice_findings
    if detail_findings := record_title_findings(document) + detail_choice_findings(document):
        raise SemanticPrototypeValidationError(detail_findings)
    all_fields: dict[str, dict[str, Any]] = {}
    for resource in resources.values():
        for field in resource["fields"]:
            field_id = str(field["id"])
            if field_id in all_fields and field_id != "id":
                _fail(f"duplicate field id {field_id!r} across resources")
            all_fields[field_id] = dict(field)
    declared_regions = document["layout"].get("regions") or []
    if declared_regions:
        regions = _unique(declared_regions, "layout region")
        unknown_region_refs = sorted(
            {
                str(item["region_role"])
                for item in [*views.values(), *surfaces.values()]
                if str(item["region_role"]) not in regions
            }
        )
        if unknown_region_refs:
            _fail(f"views reference unknown layout regions: {unknown_region_refs}")
        occupied_primary_regions = {
            region_id
            for region_id, region in regions.items()
            if region["role"] in {"main", "collection"}
            and any(
                str(item["region_role"]) == region_id
                for item in [*views.values(), *surfaces.values()]
            )
        }
        primary_regions = [region_id for region_id, region in regions.items() if region["role"] in {"main", "collection"}]
        if len(primary_regions) != 1:
            _fail("explicit semantic layout requires exactly one main or collection region")
        if not occupied_primary_regions:
            _fail("explicit semantic layout requires a populated main or collection region")
        for region_id, region in regions.items():
            sizes = [
                region.get("min_px"),
                region.get("preferred_px"),
                region.get("max_px"),
            ]
            bounded = [int(value) for value in sizes if value is not None]
            if bounded != sorted(bounded):
                _fail(
                    f"layout region {region_id!r} requires min_px <= "
                    "preferred_px <= max_px"
                )
    elif not any(
        str(item["region_role"]) == "primary"
        for item in [*views.values(), *surfaces.values()]
    ):
        _fail("semantic Prototype requires at least one view in the primary region")
    if not declared_regions:
        findings = [
            {
                "code": "semantic.layout_region_unknown",
                "path": f"$.{group}[{index}].region_role",
                "detail": (
                    f"{group} {item['id']!r} targets unknown layout region "
                    f"{item['region_role']!r}; without explicit regions use "
                    "primary, supporting or actions"
                ),
                "semantic_refs": [f"{'view' if group == 'views' else 'surface'}:{item['id']}"],
            }
            for group in ("views", "capability_surfaces")
            for index, item in enumerate(document[group])
            if str(item["region_role"]) not in {"primary", "supporting", "actions"}
        ]
        if findings:
            raise SemanticPrototypeValidationError(findings)

    views_by_resource: dict[str, list[dict[str, Any]]] = {
        resource_id: [] for resource_id in resources
    }
    for view in views.values():
        resource_id = str(view["resource_ref"])
        resource = resources.get(resource_id)
        if resource is None:
            _fail(f"view {view['id']!r} references unknown resource {resource_id!r}")
        resource_fields = {str(item["id"]) for item in resource["fields"]}
        unknown_fields = sorted(set(view["field_refs"]) - resource_fields)
        if unknown_fields:
            _fail(
                f"view {view['id']!r} references fields outside resource "
                f"{resource_id!r}: {unknown_fields}"
            )
        views_by_resource[resource_id].append(view)
        initial_selection_id = view.get("initial_selection_id")
        if initial_selection_id is not None:
            if view["role"] != "collection":
                _fail(
                    f"view {view['id']!r} initial_selection_id requires collection role"
                )
            record_ids = {str(record["id"]) for record in resource["records"]}
            if str(initial_selection_id) not in record_ids:
                _fail(
                    f"view {view['id']!r} initial_selection_id references unknown "
                    f"record {initial_selection_id!r}"
                )
    lookup_only = _lookup_only_resource_ids(document)
    for resource_id, resource_views in views_by_resource.items():
        if resource_id in lookup_only:
            continue
        if not resource_views:
            _fail(f"resource {resource_id!r} has no inspectable view")
        if not any(str(item["role"]) == "collection" for item in resource_views):
            _fail(f"resource {resource_id!r} requires a collection view")

    scope_errors = scope_findings(document, valid_value=_field_value_is_valid) + selection_findings(document)
    if scope_errors:
        _fail(scope_errors[0]['detail'])

    for relationship in relationships.values():
        target = resources.get(relationship["to_resource_ref"], {})
        target_fields = {field["id"]: field for field in target.get("fields") or []}
        for ref in relationship.get("label_field_refs") or []:
            if ref not in target_fields or target_fields[ref]["value_type"] not in FILTER_VALUE_TYPES:
                _fail(f"relationship {relationship['id']!r} label references an unknown or non-scalar target field {ref!r}")
        for side in ("from", "to"):
            resource_id = str(relationship[f"{side}_resource_ref"])
            field_id = str(relationship[f"{side}_field_ref"])
            resource = resources.get(resource_id)
            if resource is None:
                _fail(
                    f"relationship {relationship['id']!r} references unknown "
                    f"resource {resource_id!r}"
                )
            resource_fields = {str(item["id"]) for item in resource["fields"]}
            if field_id not in resource_fields and field_id != "id":
                _fail(
                    f"relationship {relationship['id']!r} references field "
                    f"{field_id!r} outside resource {resource_id!r}"
                )
        relationship = _foreign_key_relationship(relationship)
        from_resource = resources[str(relationship["from_resource_ref"])]
        to_resource = resources[str(relationship["to_resource_ref"])]
        from_field_id = str(relationship["from_field_ref"])
        to_field_id = str(relationship["to_field_ref"])
        from_field = next(
            (
                item
                for item in from_resource["fields"]
                if str(item["id"]) == from_field_id
            ),
            None,
        )
        to_field = next(
            (
                item
                for item in to_resource["fields"]
                if str(item["id"]) == to_field_id
            ),
            None,
        )
        if from_field is not None and not _relationship_field_types_compatible(
            from_field, to_field
        ):
            _fail(
                f"relationship {relationship['id']!r} connects incompatible "
                f"fields {from_field_id!r} and {to_field_id!r}"
            )
        target_values = [
            record.get(to_field_id)
            for record in to_resource["records"]
            if record.get(to_field_id) not in (None, "")
        ]
        missing_values = sorted(
            {
                str(record[from_field_id])
                for record in from_resource["records"]
                if record.get(from_field_id) not in (None, "")
                and record.get(from_field_id) not in target_values
            }
        )
        if missing_values:
            _fail(
                f"relationship {relationship['id']!r} has source values with no "
                f"target {to_field_id!r}: {missing_values}"
            )
        cardinality_errors = _relationship_cardinality_errors(relationship, from_resource, to_resource)
        if cardinality_errors:
            _fail("; ".join(cardinality_errors))

    for resource_id, resource in resources.items():
        resource_views = views_by_resource[resource_id]
        view_ids = {str(item["id"]) for item in resource_views}
        slice_document = {
            "schema": SEMANTIC_PROTOTYPE_SCHEMA,
            "document_id": document["document_id"],
            "brief_ref": document["brief_ref"],
            "brief_digest": document["brief_digest"],
            "title": copy.deepcopy(document["title"]),
            "layout": {"pattern": _legacy_layout_pattern(document["layout"])},
            "resource": copy.deepcopy(resource),
            "views": [_provider_legacy_view(item) for item in resource_views],
            "commands": [
                {
                    key: copy.deepcopy(value)
                    for key, value in item.items()
                    if key not in {"exposure", "related_record_precondition"}
                }
                for item in commands.values()
                if str(item["view_ref"]) in view_ids
            ],
            "representative_states": [
                legacy_state(item, views)
                for item in states.values()
                if str(item["view_ref"]) in view_ids
            ],
            "requirement_bindings": [],
            "capability_gaps": [],
        }
        _validate_semantic_prototype_v1(
            slice_document, brief=None, require_primary=False,
            lookup_only=resource_id in lookup_only,
            record_state_ids=frozenset(str(item["id"]) for item in states.values() if item["proof"]["kind"] == "field_predicate"),
        )

    for index, state in enumerate(states.values()):
        view = views[str(state["view_ref"])]
        findings = _state_proof_findings(state, view, index=index)
        if findings:
            _fail(findings[0]["detail"])

    query_controls = {
        str(control["id"]): dict(control)
        for view in views.values()
        for control in view.get("query_controls") or []
    }
    refs = {
        *workspace_semantic_refs(document["layout"]),
        *activity_semantic_refs(document["layout"]),
        *(f"resource:{identifier}" for identifier in resources),
        *(f"relationship:{identifier}" for identifier in relationships),
        *(f"field:{identifier}" for identifier in all_fields),
        *(f"view:{identifier}" for identifier in views),
        *(f"query:{identifier}" for identifier in query_controls),
        *(f"surface:{identifier}" for identifier in surfaces),
        *(f"command:{identifier}" for identifier in commands),
        *(f"state:{identifier}" for identifier in states),
    }
    bindings: dict[str, set[str]] = {}
    for binding in document["requirement_bindings"]:
        requirement_ref = str(binding["requirement_ref"])
        if requirement_ref in bindings:
            _fail(f"duplicate requirement binding {requirement_ref!r}")
        semantic_refs = {str(item) for item in binding["semantic_refs"]}
        unknown_refs = sorted(semantic_refs - refs)
        if unknown_refs:
            _fail(f"requirement {requirement_ref!r} has unresolved refs {unknown_refs}")
        bindings[requirement_ref] = semantic_refs
    pending_refs: set[tuple[str, str]] = set()
    for item in document.get("automation_requirements") or []:
        requirement_ref = str(item["requirement_ref"])
        identity = (requirement_ref, str(item["reason"]))
        if identity in pending_refs:
            _fail(f"duplicate automation requirement {requirement_ref!r}")
        pending_refs.add(identity)
        if brief is None and not requirement_ref.startswith(("job:", "residual:")):
            _fail("automation requirements may only defer jobs or residual requirements, not UI contracts")
        if not any(ref.startswith(("view:", "state:")) for ref in bindings.get(requirement_ref, set())):
            _fail(f"automation requirement {requirement_ref!r} needs a visible prototype binding")
        if brief is not None:
            eligible = automation_requirement_refs(brief)
            if requirement_ref not in eligible:
                _fail(f"automation requirement {requirement_ref!r} is not an accepted job or residual requirement")

    gap_refs = [str(item["requirement_ref"]) for item in document["capability_gaps"]]
    if len(set(gap_refs)) != len(gap_refs):
        _fail("duplicate capability gap requirement_ref")
    gaps = set(gap_refs)
    overlap = sorted(set(bindings) & gaps)
    if overlap:
        _fail(f"requirements cannot be both bound and capability gaps: {overlap}")

    if brief is not None:
        if document["brief_ref"] != brief.get("brief_id"):
            _fail("brief_ref does not match the supplied Prototype Brief")
        if document["brief_digest"] != brief.get("digest"):
            _fail("brief_digest does not match the supplied Prototype Brief")
        required = _brief_requirement_ids(brief)
        missing = sorted(required - set(bindings) - gaps)
        process_refs = {item["id"] for item in prototype_process_constraints(brief)}
        # Core retains exact source-field/display witnesses after independent
        # admission. They are input-only locators, not extra provider output
        # requirements and cannot be declared capability gaps.
        fact_refs={row['assertion_ref'] for row in (brief.get('task_contract') or {}).get('facts',[])
                   if row.get('assertion_ref')}
        from .semantic_ui_constraints import KINDS
        display_refs={row['assertion_ref'] for row in (brief.get('task_contract') or {}).get('constraints',[])
                      if row.get('assertion_ref') and row['kind'] in KINDS}
        unexpected = sorted((set(bindings)-required-process_refs-fact_refs-display_refs) | (gaps-required-process_refs))
        if missing:
            _fail(f"accepted requirements have no semantic binding or gap: {missing}")
        if unexpected:
            _fail(f"semantic document references unknown requirements: {unexpected}")
        from .semantic_bindings import binding_findings
        findings = binding_findings(document, brief)
        if findings:
            raise SemanticPrototypeValidationError(findings)
    return document


def _merge_locale_dictionaries(
    target: dict[str, dict[str, str]], source: Mapping[str, Any]
) -> None:
    for locale, raw_dictionary in source.items():
        if not isinstance(raw_dictionary, Mapping):
            continue
        dictionary = target.setdefault(str(locale), {})
        for key, raw_text in raw_dictionary.items():
            text = str(raw_text)
            if key in dictionary and dictionary[key] != text:
                _fail(f"localization key {key!r} has conflicting values")
            dictionary[str(key)] = text


def _relationship_cardinality_errors(
    relationship: Mapping[str, Any], source: Mapping[str, Any], target: Mapping[str, Any]
) -> list[str]:
    errors = []
    for side, resource in (("to", target), ("from", source)):
        if side == "from" and relationship["cardinality"] != "one_to_one":
            continue
        values = [record.get(relationship[f"{side}_field_ref"]) for record in resource.get("records") or []]
        values = [value for value in values if value is not None and value != ""]
        if not all(isinstance(value, (str, int, float, bool)) for value in values):
            continue
        keys = [
            ("number" if isinstance(value, (int, float)) and not isinstance(value, bool) else type(value).__name__, value)
            for value in values
        ]
        if len(keys) != len(set(keys)):
            errors.append(f"relationship {relationship['id']!r} requires unique {'target' if side == 'to' else 'source'} values")
    return errors


def _foreign_key_relationship(relationship: Mapping[str, Any]) -> dict[str, Any]:
    """Orient reference operations by declared cardinality, not fixture contents."""
    result = dict(relationship)
    if result["cardinality"] == "many_to_many":
        _fail("many_to_many relationships require an explicit link resource with scalar foreign keys")
    if result["cardinality"] == "one_to_many":
        for name in ("resource_ref", "field_ref"):
            result[f"from_{name}"], result[f"to_{name}"] = result[f"to_{name}"], result[f"from_{name}"]
        # Authored labels describe the original target, not the referenced parent.
        # Its existing collection remains the safe display fallback.
        result["label_field_refs"] = []
        result["cardinality"] = "many_to_one"
    return result


def _prototype_relation_option_fields(
    *,
    resource_id: str,
    resource: dict[str, Any],
    relationships: Sequence[Mapping[str, Any]],
    resources: Mapping[str, Mapping[str, Any]],
    views: Sequence[Mapping[str, Any]],
    project_ref: str | None = None,
    runtime_scope_ref: str | None = None,
) -> dict[str, dict[str, Any]]:
    lookups: dict[str, dict[str, Any]] = {}
    fields = {
        str(item["id"]): item
        for item in resource.get("fields") or []
        if isinstance(item, dict)
    }
    for relationship in relationships:
        relationship = _foreign_key_relationship(relationship)
        if str(relationship.get("from_resource_ref") or "") != resource_id:
            continue
        field = fields.get(str(relationship.get("from_field_ref") or ""))
        target = resources.get(str(relationship.get("to_resource_ref") or ""))
        if field is None or target is None:
            continue
        target_records = [
            dict(item)
            for item in target.get("records") or []
            if isinstance(item, Mapping)
        ]
        target_field_id = str(relationship.get("to_field_ref") or "")
        target_field = next((item for item in target["fields"] if item["id"] == target_field_id), None)
        if not _relationship_field_types_compatible(field, target_field):
            continue
        target_values = [record.get(target_field_id) for record in target_records]
        if any(value in (None, "") for value in target_values):
            continue

        display_field_ids: list[str] = list(relationship.get("label_field_refs") or [])
        target_resource_id = str(relationship.get("to_resource_ref") or "")
        for view in ([] if display_field_ids else views):
            if (
                str(view.get("resource_ref") or "") == target_resource_id
                and str(view.get("role") or "") == "collection"
            ):
                display_field_ids = [
                    str(item)
                    for item in view.get("field_refs") or []
                    if str(item) != target_field_id
                ]
                break
        selected_display_fields: list[str] = []
        for display_field_id in display_field_ids:
            selected_display_fields.append(display_field_id)
            labels = [
                tuple(str(record.get(item) or "") for item in selected_display_fields)
                for record in target_records
            ]
            if not relationship.get("label_field_refs") and len(labels) == len(set(labels)):
                break

        lookups[str(field["id"])] = {
            "optionsDataSource": {"kind": "resourceQuery", "resourceType": _runtime_resource_type(target_resource_id, project_ref, runtime_scope_ref), "query": {"limit": 100}},
            "optionValuePath": target_field_id,
            "optionLabelPaths": selected_display_fields,
        }

        relationship_id = str(relationship.get("id") or "relationship")
        options: list[dict[str, Any]] = []
        for record, target_value in zip(target_records, target_values, strict=True):
            parts = [
                str(record.get(item) or "").strip()
                for item in selected_display_fields
            ]
            label = " / ".join(item for item in parts if item) or str(target_value)
            key_suffix = _runtime_state_identifier(
                str(record.get("id") or target_value), fallback="option"
            )
            options.append(
                {
                    "value": target_value,
                    "label": {
                        "key": f"relationship.{relationship_id}.option.{key_suffix}",
                        **{locale: label for locale in _text_locales(field["label"])},
                    },
                }
            )
        if options:
            field["value_type"] = "choice"
            field["options"] = options
    return lookups


def _normalize_v2_ownership(document: dict[str, Any], *, brief: Mapping[str, Any] | None) -> list[dict]:
    from .semantic_bindings import close_bindings

    resources = {item["id"]: item for item in document["resources"]}
    for resource_id, resource in resources.items():
        _prototype_relation_option_fields(
            resource_id=resource_id, resource=resource, resources=resources,
            relationships=document["relationships"], views=document["views"],
        )
    return close_bindings(document, brief)


def _compile_declared_editor_exposure(
    *,
    document: Mapping[str, Any],
    view: Mapping[str, Any],
    commands: Sequence[Mapping[str, Any]],
    editor: dict[str, Any],
    widgets: list[dict[str, Any]],
    application: dict[str, Any],
    source_map: dict[str, list[str]],
) -> bool:
    """Compile explicit semantic command placement instead of positional toolbars."""

    if not commands or any(not isinstance(command.get("exposure"), Mapping) for command in commands):
        return False
    selection = str(editor["inputs"]["selectedStateKey"])
    surface = str(view.get("surface", "inline"))
    if any(command["exposure"]["placement"] == "details_action" for command in commands):
        from .semantic_details import bind_detail_editor
        selection = f"{selection}__editor_{_digest(view['id'])[7:19]}"
        bind_detail_editor(editor, selection)
        application["desktop"]["pageSchema"].setdefault("initialState", {})[selection] = ""
    collections = [
        item
        for item in document["views"]
        if item.get("resource_ref") == view["resource_ref"] and item.get("role") == "collection"
    ]
    collection_widgets = [
        next((widget for widget in widgets if widget.get("id") == item.get("id")), None)
        for item in collections
    ]
    collection_widgets = [widget for widget in collection_widgets if widget is not None]

    def collection_for(exposures):
        refs = {item.get("collection_view_ref") for item in exposures if item.get("collection_view_ref")}
        if len(refs) > 1:
            raise BuilderWorkflowError("compiled WebUI: editor opener requires one exact collection owner")
        targets = [widget for widget in collection_widgets if not refs or widget["id"] in refs]
        if len(targets) != 1:
            raise BuilderWorkflowError(
                "compiled WebUI: ambiguous command collection owner; declare exposure.collection_view_ref"
            )
        return targets[0]
    modal_id = f"editor-{view['id']}"
    if surface != "inline":
        widgets.remove(editor)
        editor["area"] = "main"
        editor["inputs"]["closeOnSuccess"] = True
        application.setdefault("modals", {})[modal_id] = {
            "title": editor["title"],
            "title_i18n": editor["title_i18n"],
            "presentation": {"kind": "sideSheet" if surface == "side_sheet" else "modal"},
            "schema": {
                "id": modal_id,
                "layout": {
                    "version": 2,
                    "pattern": "task-flow",
                    "density": "comfortable",
                    "contentWidth": "reading",
                    "scroll": "page",
                    "regions": [{
                        "id": "main", "role": "main", "priority": 100, "scroll": "page",
                        "presentation": {"wide": "pane", "compact": "stack"},
                    }],
                    "interaction": {"actions": "adaptive"},
                },
                "widgets": [editor],
            },
        }
        old = f"ui.application.desktop.pageSchema.widgets.@{view['id']}"
        new = f"ui.application.modals.{modal_id}.schema.widgets.@{view['id']}"
        for refs in source_map.values():
            refs[:] = [ref.replace(old, new) if ref == old or ref.startswith(old + ".") else ref for ref in refs]

    form_buttons = {
        str(button.get("id")): button
        for button in editor.get("inputs", {}).get("buttons", [])
        if isinstance(button, Mapping)
    }
    external_openers = 0
    record_openers = 0
    for command in commands:
        command_id = str(command["id"])
        kind = str(command["kind"])
        exposure = command["exposure"]
        placement = str(exposure["placement"])
        presentation = str(exposure["presentation"])
        form_button = form_buttons.get(command_id, {})
        if placement in {"editor_primary", "editor_danger"}:
            if form_button:
                form_button["kind"] = "danger" if placement == "editor_danger" else "primary"
            continue
        if placement == "details_action":
            from .semantic_details import compile_detail_opener
            detail = next(widget for widget in widgets if widget["id"] == exposure["details_view_ref"])
            compile_detail_opener(detail, command, form_button, selection=selection, modal_id=modal_id, source_map=source_map)
            external_openers += 1
            record_openers += 1
            continue
        if not collection_widgets:
            raise BuilderWorkflowError(
                f"command {command_id!r} exposure {placement!r} requires a collection for resource {view['resource_ref']!r}"
            )
        collection = collection_for([exposure])
        label = str(form_button.get("label") or editor.get("title") or command_id)
        button: dict[str, Any] = {
            "id": command_id,
            "label": label,
            **({"label_i18n": copy.deepcopy(form_button["label_i18n"])} if form_button.get("label_i18n") else {}),
            "icon": "add-outline" if kind == "create" else "trash-outline" if kind == "delete" else "create-outline",
        }
        if placement == "row_action" and presentation == "icon":
            button["title"] = label
            button.pop("label", None)
        resource = next(item for item in document["resources"] if item["id"] == view["resource_ref"])
        lock = resource.get("read_only_when") or {}
        if kind != "create" and lock.get("operator") == "not_equals":
            # Both generic table and list row actions support this exact stored
            # record projection. Provider admission remains authoritative; an
            # unavailable operation must not be advertised as a usable opener.
            button.update(whenKey=lock["field_ref"], whenEquals=lock.get("value"))
        from adaos.services.ui_component_contracts import editor_entry_point_target
        is_editor_opener = editor_entry_point_target(command, commands) is not None
        if is_editor_opener:
            # A row action is the record-aware entry point into the editor.  It
            # must not also survive as a submit button inside that editor: doing
            # so turns an innocent "Edit" affordance into a second, partial
            # resource mutation.  The matching editor_primary command is the
            # explicit evidence that this row command is an opener.  Without
            # that sibling we preserve the older direct row-command behaviour.
            editor.get("inputs", {})["buttons"] = [
                item
                for item in editor.get("inputs", {}).get("buttons", [])
                if str(item.get("id") or "") != command_id
            ]
            editor["actions"] = [
                item
                for item in editor.get("actions", [])
                if str(item.get("id") or "") != command_id
            ]
            source_map[f"command:{command_id}"] = []
        input_key = "headerActions" if placement == "collection_header" else "buttons"
        collection.setdefault("inputs", {}).setdefault(input_key, []).append(button)
        event = f"click:{command_id}"
        collection.setdefault("actions", []).append({
            "on": event,
            "type": "updateState",
            "params": {selection: "" if kind == "create" else "$event.id"},
        })
        if surface != "inline":
            collection["actions"].append({
                "on": event, "type": "navigateModal", "params": {"modalId": modal_id},
            })
        source_map.setdefault(f"command:{command_id}", []).append(
            f"ui.application.desktop.pageSchema.widgets.@{collection['id']}.inputs.{input_key}.@{command_id}"
        )
        external_openers += 1
        record_openers += placement == "row_action"
    if surface != "inline" and any(command["kind"] != "create" for command in commands) and not record_openers and collection_widgets:
        # Create clears selection and cannot expose record-bound primary actions.
        # This entry point only selects/opens; it is not a resource mutation.
        collection = collection_for([command.get("exposure") or {} for command in commands if command["kind"] != "create"])
        opener_id = f"open-record-{view['id']}"
        collection.setdefault("inputs", {}).setdefault("buttons", []).append({
            "id": opener_id, "label": editor["title"], "title": editor["title"],
            "label_i18n": copy.deepcopy(editor["title_i18n"]), "icon": "create-outline",
        })
        collection.setdefault("actions", []).extend([
            {"on": f"click:{opener_id}", "type": "updateState", "params": {selection: "$event.id"}},
            {"on": f"click:{opener_id}", "type": "navigateModal", "params": {"modalId": modal_id}},
        ])
        for command in commands:
            if command["kind"] != "create":
                source_map.setdefault(f"command:{command['id']}", []).append(
                    f"ui.application.desktop.pageSchema.widgets.@{collection['id']}.inputs.buttons.@{opener_id}"
                )
        external_openers += 1
        record_openers += 1
    if surface != "inline" and not external_openers:
        raise BuilderWorkflowError(
            f"modal editor {view['id']!r} needs at least one collection_header or row_action command exposure"
        )
    if surface != "inline" and any(command["kind"] != "create" for command in commands) and not record_openers:
        raise BuilderWorkflowError(
            f"modal editor {view['id']!r} has record commands but no selected-record row_action opener"
        )
    return True


def _compile_editor_surfaces(
    document: Mapping[str, Any], webui: dict[str, Any], source_map: dict[str, list[str]],
    dictionaries: dict[str, dict[str, str]],
) -> None:
    application = webui["ui"]["application"]
    widgets = application["desktop"]["pageSchema"]["widgets"]
    for view in document["views"]:
        surface = view.get("surface", "inline")
        if view["role"] != "editor":
            if surface != "inline":
                _fail(f"{view['role']} view {view['id']!r} requires inline surface")
            continue
        editor = next(widget for widget in widgets if widget["id"] == view["id"])
        if draft_field := view.get("draft_selection_field_ref"):
            editor["inputs"].update(
                draftStateKey=f"draft:{view['id']}", draftFields=[draft_field], draftSelectionField=draft_field,
            )
            source_map[f"view:{view['id']}"].append(
                f"ui.application.desktop.pageSchema.widgets.@{view['id']}.inputs.draftSelectionField"
            )
        selection = editor["inputs"]["selectedStateKey"]
        commands = [command for command in document["commands"] if command["view_ref"] == view["id"]]
        if _compile_declared_editor_exposure(
            document=document,
            view=view,
            commands=commands,
            editor=editor,
            widgets=widgets,
            application=application,
            source_map=source_map,
        ):
            continue
        toolbar: dict[str, Any] = {
            "id": f"open-{view['id']}", "area": view["region_role"], "type": "ui.actions",
            "inputs": {"variant": "adaptiveToolbar", "buttons": []}, "actions": [],
        }
        if any(command["kind"] == "create" for command in commands):
            toolbar["inputs"]["buttons"].append(
                {
                    "id": "new",
                    "label": editor["title"],
                    "label_i18n": editor["title_i18n"],
                    "icon": "add-outline",
                }
            )
            toolbar["actions"].append({"on": "click:new", "type": "updateState", "params": {selection: ""}})
        if surface != "inline":
            modal_id = f"editor-{view['id']}"
            if any(command["kind"] != "create" for command in commands):
                toolbar["inputs"]["buttons"].append({"id": "edit", "label": editor["title"], "label_i18n": editor["title_i18n"], "icon": "create-outline", "enabledIf": f"$state.{selection} !== ''"})
            for button in toolbar["inputs"]["buttons"]:
                toolbar["actions"].append({"on": f"click:{button['id']}", "type": "navigateModal", "params": {"modalId": modal_id}})
            widgets.remove(editor)
            editor["area"] = "main"
            editor["inputs"]["closeOnSuccess"] = True
            application.setdefault("modals", {})[modal_id] = {
                "title": editor["title"], "title_i18n": editor["title_i18n"],
                "presentation": {"kind": "sideSheet" if surface == "side_sheet" else "modal"},
                "schema": {
                    "id": modal_id,
                    "layout": {
                        "version": 2,
                        "pattern": "task-flow",
                        "density": "comfortable",
                        "contentWidth": "reading",
                        "scroll": "page",
                        "regions": [
                            {
                                "id": "main",
                                "role": "main",
                                "priority": 100,
                                "scroll": "page",
                                "presentation": {"wide": "pane", "compact": "stack"},
                            }
                        ],
                        "interaction": {"actions": "adaptive"},
                    },
                    "widgets": [editor],
                },
            }
            old = f"ui.application.desktop.pageSchema.widgets.@{view['id']}"
            new = f"ui.application.modals.{modal_id}.schema.widgets.@{view['id']}"
            for refs in source_map.values():
                refs[:] = [ref.replace(old, new) if ref == old or ref.startswith(old + ".") else ref for ref in refs]
        if toolbar["inputs"]["buttons"]:
            collections = [item for item in document["views"] if item["resource_ref"] == view["resource_ref"] and item["role"] == "collection"]
            details = [item for item in document["views"] if item["resource_ref"] == view["resource_ref"] and item["role"] == "details"]
            edit_views = [item for item in document["views"] if item["resource_ref"] == view["resource_ref"] and item["role"] == "editor" and any(command["kind"] != "create" and command["view_ref"] == item["id"] for command in document["commands"])]
            related_context = any(
                item["resource_ref"] != view["resource_ref"]
                and ((item.get("filter") or {}).get("state_ref") == selection
                     or (item.get("selection_filter") or {}).get("source_view_ref") in {collection["id"] for collection in collections})
                for item in document["views"]
            )
            row_activation_allowed = all(
                command["kind"] == "update"
                for command in commands
                if command["kind"] != "create"
            )
            if surface != "inline" and any(button["id"] == "edit" for button in toolbar["inputs"]["buttons"]):
                if details:
                    for detail_view in details:
                        detail_widget = next(widget for widget in widgets if widget["id"] == detail_view["id"])
                        detail_widget.setdefault("actions", []).append({
                            "on": f"click:edit-{view['id']}", "label": editor["title"], "label_i18n": editor["title_i18n"],
                            "type": "navigateModal", "params": {"modalId": modal_id},
                            "enabledIf": f"$state.{selection} !== ''",
                        })
                elif (
                    len(edit_views) == 1
                    and not related_context
                    and row_activation_allowed
                ):
                    for collection_view in collections:
                        collection_widget = next(widget for widget in widgets if widget["id"] == collection_view["id"])
                        collection_widget["actions"].append({"on": "select", "type": "navigateModal", "params": {"modalId": modal_id}})
                if details or (
                    collections
                    and len(edit_views) == 1
                    and not related_context
                    and row_activation_allowed
                ):
                    toolbar["inputs"]["buttons"] = [button for button in toolbar["inputs"]["buttons"] if button["id"] != "edit"]
                    toolbar["actions"] = [action for action in toolbar["actions"] if action["on"] != "click:edit"]
            if not toolbar["inputs"]["buttons"]:
                continue
            if collections:
                first = next(widget for widget in widgets if widget["id"] == collections[0]["id"])
                toolbar["area"] = first["area"]
                widgets.insert(widgets.index(first), toolbar)
            else:
                widgets.append(toolbar)


def _compile_semantic_prototype_v2(
    value: Mapping[str, Any],
    *,
    brief: Mapping[str, Any] | None = None,
    project_ref: str | None = None,
    runtime_scope_ref: str | None = None,
    primary_locale: str | None = None,
    collection_presentations: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    document = _validate_semantic_prototype_v2(value, brief=brief)
    resources = {str(item["id"]): dict(item) for item in document["resources"]}
    views = {str(item["id"]): dict(item) for item in document["views"]}
    commands = {str(item["id"]): dict(item) for item in document["commands"]}
    from .workspace_browsing import browsing_declaration
    browsing = browsing_declaration(document)
    fixture_ref = views[browsing["panes"][0]["view_ref"]]["resource_ref"] if browsing else None
    primary_locale = primary_locale or _brief_primary_locale(brief)
    dictionaries: dict[str, dict[str, str]] = {
        locale: {}
        for locale in _text_locales(
            document["title"], primary_locale=primary_locale
        )
    }
    title, title_i18n = _localized(document["title"], dictionaries)
    widgets: list[dict[str, Any]] = []
    initial_state: dict[str, Any] = {}
    source_map: dict[str, list[str]] = {}
    state_checks: list[dict[str, Any]] = []
    prototype_resources: list[dict[str, Any]] = []
    record_schemas: dict[str, Any] = {}
    resource_policies: dict[str, Any] = {}
    references = [_foreign_key_relationship(item) for item in document["relationships"]]

    for resource_id, resource in resources.items():
        resource_views = [
            item
            for item in document["views"]
            if str(item["resource_ref"]) == resource_id
        ]
        view_ids = {str(item["id"]) for item in resource_views}
        resource_states = [
            item
            for item in document["representative_states"]
            if str(item["view_ref"]) in view_ids
        ]
        resource_commands = [item for item in document["commands"] if str(item["view_ref"]) in view_ids]
        slice_document = {
            "schema": SEMANTIC_PROTOTYPE_SCHEMA,
            "document_id": document["document_id"],
            "brief_ref": document["brief_ref"],
            "brief_digest": document["brief_digest"],
            "title": copy.deepcopy(document["title"]),
            "layout": {"pattern": _legacy_layout_pattern(document["layout"])},
            "resource": copy.deepcopy(resource),
            "views": [_provider_legacy_view(item) for item in resource_views],
            "commands": [
                {
                    key: copy.deepcopy(value)
                    for key, value in item.items()
                    if key not in {"exposure", "related_record_precondition"}
                }
                for item in resource_commands
            ],
            "representative_states": [
                legacy_state(item, views)
                for item in resource_states
            ],
            "requirement_bindings": [],
            "capability_gaps": [],
        }
        lookups = _prototype_relation_option_fields(
            resource_id=resource_id,
            resource=slice_document["resource"],
            relationships=document["relationships"],
            resources=resources,
            views=document["views"],
            project_ref=project_ref,
            runtime_scope_ref=runtime_scope_ref,
        )
        runtime_type = _runtime_resource_type(resource_id, project_ref, runtime_scope_ref)
        policy = {"read_only_when": copy.deepcopy(resource["read_only_when"])} if resource.get("read_only_when") else {}
        related_preconditions = compile_related_preconditions(
            resource_commands, document["relationships"],
            resource_type=lambda identity: _runtime_resource_type(identity, project_ref, runtime_scope_ref),
        )
        details_actions = any((command.get("exposure") or {}).get("placement") == "details_action"
                              for command in resource_commands)
        command_policies = _prototype_command_policies(slice_document["commands"], resource,
                                                       required=bool(related_preconditions) or details_actions)
        if command_policies:
            policy["commands"] = command_policies
        if related_preconditions:
            policy["related_record_preconditions"] = related_preconditions
        relationships = [
            {
                "field_ref": item["from_field_ref"],
                "target_resource_type": _runtime_resource_type(item["to_resource_ref"], project_ref, runtime_scope_ref),
                "target_field_ref": item["to_field_ref"],
                **({"unique_source": True} if item["cardinality"] == "one_to_one" else {}),
            }
            for item in references if item["from_resource_ref"] == resource_id
        ]
        if relationships:
            policy["relationships"] = relationships
        if policy and resource_id != fixture_ref:
            resource_policies[runtime_type] = policy
        if not resource_views:
            validated = _validate_semantic_prototype_v1(slice_document, require_primary=False, lookup_only=True)
            record_schemas[runtime_type] = _prototype_record_schema(validated["resource"])
            prototype_resources.append({
                "resource_ref": resource_id, "resource_type": runtime_type,
                "records": [{**copy.deepcopy(record), "id": "::".join(str(record[key]).strip()
                            for key in resource["identity_field_refs"])} for record in resource["records"]],
            })
            continue
        compiled = _compile_semantic_prototype_v1(
            slice_document,
            brief=None,
            project_ref=project_ref,
            runtime_scope_ref=runtime_scope_ref,
            require_primary=False,
            record_state_ids=frozenset(str(item["id"]) for item in resource_states if item["proof"]["kind"] == "field_predicate"),
            primary_locale=primary_locale,
        )
        page = compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]
        region_by_widget = {
            str(view["id"]): str(view["region_role"])
            for view in resource_views
        }
        region_by_query = {
            f"query-{control['id']}": str(view["region_role"])
            for view in resource_views
            for control in view.get("query_controls") or []
        }
        for widget in page["widgets"]:
            widget_id = str(widget.get("id") or "")
            target_region = region_by_widget.get(widget_id) or region_by_query.get(widget_id)
            if target_region is None and widget_id.startswith("open-"):
                target_region = region_by_widget.get(widget_id.removeprefix("open-"))
            if target_region is not None:
                widget["area"] = target_region
            if widget["type"] == "ui.table" and document["layout"].get("density") == "compact":
                widget["inputs"]["rowDensity"] = "compact"
        if lookups:
            properties = page["meta"]["builder"]["prototype_record_schemas"][runtime_type]["properties"]
            for field in resource["fields"]:
                if field["id"] in lookups:
                    scalar = "number" if field["value_type"] == "number" else "boolean" if field["value_type"] == "boolean" else "string"
                    properties[field["id"]] = {"type": [scalar, "null"]}
            for widget in page["widgets"]:
                display_entries = {
                    "ui.table": "columns", "ui.list": "meta", "item.details": "fields",
                }.get(widget["type"])
                for entry in widget.get("inputs", {}).get(display_entries, []) if display_entries else []:
                    field_id = entry.get("key") or entry.get("path") or entry.get("id")
                    if field_id in lookups:
                        entry.update(copy.deepcopy(lookups[field_id]))
                        target_type = lookups[field_id]["optionsDataSource"]["resourceType"]
                        target_id = next(key for key in resources if _runtime_resource_type(key, project_ref, runtime_scope_ref) == target_type)
                        source_map.setdefault(f"resource:{target_id}", []).append(
                            f"ui.application.desktop.pageSchema.widgets.@{widget['id']}.inputs.{display_entries}.@{field_id}.optionsDataSource.resourceType")
                if widget["type"] != "ui.form":
                    continue
                for field in widget["inputs"]["fields"]:
                    if field["id"] in lookups:
                        field.update(type="dropdown", **copy.deepcopy(lookups[field["id"]]))
                        field.pop("options", None)
                        target_type = lookups[field["id"]]["optionsDataSource"]["resourceType"]
                        target_id = next(identifier for identifier in resources if _runtime_resource_type(identifier, project_ref, runtime_scope_ref) == target_type)
                        source_map.setdefault(f"resource:{target_id}", []).append(
                            f"ui.application.desktop.pageSchema.widgets.@{widget['id']}.inputs.fields.@{field['id']}.optionsDataSource.resourceType")
        widgets.extend(copy.deepcopy(page["widgets"]))
        initial_state.update(copy.deepcopy(page.get("initialState") or {}))
        _merge_locale_dictionaries(dictionaries, compiled["locale_dictionaries"])
        for semantic_ref, runtime_refs in compiled["source_map"].items():
            source_map.setdefault(str(semantic_ref), []).extend(
                str(item) for item in runtime_refs
            )
        proofs = {str(item["id"]): dict(item["proof"]) for item in resource_states}
        for check in compiled["representative_state_checks"]:
            check = copy.deepcopy(dict(check))
            proof = proofs[str(check["state_id"])]
            check["proof"] = proof
            check["observable_runtime_refs"] = copy.deepcopy(
                source_map.get(f"state:{check['state_id']}") or []
            )
            state_checks.append(check)
        if resource_id != fixture_ref:
            record_schemas.update(page["meta"]["builder"]["prototype_record_schemas"])
            prototype_resources.append(
                {
                    "resource_ref": resource_id,
                    "resource_type": _runtime_resource_type(resource_id, project_ref, runtime_scope_ref),
                    "records": copy.deepcopy(compiled["prototype_records"]),
                }
            )

    for relationship in document["relationships"]:
        relationship_ref = f"relationship:{relationship['id']}"
        source_map[relationship_ref] = list(
            dict.fromkeys(
                [
                    *source_map.get(f"field:{relationship['from_field_ref']}", []),
                    *source_map.get(f"field:{relationship['to_field_ref']}", []),
                ]
            )
        )

    region_roles = {
        str(item["region_role"])
        for item in [
            *document["views"],
            *(document.get("capability_surfaces") or []),
        ]
    }
    page_schema = {
        "id": str(document["document_id"]),
        "title": title,
        "title_i18n": title_i18n,
        "layout": _runtime_layout_v2(document, region_roles=region_roles),
        "widgets": widgets,
        "initialState": initial_state,
        "meta": {
            "builder": {
                "semantic_source": SEMANTIC_PROTOTYPE_V2_SCHEMA,
                "prototype_record_schemas": record_schemas,
                "prototype_resource_policies": resource_policies,
                "component_contract": project_component_contract()["provenance"],
                "interaction_contract": webui_interaction_identity(),
                "semantic_digest": _digest(document),
                "brief_ref": document["brief_ref"],
                "relationships": copy.deepcopy(document["relationships"]),
                "capability_gaps": copy.deepcopy(document["capability_gaps"]),
                "acceptance_stage": "prototype",
                "automation_requirements": automation_obligations(document, brief),
                "process_constraints": prototype_process_constraints(brief or {}),
            }
        },
    }
    webui = {
        "schema": "adaos.webui.v1",
        "generated_by": "builder.semantic_compiler.v2",
        "ui": {"application": {"desktop": {"pageSchema": page_schema}}},
    }
    _compile_editor_surfaces(document, webui, source_map, dictionaries)
    from .semantic_query_toolbar import compile_query_toolbars
    compile_query_toolbars(document, webui, source_map)
    compile_query_scopes(document, webui, source_map)
    compile_selection_filters(document, webui, source_map)
    from .semantic_details import compile_detail_choices
    compile_detail_choices(document, webui, source_map)
    from .semantic_media import compile_media
    compile_media(document, webui, prototype_resources, source_map)
    compile_presentations(document, webui, source_map)
    from .semantic_record_copy import compile_record_titles
    compile_record_titles(document, webui, source_map, dictionaries, localize=_localized)
    if collection_presentations:
        widgets_by_id = {widget["id"]: widget for widget in page_schema["widgets"]}
        for view_ref, presentation in sorted(collection_presentations.items()):
            view_id = view_ref.removeprefix("view:")
            view = views.get(view_id) or {}
            if (
                view_ref == view_id
                or view.get("role") != "collection"
                or view.get("presentation") != "table"
            ):
                _fail(f"table presentation choice has no table collection: {view_ref}")
            apply_table_presentation(widgets_by_id[view_id], presentation)
    from .semantic_action_previews import compile_action_previews
    compile_action_previews(document, webui, source_map, dictionaries, localize=_localized)
    project_related_command_availability(webui, resource_policies)
    from .semantic_surfaces import compile_capability_surfaces
    surface_checks = compile_capability_surfaces(
        document, webui, source_map, dictionaries, localize=_localized
    )
    from .semantic_sections import compile_sections
    compile_sections(document, webui, source_map, dictionaries, localize=_localized)
    from .semantic_workspace import (
        NESTED_WORKSPACE_PROFILE, STRUCTURAL_GROUP_PROFILE,
        compile_workspace_layout, has_nested_workspace_groups, has_untitled_workspace_groups,
    )
    compile_workspace_layout(document, webui, source_map, dictionaries, localize=_localized)
    from .semantic_activity import compile_activity_experience
    compile_activity_experience(document, webui, source_map, dictionaries, localize=_localized)
    if (document["layout"].get("workspace") or document["layout"].get("activity")) and "workspace_component_contract" not in page_schema["meta"]["builder"]:
        from adaos.services.ui_component_contracts import project_workspace_component_contract
        if has_nested_workspace_groups(document["layout"].get("workspace")):
            version = NESTED_WORKSPACE_PROFILE
        elif has_untitled_workspace_groups(document["layout"].get("workspace")):
            version = STRUCTURAL_GROUP_PROFILE
        else:
            version = "1.3.0" if document["layout"].get("activity") else "1.1.0"
        page_schema["meta"]["builder"]["workspace_component_contract"] = project_workspace_component_contract(version)["provenance"]
    for check in surface_checks:
        check["observable_runtime_refs"] = copy.deepcopy(source_map.get(f"surface:{check['surface_ref']}") or [])
    for check in state_checks:
        check["observable_runtime_refs"] = copy.deepcopy(source_map.get(f"state:{check['state_id']}") or [])
    try:
        _validator("webui.v1.schema.json").validate(webui)
    except ValidationError as exc:
        path = ".".join(str(item) for item in exc.absolute_path)
        suffix = f" at {path}" if path else ""
        _fail(f"compiled WebUI is invalid{suffix}: {exc.message}")
    validation = validate_webui_capabilities(webui)
    if not validation.get("ok"):
        _fail(
            "compiled WebUI failed capability validation: "
            + json.dumps(validation.get("findings") or [], ensure_ascii=False)
        )

    views_by_ref = {f"view:{identifier}": view for identifier, view in views.items()}
    queries_by_view = {
        str(view["id"]): [
            f"query:{control['id']}" for control in view.get("query_controls") or []
        ]
        for view in document["views"]
    }
    binding_expansions: dict[str, list[str]] = {}
    requirement_map: dict[str, list[str]] = {}
    for item in document["requirement_bindings"]:
        requirement_ref = str(item["requirement_ref"])
        explicit_refs = {str(ref) for ref in item["semantic_refs"]}
        expanded_refs = set(explicit_refs)
        for semantic_ref in explicit_refs:
            view = views_by_ref.get(semantic_ref)
            if view is None:
                continue
            expanded_refs.update(f"field:{field_id}" for field_id in view["field_refs"])
            expanded_refs.update(queries_by_view.get(str(view["id"]), []))
            expanded_refs.update(
                f"command:{command_id}"
                for command_id, command in commands.items()
                if command["view_ref"] == view["id"]
            )
        derived_refs = sorted(expanded_refs - explicit_refs)
        if derived_refs:
            binding_expansions[requirement_ref] = derived_refs
        requirement_map[requirement_ref] = sorted(
            {
                runtime_ref
                for semantic_ref in expanded_refs
                for runtime_ref in source_map.get(semantic_ref, [])
            }
        )
    unresolved_runtime = sorted(
        requirement_ref
        for requirement_ref, runtime_refs in requirement_map.items()
        if not runtime_refs
    )
    if unresolved_runtime:
        _fail(f"requirements compile to no runtime nodes: {unresolved_runtime}")

    result = {
        "schema": SEMANTIC_COMPILE_RESULT_SCHEMA,
        "semantic_digest": _digest(document),
        "semantic_document": copy.deepcopy(document),
        "webui": webui,
        "locale_dictionaries": dictionaries,
        "prototype_resources": prototype_resources,
        "representative_state_checks": state_checks,
        "source_map": source_map,
        "requirement_runtime_map": requirement_map,
        "binding_expansions": binding_expansions,
        "component_contract": project_component_contract()["provenance"],
        "contract_lowering": lowering_receipt(document, webui),
        "capability_gaps": copy.deepcopy(document["capability_gaps"]),
        "automation_requirements": automation_obligations(document, brief),
        "process_constraints": prototype_process_constraints(brief or {}),
        "validation": validation,
    }
    if surface_checks:
        result["representative_surface_checks"] = surface_checks
    if len(prototype_resources) == 1:
        result["prototype_records"] = copy.deepcopy(
            prototype_resources[0]["records"]
        )
    if collection_presentations:
        result["collection_presentations"] = dict(collection_presentations)
    return result


def validate_semantic_prototype(
    value: Mapping[str, Any], *, brief: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    if value.get("schema") == SEMANTIC_PROTOTYPE_V2_SCHEMA:
        return _validate_semantic_prototype_v2(value, brief=brief)
    return _validate_semantic_prototype_v1(value, brief=brief)


def normalize_semantic_prototype_candidate(
    value: Mapping[str, Any], *, brief: Mapping[str, Any]
) -> dict[str, Any]:
    if 'preserve_baseline' in value:
        _fail('A preservation constructor requires full compilation with its exact Core baseline')
    if value.get("schema") != SEMANTIC_PROTOTYPE_CANDIDATE_V2_SCHEMA:
        return _normalize_semantic_prototype_candidate_v1(value, brief=brief)
    from .semantic_record_copy import validate_record_copy_candidate
    validate_record_copy_candidate(value, brief)
    from .semantic_construction import lower_constructions
    value, _ = lower_constructions(value, brief, semantic_prototype_candidate_contract(version="v2"))
    from .prototype_context import expand_prototype_requirement_aliases
    candidate, _ = _canonicalize_semantic_prototype_candidate_v2(expand_prototype_requirement_aliases(value, brief))
    return _validate_semantic_prototype_v2(
        _lower_semantic_prototype_candidate_v2(candidate, brief=brief), brief=brief
    )


def _compile_semantic_prototype_v2_graph(
    value: Mapping[str, Any],
    *,
    brief: Mapping[str, Any] | None = None,
    project_ref: str | None = None,
    runtime_scope_ref: str | None = None,
    primary_locale: str | None = None,
    collection_presentations: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compile semantic v2 through its canonical, lossless Core graph.

    The graph projection is intentionally representation-only in the
    harmonization slice: provider prompts, semantic vocabulary and WebUI
    lowering stay unchanged so parity can be measured against retained runs.
    """
    from .semantic_graph_model import (
        semantic_document_to_graph,
        semantic_graph_receipt,
        semantic_graph_to_document,
    )

    # Preserve the existing semantic-v2 normalization boundary (currently the
    # optional capability_surfaces default) before projecting the graph.
    validated = _validate_semantic_prototype_v2(value, brief=brief)
    from .task_acceptance import task_candidate_findings, task_acceptance_receipt
    task_findings = task_candidate_findings(validated, brief)
    if task_findings:
        raise SemanticPrototypeValidationError(task_findings)
    graph = semantic_document_to_graph(validated, brief=brief)
    canonical = semantic_graph_to_document(graph, brief=brief)
    result = _compile_semantic_prototype_v2(
        canonical,
        brief=brief,
        project_ref=project_ref,
        runtime_scope_ref=runtime_scope_ref,
        primary_locale=primary_locale,
        collection_presentations=collection_presentations,
    )
    if result.get("semantic_document") != canonical:
        _fail("semantic graph compiler changed the canonical source")
    result["semantic_graph_receipt"] = {
        **semantic_graph_receipt(graph),
        "compiler_route": "semantic_graph.v1",
    }
    task_acceptance = task_acceptance_receipt(canonical, brief)
    if task_acceptance:
        result["task_acceptance"] = task_acceptance
    return result


def compile_semantic_prototype(
    value: Mapping[str, Any],
    *,
    brief: Mapping[str, Any] | None = None,
    project_ref: str | None = None,
    runtime_scope_ref: str | None = None,
    primary_locale: str | None = None,
    collection_presentations: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if primary_locale is not None and primary_locale not in INTERFACE_LOCALES:
        _fail("primary_locale must be a supported interface language")
    if value.get("schema") == SEMANTIC_PROTOTYPE_V2_SCHEMA:
        return _compile_semantic_prototype_v2_graph(
            value, brief=brief, project_ref=project_ref, primary_locale=primary_locale,
            runtime_scope_ref=runtime_scope_ref, collection_presentations=collection_presentations,
        )
    if collection_presentations:
        _fail("collection presentation choices require semantic v2")
    return _compile_semantic_prototype_v1(
        value, brief=brief, project_ref=project_ref, runtime_scope_ref=runtime_scope_ref
    )


def compile_semantic_prototype_candidate(
    value: Mapping[str, Any],
    *,
    brief: Mapping[str, Any],
    project_ref: str | None = None,
    runtime_scope_ref: str | None = None,
    previous: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from .prototype_context import expand_prototype_requirement_aliases
    from .activity_design_proposal import bind_candidate_layout
    from .semantic_record_copy import validate_record_copy_candidate
    validate_record_copy_candidate(value, brief)
    value, layout_normalizations = bind_candidate_layout(value, brief)

    if value.get('schema')==SEMANTIC_PROTOTYPE_CANDIDATE_V2_SCHEMA and 'preserve_baseline' in value:
        from .semantic_preservation import compile_preservation_candidate
        return compile_preservation_candidate(value,brief=brief,previous=previous,
            project_ref=project_ref,runtime_scope_ref=runtime_scope_ref)

    construction_receipts = []
    if value.get("schema") == SEMANTIC_PROTOTYPE_CANDIDATE_V2_SCHEMA:
        from .semantic_construction import lower_constructions
        value, construction_receipts = lower_constructions(
            value, brief, semantic_prototype_candidate_contract(version="v2"))
    expanded = expand_prototype_requirement_aliases(value, brief)
    alias_normalizations = list(layout_normalizations)
    if expanded != value:
        def bound_refs(candidate, group):
            rows = candidate.get(group)
            return [row.get('requirement_ref') for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []

        alias_normalizations.append({
            'kind': 'canonical_requirement_aliases',
            'from': {group: bound_refs(value, group)
                     for group in ('requirement_bindings', 'capability_gaps')},
            'to': {group: bound_refs(expanded, group)
                   for group in ('requirement_bindings', 'capability_gaps')},
            'target': '$.requirement_bindings|$.capability_gaps',
        })
    value = expanded
    if value.get("schema") != SEMANTIC_PROTOTYPE_CANDIDATE_V2_SCHEMA:
        result = _compile_semantic_prototype_candidate_v1(
            value, brief=brief, project_ref=project_ref, runtime_scope_ref=runtime_scope_ref
        )
        if alias_normalizations:
            result['normalizations'] = alias_normalizations + result.get('normalizations', [])
        return result
    retained_document = (previous or {}).get("document") or {}
    candidate, normalizations = _canonicalize_semantic_prototype_candidate_v2(
        value, retained_resources=retained_document.get("resources") or (),
    )
    normalizations = construction_receipts + alias_normalizations + normalizations
    normalizations.extend(_normalize_v2_explicit_view_intent(candidate))
    normalizations.extend(
        _apply_interface_region_content_budgets(candidate, brief=brief)
    )
    requirement_findings = _requirement_contract_findings(candidate, brief=brief)
    try:
        semantic_document = _lower_semantic_prototype_candidate_v2(
            candidate, brief=brief
        )
        normalizations.extend(_normalize_v2_ownership(semantic_document, brief=brief))
        model_findings = _semantic_v2_model_findings(semantic_document)
        model_findings.extend(presentation_findings(semantic_document))
        model_findings.extend(scope_findings(semantic_document, valid_value=_field_value_is_valid))
        model_findings.extend(selection_findings(semantic_document))
        from .semantic_bindings import binding_findings
        model_findings.extend(binding_findings(semantic_document, brief))
        from .task_acceptance import task_candidate_findings
        model_findings.extend(task_candidate_findings(semantic_document, brief, previous=previous))
        from .workspace_browsing import shortcut_findings
        model_findings.extend(shortcut_findings(semantic_document, brief))
        model_findings.extend(retained_related_precondition_findings(previous, semantic_document))
        from .semantic_reaffirmation import candidate_findings as reaffirmation_findings
        model_findings.extend(reaffirmation_findings(semantic_document, brief, previous))
        preservation_scope = None
        if previous is not None:
            from .task_preservation import fixture_revision_findings
            preservation_findings, preservation_scope = fixture_revision_findings(previous, semantic_document, brief)
            model_findings.extend(preservation_findings)
        if model_findings or requirement_findings:
            raise SemanticPrototypeValidationError(
                [*model_findings, *requirement_findings]
            )
        from .source_field_bindings import normalize_fact_bindings
        normalizations.extend(normalize_fact_bindings(semantic_document,brief,previous=previous))
        from .semantic_ui_constraints import normalize_display_bindings
        normalizations.extend(normalize_display_bindings(semantic_document,brief,previous=previous))
        normalizations.append(
            {
                "kind": "authoritative_brief_provenance",
                "from": "Prototype Brief",
                "to": str(semantic_document["brief_ref"]),
                "target": "$.brief_ref|$.brief_digest",
            }
        )
        result = _compile_semantic_prototype_v2_graph(
            semantic_document,
            brief=brief,
            project_ref=project_ref,
            runtime_scope_ref=runtime_scope_ref,
        )
    except BuilderWorkflowError as exc:
        if isinstance(exc, SemanticPrototypeValidationError):
            raise
        prefix = "invalid semantic Prototype: "
        detail = str(exc)
        if detail.startswith(prefix):
            detail = detail[len(prefix) :]
        matching_finding = next(
            (
                item
                for item in requirement_findings
                if str(item.get("detail") or "") == detail
            ),
            None,
        )
        findings = [
            copy.deepcopy(matching_finding)
            if matching_finding is not None
            else {
                "code": "semantic.compiler_contract_invalid" if detail.startswith("compiled WebUI") else "semantic.validation_failed",
                "path": "$",
                "detail": detail,
            }
        ]
        findings.extend(
            item
            for item in requirement_findings
            if str(item.get("detail") or "") != detail
        )
        raise SemanticPrototypeValidationError(findings) from exc
    result["semantic_document"] = result.get("semantic_document", semantic_document)
    result["normalizations"] = normalizations
    if preservation_scope:
        result['preservation_receipt'] = {'schema':'adaos.builder.fixture_preservation_receipt.v1',
            'status':'passed','write_scope':preservation_scope,'candidate_digest':result['semantic_digest'],
            'model_certified':False}
    from .task_acceptance import task_acceptance_receipt
    acceptance = task_acceptance_receipt(result["semantic_document"], brief)
    if acceptance:
        result["task_acceptance"] = acceptance
    return result


__all__ = [
    "SEMANTIC_COMPILE_RESULT_SCHEMA",
    "SEMANTIC_PROTOTYPE_CANDIDATE_SCHEMA",
    "SEMANTIC_PROTOTYPE_CANDIDATE_V2_SCHEMA",
    "SEMANTIC_PROTOTYPE_SCHEMA",
    "SEMANTIC_PROTOTYPE_V2_SCHEMA",
    "SemanticPrototypeValidationError",
    "compile_semantic_prototype_candidate",
    "compile_semantic_prototype",
    "normalize_semantic_prototype_candidate",
    "semantic_prototype_candidate_contract",
    "semantic_prototype_provider_contract",
    "semantic_prototype_contract",
    "validate_semantic_prototype",
]
