from __future__ import annotations

import copy
from collections import OrderedDict
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping
import threading

from jsonschema import Draft202012Validator

from adaos.services import conversation_store
from adaos.services.pending_action_review import (
    bound_review, read_owner_review, review_schema_identity, validate_review,
)


PROJECTION_SCHEMA = "adaos.pending_action.projection.v1"
_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "abi" / "pending_action.projection.v1.schema.json"
_STATUS_MAP = {
    "created": "awaiting_decision",
    "projected": "awaiting_decision",
    "awaiting_input": "awaiting_decision",
    "partially_answered": "awaiting_decision",
    "answered": "decision_recorded",
    "validation_failed": "decision_rejected",
    "accepted": "dispatch_pending",
    "completed": "succeeded",
    "expired": "expired",
    "cancelled": "cancelled",
    "superseded": "superseded",
}
_OUTCOME_STATUSES = {"succeeded", "failed", "input_required", "outcome_unknown", "cancelled"}
_PROJECTION_CACHE: OrderedDict[tuple[Any, ...], tuple[dict[str, Any], int]] = OrderedDict()
_PROJECTION_CACHE_LOCK = threading.RLock()
_PROJECTION_CACHE_MAX_ITEMS = 512
_PROJECTION_CACHE_MAX_BYTES = 8 * 1024 * 1024


class PendingActionProjectionError(ValueError):
    pass


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _digest(value: Any) -> str:
    return f"sha256:{hashlib.sha256(_canonical(value)).hexdigest()}"


def _mapping(value: Any) -> dict[str, Any]:
    return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else {}


def _schema_identity() -> tuple[str, int, int]:
    stat = _SCHEMA_PATH.stat()
    return str(_SCHEMA_PATH), stat.st_mtime_ns, stat.st_size


@lru_cache(maxsize=8)
def _validator(identity: tuple[str, int, int]) -> Draft202012Validator:
    schema = json.loads(Path(identity[0]).read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _validate(value: Mapping[str, Any]) -> dict[str, Any]:
    record = copy.deepcopy(dict(value))
    errors = sorted(
        _validator(_schema_identity()).iter_errors(record),
        key=lambda item: list(item.absolute_path),
    )
    if errors:
        location = ".".join(str(item) for item in errors[0].absolute_path) or "$"
        raise PendingActionProjectionError(f"invalid Pending Action projection at {location}: {errors[0].message}")
    if "review_evidence" in record:
        from jsonschema.exceptions import ValidationError

        try:
            validate_review(record["review_evidence"])
        except ValidationError as exc:
            raise PendingActionProjectionError(f"invalid Pending Action review evidence: {exc.message}") from exc
    return record


def _assurance(action: Mapping[str, Any]) -> dict[str, bool]:
    declared = _mapping(action.get("assurance"))
    if declared:
        return {
            "voice_permitted": bool(declared.get("voice_permitted")),
            "trusted_interface_required": bool(declared.get("trusted_interface_required")),
            "step_up_required": bool(declared.get("step_up_required")),
        }
    risk = str(action.get("risk") or "read").strip().lower()
    mutating = risk not in {"read", "none", "read_only"}
    step_up = risk in {"external", "destructive", "admin", "privileged", "registry"}
    return {
        "voice_permitted": not mutating and not bool(action.get("confirmation_required")),
        "trusted_interface_required": mutating or bool(action.get("confirmation_required")),
        "step_up_required": step_up,
    }


def project_pending_action(
    interaction: Mapping[str, Any],
    presentation: Mapping[str, Any],
    *,
    delivery_receipt: Mapping[str, Any] | None = None,
    decision_receipt: Mapping[str, Any] | None = None,
    execution_receipt: Mapping[str, Any] | None = None,
    outcome_receipt: Mapping[str, Any] | None = None,
    review_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project canonical Interaction/GWR state; never create an independent PA state machine."""

    semantic = _mapping(interaction)
    view = _mapping(presentation)
    metadata = _mapping(semantic.get("metadata"))
    if conversation_store.is_conversation_action_menu(semantic):
        raise PendingActionProjectionError("action menus belong to their conversation")
    interaction_id = str(semantic.get("interaction_id") or "").strip()
    generation = int(semantic.get("generation") or 0)
    if not interaction_id or view.get("interaction_id") != interaction_id:
        raise PendingActionProjectionError("presentation belongs to another interaction")
    presentation_generation = int(view.get("interaction_generation") or 0)
    decision = _mapping(decision_receipt)
    decision_generation = (
        int(decision.get("interaction_generation"))
        if decision.get("interaction_generation") is not None
        else None
    )
    if presentation_generation != generation and presentation_generation != decision_generation:
        raise PendingActionProjectionError("presentation generation is stale")
    if view.get("supported") is not True:
        raise PendingActionProjectionError("unsupported presentation cannot become a Pending Action")
    actions = [dict(item) for item in view.get("actions") or [] if isinstance(item, Mapping)]
    if not actions:
        raise PendingActionProjectionError("Pending Action requires at least one presented choice")
    choices: list[dict[str, Any]] = []
    decision_recorded = bool(decision)
    for action in actions:
        token = str(action.get("token") or "").strip()
        action_id = str(action.get("action_id") or "").strip()
        if not action_id or (bool(action.get("enabled")) and not token):
            raise PendingActionProjectionError("every available choice requires an exact action token")
        missing_capabilities = [
            str(item)
            for item in _mapping(action.get("assurance_admission")).get("missing_capabilities") or []
            if str(item)
        ]
        choices.append(
            {
                "id": action_id,
                "label": str(action.get("label") or "").strip(),
                "action_token": None if decision_recorded or not token else token,
                "available": not decision_recorded and bool(token),
                "command": str(action.get("command") or "").strip(),
                "risk": str(action.get("risk") or "read").strip(),
                "assurance": _assurance(action),
                "target_ref": _mapping(action.get("target_ref")) or None,
                "unavailable_reason": (
                    "assurance_handoff_required:" + ",".join(missing_capabilities)
                    if missing_capabilities and not token
                    else None
                ),
            }
        )
    outcome = _mapping(outcome_receipt)
    status = _STATUS_MAP.get(str(semantic.get("status") or ""), "awaiting_decision")
    execution_status = str(_mapping(execution_receipt).get("status") or "").strip().lower()
    if execution_status == "pending":
        status = "dispatch_pending"
    elif execution_status in {"dispatching", "dispatched", "running"}:
        status = "running"
    observed_outcome = str(outcome.get("outcome") or outcome.get("status") or "").strip().lower()
    if observed_outcome in _OUTCOME_STATUSES:
        status = observed_outcome
    subject = {
        "task_ref": semantic.get("task_ref"),
        "workflow_ref": semantic.get("workflow_ref"),
        "targets": [item.get("target_ref") for item in choices],
    }
    participant_scopes = sorted(
        {
            str(scope).strip()
            for item in actions
            for scope in item.get("principal_scope") or []
            if str(scope).strip()
        }
    )
    owner = str(semantic.get("owner") or "").strip()
    task_id = _mapping(semantic.get("task_ref")).get("id")
    workflow_id = _mapping(semantic.get("workflow_ref")).get("id")
    process = {
        "id": str(task_id or workflow_id or "").strip()[:300],
        "title": str(metadata.get("process_title") or metadata.get("workflow_type") or "").strip()[:300],
        "stage": str(metadata.get("process_stage") or metadata.get("state") or "").strip()[:300],
    }
    message_receipts = _mapping(_mapping(view.get("metadata")).get("message_receipts"))
    receipt_values = [message_receipts.get("prompt")]
    receipt_values.extend(_mapping(message_receipts.get("actions")).values())
    catalog_digests = sorted(
        {
            str(_mapping(_mapping(item).get("catalog_ref")).get("catalog_digest"))
            for item in receipt_values
            if str(_mapping(_mapping(item).get("catalog_ref")).get("catalog_digest")).startswith("sha256:")
        }
    )
    record = {
        "schema": PROJECTION_SCHEMA,
        "projection_id": f"pending-action:{interaction_id}",
        "kind": str(metadata.get("pending_action_kind") or metadata.get("workflow_type") or "human_decision").strip(),
        "interaction_ref": {
            "id": interaction_id,
            "generation": generation,
            "presentation_generation": presentation_generation,
            "presentation_id": str(view.get("presentation_id") or "").strip(),
        },
        "subject_digest": _digest(subject),
        "plan_digest": _digest(view.get("plan") or {}),
        "owner": owner,
        "process": {key: value for key, value in process.items() if value},
        "participants": list(dict.fromkeys([owner, *participant_scopes])),
        "prompt": str(view.get("prompt") or semantic.get("prompt") or "").strip(),
        "locale_context": _mapping(semantic.get("locale_context")) or None,
        "choices": choices,
        "status": status,
        "deadline": semantic.get("expires_at"),
        "receipts": {
            "delivery": _mapping(delivery_receipt) or None,
            "decision": decision or None,
            "execution": _mapping(execution_receipt) or None,
            "outcome": outcome or None,
        },
        "evidence_refs": [
            _mapping(item)
            for item in list(metadata.get("evidence_refs") or [])[:20]
            if _mapping(item)
        ],
        "lineage": {
            "interaction_schema": str(semantic.get("schema") or "").strip(),
            "presentation_schema": str(view.get("schema") or "").strip(),
            "profile_id": str(view.get("profile_id") or "").strip(),
            "profile_version": int(view.get("profile_version") or 0),
            "current_interaction_generation": generation,
            "presentation_locale": str(_mapping(view.get("metadata")).get("locale") or "").strip() or None,
            "message_catalog_digests": catalog_digests,
        },
        "created_at": str(semantic.get("created_at") or "").strip(),
        "updated_at": str(semantic.get("updated_at") or semantic.get("created_at") or "").strip(),
    }
    if review_evidence:
        source_actions = [item for item in semantic.get("actions") or [] if isinstance(item, Mapping)]
        joined = bound_review(review_evidence, source_actions, {item["id"] for item in choices})
        if joined is not None:
            record["review_evidence"] = joined
    return _validate(record)


def task_review_reference(projection: Mapping[str, Any]) -> dict[str, Any] | None:
    """Project an exact, navigation-only reference from an authorized PA view.

    The existing Interaction/response and WorkflowCommand remain the only
    decision and effect owners. A stale/terminal/unavailable presentation
    supplies no button, and no response token is copied into the task feed.
    """
    value = _validate(projection)
    ref = value["interaction_ref"]
    if (value["status"] != "awaiting_decision"
            or ref["generation"] != ref["presentation_generation"]
            or ref["generation"] != value["lineage"]["current_interaction_generation"]
            or not any(choice["available"] and choice["action_token"] for choice in value["choices"])):
        return None
    result = {"type": "review_pending_action", "address": {
        "projection_id": value["projection_id"], "interaction_ref": copy.deepcopy(ref),
        "subject_digest": value["subject_digest"], "plan_digest": value["plan_digest"]}}
    schema_path = _SCHEMA_PATH.with_name("ui.task_next_action.v1.schema.json")
    Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8"))).validate(result)
    return result


def project_pending_action_from_store(
    interaction_id: str,
    *,
    principal: Mapping[str, Any],
    _inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Rebuild one canonical PA view from durable decision/dispatch state."""

    identity = str(interaction_id or "").strip()
    interaction = _inputs.get("interaction") if _inputs is not None else conversation_store.get_interaction(identity)
    if interaction is None:
        raise PendingActionProjectionError("interaction is unavailable")
    if str(interaction.get("interaction_id") or "") != identity:
        raise PendingActionProjectionError("interaction identity mismatch")
    from adaos.services.conversation_interactions import _principal_in_scope, principal_can_read_interaction

    if not principal_can_read_interaction(interaction, principal):
        raise PendingActionProjectionError("interaction principal is not authorized")
    metadata = _mapping(interaction.get("metadata"))
    response_id = str(
        metadata.get("accepted_response_id") or metadata.get("latest_response_id") or ""
    ).strip()
    response = _inputs.get("response") if _inputs is not None else (
        conversation_store.get_interaction_response(response_id) if response_id else None)
    presentation_id = str(_mapping(response).get("presentation_id") or "").strip()
    presentation = _inputs.get("presentation") if _inputs is not None else (
        conversation_store.get_interaction_presentation(presentation_id)
        if presentation_id
        else conversation_store.latest_interaction_presentation(str(interaction["interaction_id"]))
    )
    if presentation is None:
        raise PendingActionProjectionError("interaction presentation is unavailable")
    dispatch = _inputs.get("dispatch") if _inputs is not None else (
        conversation_store.get_interaction_dispatch(response_id=response_id)
        if response_id
        else None
    )
    # Authorization always runs above, including on a cache hit. A view is
    # reusable only for the exact current canonical inputs and ABI revision;
    # changes to decisions, dispatch outcomes or presentation invalidate it.
    review_actor = (f"user:{principal.get('id')}" if principal.get("kind") == "user" and principal.get("id")
                    and interaction.get("owner") == "builder.semantic_options" else None)
    if principal.get("actor_id", review_actor) != review_actor:
        review_actor = None
    cache_key = (*_schema_identity(), _digest({"interaction": interaction, "response": response,
                                             "presentation": presentation, "dispatch": dispatch}),
                 (review_actor, review_schema_identity()) if review_actor else None)
    with _PROJECTION_CACHE_LOCK:
        cached = _PROJECTION_CACHE.get(cache_key)
        if cached is not None:
            _PROJECTION_CACHE.move_to_end(cache_key)
            return copy.deepcopy(cached[0])
    decision_receipt = None
    if response is not None:
        decision_receipt = {
            "response_id": response["response_id"],
            "interaction_generation": int(response["interaction_generation"]),
            "status": response["status"],
            "actor_id": response["actor_id"],
            "created_at": response["created_at"],
            "assurance_receipt": copy.deepcopy(response.get("assurance_receipt")),
        }
    execution_receipt = None
    outcome_receipt = None
    if dispatch is not None:
        execution_receipt = {
            "dispatch_id": dispatch["dispatch_id"],
            "status": dispatch["status"],
            "attempt_count": int(dispatch.get("attempt_count") or 0),
            "updated_at": dispatch["updated_at"],
        }
        if str(dispatch.get("status") or "") in _OUTCOME_STATUSES:
            outcome_receipt = {
                "status": dispatch["status"],
                **_mapping(dispatch.get("outcome")),
            }
    review_evidence = read_owner_review(interaction) if review_actor else None
    if review_evidence:
        scoped_choices = {action["action_id"] for action in interaction.get("actions", [])
                          if _principal_in_scope(review_actor, action.get("principal_scope") or [])}
        review_evidence = {**review_evidence, "alternatives": [row for row in review_evidence["alternatives"]
                           if row["choice_id"] in scoped_choices]}
        if not review_evidence["alternatives"]:
            review_evidence = None
    result = project_pending_action(
        interaction,
        presentation,
        decision_receipt=decision_receipt,
        execution_receipt=execution_receipt,
        outcome_receipt=outcome_receipt,
        review_evidence=review_evidence,
    )
    weight = len(_canonical(result))
    if weight <= _PROJECTION_CACHE_MAX_BYTES:
        with _PROJECTION_CACHE_LOCK:
            _PROJECTION_CACHE[cache_key] = (copy.deepcopy(result), weight)
            _PROJECTION_CACHE.move_to_end(cache_key)
            while len(_PROJECTION_CACHE) > _PROJECTION_CACHE_MAX_ITEMS or sum(
                item[1] for item in _PROJECTION_CACHE.values()
            ) > _PROJECTION_CACHE_MAX_BYTES:
                _PROJECTION_CACHE.popitem(last=False)
    return result


def observe_exact_pending_decision(
    address: Mapping[str, Any], *, principal: Mapping[str, Any], webspace_id: str, include_question: bool = False,
) -> dict[str, Any]:
    """A token-free, exact TaskProgress observation from one durable snapshot.

    The caller must establish Desktop/invocation authority first. This
    narrower binding requires the original reply webspace even when a
    personally assigned decision is also visible on other Desktops.
    A review surface may request the current question after all address and
    principal checks. Response tokens, commands and choices stay in canonical review.
    """
    from adaos.services.conversation_interactions import (
        _is_expired, _principal_in_scope, principal_can_read_interaction,
    )
    from jsonschema.exceptions import ValidationError

    schema_path = _SCHEMA_PATH.with_name("ui.task_next_action.v1.schema.json")
    stat = schema_path.stat()
    validator = _validator((str(schema_path), stat.st_mtime_ns, stat.st_size))
    try:
        validator.validate({"type": "review_pending_action", "address": address})
    except ValidationError as exc:
        raise PendingActionProjectionError("invalid exact decision address") from exc
    ref = address["interaction_ref"]
    identity = ref["id"]
    actor_id = f"user:{principal.get('id') or ''}"
    if (principal.get("kind") != "user" or not principal.get("id")
            or principal.get("actor_id", actor_id) != actor_id
            or address["projection_id"] != f"pending-action:{identity}"
            or ref["generation"] != ref["presentation_generation"]):
        raise PendingActionProjectionError("exact decision observation unavailable")
    inputs = conversation_store.read_interaction_projection_inputs([identity]).get(identity, {})
    interaction = inputs.get("interaction")
    if (not interaction or (interaction.get("metadata") or {}).get("reply_webspace_id") != webspace_id
            or not principal_can_read_interaction(interaction, principal)):
        raise PendingActionProjectionError("exact decision observation unavailable")

    def unavailable() -> dict[str, Any]:
        # No revision asserted for a replaced or otherwise unproved address.
        return {"task": {"id": identity, "status": "unknown", "can_cancel": False}, "next_action": None}

    try:
        projection = project_pending_action_from_store(identity, principal=principal, _inputs=inputs)
    except PendingActionProjectionError:
        return unavailable()
    actual = projection["interaction_ref"]
    if (projection["projection_id"] != address["projection_id"]
            or any(projection[key] != address[key] for key in ("subject_digest", "plan_digest"))
            or any(actual[key] != ref[key] for key in ("id", "presentation_generation", "presentation_id"))):
        return unavailable()
    decision = projection["receipts"].get("decision") or {}
    status = projection["status"]
    if decision:
        # Responses advance the current interaction generation. The retained
        # response still must bind the *presented* generation and plan.
        if decision.get("interaction_generation") != ref["generation"]:
            return unavailable()
    elif actual["generation"] != ref["generation"]:
        return unavailable()
    elif _is_expired(interaction.get("expires_at")):
        return unavailable()

    next_action = task_review_reference(projection) if not decision else None
    if next_action:
        available_ids = {choice["id"] for choice in projection["choices"] if choice["available"]}
        if (next_action["address"] != address
                or not any(action["action_id"] in available_ids
                           and _principal_in_scope(actor_id, action.get("principal_scope") or [])
                           for action in interaction.get("actions") or [])):
            next_action = None

    # A recorded decision is not evidence of its execution outcome. The
    # canonical projector owns dispatch/result status; unknown remains unknown.
    if status == "succeeded" and (not decision or (projection["receipts"].get("execution") or {}).get("status") != "succeeded"):
        status = "outcome_unknown"
    task_status = {
        "awaiting_decision": "input_required", "decision_recorded": "queued",
        "decision_rejected": "failed", "dispatch_pending": "queued",
        "running": "running", "succeeded": "completed", "failed": "failed",
        "input_required": "input_required", "cancelled": "cancelled",
    }.get(status, "unknown")
    task = {"id": identity, "revision": actual["generation"], "status": task_status, "can_cancel": False}
    if include_question and next_action:
        task["message"] = projection["prompt"]
    return {"task": task, "next_action": next_action}


def project_pending_action_page_from_store(
    *, principal: Mapping[str, Any], conversation_id: str | None = None,
    limit: int = 50, cursor: str | None = None,
    view: str = "all",
    webspace_id: str | None = None,
) -> dict[str, Any]:
    """Read a bounded ACL-checked page without touching a live Yjs document.

    This synchronous durable-store work must run off the websocket owner loop.
    Pagination and per-item authorization remain the store's authority.
    """
    from adaos.services.conversation_interactions import query_interactions
    active = ("created", "projected", "awaiting_input", "partially_answered", "validation_failed", "answered", "accepted")
    history = ("completed", "expired", "cancelled", "superseded")
    if view not in {"all", "active", "history"}:
        raise PendingActionProjectionError("unsupported Pending Action view")
    statuses = (*active, *history)
    page = query_interactions(principal=principal, conversation_id=conversation_id,
        statuses=statuses,
        active_only=False, field_mask="summary", limit=max(1, min(int(limit), 100)), cursor=cursor,
        projection_view=view,
        **({"webspace_id":webspace_id} if webspace_id is not None else {}))
    inputs = conversation_store.read_interaction_projection_inputs([
        str(item.get("interaction_id") or "").strip() for item in page.get("items") or []])
    items, skipped = [], []
    for item in page.get("items") or []:
        interaction_id = str(item.get("interaction_id") or "").strip()
        try:
            items.append(project_pending_action_from_store(interaction_id, principal=principal,
                _inputs=inputs.get(interaction_id, {})))
        except Exception as error:
            skipped.append({"interaction_id": interaction_id, "reason_code": type(error).__name__})
    return {"schema": "adaos.pending_action.projection_page.v1", "items": items,
        "next_cursor": page.get("next_cursor"), "skipped": skipped}


__all__ = [
    "PROJECTION_SCHEMA",
    "PendingActionProjectionError",
    "project_pending_action",
    "project_pending_action_from_store",
    "project_pending_action_page_from_store",
    "observe_exact_pending_decision",
]
