from __future__ import annotations

import copy
import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping

from adaos.services import conversation_store, durable_delivery, workflow_persistence
from adaos.services.governed_workflow import (
    CompiledWorkflowDefinition,
    VerifiedWorkflowPrincipal,
    WorkflowResolver,
    apply_workflow_command,
    compile_definition,
    validate_workflow_record,
    workflow_definition_digest,
    workflow_ref,
)
from adaos.services.workflow_registry import WorkflowAdapterRegistry


WORKFLOW_INVOCATION_SCHEMA = "adaos.workflow.invocation.v1"
WORKFLOW_INGRESS_CONFORMANCE_SCHEMA = "adaos.workflow.ingress_conformance.v1"
_INGRESS_CHANNELS = ("web", "telegram", "text", "sdk")
WorkflowActivityHandler = Callable[[Mapping[str, Any]], Mapping[str, Any]]


class WorkflowExecutionError(ValueError):
    """Raised when a command cannot enter the canonical execution boundary."""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _digest(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ref(value: Mapping[str, Any] | None, *, fallback_kind: str | None = None) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    identifier = str(value.get("id") or value.get("route_id") or "").strip()
    kind = str(value.get("kind") or fallback_kind or "").strip()
    if not identifier or not kind:
        return None
    return workflow_ref(
        kind,
        identifier,
        version=str(value.get("version") or "").strip() or None,
        generation=(int(value["generation"]) if value.get("generation") is not None else None),
        digest=str(value.get("digest") or "").strip() or None,
    )


@dataclass(frozen=True, slots=True)
class WorkflowExecutorRegistration:
    adapter_id: str
    contract_digest: str
    executor_id: str
    available: bool = True
    reason_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "contract_digest": self.contract_digest,
            "executor_id": self.executor_id,
            "available": self.available,
            "reason_code": self.reason_code,
        }


@dataclass(slots=True)
class WorkflowExecutorRegistry:
    """Immutable runtime readiness bindings for registered activity contracts.

    The adapter registry proves what an activity may do. This registry proves
    that one concrete executor is currently able to accept the activity. A
    presentation may not infer readiness from the adapter name alone.
    """

    adapters: WorkflowAdapterRegistry
    registrations: Iterable[WorkflowExecutorRegistration] = ()
    _registrations: dict[str, WorkflowExecutorRegistration] = field(
        init=False, default_factory=dict
    )

    def __post_init__(self) -> None:
        for registration in self.registrations:
            self.register(registration)

    def register(self, registration: WorkflowExecutorRegistration) -> None:
        adapter_id = str(registration.adapter_id or "").strip()
        contract = self.adapters.get("activity", adapter_id)
        if contract is None:
            raise WorkflowExecutionError(f"activity adapter is not registered: {adapter_id}")
        if str(contract["contract_digest"]) != str(registration.contract_digest):
            raise WorkflowExecutionError(
                f"executor contract digest does not match activity adapter: {adapter_id}"
            )
        previous = self._registrations.get(adapter_id)
        if previous is not None and previous != registration:
            raise WorkflowExecutionError(
                f"mutable workflow executor registration rejected: {adapter_id}"
            )
        self._registrations[adapter_id] = registration

    def status(self, adapter_id: str | None) -> dict[str, Any]:
        if not adapter_id:
            return {
                "available": True,
                "adapter_id": None,
                "executor_id": "adaos.workflow.pure_transition",
                "reason_code": None,
                "contract_digest": None,
            }
        registration = self._registrations.get(str(adapter_id))
        if registration is None:
            return {
                "available": False,
                "adapter_id": str(adapter_id),
                "executor_id": None,
                "reason_code": "executor_unavailable",
                "contract_digest": None,
            }
        return registration.to_dict()


@dataclass(slots=True)
class WorkflowActivityRunner:
    """Run exact registered activity handlers over the durable attempt ledger.

    The handler is invoked only after the attempt is durably claimed and marked
    as effect-started.  Any exception after that boundary is persisted as
    ``outcome_unknown`` and is never retried by this runner.
    """

    executors: WorkflowExecutorRegistry
    executor_id: str
    handlers: Mapping[str, WorkflowActivityHandler]

    def __post_init__(self) -> None:
        executor = str(self.executor_id or "").strip()
        if not executor:
            raise WorkflowExecutionError("activity runner executor_id is required")
        for adapter_id, handler in self.handlers.items():
            status = self.executors.status(str(adapter_id))
            if not status.get("available") or status.get("executor_id") != executor:
                raise WorkflowExecutionError(
                    f"activity handler does not match a ready executor registration: {adapter_id}"
                )
            if not callable(handler):
                raise WorkflowExecutionError(f"activity handler is not callable: {adapter_id}")

    def run_once(self) -> dict[str, Any] | None:
        attempt = workflow_persistence.claim_next_activity(self.executor_id)
        if attempt is None:
            return None
        activity = str(attempt.get("activity") or "").strip()
        handler = self.handlers.get(activity)
        if handler is None:
            # No effect has started, so the claim remains safe for a correctly
            # configured runner.  Do not convert configuration drift into an
            # uncertain external outcome.
            raise WorkflowExecutionError(f"activity handler is unavailable: {activity}")
        binding = dict(attempt.get("effect_binding") or {})
        conversation_id = str(binding.get("conversation_id") or "").strip()
        route_ids = [str(item) for item in binding.get("reply_route_ids") or [] if str(item)]
        common = {
            "workflow_ref": {"kind": "workflow", "id": attempt["instance_id"], "generation": attempt["generation"]},
            "interaction_ref": copy.deepcopy(binding.get("interaction_ref")),
            "command_id": str(binding.get("command_id") or attempt["transition_id"]),
            "reply_route_ids": route_ids,
            "turn_trace_id": attempt.get("turn_trace_id"),
            "trace": copy.deepcopy(dict(attempt.get("trace") or {})),
            "task_ref": {"kind": "task", "id": attempt["attempt_id"]},
        }
        if conversation_id:
            durable_delivery.enqueue_response(
                conversation_id,
                "started",
                text=f"{activity} started.",
                data={"attempt_id": attempt["attempt_id"], "activity": activity},
                envelope_id=f"response:{attempt['attempt_id']}:started",
                **common,
            )
        started = workflow_persistence.mark_effect_started(attempt["attempt_id"])
        try:
            raw = handler(copy.deepcopy(started))
            result = copy.deepcopy(dict(raw or {}))
        except Exception as exc:
            completed = workflow_persistence.complete_activity(
                attempt["attempt_id"],
                "outcome_unknown",
                result={"reason_code": "handler_exception_after_effect_start", "error": str(exc)[:1000]},
            )
            dispatch_id = str(binding.get("interaction_dispatch_id") or "").strip()
            if dispatch_id:
                conversation_store.complete_interaction_dispatch(
                    dispatch_id,
                    lease_owner=self.executor_id,
                    status="outcome_unknown",
                    outcome={
                        "attempt_id": attempt["attempt_id"],
                        "reason_code": "handler_exception_after_effect_start",
                    },
                )
            if conversation_id:
                durable_delivery.enqueue_response(
                    conversation_id,
                    "terminal",
                    text=f"{activity} outcome is unknown and requires reconciliation.",
                    data={"attempt_id": attempt["attempt_id"], "outcome": "outcome_unknown"},
                    envelope_id=f"response:{attempt['attempt_id']}:terminal",
                    **common,
                )
            return completed
        outcome = str(result.get("outcome") or "succeeded").strip().lower()
        if outcome not in {"succeeded", "failed", "input_required", "cancelled", "outcome_unknown"}:
            outcome = "outcome_unknown"
            result = {
                **result,
                "reason_code": "invalid_activity_outcome",
            }
        result_data = copy.deepcopy(dict(result.get("data") or result))
        effect_assertion = result.get("effect_assertion")
        if not isinstance(effect_assertion, Mapping):
            effect_assertion = result_data.get("effect_assertion")
        elif "effect_assertion" not in result_data:
            result_data["effect_assertion"] = copy.deepcopy(dict(effect_assertion))
        completed = workflow_persistence.complete_activity(
            attempt["attempt_id"],
            outcome,
            result=result_data,
            evidence_refs=tuple(str(item) for item in result.get("evidence_refs") or []),
        )
        dispatch_id = str(binding.get("interaction_dispatch_id") or "").strip()
        if dispatch_id:
            conversation_store.complete_interaction_dispatch(
                dispatch_id,
                lease_owner=self.executor_id,
                status=outcome,
                outcome={
                    "attempt_id": attempt["attempt_id"],
                    "result": result_data,
                    "evidence_refs": list(result.get("evidence_refs") or []),
                    **(
                        {"effect_assertion": copy.deepcopy(dict(effect_assertion))}
                        if isinstance(effect_assertion, Mapping)
                        else {}
                    ),
                },
            )
        if conversation_id:
            category = "input_required" if outcome == "input_required" else "terminal"
            durable_delivery.enqueue_response(
                conversation_id,
                category,
                text=str(result.get("text") or f"{activity} {outcome}."),
                data={"attempt_id": attempt["attempt_id"], "outcome": outcome, **dict(result.get("data") or {})},
                envelope_id=f"response:{attempt['attempt_id']}:{category}",
                **common,
            )
        return completed


def reconcile_workflow_interaction_dispatches(
    *,
    now_epoch: float | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Reconcile bounded GWR dispatch state without guessing provider outcomes.

    A terminal durable activity is authoritative and can close the matching
    dispatch after a process crash.  An abandoned pre-effect GWR claim is safe
    to resume through the exact replay contract, but this scanner does not
    execute it.  Generic abandoned claims and started/unknown effects are only
    reported for provider reconciliation.
    """

    observed_epoch = float(time.time() if now_epoch is None else now_epoch)
    safe_limit = max(1, min(int(limit or 200), 500))
    records = conversation_store.list_interaction_dispatches(
        statuses=("dispatching", "dispatched", "outcome_unknown"),
        limit=safe_limit + 1,
    )
    has_more = len(records) > safe_limit
    reconciled: list[str] = []
    safe_resume: list[str] = []
    waiting: list[str] = []
    reconciliation_required: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    terminal_attempt_statuses = {
        "succeeded",
        "failed",
        "input_required",
        "cancelled",
        "outcome_unknown",
    }
    for dispatch in records[:safe_limit]:
        dispatch_id = str(dispatch.get("dispatch_id") or "").strip()
        status = str(dispatch.get("status") or "").strip()
        workflow_ref_value = dispatch.get("workflow_ref")
        workflow_bound = (
            isinstance(workflow_ref_value, Mapping)
            and bool(str(workflow_ref_value.get("id") or "").strip())
        )
        if status == "dispatching":
            lease_until = float(dispatch.get("lease_until") or 0)
            if lease_until > observed_epoch:
                waiting.append(dispatch_id)
            elif workflow_bound:
                safe_resume.append(dispatch_id)
            else:
                reconciliation_required.append(
                    {"dispatch_id": dispatch_id, "reason_code": "provider_replay_contract_missing"}
                )
            continue
        if status == "outcome_unknown":
            reconciliation_required.append(
                {"dispatch_id": dispatch_id, "reason_code": "effect_outcome_unknown"}
            )
            continue
        if status != "dispatched" or not workflow_bound:
            continue
        attempt_id = str(dict(dispatch.get("outcome") or {}).get("attempt_id") or "").strip()
        if not attempt_id:
            errors.append(
                {"dispatch_id": dispatch_id, "reason_code": "activity_attempt_ref_missing"}
            )
            continue
        try:
            attempt = workflow_persistence.get_activity_attempt(attempt_id)
        except Exception:
            errors.append(
                {"dispatch_id": dispatch_id, "reason_code": "activity_attempt_missing"}
            )
            continue
        attempt_status = str(attempt.get("status") or "").strip()
        if attempt_status not in terminal_attempt_statuses:
            if bool(attempt.get("effect_started")):
                reconciliation_required.append(
                    {"dispatch_id": dispatch_id, "reason_code": "activity_effect_in_flight"}
                )
            else:
                waiting.append(dispatch_id)
            continue
        attempt_outcome = copy.deepcopy(dict(attempt.get("outcome") or {}))
        outcome = {
            "attempt_id": attempt_id,
            "result": attempt_outcome,
            "evidence_refs": list(attempt.get("evidence_refs") or []),
        }
        assertion = attempt_outcome.get("effect_assertion")
        if isinstance(assertion, Mapping):
            outcome["effect_assertion"] = copy.deepcopy(dict(assertion))
        try:
            conversation_store.complete_interaction_dispatch(
                dispatch_id,
                lease_owner="reconciler:governed-workflow",
                status=attempt_status,
                outcome=outcome,
                now_epoch=observed_epoch,
            )
        except Exception as exc:
            errors.append(
                {
                    "dispatch_id": dispatch_id,
                    "reason_code": "dispatch_reconciliation_failed",
                    "detail": str(exc)[:300],
                }
            )
            continue
        reconciled.append(dispatch_id)
    return {
        "schema": "adaos.conversation.interaction_dispatch_reconciliation.v1",
        "observed_epoch": observed_epoch,
        "scanned_total": min(len(records), safe_limit),
        "reconciled_dispatch_ids": reconciled,
        "safe_resume_dispatch_ids": safe_resume,
        "waiting_dispatch_ids": waiting,
        "reconciliation_required": reconciliation_required,
        "errors": errors,
        "complete": not has_more,
    }


def description_with_executor_readiness(
    description: Mapping[str, Any],
    definition: CompiledWorkflowDefinition | Mapping[str, Any],
    executors: WorkflowExecutorRegistry,
) -> dict[str, Any]:
    """Move commands without a ready executor into the canonical blocked set."""

    compiled = definition if isinstance(definition, CompiledWorkflowDefinition) else compile_definition(definition)
    snapshot = copy.deepcopy(dict(description or {}))
    if snapshot.get("schema") != "adaos.workflow.description.v1":
        raise WorkflowExecutionError("workflow description must use adaos.workflow.description.v1")
    if snapshot.get("workflow_type") != compiled.workflow_type:
        raise WorkflowExecutionError("workflow description type does not match definition")
    if snapshot.get("definition_digest") != workflow_definition_digest(compiled):
        raise WorkflowExecutionError("workflow description definition digest is stale")
    state = str(snapshot.get("state") or "")
    ready: list[dict[str, Any]] = []
    blocked = [copy.deepcopy(dict(item)) for item in snapshot.get("blocked_commands") or []]
    for raw in snapshot.get("allowed_commands") or []:
        command = copy.deepcopy(dict(raw))
        transition = compiled.by_source_command.get((state, str(command.get("command") or "")))
        if transition is None:
            raise WorkflowExecutionError("workflow description contains an undeclared command")
        activity = str(transition.descriptor["effect"].get("activity") or "").strip() or None
        status = executors.status(activity)
        command["executor"] = status
        if status["available"]:
            ready.append(command)
            continue
        blocked.append(
            {
                **command,
                "reason_code": str(status.get("reason_code") or "executor_unavailable"),
                "reason_key": "workflow.reason.executor_unavailable",
                "explanation": (
                    f"{command.get('command')} is valid for this state, but its registered "
                    "activity executor is unavailable."
                ),
            }
        )
    snapshot["allowed_commands"] = ready
    snapshot["blocked_commands"] = blocked
    snapshot["blockers"] = [
        {
            "command": item.get("command"),
            "reason_code": item.get("reason_code"),
            "reason_key": item.get("reason_key"),
        }
        for item in blocked
    ]
    snapshot["executor_readiness"] = {
        "ready": len(ready),
        "blocked": sum(1 for item in blocked if item.get("reason_code") == "executor_unavailable"),
    }
    return snapshot


def _authoritative_interaction_response(
    response: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    response_id = str(response.get("response_id") or "").strip()
    interaction_id = str(response.get("interaction_id") or "").strip()
    if not response_id or not interaction_id:
        raise WorkflowExecutionError("interaction response identity is required")
    stored_response = conversation_store.get_interaction_response(response_id)
    stored_interaction = conversation_store.get_interaction(interaction_id)
    if stored_response is None or stored_interaction is None:
        raise WorkflowExecutionError("authoritative interaction response is unavailable")
    if _digest(stored_response) != _digest(dict(response)):
        raise WorkflowExecutionError("interaction response differs from the durable record")
    return stored_interaction, stored_response


def admitted_interaction_action(interaction: Mapping[str, Any], stored_response: Mapping[str, Any],
                                *, now: str | None = None) -> tuple[dict, dict, dict]:
    """Verify a choice from durable owner records, including choices made before a workflow exists."""
    from adaos.services.conversation_interactions import interaction_semantic_digest

    expected_semantic_digest = str(
        dict(interaction.get("metadata") or {}).get("semantic_digest") or ""
    )
    observed_semantic_digest = interaction_semantic_digest(interaction)
    if expected_semantic_digest and expected_semantic_digest != observed_semantic_digest:
        raise WorkflowExecutionError("interaction semantic material changed before execution")
    interaction_status = str(interaction.get("status") or "")
    if interaction_status in {"expired", "cancelled", "superseded"}:
        raise WorkflowExecutionError(f"interaction is terminal: {interaction_status}")
    expires_at = str(interaction.get("expires_at") or "").strip()
    reference_time = str(now or _now())
    if expires_at:
        try:
            deadline = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            observed = datetime.fromisoformat(reference_time.replace("Z", "+00:00"))
        except ValueError as exc:
            raise WorkflowExecutionError("interaction expiry is invalid") from exc
        if deadline <= observed:
            raise WorkflowExecutionError("interaction expired before workflow execution")
    if str(stored_response.get("status") or "") not in {"answered", "accepted"}:
        raise WorkflowExecutionError("only an answered interaction response may be invoked")
    consumed = dict(stored_response.get("consumed_command") or {})
    if not consumed:
        raise WorkflowExecutionError("interaction response does not contain a consumed command")
    dispatch = conversation_store.get_interaction_dispatch(
        response_id=str(stored_response["response_id"])
    )
    if dispatch is None:
        raise WorkflowExecutionError("interaction response has no durable dispatch obligation")
    if str(dispatch.get("command_digest") or "") != _digest(consumed):
        raise WorkflowExecutionError("interaction dispatch command digest does not match response")
    values = copy.deepcopy(dict(stored_response.get("values") or {}))
    action_id = str(values.get("action_id") or "").strip()
    action = next(
        (
            dict(item)
            for item in interaction.get("actions") or []
            if str(item.get("action_id") or "") == action_id
        ),
        None,
    )
    if action is None:
        raise WorkflowExecutionError("interaction command is not bound to an authoritative action")
    if str(action.get("command") or "") != str(consumed.get("command") or ""):
        raise WorkflowExecutionError("interaction action command binding changed")
    if _digest(action.get("target_ref")) != _digest(consumed.get("target_ref")):
        raise WorkflowExecutionError("interaction action target binding changed")
    confirmation_required = bool(consumed.get("confirmation_required"))
    if confirmation_required and values.get("confirmed") is not True:
        raise WorkflowExecutionError("workflow command requires an explicit confirmed response")
    return action, consumed, dispatch


def prepare_interaction_invocation(
    response: Mapping[str, Any],
    *,
    source: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Convert any channel's durable response into one WorkflowCommand."""
    interaction, stored_response = _authoritative_interaction_response(response)
    action, consumed, dispatch = admitted_interaction_action(interaction, stored_response, now=now)
    workflow = _ref(interaction.get("workflow_ref"), fallback_kind="workflow")
    if workflow is None or not workflow.get("version"):
        raise WorkflowExecutionError("interaction is not bound to an exact workflow definition")
    if workflow.get("generation") is None:
        raise WorkflowExecutionError("interaction is not bound to a workflow generation")
    expected_generation = int(consumed.get("expected_generation") or 0)
    if expected_generation != int(workflow["generation"]):
        raise WorkflowExecutionError("interaction command workflow generation is inconsistent")
    values = copy.deepcopy(dict(stored_response.get("values") or {}))
    confirmation_required = bool(consumed.get("confirmation_required"))
    command_input = values.get("command_input")
    if isinstance(command_input, Mapping):
        input_value = copy.deepcopy(dict(command_input))
    else:
        ignored = {"action_id", "command", "value", "choice", "choices", "text"}
        input_value = {
            key: copy.deepcopy(value)
            for key, value in values.items()
            if key not in ignored
        }
    actor_id = str(stored_response.get("actor_id") or "").strip()
    command_context = _ref(action.get("command_context_ref"), fallback_kind="command_context")
    reply_route = _ref(interaction.get("reply_route_ref"), fallback_kind="reply_route")
    created_at = now or str(stored_response.get("created_at") or _now())
    source_meta = dict(stored_response.get("metadata") or {})
    selected_turn_trace_id = str(
        stored_response.get("turn_trace_id")
        or source_meta.get("turn_trace_id")
        or interaction.get("turn_trace_id")
        or ""
    ).strip() or None
    selected_trace = copy.deepcopy(
        dict(
            stored_response.get("trace")
            or source_meta.get("trace")
            or interaction.get("trace")
            or {}
        )
    )
    command = validate_workflow_record(
        "adaos.workflow.command.v1",
        {
            "schema": "adaos.workflow.command.v1",
            "command_id": str(consumed.get("command") or "").strip(),
            "workflow_type": str(dict(interaction.get("metadata") or {}).get("workflow_type") or "").strip(),
            "instance_ref": workflow,
            "actor_ref": workflow_ref("principal", actor_id),
            "expected_generation": expected_generation,
            "idempotency_key": str(stored_response.get("idempotency_key") or "").strip(),
            "input": input_value,
            "context_ref": command_context,
            "reply_route_ref": reply_route,
            "created_at": created_at,
            "turn_trace_id": selected_turn_trace_id,
            "trace": selected_trace,
        },
    )
    selected_source = str(source or source_meta.get("io_type") or stored_response.get("source") or "system").strip().lower()
    if selected_source == "action":
        selected_source = "web"
    if selected_source not in {"web", "telegram", "max", "text", "intent", "sdk", "system"}:
        selected_source = "system"
    record = {
        "schema": WORKFLOW_INVOCATION_SCHEMA,
        "invocation_id": f"invocation:{stored_response['response_id']}",
        "source": selected_source,
        "conversation_id": str(interaction.get("conversation_id") or "").strip() or None,
        "interaction_ref": workflow_ref(
            "interaction",
            str(interaction["interaction_id"]),
            generation=int(stored_response["interaction_generation"]),
        ),
        "response_ref": workflow_ref("interaction_response", str(stored_response["response_id"])),
        "target_ref": copy.deepcopy(consumed.get("target_ref")),
        "risk": str(consumed.get("risk") or "read"),
        "confirmation_required": confirmation_required,
        "command": command,
        "created_at": created_at,
        "turn_trace_id": selected_turn_trace_id,
        "trace": selected_trace,
        "metadata": {
            "presentation_id": stored_response.get("presentation_id"),
            "interaction_dispatch_id": dispatch["dispatch_id"],
            "source_message_ref": copy.deepcopy(stored_response.get("source_message_ref")),
            "turn_trace_id": selected_turn_trace_id,
            "trace": selected_trace,
        },
    }
    return validate_workflow_record(WORKFLOW_INVOCATION_SCHEMA, record)


def prepare_sdk_invocation(
    *,
    workflow_type: str,
    instance_ref: Mapping[str, Any],
    actor_id: str,
    command_id: str,
    expected_generation: int,
    idempotency_key: str,
    input_value: Mapping[str, Any] | None = None,
    target_ref: Mapping[str, Any] | None = None,
    context_ref: Mapping[str, Any] | None = None,
    reply_route_ref: Mapping[str, Any] | None = None,
    risk: str = "read",
    confirmation_required: bool = False,
    turn_trace_id: str | None = None,
    trace: Mapping[str, Any] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Build the same invocation record for an internal SDK caller."""

    timestamp = now or _now()
    instance = _ref(instance_ref, fallback_kind="workflow")
    if instance is None or not instance.get("version") or instance.get("generation") is None:
        raise WorkflowExecutionError("SDK invocation requires an exact workflow instance ref")
    selected_turn_trace_id = str(turn_trace_id or "").strip() or None
    selected_trace = copy.deepcopy(dict(trace or {}))
    command = validate_workflow_record(
        "adaos.workflow.command.v1",
        {
            "schema": "adaos.workflow.command.v1",
            "command_id": str(command_id or "").strip(),
            "workflow_type": str(workflow_type or "").strip(),
            "instance_ref": instance,
            "actor_ref": workflow_ref("principal", str(actor_id or "").strip()),
            "expected_generation": int(expected_generation),
            "idempotency_key": str(idempotency_key or "").strip(),
            "input": copy.deepcopy(dict(input_value or {})),
            "context_ref": _ref(context_ref, fallback_kind="command_context"),
            "reply_route_ref": _ref(reply_route_ref, fallback_kind="reply_route"),
            "created_at": timestamp,
            "turn_trace_id": selected_turn_trace_id,
            "trace": selected_trace,
        },
    )
    record = {
        "schema": WORKFLOW_INVOCATION_SCHEMA,
        "invocation_id": "invocation:sdk:" + _digest(command).removeprefix("sha256:"),
        "source": "sdk",
        "conversation_id": None,
        "interaction_ref": None,
        "response_ref": None,
        "target_ref": copy.deepcopy(dict(target_ref)) if target_ref is not None else None,
        "risk": str(risk),
        "confirmation_required": bool(confirmation_required),
        "command": command,
        "created_at": timestamp,
        "turn_trace_id": selected_turn_trace_id,
        "trace": selected_trace,
        "metadata": {
            "turn_trace_id": selected_turn_trace_id,
            "trace": selected_trace,
        },
    }
    return validate_workflow_record(WORKFLOW_INVOCATION_SCHEMA, record)


def _reply_route_ids(invocation: Mapping[str, Any]) -> list[str]:
    route = dict(dict(invocation["command"]).get("reply_route_ref") or {})
    route_id = str(route.get("id") or "").strip()
    return [route_id] if route_id else []


def _invocation_semantics(invocation: Mapping[str, Any]) -> dict[str, Any]:
    record = validate_workflow_record(WORKFLOW_INVOCATION_SCHEMA, invocation)
    command = dict(record["command"])
    return {
        "workflow_type": command["workflow_type"],
        "command_id": command["command_id"],
        "instance_ref": copy.deepcopy(command["instance_ref"]),
        "actor_ref": copy.deepcopy(command["actor_ref"]),
        "expected_generation": int(command["expected_generation"]),
        "input": copy.deepcopy(command["input"]),
        "target_ref": copy.deepcopy(record.get("target_ref")),
        "risk": record["risk"],
        "confirmation_required": bool(record["confirmation_required"]),
    }


def cross_channel_ingress_conformance(
    invocations: Mapping[str, Mapping[str, Any]],
    definition: CompiledWorkflowDefinition | Mapping[str, Any],
    instance: Mapping[str, Any],
    *,
    principal: VerifiedWorkflowPrincipal,
    adapters: WorkflowAdapterRegistry,
    executors: WorkflowExecutorRegistry,
    context: Mapping[str, Any] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Prove that Web, Telegram, text, and SDK share one ingress contract.

    Transport-specific response, presentation, route, timestamp, and
    idempotency identities are deliberately excluded from the semantic digest.
    Authority, guards, generation, target, risk, and executor readiness are not.
    """

    supplied = {str(key).strip().lower(): value for key, value in invocations.items()}
    if set(supplied) != set(_INGRESS_CHANNELS):
        missing = sorted(set(_INGRESS_CHANNELS) - set(supplied))
        extra = sorted(set(supplied) - set(_INGRESS_CHANNELS))
        raise WorkflowExecutionError(
            "cross-channel ingress requires exactly web, telegram, text, and sdk "
            f"(missing={missing}, extra={extra})"
        )
    compiled = (
        definition
        if isinstance(definition, CompiledWorkflowDefinition)
        else compile_definition(definition)
    )
    adapters.bind(compiled)
    current = copy.deepcopy(dict(instance))
    diagnostics: list[dict[str, str]] = []
    channels: list[dict[str, Any]] = []
    comparison: list[dict[str, Any]] = []

    for channel in _INGRESS_CHANNELS:
        invocation = validate_workflow_record(WORKFLOW_INVOCATION_SCHEMA, supplied[channel])
        if invocation["source"] != channel:
            diagnostics.append(
                {
                    "code": "workflow.ingress.source_mismatch",
                    "severity": "error",
                    "path": f"invocations.{channel}.source",
                    "message": f"{channel} ingress produced source={invocation['source']}",
                }
            )
        command = dict(invocation["command"])
        semantics = _invocation_semantics(invocation)
        semantic_digest = _digest(semantics)
        guard = apply_workflow_command(
            compiled,
            current,
            command,
            resolver=WorkflowResolver(require_verified_principal=True),
            principal=principal,
            context=context,
        )
        transition = compiled.by_source_command.get(
            (str(current.get("state") or ""), str(command["command_id"]))
        )
        activity = (
            str(transition.descriptor["effect"].get("activity") or "").strip() or None
            if transition is not None
            else None
        )
        executor = executors.status(activity)
        execution = execute_invocation(
            invocation,
            compiled,
            current,
            principal=principal,
            adapters=adapters,
            executors=executors,
            context=context,
            persist=False,
        )
        comparison.append(
            {
                "semantic_digest": semantic_digest,
                "guard": (
                    bool(guard["accepted"]),
                    guard.get("reason_code"),
                    guard.get("transition_id"),
                ),
                "executor": (
                    bool(executor.get("available")),
                    executor.get("adapter_id"),
                    executor.get("reason_code"),
                ),
                "execution": (
                    bool(execution["accepted"]),
                    execution.get("status"),
                    execution.get("reason_code"),
                ),
            }
        )
        channels.append(
            {
                "channel": channel,
                "invocation_id": invocation["invocation_id"],
                "semantic_digest": semantic_digest,
                "workflow_type": command["workflow_type"],
                "command_id": command["command_id"],
                "expected_generation": int(command["expected_generation"]),
                "target_ref": copy.deepcopy(invocation.get("target_ref")),
                "guard": {
                    "accepted": bool(guard["accepted"]),
                    "reason_code": guard.get("reason_code"),
                    "transition_id": guard.get("transition_id"),
                },
                "executor": copy.deepcopy(executor),
                "execution": {
                    "accepted": bool(execution["accepted"]),
                    "status": str(execution["status"]),
                    "reason_code": execution.get("reason_code"),
                },
            }
        )

    for comparison_field, code in (
        ("semantic_digest", "workflow.ingress.semantic_mismatch"),
        ("guard", "workflow.ingress.guard_mismatch"),
        ("executor", "workflow.ingress.executor_mismatch"),
        ("execution", "workflow.ingress.execution_mismatch"),
    ):
        values = {
            _digest({"value": item[comparison_field]}) for item in comparison
        }
        if len(values) > 1:
            diagnostics.append(
                {
                    "code": code,
                    "severity": "error",
                    "path": f"channels.*.{comparison_field}",
                    "message": (
                        f"{comparison_field} differs across workflow ingress channels"
                    ),
                }
            )
    report = {
        "schema": WORKFLOW_INGRESS_CONFORMANCE_SCHEMA,
        "valid": not diagnostics,
        "generated_at": now or _now(),
        "required_channels": list(_INGRESS_CHANNELS),
        "semantic_digest": (
            comparison[0]["semantic_digest"]
            if len({item["semantic_digest"] for item in comparison}) == 1
            else None
        ),
        "channels": channels,
        "diagnostics": diagnostics,
    }
    return validate_workflow_record(WORKFLOW_INGRESS_CONFORMANCE_SCHEMA, report)


def execute_invocation(
    invocation: Mapping[str, Any],
    definition: CompiledWorkflowDefinition | Mapping[str, Any],
    instance: Mapping[str, Any],
    *,
    principal: VerifiedWorkflowPrincipal,
    adapters: WorkflowAdapterRegistry,
    executors: WorkflowExecutorRegistry,
    context: Mapping[str, Any] | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Resolve and durably admit a channel-neutral workflow invocation.

    External activities are only scheduled here. Their worker owns effect
    execution and terminal reporting, so transport retries cannot repeat work.
    """

    record = validate_workflow_record(WORKFLOW_INVOCATION_SCHEMA, invocation)
    command = dict(record["command"])
    dispatch: dict[str, Any] | None = None
    dispatch_owner = f"workflow:{record['invocation_id']}"
    response_ref = dict(record.get("response_ref") or {})
    if persist and str(response_ref.get("id") or "").strip():
        stored_response = conversation_store.get_interaction_response(str(response_ref["id"]))
        if stored_response is None:
            raise WorkflowExecutionError("interaction invocation response disappeared")
        dispatch = conversation_store.get_interaction_dispatch(
            response_id=str(response_ref["id"])
        )
        if dispatch is None:
            raise WorkflowExecutionError("interaction invocation has no durable dispatch obligation")
        if str(dict(record.get("metadata") or {}).get("interaction_dispatch_id") or "") != str(dispatch["dispatch_id"]):
            raise WorkflowExecutionError("interaction invocation dispatch binding changed")
        if str(dispatch.get("command_digest") or "") != _digest(
            dict(stored_response.get("consumed_command") or {})
        ):
            raise WorkflowExecutionError("interaction dispatch command binding changed")
        expected_invocation = prepare_interaction_invocation(
            stored_response,
            source=str(record["source"]),
            now=str(record["created_at"]),
        )
        for field in ("command", "target_ref", "risk", "confirmation_required"):
            if _digest(record.get(field)) != _digest(expected_invocation.get(field)):
                raise WorkflowExecutionError(
                    f"interaction invocation {field} differs from durable dispatch"
                )
        if str(dispatch.get("status") or "") not in {"pending", "dispatching"}:
            outcome = dict(dispatch.get("outcome") or {})
            return {
                "accepted": str(dispatch.get("status")) in {"dispatched", "succeeded"},
                "status": str(dispatch.get("status")),
                "reason_code": outcome.get("reason_code"),
                "invocation": record,
                "decision": None,
                "commit": None,
                "responses": [],
                "dispatch": dispatch,
                "reconciled": True,
            }
    compiled = definition if isinstance(definition, CompiledWorkflowDefinition) else compile_definition(definition)
    adapters.bind(compiled)
    if command["workflow_type"] != compiled.workflow_type:
        raise WorkflowExecutionError("invocation workflow type does not match definition")
    current = copy.deepcopy(dict(instance))
    if persist:
        stored = workflow_persistence.get_instance(str(command["instance_ref"]["id"]))
        if stored is None:
            workflow_persistence.create_instance(current)
        else:
            current = stored
    transition = compiled.by_source_command.get((str(current.get("state") or ""), str(command["command_id"])))
    if transition is None:
        status = {"available": True, "adapter_id": None, "executor_id": "adaos.workflow.pure_transition"}
    else:
        activity = str(transition.descriptor["effect"].get("activity") or "").strip() or None
        status = executors.status(activity)
        if not status.get("available"):
            return {
                "accepted": False,
                "status": "rejected",
                "reason_code": str(status.get("reason_code") or "executor_unavailable"),
                "invocation": record,
                "decision": None,
                "commit": None,
                "responses": [],
                "dispatch": dispatch,
            }
    if dispatch is not None:
        dispatch = conversation_store.claim_interaction_dispatch(
            str(response_ref["id"]),
            lease_owner=dispatch_owner,
            reconciliation_contract="adaos.governed_workflow.dispatch_replay.v1",
        )
        if dispatch is None:
            raise WorkflowExecutionError("interaction dispatch disappeared before execution")
    decision = apply_workflow_command(
        compiled,
        current,
        command,
        resolver=WorkflowResolver(require_verified_principal=True),
        principal=principal,
        context=context,
    )
    if decision["accepted"] and decision["status"] == "accepted":
        decision = copy.deepcopy(decision)
        for event in decision.get("event_records") or []:
            event["turn_trace_id"] = record.get("turn_trace_id")
            event["trace"] = copy.deepcopy(dict(record.get("trace") or {}))
            validate_workflow_record("adaos.workflow.event.v1", event)
    if not decision["accepted"]:
        if dispatch is not None:
            dispatch = conversation_store.complete_interaction_dispatch(
                str(dispatch["dispatch_id"]),
                lease_owner=dispatch_owner,
                status="rejected",
                outcome={"reason_code": decision["reason_code"]},
            )
        return {
            "accepted": False,
            "status": "rejected",
            "reason_code": decision["reason_code"],
            "invocation": record,
            "decision": decision,
            "commit": None,
            "responses": [],
            "dispatch": dispatch,
        }
    commit: dict[str, Any] | None = None
    if decision["status"] == "accepted" and persist:
        activity = str(dict(decision.get("activity") or {}).get("activity") or "").strip()
        effect_binding = None
        if activity:
            effect_binding = {
                "activity": activity,
                "executor": status.get("executor_id"),
                "contract_digest": status.get("contract_digest"),
                "invocation_id": record.get("invocation_id"),
                "conversation_id": record.get("conversation_id"),
                "interaction_ref": copy.deepcopy(record.get("interaction_ref")),
                "command_id": command.get("command_id"),
                "command_input": copy.deepcopy(dict(command.get("input") or {})),
                "target_ref": copy.deepcopy(record.get("target_ref")),
                "reply_route_ids": _reply_route_ids(record),
                "turn_trace_id": record.get("turn_trace_id"),
                "trace": copy.deepcopy(dict(record.get("trace") or {})),
                "interaction_dispatch_id": (
                    str(dispatch["dispatch_id"]) if dispatch is not None else None
                ),
            }
        target = dict(record.get("target_ref") or {})
        target_digest = str(target.get("digest") or "").strip() or None
        commit = workflow_persistence.commit_decision(
            decision,
            idempotency_key=str(command["idempotency_key"]),
            permission_granted=True,
            target_digest=target_digest,
            expected_target_digest=target_digest,
            approval_required=bool(record["confirmation_required"]),
            approval_witness=(
                {
                    "actor": command["actor_ref"]["id"],
                    "interaction_ref": copy.deepcopy(record.get("interaction_ref")),
                    "response_ref": copy.deepcopy(record.get("response_ref")),
                }
                if record["confirmation_required"]
                else None
            ),
            effect_binding=effect_binding,
        )
        if dispatch is not None:
            activity_attempt_id = str(dict(commit or {}).get("activity_attempt_id") or "").strip()
            completion_status = "dispatched" if activity_attempt_id else "succeeded"
            dispatch_outcome: dict[str, Any] = {
                "attempt_id": activity_attempt_id or None,
                "workflow_instance_id": str(command["instance_ref"]["id"]),
                "workflow_generation": int(dict(decision["after"])["generation"]),
            }
            action_semantics = dict(dict(dispatch.get("command") or {}).get("semantics") or {})
            if (
                not activity_attempt_id
                and action_semantics.get("assertion_required") is True
                and str(action_semantics.get("executor") or "") == "core"
                and action_semantics.get("mutates_domain") is False
            ):
                assertion = {
                    "schema": "adaos.conversation.action_effect_assertion.v1",
                    "preset": str(action_semantics.get("preset") or "custom"),
                    "operation": str(action_semantics.get("operation") or ""),
                    "effect_ref": copy.deepcopy(action_semantics.get("effect_ref")),
                    "observed": True,
                    "domain_mutated": False,
                }
                if assertion["preset"] == "snooze":
                    assertion["resume_at"] = str(
                        dict(action_semantics.get("schedule") or {}).get("resume_at") or ""
                    )
                dispatch_outcome["effect_assertion"] = assertion
            dispatch = conversation_store.complete_interaction_dispatch(
                str(dispatch["dispatch_id"]),
                lease_owner=dispatch_owner,
                status=completion_status,
                outcome=dispatch_outcome,
            )
    route_ids = _reply_route_ids(record)
    responses: list[dict[str, Any]] = []
    async_reply = dict(decision.get("async_reply") or {})
    if async_reply.get("mode") != "none" and record.get("conversation_id"):
        common = {
            "workflow_ref": copy.deepcopy(command["instance_ref"]),
            "interaction_ref": copy.deepcopy(record.get("interaction_ref")),
            "command_id": str(command["command_id"]),
            "reply_route_ids": route_ids,
            "turn_trace_id": record.get("turn_trace_id"),
            "trace": copy.deepcopy(dict(record.get("trace") or {})),
        }
        responses.append(
            durable_delivery.enqueue_response(
                str(record["conversation_id"]),
                "accepted",
                text=str(decision.get("explanation") or "Command accepted."),
                data={"invocation_id": record["invocation_id"]},
                envelope_id=f"response:{record['invocation_id']}:accepted",
                **common,
            )
        )
        if not dict(decision.get("activity") or {}).get("activity"):
            responses.append(
                durable_delivery.enqueue_response(
                    str(record["conversation_id"]),
                    "terminal",
                    text=str(decision.get("explanation") or "Command completed."),
                    data={
                        "invocation_id": record["invocation_id"],
                        "state": dict(decision["after"])["state"],
                        "generation": dict(decision["after"])["generation"],
                    },
                    envelope_id=f"response:{record['invocation_id']}:terminal",
                    **common,
                )
            )
    return {
        "accepted": True,
        "status": decision["status"],
        "reason_code": decision.get("reason_code"),
        "invocation": record,
        "decision": decision,
        "commit": commit,
        "responses": responses,
        "dispatch": dispatch,
    }


__all__ = [
    "WORKFLOW_INGRESS_CONFORMANCE_SCHEMA",
    "WORKFLOW_INVOCATION_SCHEMA",
    "WorkflowExecutionError",
    "WorkflowActivityHandler",
    "WorkflowActivityRunner",
    "WorkflowExecutorRegistration",
    "WorkflowExecutorRegistry",
    "cross_channel_ingress_conformance",
    "description_with_executor_readiness",
    "execute_invocation",
    "prepare_interaction_invocation",
    "prepare_sdk_invocation",
]
