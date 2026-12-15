"""Check the exact receiver and current Hub authority of a dispatched attempt."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import time
from typing import Any, Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import InvocationAdmissionError
from adaos.domain.node_identity import node_identity_token
from adaos.services.agent_context import use_ctx
from adaos.services.invocation_journal import InvocationJournal

MEMBER_AUTHORIZATION_SCHEMA = "adaos.invocation.member_authorization.v1"
MEMBER_AUTHORIZATION_RESULT_SCHEMA = "adaos.invocation.member_authorization_result.v2"
MEMBER_DISPATCH_CHECK_RESULT_SCHEMA = "adaos.invocation.member_dispatch_check_result.v1"
MEMBER_AUTHORIZATION_METHOD = "distributed.application.authorize"
MEMBER_DISPATCH_CHECK_METHOD = "distributed.application.check_dispatch"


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
        patterns = ((self.invocation_id, r"inv:[a-f0-9]{32}"), (self.attempt_id, r"attempt:[a-f0-9]{32}"),
                    (self.envelope_digest, r"sha256:[a-f0-9]{64}"))
        if any(not isinstance(value, str) or not re.fullmatch(pattern, value) for value, pattern in patterns):
            raise InvocationAdmissionError("authority_invalid", "invalid_member_authorization_request")

    def to_dict(self) -> dict[str, str]:
        return {"schema": MEMBER_AUTHORIZATION_SCHEMA, "invocation_id": self.invocation_id,
                "attempt_id": self.attempt_id, "envelope_digest": self.envelope_digest}


def verify_member_dispatch(value: Any, request: MemberAuthorizationRequest, *, request_id: str,
                           local_node_id: str, authenticated_issuer_node_id: str) -> dict[str, Any]:
    """Consume the Hub's live reply and check the same native slot on this member."""
    from adaos.services.distributed_runtime.executor_observation import ExecutorObservationRequest
    from adaos.services.distributed_runtime.operations import TopologyExecutionError
    from adaos.services.distributed_runtime.service_invocation import observe_registered_service_executor

    expected = {
        "schema": MEMBER_AUTHORIZATION_RESULT_SCHEMA, "request_id": request_id,
        "invocation_id": request.invocation_id, "attempt_id": request.attempt_id,
        "envelope_digest": request.envelope_digest, "admitted_by": "node:" + node_identity_token(authenticated_issuer_node_id),
        "executor_node_ref": "node:" + node_identity_token(local_node_id),
    }
    if (not isinstance(value, dict)
            or set(value) != {*expected, "deadline_at", "executor_probe", "slot_digest"}
            or any(value[name] != required for name, required in expected.items())):
        raise InvocationAdmissionError("not_authorized", "member_authorization_mismatch")
    deadline = value["deadline_at"]
    if type(deadline) not in (int, float) or not 0 < deadline < 10**12:
        raise InvocationAdmissionError("authority_invalid", "member_authorization_invalid_deadline")
    if time.time() >= deadline:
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
    if time.time() >= deadline:
        raise InvocationAdmissionError("deadline_exceeded", "member_dispatch_expired")
    return {**expected, "schema": MEMBER_DISPATCH_CHECK_RESULT_SCHEMA,
            "deadline_at": deadline, "execution_authority": False}


def _slot_digest(slot_ref: str, manifest_digest: str) -> str:
    return canonical_payload_digest({"runtime_slot_ref": slot_ref, "resolved_manifest_digest": manifest_digest})


def authorize_member_dispatch(
    ctx: Any, request: MemberAuthorizationRequest, *, authenticated_member_id: str,
    member_link_ref: str, request_id: str,
) -> dict[str, Any]:
    """Recheck the original authority and route on the current Hub."""
    from adaos.services.distributed_runtime.executor_observation import build_executor_observation_request
    from adaos.services.distributed_runtime.operations import TopologyExecutionError

    from .invocation_execution import _verify_current_application_access
    from .logical_invocation import verify_current_member_logical_invocation

    if not isinstance(request_id, str) or not re.fullmatch(r"rpc_[a-f0-9]{32}", request_id):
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
    with use_ctx(authority):
        _verify_current_application_access(authority, envelope)
        route = verify_current_member_logical_invocation(authority, envelope)
        if route.selected is None:
            raise InvocationAdmissionError("binding_unavailable", "logical_member_route_changed")
        try:
            probe = build_executor_observation_request(route.active_binding, route.selected, issuer_node_id=config.node_id)
        except TopologyExecutionError as exc:
            raise InvocationAdmissionError("binding_unavailable", "member_executor_unavailable") from exc
        _verify_current_application_access(authority, envelope)
    dispatched_envelope()
    return {
        "schema": MEMBER_AUTHORIZATION_RESULT_SCHEMA, "request_id": request_id,
        "invocation_id": request.invocation_id, "attempt_id": request.attempt_id,
        "envelope_digest": request.envelope_digest, "admitted_by": envelope.admitted_by,
        "executor_node_ref": envelope.executor_node_ref, "deadline_at": envelope.control.deadline_at,
        "executor_probe": probe.to_dict(),
        "slot_digest": _slot_digest(envelope.binding.runtime_slot_ref, envelope.binding.resolved_manifest_digest),
    }
