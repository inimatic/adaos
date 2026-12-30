"""Private Application dispatch over an authenticated MemberLink."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Mapping

from adaos.domain.application_access import ApplicationAccessGrant
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import (
    FAILURE_CODES, ApplicationEditionExecutionIdentity, ApplicationExecutionIdentity,
    InvocationAdmissionError, InvocationAttempt, InvocationEnvelope,
)
from adaos.domain.node_identity import node_identity_token
from adaos.services.agent_context import use_ctx
from adaos.services.invocation_journal import InvocationJournal, MemberTerminalOutcome
from adaos.services.skill.tool_contract import side_effects_are_read_only
from adaos.services.subnet.peer_clock import authority_time

MEMBER_AUTHORIZATION_SCHEMA = "adaos.invocation.member_authorization.v1"
MEMBER_AUTHORIZATION_RESULT_SCHEMA = "adaos.invocation.member_authorization_result.v2"
MEMBER_DISPATCH_CHECK_RESULT_SCHEMA = "adaos.invocation.member_dispatch_check_result.v1"
MEMBER_AUTHORIZATION_METHOD = "distributed.application.authorize"
MEMBER_DISPATCH_CHECK_METHOD = "distributed.application.check_dispatch"
MEMBER_EXECUTION_METHOD = "distributed.application.execute"
MEMBER_EXECUTION_AUTHORIZATION_METHOD = "distributed.application.authorize_execution"
MEMBER_OUTCOME_METHOD = "distributed.application.observe_outcome"
MEMBER_EXECUTION_VERSION = 1
MEMBER_EXECUTION_SCHEMA = "adaos.invocation.member_execution.v1"
MEMBER_EXECUTION_RESULT_SCHEMA = "adaos.invocation.member_execution_result.v1"
MEMBER_EXECUTION_AUTHORIZATION_RESULT_SCHEMA = "adaos.invocation.member_execution_authorization_result.v1"
MEMBER_OUTCOME_SCHEMA = "adaos.invocation.member_outcome.v1"
_ATTEMPT_ID = re.compile(r"attempt:[a-f0-9]{32}")


@dataclass(frozen=True, slots=True)
class MemberAuthorizationRequest:
    invocation_id: str
    attempt_id: str
    envelope_digest: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> MemberAuthorizationRequest:
        if (not isinstance(value, Mapping) or set(value) != {"schema", *cls.__dataclass_fields__}
                or value["schema"] != MEMBER_AUTHORIZATION_SCHEMA):
            raise InvocationAdmissionError("authority_invalid", "invalid_member_authorization_request")
        return cls(**{name: value[name] for name in cls.__dataclass_fields__})

    def __post_init__(self) -> None:
        patterns = ((self.invocation_id, r"inv:[a-f0-9]{32}"), (self.attempt_id, _ATTEMPT_ID),
                    (self.envelope_digest, r"sha256:[a-f0-9]{64}"))
        if any(not isinstance(value, str) or not re.fullmatch(pattern, value) for value, pattern in patterns):
            raise InvocationAdmissionError("authority_invalid", "invalid_member_authorization_request")

    def to_dict(self) -> dict[str, str]:
        return {"schema": MEMBER_AUTHORIZATION_SCHEMA, "invocation_id": self.invocation_id,
                "attempt_id": self.attempt_id, "envelope_digest": self.envelope_digest}


@dataclass(frozen=True, slots=True)
class MemberExecutionRequest:
    envelope: InvocationEnvelope
    attempt_id: str
    arguments: dict[str, Any]
    mutating: bool

    @property
    def authorization(self) -> MemberAuthorizationRequest:
        return MemberAuthorizationRequest(self.envelope.invocation_id, self.attempt_id, self.envelope.digest)

    def to_dict(self) -> dict[str, Any]:
        return {"schema": MEMBER_EXECUTION_SCHEMA, "envelope": self.envelope.to_dict(),
                "attempt_id": self.attempt_id, "arguments": self.arguments, "mutating": self.mutating}

    @classmethod
    def from_mapping(cls, value: Any) -> MemberExecutionRequest:
        if (not isinstance(value, dict) or set(value) != {"schema", "envelope", "attempt_id", "arguments", "mutating"}
                or value["schema"] != MEMBER_EXECUTION_SCHEMA or not isinstance(value["arguments"], dict)
                or not isinstance(value["attempt_id"], str) or not _ATTEMPT_ID.fullmatch(value["attempt_id"])
                or type(value["mutating"]) is not bool):
            raise InvocationAdmissionError("authority_invalid", "invalid_member_execution_request")
        try:
            envelope = InvocationEnvelope.from_mapping(value["envelope"])
            arguments = value["arguments"]
            mutating = value["mutating"]
            if (envelope.logical_target is None or envelope.executor_node_ref == envelope.admitted_by
                    or (mutating and envelope.logical_target.address.partition_id is not None)
                    or (mutating and not envelope.control.idempotency_key)
                    or (not mutating and not side_effects_are_read_only(envelope.effect))
                    or envelope.control.deadline_at is None or envelope.input_digest != canonical_payload_digest(arguments)):
                raise ValueError("member_execution_binding_mismatch")
            request = cls(envelope, value["attempt_id"], arguments, mutating)
        except (ValueError, TypeError, RecursionError) as exc:
            raise InvocationAdmissionError("authority_invalid", "invalid_member_execution_binding") from exc
        return request


def member_execution_receipt(request: MemberExecutionRequest, attempt: InvocationAttempt, *,
                             result: Any = None, failure: InvocationAdmissionError | None = None) -> dict[str, Any]:
    return {"schema": MEMBER_EXECUTION_RESULT_SCHEMA, "envelope_digest": request.authorization.envelope_digest,
            "attempt": attempt.to_dict(), "result": result, "failure": failure.to_dict() if failure else None}


def read_member_execution_receipt(value: Any, request: MemberExecutionRequest) -> tuple[InvocationAttempt, Any, InvocationAdmissionError | None]:
    if (not isinstance(value, dict) or set(value) != {"schema", "envelope_digest", "attempt", "result", "failure"}
            or value["schema"] != MEMBER_EXECUTION_RESULT_SCHEMA
            or value["envelope_digest"] != request.authorization.envelope_digest):
        raise InvocationAdmissionError("authority_invalid", "member_execution_receipt_mismatch")
    try:
        attempt = InvocationAttempt.from_mapping(value["attempt"])
        envelope = request.envelope
        if (attempt.attempt_id != request.attempt_id or attempt.invocation_id != envelope.invocation_id
                or attempt.node_ref != envelope.executor_node_ref or attempt.ordinal != 1
                or attempt.runtime_root_ref != envelope.binding.provider.runtime_root_ref
                or attempt.finished_at is None or attempt.member_link_ref is not None):
            raise ValueError("member_execution_attempt_mismatch")
        if attempt.outcome == "completed":
            if value["failure"] is not None or attempt.result_digest != canonical_payload_digest({"result": value["result"]}):
                raise ValueError("member_execution_result_mismatch")
            return attempt, value["result"], None
        failure = value["failure"]
        if (value["result"] is not None or not isinstance(failure, dict) or set(failure) != {"code", "reason"}
                or not isinstance(failure["code"], str) or failure["code"] not in FAILURE_CODES
                or failure["code"] != attempt.failure_code or not isinstance(failure["reason"], str)
                or not re.fullmatch(r"[a-z][a-z0-9_]{0,95}", failure["reason"])):
            raise ValueError("member_execution_failure_mismatch")
        return attempt, None, InvocationAdmissionError(failure["code"], failure["reason"])
    except (ValueError, TypeError, RecursionError) as exc:
        raise InvocationAdmissionError("authority_invalid", "member_execution_receipt_mismatch") from exc


def observe_member_outcome(ctx: Any, params: Any, *, authenticated_issuer_node_id: str) -> dict[str, Any]:
    address = MemberAuthorizationRequest.from_mapping(params)
    config = ctx.config
    issuer = node_identity_token(authenticated_issuer_node_id)
    executor = node_identity_token(config.node_id)
    if config.role != "member" or not issuer or not executor or issuer == executor:
        raise InvocationAdmissionError("not_authorized", "member_outcome_scope_mismatch")
    journal = InvocationJournal(Path(ctx.paths.state_dir()))
    outcome = journal.member_terminal_outcome(
        address.invocation_id, address.attempt_id, address.envelope_digest,
        admitted_by="node:" + issuer, executor_node_ref="node:" + executor,
    )
    return {"schema": MEMBER_OUTCOME_SCHEMA, "address": address.to_dict(),
            "attempt": outcome.attempt.to_dict() if outcome else None,
            "failure_reason": outcome.failure_reason if outcome else None}


def read_member_outcome(value: Any, address: MemberAuthorizationRequest) -> MemberTerminalOutcome | None:
    if (not isinstance(value, dict) or set(value) != {"schema", "address", "attempt", "failure_reason"}
            or value["schema"] != MEMBER_OUTCOME_SCHEMA or value["address"] != address.to_dict()):
        raise InvocationAdmissionError("authority_invalid", "member_outcome_receipt_mismatch")
    if value["attempt"] is None and value["failure_reason"] is None:
        return None
    try:
        attempt = InvocationAttempt.from_mapping(value["attempt"])
        reason = value["failure_reason"]
        if (attempt.attempt_id != address.attempt_id or attempt.invocation_id != address.invocation_id
                or attempt.dispatched_at is not None or attempt.outcome not in {"completed", "failed", "cancelled"}
                or reason is not None and (not isinstance(reason, str) or not re.fullmatch(r"[a-z0-9_]{1,96}", reason))
                or attempt.outcome == "completed" and reason is not None):
            raise ValueError("member_outcome_receipt_mismatch")
        return MemberTerminalOutcome(attempt, reason)
    except (ValueError, TypeError) as exc:
        raise InvocationAdmissionError("authority_invalid", "member_outcome_receipt_mismatch") from exc


def verify_member_dispatch(value: Any, request: MemberAuthorizationRequest, *, request_id: str,
                           local_node_id: str, authenticated_issuer_node_id: str,
                           execution_phase: str | None = None) -> dict[str, Any]:
    """Consume the Hub's live reply and check the same native slot on this member."""
    from adaos.services.distributed_runtime.executor_observation import ExecutorObservationRequest
    from adaos.services.distributed_runtime.operations import TopologyExecutionError
    from adaos.services.distributed_runtime.service_invocation import observe_registered_service_executor

    expected = {
        "schema": MEMBER_EXECUTION_AUTHORIZATION_RESULT_SCHEMA if execution_phase else MEMBER_AUTHORIZATION_RESULT_SCHEMA,
        "request_id": request_id,
        "invocation_id": request.invocation_id, "attempt_id": request.attempt_id,
        "envelope_digest": request.envelope_digest, "admitted_by": "node:" + node_identity_token(authenticated_issuer_node_id),
        "executor_node_ref": "node:" + node_identity_token(local_node_id),
    }
    required = {*expected, "deadline_at", "executor_probe", "slot_digest"}
    if execution_phase is not None:
        expected["phase"] = execution_phase
        required.update({"phase", "grant"})
    if (not isinstance(value, dict)
            or set(value) != required
            or any(value[name] != required for name, required in expected.items())):
        raise InvocationAdmissionError("not_authorized", "member_authorization_mismatch")
    deadline = value["deadline_at"]
    if type(deadline) not in (int, float) or not 0 < deadline < 10**12:
        raise InvocationAdmissionError("authority_invalid", "member_authorization_invalid_deadline")
    if authority_time() >= deadline:
        raise InvocationAdmissionError("deadline_exceeded", "member_dispatch_expired")
    try:
        probe = ExecutorObservationRequest.from_mapping(value["executor_probe"])
        if probe.target_node_id != local_node_id or probe.issuer_node_id != authenticated_issuer_node_id:
            raise InvocationAdmissionError("not_authorized", "member_dispatch_scope_mismatch")
        witness = observe_registered_service_executor(probe.to_dict(), authenticated_issuer_node_id=authenticated_issuer_node_id)
    except TopologyExecutionError as exc:
        raise InvocationAdmissionError("binding_unavailable", "member_executor_unavailable") from exc
    if witness.get("state") != "ready":
        raise InvocationAdmissionError("binding_unavailable", witness["reason_code"])
    if _slot_digest(witness["runtime_slot_ref"], witness["resolved_manifest_digest"]) != value["slot_digest"]:
        raise InvocationAdmissionError("binding_mismatch", "member_executor_slot_changed")
    if authority_time() >= deadline:
        raise InvocationAdmissionError("deadline_exceeded", "member_dispatch_expired")
    if execution_phase is not None:
        try:
            grant = ApplicationAccessGrant.from_mapping(value["grant"])
        except (TypeError, ValueError) as exc:
            raise InvocationAdmissionError("authority_invalid", "member_authorization_grant_invalid") from exc
        return {**expected, "deadline_at": deadline, "grant": grant}
    return {**expected, "schema": MEMBER_DISPATCH_CHECK_RESULT_SCHEMA,
            "deadline_at": deadline, "execution_authority": False}


def _slot_digest(slot_ref: str, manifest_digest: str) -> str:
    return canonical_payload_digest({"runtime_slot_ref": slot_ref, "resolved_manifest_digest": manifest_digest})


def verify_member_invocation_origin(ctx: Any, envelope: InvocationEnvelope):
    from .invocation_authority import ApplicationInvocationAuthority
    from .invocation_execution import _verify_current_application_access
    from .logical_invocation import verify_current_member_logical_invocation

    authority = getattr(ctx, "authority_context", None) or ctx
    state = Path(getattr(ctx, "authority_state_dir", None) or authority.paths.state_dir())
    releases = ApplicationInvocationAuthority(state)
    with use_ctx(authority):
        _verify_current_application_access(authority, envelope)
        releases.recheck(envelope.application)
        provider = envelope.binding.provider
        if isinstance(provider, ApplicationEditionExecutionIdentity):
            releases.recheck_edition(provider)
        elif isinstance(provider, ApplicationExecutionIdentity) and provider != envelope.application:
            releases.recheck(provider)
        route = verify_current_member_logical_invocation(authority, envelope)
        grant = _verify_current_application_access(authority, envelope)
    return route, grant


def authorize_member_dispatch(
    ctx: Any, request: MemberAuthorizationRequest, *, authenticated_member_id: str,
    member_link_ref: str, request_id: str, execution_phase: str | None = None,
) -> dict[str, Any]:
    """Recheck the original authority and route on the current Hub."""
    from adaos.services.distributed_runtime.executor_observation import build_executor_observation_request
    from adaos.services.distributed_runtime.operations import TopologyExecutionError


    if (not isinstance(request_id, str) or not re.fullmatch(r"rpc_[a-f0-9]{32}", request_id)
            or execution_phase not in (None, "verify", "accept")):
        raise InvocationAdmissionError("authority_invalid", "invalid_member_authorization_request")
    authority = getattr(ctx, "authority_context", None) or ctx
    config = getattr(authority, "config", None)
    issuer = node_identity_token(getattr(config, "node_id", ""))
    executor = node_identity_token(authenticated_member_id)
    if getattr(config, "role", None) != "hub" or not issuer or not executor or issuer == executor:
        raise InvocationAdmissionError("not_authorized", "current_member_dispatch_required")
    state = Path(getattr(ctx, "authority_state_dir", None) or authority.paths.state_dir())
    journal = InvocationJournal(state)

    def dispatched_envelope():
        return journal.require_current_member_dispatch(
            request.invocation_id, request.attempt_id, request.envelope_digest,
            executor_node_ref="node:" + executor, member_link_ref=member_link_ref,
        )

    envelope = dispatched_envelope()
    if envelope.admitted_by != "node:" + issuer:
        raise InvocationAdmissionError("not_authorized", "current_member_dispatch_required")
    route, grant = verify_member_invocation_origin(authority, envelope)
    if route.selected is None:
        raise InvocationAdmissionError("binding_unavailable", "logical_member_route_changed")
    try:
        probe = build_executor_observation_request(route.executor_binding or route.active_binding, route.selected,
                                                   issuer_node_id=config.node_id)
    except TopologyExecutionError as exc:
        raise InvocationAdmissionError("binding_unavailable", "member_executor_unavailable") from exc
    dispatched_envelope()
    if execution_phase == "accept":
        journal.accept_member_dispatch(envelope, request.attempt_id, member_link_ref=member_link_ref)
    return {
        "schema": MEMBER_EXECUTION_AUTHORIZATION_RESULT_SCHEMA if execution_phase else MEMBER_AUTHORIZATION_RESULT_SCHEMA,
        "request_id": request_id,
        "invocation_id": request.invocation_id, "attempt_id": request.attempt_id,
        "envelope_digest": request.envelope_digest, "admitted_by": envelope.admitted_by,
        "executor_node_ref": envelope.executor_node_ref, "deadline_at": envelope.control.deadline_at,
        "executor_probe": probe.to_dict(),
        "slot_digest": _slot_digest(envelope.binding.runtime_slot_ref, envelope.binding.resolved_manifest_digest),
        **({"phase": execution_phase, "grant": grant.to_dict()} if execution_phase is not None else {}),
    }
