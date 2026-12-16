"""Trusted tool-invocation identity bound by Core ingress.

Request identity is transport metadata, not an application argument.  Skills may
read it through :mod:`adaos.sdk.access`, but only trusted HTTP, authenticated
dialog transport or authenticated subnet RPC ingress is allowed to bind it.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
import hashlib
import json
import logging
from threading import Lock
from typing import TYPE_CHECKING, Any, Iterator, Literal, Mapping

from adaos.domain.invocation import InvocationAdmissionError, InvocationEnvelope
from adaos.domain.resource_declaration import LocalResourceDeclarationBinding

if TYPE_CHECKING:
    from adaos.domain.application_access import ApplicationAccessGrant
    from adaos.domain.event_envelope import InvocationRef


@dataclass(frozen=True, slots=True)
class _AcceptedExecutorFacts:
    """Owner facts from the actual worker fence, not SDK-supplied authority."""

    component_permissions: tuple[str, ...]
    grant: ApplicationAccessGrant
    resource_declaration_binding: LocalResourceDeclarationBinding | None = None


@dataclass(frozen=True, slots=True)
class _InvocationState:
    ingress: dict[str, str | None]
    envelope: InvocationEnvelope | None = None
    executing: bool = False
    attempt: Any = None
    executor_facts: _AcceptedExecutorFacts | None = None


_INVOCATION: ContextVar[_InvocationState | None] = ContextVar(
    "adaos_verified_invocation",
    default=None,
)


ToolCompatibilityRoute = Literal["development", "application_claims", "ambient"]
ToolCompatibilityStage = Literal["entered", "transport_replay", "transport_wait", "dispatch_ready", "local_result"]
ToolCompatibilityEffect = Literal["unknown", "read", "may_mutate"]
_COMPATIBILITY_LOCK = Lock()
_COMPATIBILITY_COUNTS: dict[tuple[ToolCompatibilityRoute, ToolCompatibilityStage, ToolCompatibilityEffect], int] = {}
_compatibility_log = logging.getLogger("adaos.invocation.compatibility")


def record_tool_compatibility(
    route: ToolCompatibilityRoute,
    stage: ToolCompatibilityStage,
    effect: ToolCompatibilityEffect = "unknown",
) -> None:
    """Record only bounded ingress and policy facts, without caller or request identifiers."""
    key = route, stage, effect
    with _COMPATIBILITY_LOCK:
        count = _COMPATIBILITY_COUNTS.get(key, 0) + 1
        _COMPATIBILITY_COUNTS[key] = count
    # Keep warning volume logarithmic for each known compatibility path.
    if count & (count - 1) == 0:
        level = logging.WARNING if effect == "may_mutate" else logging.INFO
        _compatibility_log.log(level, "ToolCall compatibility route=%s stage=%s effect=%s count=%d", *key, count)


def tool_compatibility_snapshot() -> dict[str, Any]:
    with _COMPATIBILITY_LOCK:
        counters = sorted(_COMPATIBILITY_COUNTS.items())
    return {
        "schema": "adaos.invocation.tool_compatibility.v1",
        "scope": "runtime_process",
        "counts": [{"route": route, "stage": stage, "effect": effect, "count": count}
                   for (route, stage, effect), count in counters],
    }


def current_invocation() -> dict[str, Any] | None:
    """Return a defensive copy of the current verified ingress identity."""

    value = _INVOCATION.get()
    if value is None:
        return None
    if value.envelope is None:
        return dict(value.ingress)
    from adaos.services.applications.invocation_attempt import ContinuationInvocationAttempt

    control = (value.attempt.original_control if isinstance(value.attempt, ContinuationInvocationAttempt)
               else value.envelope.control)
    return {
        **value.ingress, **value.envelope.projection(),
        "request_id": control.request_id,
        "idempotency_key": control.idempotency_key,
    }


def current_envelope() -> InvocationEnvelope | None:
    """The admitted Core record, never reconstructed from SDK/transport args."""
    value = _INVOCATION.get()
    return value.envelope if value is not None else None


def current_invocation_ref() -> InvocationRef | None:
    """Return correlation from the current admitted invocation, never authority."""
    value = _INVOCATION.get()
    if value is None or value.envelope is None:
        return None
    from adaos.domain.event_envelope import InvocationRef

    envelope = value.envelope
    attempt_id = getattr(value.attempt, "attempt_id", None)
    return InvocationRef(
        invocation_id=envelope.invocation_id,
        root_invocation_id=envelope.root_invocation_id,
        parent_invocation_id=envelope.parent_invocation_id,
        attempt_id=attempt_id if isinstance(attempt_id, str) and attempt_id else None,
    )


def invocation_is_executing() -> bool:
    value = _INVOCATION.get()
    return bool(value and value.executing)


def invocation_is_accepted() -> bool:
    value = _INVOCATION.get()
    return bool(value and value.executing and value.attempt is not None and value.attempt.accepted())


def current_invocation_attempt() -> Any:
    value = _INVOCATION.get()
    return value.attempt if value is not None else None


@contextmanager
def invocation_execution_scope() -> Iterator[None]:
    """Mark the actual executor hop; a nested operation needs child admission."""
    value = _INVOCATION.get()
    if value is None or value.envelope is None:
        yield
        return
    if value.executing:
        raise InvocationAdmissionError("authority_invalid", "nested_admission_required")
    marker = _INVOCATION.set(_InvocationState(value.ingress, value.envelope, True, value.attempt))
    try:
        yield
    finally:
        _INVOCATION.reset(marker)


def mark_invocation_accepted() -> bool:
    value = _INVOCATION.get()
    if value is None or value.envelope is None:
        return False
    if not value.executing or value.attempt is None:
        raise InvocationAdmissionError("authority_invalid", "invocation_attempt_missing")
    value.attempt.accept()
    return getattr(value.attempt, "journal", None) is not None


def bind_accepted_executor_facts(
    contract: Mapping[str, Any], grant: ApplicationAccessGrant,
    *, resource_declaration_binding: LocalResourceDeclarationBinding | None = None,
) -> None:
    """Bind the rechecked local declaration and grant to this accepted attempt.

    These are secondary SDK operation policy inputs, not permission IDs
    added to the envelope. They never authorize generic sdk.access.require.
    """
    from adaos.domain.artifact_release import canonical_payload_digest

    value = _INVOCATION.get()
    envelope = current_envelope()
    if (
        value is None or envelope is None or not invocation_is_accepted()
        or value.executor_facts is not None
        or canonical_payload_digest(dict(contract)) != envelope.binding.contract_digest
        or contract.get("side_effects") != envelope.effect
        or grant.grant_id != envelope.grant_ref
        or grant.revision != envelope.grant_revision
        or grant.application_id != envelope.application.application_id
        or grant.subject_ref != envelope.principal.subject.ref()
        or grant.reviewed_permission_profile_digest != envelope.application.permission_profile_digest
        or grant.status != "active"
        or resource_declaration_binding is not None and (
            not isinstance(resource_declaration_binding, LocalResourceDeclarationBinding)
            or resource_declaration_binding.component_ref != envelope.binding.component_ref
            or resource_declaration_binding.package_digest != envelope.binding.package_digest
            or resource_declaration_binding.package_manifest_digest != envelope.binding.package_manifest_digest
        )
    ):
        raise InvocationAdmissionError("authority_invalid", "executor_policy_facts_mismatch")
    _INVOCATION.set(replace(
        value, executor_facts=_AcceptedExecutorFacts(
            tuple(contract["permissions"]), grant, resource_declaration_binding,
        ),
    ))


def current_accepted_executor_facts() -> _AcceptedExecutorFacts | None:
    value = _INVOCATION.get()
    return (
        value.executor_facts
        if value is not None and invocation_is_accepted()
        and value.attempt.snapshot().outcome == "accepted"
        else None
    )


@contextmanager
def admitted_invocation(envelope: InvocationEnvelope, *, attempt: Any = None) -> Iterator[None]:
    """Promote the same trusted ingress to one immutable admitted identity.

    Do not create a parallel ambient authority stack. A future child adapter
    must explicitly attenuate its parent; re-entering a root scope is not a
    child admission.
    """
    from adaos.services.policy.caller import current_caller, current_caller_scope

    value = _INVOCATION.get()
    scope = current_caller_scope()
    if (
        value is None or value.envelope is not None
        or current_caller() != envelope.principal.actor
        or scope is not None and scope != envelope.effective_scope
        or value.ingress.get("request_id") not in {None, envelope.control.request_id}
        or value.ingress.get("idempotency_key") != envelope.control.idempotency_key
        or value.ingress.get("webspace_id") != envelope.origin.webspace_id
    ):
        raise InvocationAdmissionError("authority_invalid", "invocation_ingress_mismatch")
    if attempt is not None and attempt.envelope != envelope:
        raise InvocationAdmissionError("authority_invalid", "attempt_envelope_mismatch")
    marker = _INVOCATION.set(_InvocationState(dict(value.ingress), envelope, False, attempt))
    try:
        yield
    finally:
        _INVOCATION.reset(marker)


def dialog_source_message_id(webspace_id: str) -> str | None:
    """Address a human message by the authenticated transport event, including its scope."""
    invocation = current_invocation() or {}
    actor = invocation.get("conversation_actor_id")
    event = invocation.get("idempotency_key") or invocation.get("request_id")
    if not actor or not event or not webspace_id or invocation.get("webspace_id") != webspace_id:
        return None
    address = json.dumps([webspace_id, actor, event], ensure_ascii=True, separators=(",", ":"))
    return "m.dialog." + hashlib.sha256(address.encode()).hexdigest()


@contextmanager
def verified_invocation(
    *,
    request_id: str | None,
    idempotency_key: str | None,
    webspace_id: str | None = None,
    conversation_actor_id: str | None = None,
    conversation_focus_ref: str | None = None,
    interaction_response_id: str | None = None,
) -> Iterator[None]:
    """Bind request identity and addressed webspace at trusted ingress."""

    if current_envelope() is not None:
        raise InvocationAdmissionError("authority_invalid", "nested_admission_required")
    value = {
        "request_id": str(request_id or "").strip() or None,
        "idempotency_key": str(idempotency_key or "").strip() or None,
    }
    bound_webspace = str(webspace_id or "").strip()
    if bound_webspace:
        value["webspace_id"] = bound_webspace
    if interaction_response_id:
        value["interaction_response_id"] = interaction_response_id
    if conversation_actor_id:
        value["conversation_actor_id"] = conversation_actor_id
        if conversation_focus_ref:
            value["conversation_focus_ref"] = conversation_focus_ref
    marker = _INVOCATION.set(_InvocationState(value))
    try:
        yield
    finally:
        _INVOCATION.reset(marker)


__all__ = [
    "admitted_invocation", "current_envelope", "current_invocation", "current_invocation_ref",
    "verified_invocation",
]
