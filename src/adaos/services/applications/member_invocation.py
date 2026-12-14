"""Current Hub authorization of one dispatched Application attempt."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Mapping

from adaos.domain.invocation import InvocationAdmissionError
from adaos.domain.node_identity import node_identity_token
from adaos.services.agent_context import use_ctx
from adaos.services.invocation_journal import InvocationJournal

from .invocation_execution import _verify_current_application_access
from .logical_invocation import verify_current_member_logical_invocation


MEMBER_AUTHORIZATION_SCHEMA = "adaos.invocation.member_authorization.v1"
MEMBER_AUTHORIZATION_RESULT_SCHEMA = "adaos.invocation.member_authorization_result.v1"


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


def authorize_member_dispatch(
    ctx: Any, request: MemberAuthorizationRequest, *, authenticated_member_id: str,
    member_link_ref: str, request_id: str,
) -> dict[str, Any]:
    """Recheck the original authority and route on the current Hub."""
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
        verify_current_member_logical_invocation(authority, envelope)
        _verify_current_application_access(authority, envelope)
    dispatched_envelope()
    return {
        "schema": MEMBER_AUTHORIZATION_RESULT_SCHEMA, "request_id": request_id,
        "invocation_id": request.invocation_id, "attempt_id": request.attempt_id,
        "envelope_digest": request.envelope_digest, "admitted_by": envelope.admitted_by,
        "executor_node_ref": envelope.executor_node_ref, "deadline_at": envelope.control.deadline_at,
    }
