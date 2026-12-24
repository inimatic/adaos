"""Fail-closed acceptance evidence for executable Builder prototypes."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from jsonschema import Draft202012Validator, ValidationError

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.resources.prototype import prototype_webui_digest
from adaos.services.ui_capabilities import evaluate_ui_request
from adaos.services.ui_widget_inputs import flatten_widgets

from .cbs_intent import validate_cbs_intent
from .errors import BuilderWorkflowError
from .prototype_stage import (
    prototype_automation_requirements,
    prototype_builder_metadata,
    prototype_cbs_intent,
)


PROTOTYPE_ACCEPTANCE_SCHEMA = "adaos.builder.prototype_acceptance.v1"


class UnresolvedPrototypeCapabilities(BuilderWorkflowError):
    def __init__(self, gaps: Sequence[Mapping[str, Any]]) -> None:
        super().__init__("prototype acceptance has unresolved platform capability gaps")
        self.gaps = gaps


def _schema(name: str) -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "abi" / name
    return json.loads(path.read_text(encoding="utf-8"))


def _validate(name: str, value: Mapping[str, Any], *, label: str) -> None:
    try:
        Draft202012Validator(_schema(name)).validate(dict(value))
    except (OSError, json.JSONDecodeError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            location = ".".join(str(item) for item in exc.absolute_path)
            suffix = f" at {location}" if location else ""
            message = f"{exc.message}{suffix}"
        else:
            message = str(exc)
        raise BuilderWorkflowError(f"invalid {label}: {message}") from exc


def _required_behavior_ids(
    evaluation: Mapping[str, Any], webui: Mapping[str, Any]
) -> set[str]:
    qualification = (
        evaluation.get("qualification")
        if isinstance(evaluation.get("qualification"), Mapping)
        else {}
    )
    requirements = (
        qualification.get("requirements")
        if isinstance(qualification.get("requirements"), Mapping)
        else {}
    )
    required = {"render.ready"}
    if requirements.get("component_type") == "collection.board":
        required.update({"board.lanes", "board.select"})
    if requirements.get("drag_drop") is True:
        required.update({"board.move", "board.move.alternative"})
    application = dict(dict(webui.get("ui") or {}).get("application") or {})
    page_schemas = [
        dict(dict(application.get("desktop") or {}).get("pageSchema") or {})
    ]
    page_schemas.extend(
        dict(dict(modal or {}).get("schema") or {})
        for modal in dict(application.get("modals") or {}).values()
        if isinstance(modal, Mapping)
    )
    if any(
        str(widget.get("type") or "") == "ui.list"
        and dict(dict(widget.get("inputs") or {}).get("reorder") or {}).get("enabled") is True
        for page in page_schemas
        for widget in flatten_widgets(page.get("widgets"))
        if isinstance(widget, Mapping)
    ):
        required.update({"list.move", "list.move.alternative"})
    if requirements.get("resource_query") is True:
        required.update({"resource.query", "resource.filter"})
    required.update(
        f"resource.{operation}"
        for operation in requirements.get("operation_kinds") or []
        if str(operation).strip()
    )
    return required


def _checks(
    values: Sequence[Mapping[str, Any]],
    *,
    required: set[str],
) -> list[dict[str, Any]]:
    checks = [copy.deepcopy(dict(item)) for item in values]
    identifiers = [str(item.get("id") or "").strip() for item in checks]
    if len(identifiers) != len(set(identifiers)):
        raise BuilderWorkflowError("prototype behavior check ids must be unique")
    failed = sorted(
        identifier
        for identifier, item in zip(identifiers, checks, strict=True)
        if not identifier
        or str(item.get("status") or "").strip().lower() != "passed"
        or not [str(ref).strip() for ref in item.get("evidence_refs") or [] if str(ref).strip()]
    )
    if failed:
        raise BuilderWorkflowError(
            "prototype behavior checks require passed evidence: " + ", ".join(failed)
        )
    missing = sorted(required - set(identifiers))
    if missing:
        raise BuilderWorkflowError(
            "prototype acceptance is missing behavior evidence: " + ", ".join(missing)
        )
    return checks


def _visual_checks(values: Sequence[Mapping[str, Any]], *, require_coverage: bool = True) -> list[dict[str, Any]]:
    from .viewport_policy import review_viewport_profile

    checks = [copy.deepcopy(dict(item)) for item in values]
    breakpoints = {str(item.get("breakpoint") or "").strip(): item for item in checks}
    missing = sorted({"compact", "wide"} - set(breakpoints))
    if missing and require_coverage:
        raise BuilderWorkflowError(
            "prototype acceptance is missing visual evidence: " + ", ".join(missing)
        )
    if "medium" in breakpoints or not require_coverage:
        for key, check in breakpoints.items():
            viewport = dict(check.get("viewport") or {})
            if review_viewport_profile(viewport.get("width"), viewport.get("height")) != key:
                raise BuilderWorkflowError(f"prototype visual evidence does not cover the {key} layout")
    else:
        # Older delegated evidence used two reference widths.
        compact_width = int(dict(breakpoints["compact"].get("viewport") or {}).get("width") or 0)
        wide_width = int(dict(breakpoints["wide"].get("viewport") or {}).get("width") or 0)
        if compact_width > 768 or wide_width < 1024 or compact_width >= wide_width:
            raise BuilderWorkflowError("prototype visual evidence does not cover compact and wide layouts")
    return checks


def _evaluate_prototype(
    *,
    webui: Mapping[str, Any],
    request: str,
    prototype_records: Sequence[Mapping[str, Any]] | None = None,
    prototype_resource_snapshots: Sequence[Mapping[str, Any]] | None = None,
    locale_dictionaries: Mapping[str, Mapping[str, Any]] | None = None,
    domain_packs: Sequence[str] | None = None,
    intent: Mapping[str, Any] | None = None,
    prototype_brief: Mapping[str, Any] | None = None,
    meaning_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:

    from .prototype_stage import is_initial_canvas

    _validate("webui.v1.schema.json", webui, label="prototype WebUI")
    if is_initial_canvas(webui):
        raise BuilderWorkflowError("The initial canvas has no authored prototype to review")
    if gaps := prototype_builder_metadata(webui).get("capability_gaps"):
        raise UnresolvedPrototypeCapabilities(gaps)
    if any(value is not None for value in (intent, prototype_brief, meaning_evidence)) and not all(
        value is not None for value in (intent, prototype_brief, meaning_evidence)
    ):
        raise BuilderWorkflowError('Semantic acceptance requires the complete retained meaning')
    if meaning_evidence is not None:
        from .task_spec import compile_task_spec
        compile_task_spec(intent, prototype_brief)
        if (meaning_evidence.get('brief_ref') != prototype_brief['brief_id']
                or meaning_evidence.get('brief_digest') != prototype_brief['digest']
                or meaning_evidence.get('intent_ref') != intent['intent_id']
                or meaning_evidence.get('intent_digest') != intent['digest']
                or request != intent['statement']):
            raise BuilderWorkflowError('Semantic acceptance meaning identity mismatch')
    evaluation = evaluate_ui_request(
        request,
        webui,
        prototype_records=prototype_records,
        prototype_resources=prototype_resource_snapshots,
        locale_dictionaries=locale_dictionaries,
        domain_packs=domain_packs,
        **({'intent': intent, 'prototype_brief': prototype_brief} if meaning_evidence is not None else {}),
    )
    if not bool(evaluation.get("ok")):
        failures = [
            str(item.get("id") or item.get("code") or "unknown")
            for item in [
                *list(evaluation.get("postconditions") or []),
                *list(evaluation.get("capability_gaps") or []),
                *list(dict(evaluation.get("capability_validation") or {}).get("findings") or []),
            ]
            if isinstance(item, Mapping)
            and (item.get("ok") is False or item.get("severity") == "error" or "code" in item)
        ]
        raise BuilderWorkflowError(
            "prototype does not satisfy its qualified request"
            + (": " + ", ".join(failures) if failures else "")
        )
    return evaluation


def _review_evaluation(inputs: Mapping[str, Any]) -> dict[str, Any]:
    return _evaluate_prototype(**{key: inputs[key] for key in (
        "webui", "request", "prototype_records", "prototype_resource_snapshots", "locale_dictionaries",
        "domain_packs", "intent", "prototype_brief", "meaning_evidence",
    ) if key in inputs})


def prototype_review_checklist(inputs: Mapping[str, Any]) -> list[str]:
    """List the behavior to exercise on the current edition."""
    return sorted(_required_behavior_ids(_review_evaluation(inputs), inputs["webui"]))


def assess_prototype(
    *,
    project_ref: str,
    change_id: str,
    revision: str,
    webui: Mapping[str, Any],
    request: str,
    reviewer: Mapping[str, Any],
    behavior_checks: Sequence[Mapping[str, Any]],
    visual_checks: Sequence[Mapping[str, Any]],
    prototype_records: Sequence[Mapping[str, Any]] | None = None,
    prototype_resources: Sequence[Mapping[str, Any]] | None = None,
    prototype_resource_snapshots: Sequence[Mapping[str, Any]] | None = None,
    locale_dictionaries: Mapping[str, Mapping[str, Any]] | None = None,
    domain_packs: Sequence[str] | None = None,
    intent: Mapping[str, Any] | None = None,
    prototype_brief: Mapping[str, Any] | None = None,
    meaning_evidence: Mapping[str, Any] | None = None,
    owner_review_ref: str | None = None,
) -> dict[str, Any]:
    """Validate observations against the executable prototype without recording a verdict."""
    evaluation = _evaluate_prototype(webui=webui, request=request, prototype_records=prototype_records,
        prototype_resource_snapshots=prototype_resource_snapshots, locale_dictionaries=locale_dictionaries,
        domain_packs=domain_packs, intent=intent, prototype_brief=prototype_brief, meaning_evidence=meaning_evidence)
    checks = _checks(behavior_checks, required=set() if owner_review_ref else _required_behavior_ids(evaluation, webui))
    visuals = _visual_checks(visual_checks, require_coverage=not owner_review_ref)
    cbs_intent = prototype_cbs_intent(webui)
    if cbs_intent is not None:
        cbs_intent = validate_cbs_intent(cbs_intent)
    payload: dict[str, Any] = {
        "project_ref": str(project_ref).strip(),
        "change_id": str(change_id).strip(),
        "revision": str(revision).strip(),
        "webui_digest": prototype_webui_digest(webui),
        "request_digest": canonical_payload_digest({"request": str(request)}),
        "reviewer": copy.deepcopy(dict(reviewer)),
        "automation_requirements": prototype_automation_requirements(webui),
        "deterministic_evaluation": copy.deepcopy(dict(evaluation)),
        "prototype_resources": [
            copy.deepcopy(dict(item)) for item in prototype_resources or [] if isinstance(item, Mapping)
        ],
        "behavior_checks": checks,
        "visual_checks": visuals,
    }
    if cbs_intent is not None:
        payload["cbs_intent"] = cbs_intent
    if owner_review_ref:
        payload["owner_review_ref"] = owner_review_ref
    if meaning_evidence is not None:
        payload['admitted_meaning'] = copy.deepcopy(dict(meaning_evidence))
    schema = _schema("builder.prototype_acceptance.v1.schema.json")
    try:
        Draft202012Validator({**schema, "required": [key for key in schema["required"] if key not in {
            "schema", "acceptance_id", "accepted_at", "decision", "digest"}]}).validate(payload)
    except ValidationError as exc:
        location = ".".join(str(item) for item in exc.absolute_path)
        raise BuilderWorkflowError(f"Invalid prototype review evidence at {location}: {exc.message}") from exc
    return payload


def acceptance_from_assessment(assessment: Mapping[str, Any], *, acceptance_id: str,
                               accepted_at: str | None = None) -> dict[str, Any]:
    payload = {**copy.deepcopy(dict(assessment)), "schema": PROTOTYPE_ACCEPTANCE_SCHEMA,
               "acceptance_id": str(acceptance_id).strip(), "decision": "accepted",
               "acceptance_stage": "prototype", "accepted_at": str(accepted_at or datetime.now(timezone.utc).isoformat()).strip()}
    payload["digest"] = canonical_payload_digest(payload)
    _validate(
        "builder.prototype_acceptance.v1.schema.json",
        payload,
        label="prototype acceptance",
    )
    return payload


def build_prototype_acceptance(*, acceptance_id: str, accepted_at: str | None = None, **inputs) -> dict[str, Any]:
    """Build acceptance only after deterministic, behavioral, and visual checks pass."""
    return acceptance_from_assessment(assess_prototype(**inputs), acceptance_id=acceptance_id, accepted_at=accepted_at)


def admit_prototype_acceptance(
    value: Mapping[str, Any],
    *,
    expected_project_ref: str,
    expected_change_id: str,
    expected_revision: str,
    expected_webui_digest: str,
    expected_prototype_resources: Sequence[Mapping[str, Any]] | None = None,
    expected_automation_requirements: Sequence[Mapping[str, Any]] | None = None,
    expected_cbs_intent: Mapping[str, Any] | None = None,
    expected_admitted_meaning: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify immutable acceptance identity before crossing the Automation gate."""

    acceptance = copy.deepcopy(dict(value))
    _validate(
        "builder.prototype_acceptance.v1.schema.json",
        acceptance,
        label="prototype acceptance",
    )
    supplied_digest = str(acceptance.get("digest") or "")
    unsigned = copy.deepcopy(acceptance)
    unsigned.pop("digest", None)
    if supplied_digest != canonical_payload_digest(unsigned):
        raise BuilderWorkflowError("prototype acceptance digest does not match its evidence")
    expected = {
        "project_ref": expected_project_ref,
        "change_id": expected_change_id,
        "revision": expected_revision,
        "webui_digest": expected_webui_digest,
    }
    mismatches = [
        key for key, expected_value in expected.items() if str(acceptance.get(key) or "") != str(expected_value)
    ]
    if mismatches:
        raise BuilderWorkflowError(
            "prototype acceptance is stale or belongs to another Change: " + ", ".join(mismatches)
        )
    if expected_admitted_meaning is not None and canonical_payload_digest(
        acceptance.get('admitted_meaning')
    ) != canonical_payload_digest(dict(expected_admitted_meaning)):
        raise BuilderWorkflowError('prototype acceptance is stale: admitted_meaning')
    if expected_prototype_resources is not None:
        actual_resources = list(acceptance.get("prototype_resources") or [])
        expected_resources = [dict(item) for item in expected_prototype_resources]
        if canonical_payload_digest(actual_resources) != canonical_payload_digest(expected_resources):
            raise BuilderWorkflowError("prototype acceptance is stale: prototype_resources")
    if not bool(dict(acceptance.get("deterministic_evaluation") or {}).get("ok")):
        raise BuilderWorkflowError("prototype acceptance contains a failed deterministic evaluation")
    if expected_automation_requirements is not None and canonical_payload_digest(
        acceptance.get("automation_requirements") or []
    ) != canonical_payload_digest(list(expected_automation_requirements)):
        raise BuilderWorkflowError("prototype acceptance lost or changed automation requirements")
    if expected_cbs_intent is not None:
        actual_intent = acceptance.get("cbs_intent")
        if not isinstance(actual_intent, Mapping) or canonical_payload_digest(
            validate_cbs_intent(actual_intent)
        ) != canonical_payload_digest(validate_cbs_intent(expected_cbs_intent)):
            raise BuilderWorkflowError("prototype acceptance lost or changed CBS intent")
    return acceptance


__all__ = [
    "PROTOTYPE_ACCEPTANCE_SCHEMA",
    "admit_prototype_acceptance",
    "build_prototype_acceptance",
]
