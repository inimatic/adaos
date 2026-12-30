"""Authenticated browser ingress adapter for Core-owned launch references."""
from __future__ import annotations

from pathlib import Path
import sqlite3
import time
from typing import Any

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from adaos.domain.invocation import InvocationAdmissionError, InvocationPrincipal, normalize_idempotency_key
from adaos.domain.personalization_access import ScopeRef, SubjectRef
from adaos.services.applications.invocation_context import InvocationContextService
from adaos.services.applications.read_observation import collect_read_timings
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.runtime_executor import BrowserControlBusy, run_runtime_browser_control
from adaos.services.yjs.projection_convergence import InvocationPublicationCut, InvocationPublicationPending


CONTEXT_HEADER = "X-AdaOS-Invocation-Context"
WEBSPACE_HEADER = "X-AdaOS-Webspace-Id"
_CONTEXT_PUBLICATION_WAIT_SECONDS = 0.45
_CONTEXT_OWNER_TIMINGS = {
    "context.application.invocation_context_issue.launch_surface": "launch-surface",
    "context.application.invocation_context_issue.launch_surface_recheck": "launch-surface-recheck",
    "context.application.invocation_context_issue.native_channel": "native-channel",
    "context.application.invocation_context_issue.launcher_package": "launcher-package",
    "context.application.invocation_release_authority.release_source": "release-source",
    "context.application.invocation_release_authority.release_interface": "release-interface",
    "context.application.invocation_release_authority.runtime_admission": "runtime-admission",
}


class BrowserInvocationContextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projection_generation: str = Field(min_length=1, max_length=200)
    scenario_id: str = Field(min_length=1, max_length=200)
    modal_id: str | None = Field(default=None, min_length=1, max_length=256)
    launcher_id: str | None = Field(default=None, min_length=1, max_length=256)
    application_id: str | None = Field(default=None, min_length=1, max_length=200)
    application_release_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")


class BrowserInvocationObservationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invocation_id: str | None = Field(default=None, pattern=r"^inv:[0-9a-f]{32}$")
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=512)

    @model_validator(mode="after")
    def one_selector(self):
        if (self.invocation_id is None) == (self.idempotency_key is None):
            raise ValueError("one invocation observation selector required")
        if self.idempotency_key is not None and not normalize_idempotency_key(self.idempotency_key):
            raise ValueError("idempotency key is empty")
        return self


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
        "invalid_input": 422,
        "outcome_unknown": 409,
        "result_unavailable": 409,
        "execution_failed": 500,
    }[exc.code]
    return HTTPException(status_code=status, detail=exc.to_dict())


def invocation_context_service(ctx: Any) -> InvocationContextService:
    return InvocationContextService(Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir()))


def verified_browser_invocation_principal(
    request: Request, ctx: Any, webspace_id: str, *, production_workspace: bool = False,
    timings: dict[str, float] | None = None,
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

    def observe(phase: str, started: float) -> None:
        if timings is not None:
            timings[phase] = timings.get(phase, 0.0) + (time.perf_counter() - started) * 1000

    try:
        from adaos.services.personalization_runtime import personalization_access_service

        started = time.perf_counter()
        access = personalization_access_service(ctx)
        desktop = DesktopAccessService(access=access)
        observe("principal-store", started)
        started = time.perf_counter()
        with access.read_batch():
            observe("principal-facts", started)
            started = time.perf_counter()
            try:
                if production_workspace:
                    desktop.require(principal, webspace_id)
                else:
                    desktop.require_attachment(principal, webspace_id)
            finally:
                observe("principal-desktop", started)
            started = time.perf_counter()
            invocation_principal = desktop.invocation_principal(principal)
            observe("principal-subject", started)
    except (CallerAccessDenied, ValueError) as exc:
        raise InvocationAdmissionError("not_authorized", "desktop_authority_unavailable") from exc
    if production_workspace:
        # The current classification also confirms attachment to an existing row.
        from adaos.services.workspaces.index import get_workspace_kind

        try:
            workspace_kind = get_workspace_kind(webspace_id)
        except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
            raise InvocationAdmissionError("authority_invalid", "workspace_authority_unavailable") from exc
        if not workspace_kind or str(workspace_kind).lower() == "dev":
            raise InvocationAdmissionError("authority_invalid", "launch_cannot_execute_dev")
    return invocation_principal, principal


async def issue_browser_invocation_context(
    request: Request, ctx: Any, webspace_id: str, body: BrowserInvocationContextRequest,
    *, timings: dict[str, float] | None = None,
) -> dict[str, Any]:
    original_principal: InvocationPrincipal | None = None

    def observe(phase: str, started: float) -> None:
        if timings is not None:
            timings[phase] = timings.get(phase, 0.0) + (time.perf_counter() - started) * 1000

    def issue(publication: InvocationPublicationCut | None = None):
        nonlocal original_principal
        started = time.perf_counter()
        try:
            principal, desktop = verified_browser_invocation_principal(request, ctx, webspace_id, timings=timings)
        finally:
            observe("principal", started)
        if original_principal is not None and principal != original_principal:
            raise InvocationAdmissionError("not_authorized", "desktop_authority_unavailable")
        original_principal = principal
        started = time.perf_counter()
        native_timings = {} if timings is not None else None
        try:
            with collect_read_timings(native_timings, prefix="context"):
                return invocation_context_service(ctx).issue(
                    principal, webspace_id=webspace_id, generation=body.projection_generation,
                    scenario_id=body.scenario_id, modal_id=body.modal_id, launcher_id=body.launcher_id,
                    claimed_application_id=body.application_id, claimed_release_digest=body.application_release_digest,
                    session_expires_at=desktop.expires_at, expected_publication=publication,
                ).to_dict()
        finally:
            observe("authority", started)
            if timings is not None and native_timings:
                for field, label in _CONTEXT_OWNER_TIMINGS.items():
                    if field in native_timings:
                        timings[label] = timings.get(label, 0.0) + native_timings[field]

    async def dispatch(publication: InvocationPublicationCut | None = None) -> dict[str, Any]:
        submitted = time.perf_counter()

        def run():
            observe("control-queue", submitted)
            return issue(publication)

        return await run_runtime_browser_control(run)

    try:
        try:
            return await dispatch()
        except InvocationPublicationPending as exc:
            started = time.perf_counter()
            try:
                if not await exc.publication.wait(timeout=_CONTEXT_PUBLICATION_WAIT_SECONDS):
                    raise
            finally:
                observe("publication-wait", started)
            publication = exc.publication
        return await dispatch(publication)
    except InvocationAdmissionError as exc:
        raise invocation_failure_http(exc) from exc
    except BrowserControlBusy as exc:
        raise HTTPException(status_code=503, detail="browser_control_busy", headers={"Retry-After": "1"}) from exc


async def observe_browser_invocation(
    request: Request, ctx: Any, webspace_id: str, body: BrowserInvocationObservationRequest, *,
    cancel_unaccepted: bool = False,
) -> dict[str, Any]:
    """Observe a human's own redacted durable receipt, not an execution grant."""
    from adaos.services.invocation_journal import InvocationJournal

    def observe():
        principal, _ = verified_browser_invocation_principal(request, ctx, webspace_id)
        scope = ScopeRef("webspace", webspace_id)
        journal = InvocationJournal(Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir()))
        if cancel_unaccepted:
            if body.invocation_id is None:
                raise InvocationAdmissionError("authority_invalid", "invocation_cancel_address_required")
            observed = journal.cancel_unaccepted(principal, scope, body.invocation_id)
        else:
            observed = journal.observe(
                principal, scope, invocation_id=body.invocation_id,
                key=normalize_idempotency_key(body.idempotency_key) if body.idempotency_key is not None else None,
            )
        if observed is None:
            # Unknown and someone else's invocation are indistinguishable.
            raise HTTPException(status_code=404, detail={"code": "invocation_not_found"})
        result = journal.project_result(observed)
        if cancel_unaccepted:
            result["cancel_applied"] = observed.attempt.outcome == "cancelled" and observed.attempt.accepted_at is None
        return result

    try:
        return await run_runtime_browser_control(observe)
    except InvocationAdmissionError as exc:
        raise invocation_failure_http(exc) from exc
    except BrowserControlBusy as exc:
        raise HTTPException(status_code=503, detail="browser_control_busy", headers={"Retry-After": "1"}) from exc


async def reconcile_browser_invocation(
    request: Request, ctx: Any, webspace_id: str, body: BrowserInvocationObservationRequest,
) -> dict[str, Any]:
    """Resolve one actor-scoped outcome using the original executor's journal."""
    from adaos.services.applications.member_execution import probe_member_outcome
    from adaos.services.invocation_journal import InvocationJournal, InvocationObservation

    scope = ScopeRef("webspace", webspace_id)
    journal = InvocationJournal(Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir()))

    def authorize():
        principal, _ = verified_browser_invocation_principal(request, ctx, webspace_id)
        target = journal.member_reconciliation_target(
            principal, scope, invocation_id=body.invocation_id,
            key=normalize_idempotency_key(body.idempotency_key) if body.idempotency_key is not None else None,
        )
        if target is None:
            raise HTTPException(status_code=404, detail={"code": "invocation_not_found"})
        return principal, target

    def reply(observed: InvocationObservation, *, state: str, reason: str | None = None):
        return {"schema": "adaos.invocation.reconciliation.v1", "state": state, "reason": reason,
                "observation": journal.project_result(observed)}

    try:
        principal, target = await run_runtime_browser_control(authorize)
        status = target.observation.projection()["status"]
        if status != "outcome_unknown":
            if status == "in_progress":
                return reply(target.observation, state="pending", reason="invocation_in_progress")
            return reply(target.observation, state="already_settled")
        if target.observation.attempt.dispatched_at is None:
            return reply(target.observation, state="unavailable", reason="invocation_member_dispatch_missing")

        received, reason = await probe_member_outcome(ctx, target)

        def finish():
            confirmed, _ = verified_browser_invocation_principal(request, ctx, webspace_id)
            if confirmed != principal:
                raise InvocationAdmissionError("not_authorized", "desktop_authority_unavailable")
            if received is None:
                observed = journal.observe(principal, scope, invocation_id=target.observation.attempt.invocation_id)
                changed = False
            else:
                observed, changed = journal.reconcile_member_outcome(principal, scope, target, received)
            if observed is None:
                raise HTTPException(status_code=404, detail={"code": "invocation_not_found"})
            if changed:
                return reply(observed, state="reconciled")
            status = observed.projection()["status"]
            if status == "in_progress":
                return reply(observed, state="pending", reason="invocation_in_progress")
            if status != "outcome_unknown":
                return reply(observed, state="already_settled")
            return reply(observed, state="unavailable", reason=reason or "member_terminal_outcome_unavailable")

        return await run_runtime_browser_control(finish)
    except InvocationAdmissionError as exc:
        raise invocation_failure_http(exc) from exc
    except BrowserControlBusy as exc:
        raise HTTPException(status_code=503, detail="browser_control_busy", headers={"Retry-After": "1"}) from exc
