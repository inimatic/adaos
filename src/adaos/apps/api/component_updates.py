from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from adaos.apps.api.auth import require_token
from adaos.apps.api.notifications import notification_user
from adaos.services.applications.access import ApplicationAccessError
from adaos.services.applications.runtime_channel import RuntimeChannelConflict
from adaos.services.artifact_pipeline.activation import ActivationError
from adaos.services.component_updates import ComponentUpdateService


router = APIRouter(tags=["component-updates"], dependencies=[Depends(require_token)])


class _NoticeReconciler:
    """Repair legacy projections off the read path, with one bounded worker.

    Builder completion and Trial acceptance already write notices synchronously.
    GET must read that projection, not replay every historical Builder session.
    Recovery is coalesced per state root/room; archive recovery runs once per
    root and process, while selected Trial recovery can run every 60 seconds.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pending: OrderedDict[tuple[str, str], ComponentUpdateService] = OrderedDict()
        self.next_at: OrderedDict[tuple[str, str], float] = OrderedDict()
        self.recovered: OrderedDict[str, None] = OrderedDict()
        self.worker: threading.Thread | None = None
        self.active: tuple[str, str] | None = None

    def schedule(self, service: ComponentUpdateService, webspace_id: str) -> bool:
        from adaos.services.runtime_paths import current_state_dir

        key = (str(service.state_dir or current_state_dir()), webspace_id)
        with self.lock:
            if time.monotonic() < self.next_at.get(key, 0) or len(self.pending) >= 16:
                return key in self.pending or self.active == key
            self.pending[key] = service
            self.next_at[key] = time.monotonic() + 60.0
            self.next_at.move_to_end(key)
            while len(self.next_at) > 64:
                self.next_at.popitem(last=False)
            if self.worker is None:
                self.worker = threading.Thread(
                    target=self._run, name="adaos-component-update-recovery", daemon=True
                )
                self.worker.start()
            return True

    def _run(self) -> None:
        while True:
            with self.lock:
                if not self.pending:
                    self.worker = None
                    return
                (root, room), service = self.pending.popitem(last=False)
                self.active = (root, room)
            try:
                if root not in self.recovered:
                    service.reconcile_builder_sessions()
                    self.recovered[root] = None
                    while len(self.recovered) > 16:
                        self.recovered.popitem(last=False)
                service.reconcile_local_trials(room)
            except Exception:
                logging.getLogger(__name__).exception("Component notice recovery deferred")
            finally:
                with self.lock:
                    self.active = None


_NOTICE_RECONCILER = _NoticeReconciler()


def _get_service() -> ComponentUpdateService:
    return ComponentUpdateService()


def _acceptance_receipt(result: Any) -> dict[str, Any]:
    """Return the stable acceptance identity, not its internal projections.

    Publication carries full workflow and runtime-refresh diagnostics for local
    recovery.  Sending those private projections to the desktop made a single
    successful acceptance response exceed a megabyte even though the client
    only needs acknowledgement and the newly selected runtime identity.
    """

    source = dict(result) if isinstance(result, dict) else {}
    workflow = source.get("workflow") if isinstance(source.get("workflow"), dict) else {}
    delivery = workflow.get("delivery") if isinstance(workflow.get("delivery"), dict) else {}
    publication = workflow.get("publication") if isinstance(workflow.get("publication"), dict) else {}
    direct_publication = (
        source.get("publication")
        if isinstance(source.get("publication"), dict)
        else {}
    )
    selection = source.get("runtime_selection") if isinstance(source.get("runtime_selection"), dict) else {}
    direct_published = (
        bool(direct_publication.get("ok"))
        and str(direct_publication.get("lifecycle_phase") or "").strip()
        == "workspace"
        and bool(str(direct_publication.get("candidate_id") or "").strip())
        and bool(str(direct_publication.get("release_digest") or "").strip())
        and str(selection.get("source") or "").strip() == "stable_installation"
        and str(selection.get("release_digest") or "").strip()
        == str(direct_publication.get("release_digest") or "").strip()
        and not (
            str(delivery.get("candidate_id") or "").strip()
            == str(direct_publication.get("candidate_id") or "").strip()
            and str(publication.get("status") or "").strip().lower() == "published"
        )
    )
    installation = source.get("installation") if isinstance(source.get("installation"), dict) else {}
    verification = (
        source.get("application_verification")
        if isinstance(source.get("application_verification"), dict)
        else {}
    )
    promoted = (
        source.get("publication_verification")
        if isinstance(source.get("publication_verification"), dict)
        else {}
    )
    report = promoted.get("report") if isinstance(promoted.get("report"), dict) else {}
    return {
        "schema": "adaos.component_trial_acceptance_receipt.v1",
        "ok": bool(source.get("ok", True)),
        "workflow": {
            "generation": None if direct_published else workflow.get("generation"),
            "delivery_status": "accepted" if direct_published else delivery.get("status"),
            "publication_status": "published" if direct_published else publication.get("status"),
        },
        "installation": {
            key: installation.get(key)
            for key in ("application_id", "status", "installed_release_digest", "revision")
            if installation.get(key) is not None
        },
        "runtime_selection": selection,
        "application_verification": {
            key: verification.get(key)
            for key in ("application_id", "release_digest", "stage", "report_digest")
            if verification.get(key) is not None
        },
        "publication_verification": {
            "publication_allowed": promoted.get("publication_allowed"),
            "promoted": promoted.get("promoted"),
            "report_digest": report.get("report_digest") or promoted.get("report_digest"),
        },
    }


class ComponentUpdateResponseRequest(BaseModel):
    action: str = Field(pattern="^(presented|review_started|dismiss_auto|restore_auto)$")
    actor: str = "user:local"
    webspace_id: str = "desktop"


@router.get("")
def list_component_updates(
    component_type: str | None = Query(default=None),
    component_id: str | None = Query(default=None),
    stage: str | None = Query(default=None),
    status: str | None = Query(default="active"),
    actor: str = Query(default="user:local"),
    webspace_id: str = Query(default="desktop"),
    unread_only: bool = Query(default=False),
    service: ComponentUpdateService = Depends(_get_service),
) -> dict[str, Any]:
    items = service.list_notices(
        component_type=component_type,
        component_id=component_id,
        stage=stage,
        status=status,
        actor=actor,
        webspace_id=webspace_id,
        unread_only=unread_only,
    )
    recovery_pending = _NOTICE_RECONCILER.schedule(service, webspace_id)
    return {
        "ok": True,
        "reconciliation_pending": recovery_pending,
        "items": items,
        "total": len(items),
        "unread": sum(1 for item in items if item.get("unread")),
        "awaiting_decision": sum(
            1
            for item in items
            if bool((item.get("transition") or {}).get("requires_user_decision"))
        ),
        "publishing": sum(
            1
            for item in items
            if str((item.get("transition") or {}).get("state") or "") == "publishing"
        ),
        "workspace_committed": sum(
            1
            for item in items
            if bool((item.get("transition") or {}).get("workspace_committed"))
        ),
    }


@router.post("/{notice_id}/respond")
def respond_to_component_update(
    notice_id: str,
    body: ComponentUpdateResponseRequest,
    service: ComponentUpdateService = Depends(_get_service),
) -> dict[str, Any]:
    try:
        notice = service.respond(
            notice_id,
            action=body.action,
            actor=body.actor,
            webspace_id=body.webspace_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="component_update_not_found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "notice": notice}


def _review_owner(request: Request) -> str:
    from adaos.services.personalization_runtime import current_user_id
    principal = request.state.notification_subject.ref()
    if principal != "user:" + current_user_id():
        raise HTTPException(403, "This Trial is addressed to its publisher")
    return principal


@router.get("/{notice_id}/review", dependencies=[Depends(notification_user)])
def open_trial_review(notice_id: str, request: Request, service: ComponentUpdateService = Depends(_get_service),
                      include_outcome: bool = False):
    from adaos.services.personalization_runtime import current_subnet_id

    actor = _review_owner(request)
    page = service.trial_review_page(notice_id, actor=actor, subnet_id=current_subnet_id(), include_outcome=include_outcome)
    if not page:
        raise HTTPException(409, "This Trial is no longer available for review")
    return {"ok": True, **page}


class TrialReworkRequest(BaseModel):
    application_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1)
    package_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    track: str = Field(pattern=r"^(development|maintenance)$")
    iteration_id: str = Field(min_length=1)
    expected_revision: int = Field(ge=0)


@router.post("/{notice_id}/request-changes", dependencies=[Depends(notification_user)])
def request_trial_changes(notice_id: str, body: TrialReworkRequest, request: Request,
                          service: ComponentUpdateService = Depends(_get_service)):
    from adaos.services.agent_context import get_ctx
    from adaos.services.builder.work_plans import BuilderWorkPlans
    actor = _review_owner(request)
    from adaos.services.personalization_runtime import current_subnet_id
    plans = BuilderWorkPlans(service.root.parent, "subnet:" + current_subnet_id(get_ctx()))
    try:
        receipt = plans.request_trial_changes(**body.model_dump(), notice_id=notice_id, actor=actor)
    except (ValueError, KeyError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "receipt": receipt}


class ComponentTrialAcceptRequest(BaseModel):
    candidate_id: str = Field(min_length=1)
    candidate_digest: str = Field(min_length=1)
    webspace_id: str = Field(min_length=1)
    confirmed: bool = False
    publish_and_apply: bool = False


@router.post("/{notice_id}/accept-review", dependencies=[Depends(notification_user)])
def accept_trial_review(notice_id: str, body: ComponentTrialAcceptRequest, request: Request,
                        service: ComponentUpdateService = Depends(_get_service)) -> dict[str, Any]:
    actor = _review_owner(request)
    if not body.confirmed:
        raise HTTPException(409, "Trial review requires confirmation")
    try:
        return service.accept_review(notice_id, candidate_id=body.candidate_id,
            candidate_digest=body.candidate_digest, webspace_id=body.webspace_id, actor=actor)
    except (ValueError, KeyError, FileNotFoundError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{notice_id}/accept-trial")
def accept_component_trial(notice_id: str, body: ComponentTrialAcceptRequest,
                           service: ComponentUpdateService = Depends(_get_service)) -> dict[str, Any]:
    from adaos.services.personalization_runtime import current_user_id

    if not body.confirmed:
        raise HTTPException(status_code=409, detail="Workspace acceptance requires confirmation")
    if not body.publish_and_apply and service.has_owner_review(notice_id, body.candidate_id):
        raise HTTPException(409, "Open Latest changes and accept the review result. Publish the release separately in Applications.")
    try:
        result = service.accept_local_trial(notice_id, candidate_id=body.candidate_id,
            candidate_digest=body.candidate_digest, webspace_id=body.webspace_id,
            actor="user:" + current_user_id())
        return _acceptance_receipt(result)
    except (ApplicationAccessError, ValueError, FileNotFoundError, RuntimeChannelConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ActivationError as exc:
        raise HTTPException(status_code=409, detail={
            "error": "application_workspace_acceptance_stopped", "retryable": False,
            "notice_id": notice_id, "next_action": "observe_core_lifecycle",
        }) from exc
