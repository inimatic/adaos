"""Execute a selected Application operation on its paired member."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
import time
from typing import Any, Callable

from adaos.domain.application_access import ApplicationAccessGrant
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import ComponentBinding, InvocationAdmissionError, InvocationAttempt
from adaos.domain.node_identity import node_identity_token
from adaos.services.distributed_runtime.executor_observation import (
    build_executor_observation_request, observe_member_executor,
)
from adaos.services.distributed_runtime.logical_service import LogicalServiceRouteObservation
from adaos.services.distributed_runtime.operations import TopologyExecutionError
from adaos.services.invocation_journal import InvocationJournal, MemberReconciliationTarget, MemberTerminalOutcome
from adaos.services.subnet.peer_clock import authority_time
from adaos.services.subnet.rpc_errors import (
    MemberRpcIncompatibleProtocol, MemberRpcNotSent, RemoteMemberRpcError, rpc_error_code,
)

from .invocation_attempt import MemberInvocationAttempt
from .invocation_execution import PreparedInvocation, workspace_execution_lock
from .member_invocation import (
    MEMBER_EXECUTION_METHOD, MEMBER_OUTCOME_METHOD, MemberAuthorizationRequest, MemberExecutionRequest,
    member_execution_receipt, read_member_execution_receipt, read_member_outcome,
    verify_member_invocation_origin,
)


@dataclass(frozen=True, slots=True)
class PreparedMemberExecutor:
    node_id: str
    link_ref: str
    binding: ComponentBinding


async def probe_member_outcome(ctx: Any, target: MemberReconciliationTarget) -> tuple[MemberTerminalOutcome | None, str | None]:
    """Query the original executor's journal over its current paired connection."""
    from adaos.services.agent_context import use_ctx
    from adaos.services.subnet.link_manager import get_hub_link_manager

    authority = getattr(ctx, "authority_context", None) or ctx
    config = authority.config
    if config.role != "hub" or "node:" + node_identity_token(config.node_id) != target.admitted_by:
        return None, "invocation_admission_owner_unavailable"
    attempt = target.observation.attempt
    node_id = node_identity_token(attempt.node_ref)
    if attempt.dispatched_at is None or attempt.node_ref == target.admitted_by:
        return None, "invocation_member_dispatch_missing"
    manager = get_hub_link_manager()
    try:
        link_ref = manager.application_execution_link_ref(node_id, require_protocol=True)
    except MemberRpcIncompatibleProtocol:
        return None, "member_outcome_protocol_unavailable"
    if link_ref is None:
        return None, "member_outcome_link_unavailable"
    address = MemberAuthorizationRequest(attempt.invocation_id, attempt.attempt_id, target.envelope_digest)
    try:
        with use_ctx(authority):
            value = await manager.rpc_call_on_owner_loop(
                node_id, method=MEMBER_OUTCOME_METHOD, params=address.to_dict(), timeout=5.0,
                expected_link_ref=link_ref,
            )
        outcome = read_member_outcome(value, address)
    except InvocationAdmissionError:
        return None, "member_outcome_receipt_mismatch"
    except RemoteMemberRpcError as exc:
        return None, "member_outcome_protocol_unavailable" if exc.code == "unknown_method" else "member_outcome_receiver_unavailable"
    except (OSError, RuntimeError, TimeoutError):
        return None, "member_outcome_link_unavailable"
    return (outcome, None) if outcome is not None else (None, "member_terminal_outcome_unavailable")


def prepare_member_executor(ctx: Any, prepared: PreparedInvocation,
                            route: LogicalServiceRouteObservation) -> PreparedMemberExecutor:
    from adaos.services.subnet.link_manager import get_hub_link_manager

    config = (getattr(ctx, "authority_context", None) or ctx).config
    selected = route.selected
    if config.role != "hub" or selected is None or selected.transport != "member":
        raise InvocationAdmissionError("binding_unavailable", "logical_remote_invocation_not_qualified")
    manager = get_hub_link_manager()
    try:
        link_ref = manager.application_execution_link_ref(selected.node_id, require_protocol=True)
    except MemberRpcIncompatibleProtocol as exc:
        raise InvocationAdmissionError("binding_unavailable", "member_execution_protocol_unavailable") from exc
    if link_ref is None:
        raise InvocationAdmissionError("binding_unavailable", "logical_remote_invocation_not_qualified")
    try:
        probe = build_executor_observation_request(route.executor_binding or route.active_binding, selected, issuer_node_id=config.node_id)
    except TopologyExecutionError as exc:
        raise InvocationAdmissionError("binding_unavailable", "member_executor_unavailable") from exc

    def observe(node_id: str, *, method: str, params: dict[str, Any], timeout: float):
        if prepared.deadline_at is not None:
            timeout = min(timeout, prepared.deadline_at - time.time())
        if timeout <= 0:
            raise TimeoutError("deadline_before_executor_probe")
        return manager.rpc_call_sync(node_id, method=method, params=params, timeout=timeout,
                                     end_to_end_timeout=True, expected_link_ref=link_ref)

    observed = observe_member_executor(observe, probe)
    if observed["state"] != "ready":
        raise InvocationAdmissionError("binding_unavailable", observed["reason_code"])
    requirement = prepared.requirement
    package = requirement.package
    binding = ComponentBinding(
        component_ref=requirement.component_ref, package_digest=package.digest, package_version=package.version,
        entry_point=route.active_binding.operation_entry_point,
        contract_digest=canonical_payload_digest(prepared.contract), provider=requirement.provider.identity,
        runtime_slot_ref=observed["runtime_slot_ref"], package_manifest_digest=package.manifest_digest,
        resolved_manifest_digest=observed["resolved_manifest_digest"],
    )
    return PreparedMemberExecutor(selected.node_id, link_ref, binding)


def dispatch_member_execution(
    ctx: Any, executor: PreparedMemberExecutor, request: MemberExecutionRequest, journal: InvocationJournal,
    *, validate_result: Callable[[Any], None],
) -> tuple[InvocationAttempt, Any, InvocationAdmissionError | None]:
    from adaos.services.policy.invocation import current_envelope
    from adaos.services.subnet.link_manager import get_hub_link_manager
    from .runtime_selection import application_execution

    envelope = request.envelope
    if current_envelope() != envelope:
        raise InvocationAdmissionError("authority_invalid", "member_execution_ingress_mismatch")

    def record_dispatch() -> None:
        journal.record_member_dispatch(envelope, request.attempt_id, member_link_ref=executor.link_ref)

    try:
        budget = envelope.control.deadline_at - time.time()
        if budget <= 0:
            raise InvocationAdmissionError("deadline_exceeded", "deadline_before_dispatch")
        with application_execution(ctx, envelope.binding.component_ref.removeprefix("skill:")):
            verify_member_invocation_origin(ctx, envelope)
            budget = envelope.control.deadline_at - time.time()
            if budget <= 0:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_dispatch")
            value = get_hub_link_manager().rpc_call_sync(
                executor.node_id, method=MEMBER_EXECUTION_METHOD, params=request.to_dict(), timeout=budget,
                end_to_end_timeout=True, expected_link_ref=executor.link_ref, record_dispatch=record_dispatch,
            )
        received, result, failure = read_member_execution_receipt(value, request)
        if failure is None:
            validate_result(result)
        current = journal.current(envelope.invocation_id).attempt
        if current.accepted_at is not None and received.accepted_at is None:
            raise InvocationAdmissionError("authority_invalid", "member_execution_acceptance_mismatch")
        finished = journal.settle_member_dispatch(
            envelope, request.attempt_id, member_link_ref=executor.link_ref, outcome=received.outcome,
            failure_code=received.failure_code, result_digest=received.result_digest,
            reason=failure.reason if failure else None,
        )
        if finished.outcome != received.outcome:
            raise InvocationAdmissionError("outcome_unknown", "member_execution_already_settled")
        return finished, result, failure
    except Exception as exc:
        observation = journal.current(envelope.invocation_id)
        if observation is None:
            raise
        current = observation.attempt
        if current.dispatched_at is not None:
            failure = InvocationAdmissionError("outcome_unknown", "member_execution_receipt_unavailable")
            finished = journal.settle_member_dispatch(
                envelope, request.attempt_id, member_link_ref=executor.link_ref, outcome="outcome_unknown",
                failure_code=failure.code, reason=failure.reason,
            )
        else:
            failure = exc if isinstance(exc, InvocationAdmissionError) else InvocationAdmissionError(
                "deadline_exceeded" if isinstance(exc, TimeoutError) else "binding_unavailable",
                rpc_error_code(exc) if isinstance(exc, MemberRpcNotSent) else "member_execution_not_dispatched",
            )
            finished = journal.finish(envelope, replace(
                current, finished_at=max(time.time(), current.started_at), outcome="failed", failure_code=failure.code,
            ), reason=failure.reason)
        return finished, None, failure


def execute_member_application(
    ctx: Any, manager: Any, request: MemberExecutionRequest,
    *, verify_authority: Callable[[bool], ApplicationAccessGrant],
) -> dict[str, Any]:
    from adaos.services.policy.caller import verified_caller
    from adaos.services.policy.invocation import admitted_invocation, verified_invocation

    envelope = request.envelope
    config = ctx.config
    skill = envelope.binding.component_ref.removeprefix("skill:")
    tool = envelope.binding.entry_point.removeprefix(skill + ".")
    if (config.role != "member" or envelope.executor_node_ref != "node:" + node_identity_token(config.node_id)
            or skill == envelope.binding.component_ref or tool == envelope.binding.entry_point):
        raise InvocationAdmissionError("not_authorized", "member_dispatch_scope_mismatch")
    journal = InvocationJournal(Path(ctx.paths.state_dir()), now=authority_time)
    attempt = MemberInvocationAttempt(envelope, attempt_id=request.attempt_id, journal=journal, verify_authority=verify_authority)
    try:
        verify_authority(False)
    except InvocationAdmissionError as exc:
        failure = InvocationAdmissionError(exc.code, rpc_error_code(exc.reason, fallback="member_executor_denied"))
        finished = attempt.finish("failed", failure_code=failure.code, reason=failure.reason, persist=False)
        return member_execution_receipt(request, finished, failure=failure)
    reservation = journal.reserve(envelope, attempt.snapshot(), request.authorization.envelope_digest)
    if not reservation.owner:
        raise InvocationAdmissionError("authority_invalid", "member_execution_already_reserved")
    try:
        with verified_caller(envelope.principal.actor, envelope.effective_scope), verified_invocation(
            request_id=envelope.control.request_id, idempotency_key=envelope.control.idempotency_key,
            webspace_id=envelope.origin.webspace_id,
        ), admitted_invocation(envelope, attempt=attempt), (workspace_execution_lock(skill) if request.mutating else nullcontext()):
            budget = envelope.control.deadline_at - authority_time()
            if budget <= 0:
                raise InvocationAdmissionError("deadline_exceeded", "deadline_before_dispatch")
            result = manager.run_tool(skill, tool, request.arguments, timeout=budget)
        if not attempt.effect_authorized():
            raise InvocationAdmissionError("authority_invalid", "attempt_acceptance_missing")
        finished = attempt.finish("completed", result_digest=canonical_payload_digest({"result": result}))
        return member_execution_receipt(request, finished, result=result)
    except Exception as exc:
        attempt.cancel()
        if attempt.effect_authorized() and request.mutating:
            failure = InvocationAdmissionError("outcome_unknown", "accepted_member_result_unavailable")
            outcome = "outcome_unknown"
        else:
            code = exc.code if isinstance(exc, InvocationAdmissionError) else (
                "deadline_exceeded" if isinstance(exc, TimeoutError) else "execution_failed"
            )
            reason = rpc_error_code(exc.reason, fallback="member_executor_denied") if isinstance(exc, InvocationAdmissionError) else "member_executor_failed"
            failure = InvocationAdmissionError(code, reason)
            outcome = "cancelled" if code == "cancelled" else "failed"
        finished = attempt.finish(outcome, failure_code=failure.code, reason=failure.reason)
        return member_execution_receipt(request, finished, failure=failure)
