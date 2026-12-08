"""Authenticated browser ingress adapter for Core-owned launch references."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from adaos.domain.invocation import InvocationAdmissionError, InvocationPrincipal
from adaos.domain.personalization_access import SubjectRef
from adaos.services.applications.invocation_context import InvocationContextService
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.runtime_executor import BrowserControlBusy, run_runtime_browser_control


CONTEXT_HEADER = "X-AdaOS-Invocation-Context"
WEBSPACE_HEADER = "X-AdaOS-Webspace-Id"


class BrowserInvocationContextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projection_generation: str = Field(min_length=1, max_length=200)
    scenario_id: str = Field(min_length=1, max_length=200)
    modal_id: str | None = Field(default=None, min_length=1, max_length=256)
    launcher_id: str | None = Field(default=None, min_length=1, max_length=256)
    application_id: str | None = Field(default=None, min_length=1, max_length=200)
    application_release_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")


def invocation_failure_http(exc: InvocationAdmissionError) -> HTTPException:
    status = {
        "context_missing": 409,
        "context_stale": 409,
        "context_ambiguous": 409,
        "authority_invalid": 403,
        "not_authorized": 403,
        "binding_unavailable": 503,
        "binding_mismatch": 409,
        "deadline_exceeded": 408,
        "cancelled": 409,
        "idempotency_conflict": 409,
        "outcome_unknown": 409,
        "execution_failed": 500,
    }[exc.code]
    return HTTPException(status_code=status, detail=exc.to_dict())


def invocation_context_service(ctx: Any) -> InvocationContextService:
    return InvocationContextService(Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir()))


def verified_browser_invocation_principal(
    request: Request, ctx: Any, webspace_id: str,
) -> tuple[InvocationPrincipal, DesktopPrincipal]:
    """Use only the actual authenticated transport principal.

    Desktop-purpose credentials and the verified local owner ingress can
    use browser launch references. A scoped skill credential with a claimed
    browser scope cannot be promoted to a Desktop session here.
    """
    actor = getattr(request.state, "adaos_verified_caller", None)
    principal = getattr(request.state, "adaos_desktop_principal", None)
    if not isinstance(actor, SubjectRef):
        raise InvocationAdmissionError("not_authorized", "verified_browser_principal_required")
    if principal is None and getattr(request.state, "adaos_owner_node_credential", False):
        principal = DesktopPrincipal(actor)
    if not isinstance(principal, DesktopPrincipal) or principal.actor != actor:
        raise InvocationAdmissionError("not_authorized", "verified_browser_principal_required")
    try:
        from adaos.services.personalization_runtime import personalization_access_service

        desktop = DesktopAccessService(access=personalization_access_service(ctx))
        desktop.require_attachment(principal, webspace_id)
        subject, session_ref = desktop.invocation_subject(principal)
    except (CallerAccessDenied, ValueError) as exc:
        raise InvocationAdmissionError("not_authorized", "desktop_authority_unavailable") from exc
    return InvocationPrincipal(actor, subject, session_ref, session_ref or actor.ref()), principal


async def issue_browser_invocation_context(
    request: Request, ctx: Any, webspace_id: str, body: BrowserInvocationContextRequest,
) -> dict[str, Any]:
    def issue():
        principal, desktop = verified_browser_invocation_principal(request, ctx, webspace_id)
        return invocation_context_service(ctx).issue(
            principal, webspace_id=webspace_id, generation=body.projection_generation,
            scenario_id=body.scenario_id, modal_id=body.modal_id, launcher_id=body.launcher_id,
            claimed_application_id=body.application_id, claimed_release_digest=body.application_release_digest,
            session_expires_at=desktop.expires_at,
        ).to_dict()

    try:
        return await run_runtime_browser_control(issue)
    except InvocationAdmissionError as exc:
        raise invocation_failure_http(exc) from exc
    except BrowserControlBusy as exc:
        raise HTTPException(status_code=503, detail="browser_control_busy", headers={"Retry-After": "1"}) from exc
