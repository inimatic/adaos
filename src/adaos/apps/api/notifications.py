"""Authenticated private notification commands, independent of shared desktop Yjs."""
from __future__ import annotations

import asyncio
from functools import wraps
import re
import secrets
from time import perf_counter
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from adaos.apps.api.auth import require_token
from adaos.domain.notifications import NotificationConflict, NotificationError, NotificationUnavailable
from adaos.domain.notifications import NotificationBackpressure
from adaos.domain.notifications import digest
from adaos.domain.personalization_access import SubjectRef
from adaos.services.agent_context import get_ctx
from adaos.services.notifications.runtime import NotificationService
from adaos.services.notifications.endpoints import EndpointService
from adaos.services.personalization_runtime import current_subnet_id, current_user_id, personalization_access_service


async def notification_user(request: Request):
    credential = str(request.headers.get("X-AdaOS-Desktop-Credential") or "")
    bearer = str(request.headers.get("Authorization") or "")
    if bearer.lower().startswith("bearer adaos-desktop-v1."):
        credential = bearer[7:].strip()
    if credential:
        from adaos.services.desktop_access import DesktopAccessService
        try:
            admitted = await asyncio.to_thread(DesktopAccessService().authenticate, credential)
            actor = admitted.actor
        except (PermissionError, ValueError) as exc:
            raise HTTPException(401, "notification_user_not_authenticated") from exc
    else:
        await require_token(request, request.headers.get("X-AdaOS-Token"), request.headers.get("Authorization"))
        actor = request.state.adaos_verified_caller
    subject = actor
    if actor.kind == "session":
        record = personalization_access_service(get_ctx()).store.get_session(actor.id)
        bound = (record or {}).get("subject") or {}
        if bound.get("kind") == "user" and bound.get("id"):
            subject = SubjectRef("user", bound["id"])
    if subject.kind != "user":
        raise HTTPException(403, "notifications_require_a_personal_user")
    request.state.notification_actor = actor
    request.state.notification_subject = subject


router = APIRouter(prefix="/notifications", tags=["notifications"], dependencies=[Depends(notification_user)])
relay_router = APIRouter(prefix="/notification-relay", tags=["notification-relay"])


def _scope(request: Request, *, write=False):
    subject = request.state.notification_subject
    ctx = get_ctx()
    personalization_access_service(ctx).require_user_private_content_access(
        actor=request.state.notification_actor, subject=subject,
        action="preferences.write.self" if write else "preferences.read.self",
        resource="notifications", audit_success=False)
    return subject.ref(), "subnet:" + current_subnet_id(ctx).removeprefix("subnet:")


def _private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization, X-AdaOS-Token, X-AdaOS-Desktop-Credential, Cookie"


def _session(request: Request, response: Response, *, create=False):
    name = "adaos_notification_" + digest(current_subnet_id(get_ctx()))[:16]
    token = str(request.headers.get("X-AdaOS-Notification-Session") or "").strip()
    if re.fullmatch(r"[a-f0-9]{48}", token):
        return "notification-session:" + token
    cookie = request.cookies.get(name, "")
    if not re.fullmatch(r"[a-f0-9]{48}", cookie):
        if not create:
            raise PermissionError("notification device session is not enrolled")
        cookie = secrets.token_hex(24)
        response.set_cookie(name, cookie, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", path="/", max_age=2592000)
    return "notification-session:" + cookie


def _errors(function):
    @wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except PermissionError as exc:
            raise HTTPException(403, {"code": "permission_denied", "message": str(exc)[:4000], "retryable": False}) from exc
        except NotificationConflict as exc:
            raise HTTPException(409, exc.as_dict()) from exc
        except NotificationBackpressure as exc:
            raise HTTPException(429, exc.as_dict(), headers={"Retry-After": str(exc.retry_after_seconds)}) from exc
        except NotificationUnavailable as exc:
            raise HTTPException(503, exc.as_dict()) from exc
        except (NotificationError, ValueError) as exc:
            raise HTTPException(422, exc.as_dict() if isinstance(exc, NotificationError) else {
                "code": "notification_invalid", "message": str(exc)[:4000], "retryable": False}) from exc
    return call


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PreferencesBody(StrictBody):
    settings: dict[str, Any]
    expected_revision: int = Field(ge=0)


class RecipientBody(StrictBody):
    action: Literal["read", "archive", "snooze"]
    value: int | float | bool | None
    expected_revision: int = Field(ge=0)
    operation_key: str = Field(min_length=1, max_length=240)


class EndpointBody(StrictBody):
    status: Literal["active", "paused", "revoked"]
    expected_revision: int = Field(ge=1)

class PendingActionChoice(StrictBody):
    mode: Literal["off", "center_only", "digest", "immediate"]
    endpoint_ids: list[str] = Field(max_length=20)


class PendingActionChannelsBody(StrictBody):
    application_id: str | None = Field(default=None, min_length=1, max_length=240)
    expected_revision: int = Field(ge=0)
    choice: PendingActionChoice | None


class PendingActionDeliveryBody(StrictBody):
    action_id: str = Field(min_length=1, max_length=240)
    canonical: bool
    endpoint_id: str = Field(min_length=1, max_length=240)
    expected_revision: int = Field(ge=1)
    locale: str | None = Field(default=None, pattern=r"^[a-z]{2}(-[A-Za-z]{2})?$")


class InteractionScope(StrictBody):
    purpose: Literal["notification", "conversation", "pending_action"] | None = None
    pending_actions: Literal[True] | None = None
    application_id: str | None = Field(default=None, min_length=1, max_length=240)
    category_id: str | None = Field(default=None, min_length=1, max_length=128)
    source_id: str | None = Field(default=None, min_length=1, max_length=240)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=240)
    thread_id: str | None = Field(default=None, min_length=1, max_length=240)

    def bind(self, subnet: str) -> dict:
        return {"subnet_ref": subnet, **self.model_dump(exclude_none=True)}


class InteractionChoice(PendingActionChoice):
    fallback_endpoint_ids: list[str] | None = Field(default=None, max_length=20)
    playback_endpoint_id: str | None = Field(default=None, min_length=1, max_length=240)
    quiet_exception: bool | None = None
    escalate_after_seconds: int | None = Field(default=None, ge=1, le=86400)


class InteractionRuleBody(StrictBody):
    scope: InteractionScope
    expected_revision: int = Field(ge=0)
    choice: InteractionChoice | None


class DeviceBody(StrictBody):
    kind: Literal["browser", "native"] = "browser"
    permission: Literal["default", "granted", "denied"] = "default"
    speech_playback: bool = False
    browser_device_id: str | None = Field(default=None, min_length=1, max_length=128)


class EndpointTestBody(StrictBody):
    expected_revision: int = Field(ge=1)
    operation_key: str = Field(min_length=1, max_length=240)
    allow_quiet: bool = False
    locale: str = Field(default="en", min_length=2, max_length=5)


class EndpointReconnectBody(StrictBody):
    expected_revision: int = Field(ge=1)
    permission: Literal["default", "granted", "denied"] | None = None


class DevicePresentation(StrictBody):
    intent_id: str = Field(min_length=1, max_length=240)
    presentation_token: str = Field(min_length=1, max_length=100)


class DeviceAck(DevicePresentation):
    evidence: Literal["presented", "system_accepted", "played", "permission_denied", "failed", "cancelled"]


class RelayCheck(StrictBody):
    intent_id: str = Field(min_length=1, max_length=240)
    token: str = Field(min_length=48, max_length=48)


@relay_router.post("/authorize")
@_errors
def authorize_relay(body: RelayCheck, request: Request, response: Response):
    from adaos.apps.api.notification_relay_http import record_relay_check
    from adaos.services.notifications.relay import authorize
    _private(response)
    started = perf_counter()
    proof = authorize(body.intent_id, body.token)
    record_relay_check(request.scope, proof, started)
    return proof


@router.get("")
@_errors
def list_notifications(request: Request, response: Response,
                       limit: int = Query(50, ge=1, le=100), cursor: str | None = Query(None, max_length=1024),
                       view: Literal["all", "inbox", "unread", "archived", "snoozed", "needs_action"] = "all",
                       kind: Literal["notification", "pending_action"] | None = None,
                       application_id: str | None = Query(None, max_length=240),
                       category_id: str | None = Query(None, max_length=128),
                       source_id: str | None = Query(None, max_length=240),
                       current_subnet: bool = False):
    user, subnet = _scope(request)
    _private(response)
    result = NotificationService().list(user, limit=limit, cursor=cursor, view=view,
        subnet_ref=subnet if current_subnet or application_id or category_id or source_id else None,
        application_id=application_id, category_id=category_id, source_id=source_id, kind=kind)
    if current_subnet:
        result["scope"] = {"subnet_ref": subnet, "owner": user == "user:" + current_user_id(get_ctx())}
    return result


@router.get("/preferences")
@_errors
def read_preferences(request: Request, response: Response):
    user, subnet = _scope(request)
    _private(response)
    return NotificationService().preferences.read(user, subnet)


@router.put("/preferences")
@router.patch("/preferences")
@_errors
def write_preferences(body: PreferencesBody, request: Request, response: Response):
    user, subnet = _scope(request, write=True)
    _private(response)
    return NotificationService().write_preferences(user, subnet, body.settings, expected_revision=body.expected_revision)


@router.get("/endpoints")
@_errors
def endpoints(request: Request, response: Response, discover: bool = False):
    user, subnet = _scope(request)
    _private(response)
    service = EndpointService()
    return {"items": service.discover_messengers(user, subnet) if discover else service.list(user, subnet)}


@router.get("/channels")
@_errors
def channels(request: Request, response: Response, discover: bool = False, include_inactive: bool = False):
    user, subnet = _scope(request)
    _private(response)
    service = EndpointService()
    owner = user == "user:" + current_user_id(get_ctx())
    if discover and owner:
        service.discover_messengers(user, subnet)
    return {**service.directory(user, subnet, include_inactive=include_inactive), "can_discover": owner}


@router.get("/sources")
@_errors
def list_sources(request: Request, response: Response):
    from adaos.services.notifications.source_controls import recent_sources
    user, subnet = _scope(request)
    _private(response)
    return recent_sources(NotificationService(), user, subnet)


@router.post("/rules/inspect")
@_errors
def inspect_rule(body: InteractionScope, request: Request, response: Response):
    from adaos.services.notifications.source_controls import rule_view
    user, subnet = _scope(request)
    _private(response)
    return rule_view(NotificationService(), user, subnet, body.bind(subnet))


@router.post("/rules/preview")
@router.patch("/rules")
@_errors
def update_rule(body: InteractionRuleBody, request: Request, response: Response):
    from adaos.services.notifications.source_controls import set_rule
    preview = request.method == "POST"
    user, subnet = _scope(request, write=not preview)
    _private(response)
    choice = body.choice.model_dump(exclude_none=True) if body.choice else None
    return set_rule(NotificationService(), user, subnet, body.scope.bind(subnet), choice,
                    expected_revision=body.expected_revision, preview=preview)


def _pending_action_channels(request, response, *, write=False):
    from adaos.services.notifications.pending_actions import PendingActionChannels

    user, subnet = _scope(request, write=write)
    _private(response)
    return PendingActionChannels(user, subnet)


@router.get("/pending-action-channels")
@_errors
def read_pending_action_channels(
    request: Request, response: Response,
    application_id: str | None = Query(None, min_length=1, max_length=240), discover: bool = False,
):
    return _pending_action_channels(request, response).settings(application_id, discover=discover)


@router.patch("/pending-action-channels")
@_errors
def write_pending_action_channels(body: PendingActionChannelsBody, request: Request, response: Response):
    return _pending_action_channels(request, response, write=True).write(
        body.application_id, body.choice.model_dump() if body.choice else None,
        expected_revision=body.expected_revision,
    )


@router.get("/pending-action-channels/delivery")
@_errors
def read_pending_action_delivery(
    request: Request, response: Response, action_id: str = Query(min_length=1, max_length=240),
    canonical: bool = False, discover: bool = False,
):
    return _pending_action_channels(request, response).delivery(action_id, canonical=canonical, discover=discover)


@router.post("/pending-action-channels/delivery")
@_errors
def send_pending_action_delivery(body: PendingActionDeliveryBody, request: Request, response: Response):
    return _pending_action_channels(request, response, write=True).send(
        body.action_id, canonical=body.canonical, endpoint_id=body.endpoint_id, expected_revision=body.expected_revision,
        locale=body.locale,
    )


@router.get("/export")
@_errors
def export_notifications(request: Request, response: Response, limit: int = Query(50, ge=1, le=100),
                         cursor: str | None = Query(None, max_length=1024)):
    user, _ = _scope(request)
    _private(response)
    return NotificationService().list(user, limit=limit, cursor=cursor, _export=True)


@router.delete("/history")
@_errors
def erase_notification_history(request: Request, response: Response):
    user, _ = _scope(request, write=True)
    _private(response)
    return NotificationService().clear_history(user)


@router.delete("/data")
@_errors
def reset_notification_data(request: Request, response: Response):
    """Explicit notification reset: erase snapshots and revoke endpoint/publisher grants."""
    user, _ = _scope(request, write=True)
    _private(response)
    return NotificationService().forget_user(user)


@router.post("/devices")
@_errors
def register_device(body: DeviceBody, request: Request, response: Response):
    user, subnet = _scope(request, write=True)
    _private(response)
    session_ref = _session(request, response, create=True)
    endpoint = EndpointService().admit_device(
        user, subnet, session_ref, kind=body.kind, permission=body.permission, speech_playback=body.speech_playback,
        label=_named_browser(request, user, body.browser_device_id) if body.kind == "browser" else None,
    )
    # The browser keeps this opaque capability in memory.  It avoids a
    # credentialed-CORS dependency while remaining bound to the admitted user,
    # subnet and endpoint session inside EndpointService.
    return {
        **endpoint,
        "device_session_token": session_ref.removeprefix("notification-session:"),
    }


def _named_browser(request: Request, user: str, device_id: str | None) -> str | None:
    if not device_id:
        return None
    actor = request.state.notification_actor
    ctx = get_ctx()
    if user != "user:" + current_user_id(ctx):
        if actor.kind != "session":
            return None
        session = personalization_access_service(ctx).store.get_session(actor.id) or {}
        if session.get("device_id") != device_id:
            return None
    from adaos.services.access_links import get_link
    entry = get_link("browser", device_id)
    if not entry or entry.get("access_class") == "guest":
        return None
    label = str(entry.get("display_name") or entry.get("device_display_name") or "").strip()
    return label[:120] or None


@router.patch("/endpoints/{endpoint_id}")
@_errors
def update_endpoint(endpoint_id: str, body: EndpointBody, request: Request, response: Response):
    user, _ = _scope(request, write=True)
    _private(response)
    return EndpointService().set_status(user, endpoint_id, status=body.status, expected_revision=body.expected_revision)


@router.get("/endpoints/{endpoint_id}/pending")
@_errors
def device_pending(endpoint_id: str, request: Request, response: Response):
    from adaos.services.notifications.device_delivery import pull
    user, _ = _scope(request)
    _private(response)
    return pull(user, endpoint_id, _session(request, response))


@router.post("/endpoints/{endpoint_id}/test")
@_errors
def test_endpoint(endpoint_id: str, body: EndpointTestBody, request: Request, response: Response):
    from adaos.services.notifications.probes import send_test
    user, subnet = _scope(request, write=True)
    _private(response)
    return send_test(get_ctx(), user, subnet, request.state.notification_actor.ref(), endpoint_id, **body.model_dump())


@router.post("/endpoints/{endpoint_id}/reconnect")
@_errors
def reconnect_endpoint(endpoint_id: str, body: EndpointReconnectBody, request: Request, response: Response):
    user, subnet = _scope(request, write=True)
    _private(response)
    try:
        session_ref = _session(request, response)
    except PermissionError:
        session_ref = None
    return EndpointService().reconnect(user, subnet, endpoint_id, expected_revision=body.expected_revision,
        permission=body.permission, session_ref=session_ref)


@router.get("/endpoints/{endpoint_id}/deliveries")
@_errors
def inspect_endpoint(endpoint_id: str, request: Request, response: Response,
                     limit: int = Query(20, ge=1, le=100), cursor: str | None = Query(None, max_length=240)):
    from adaos.services.notifications.inspection import inspect_endpoint as inspect
    user, subnet = _scope(request)
    _private(response)
    return inspect(get_ctx(), user, subnet, endpoint_id, limit=limit, cursor=cursor)


@router.post("/endpoints/{endpoint_id}/playback")
@_errors
def device_playback(endpoint_id: str, body: DevicePresentation, request: Request, response: Response):
    from adaos.services.notifications.device_delivery import speech_playback_allowed
    user, _ = _scope(request)
    _private(response)
    return {"allowed": speech_playback_allowed(user, endpoint_id, _session(request, response), **body.model_dump())}


@router.post("/endpoints/{endpoint_id}/ack")
@_errors
def device_ack(endpoint_id: str, body: DeviceAck, request: Request, response: Response):
    from adaos.services.notifications.device_delivery import acknowledge
    user, _ = _scope(request, write=True)
    _private(response)
    return acknowledge(user, endpoint_id, _session(request, response), **body.model_dump())


@router.get("/records/{notification_id}")
@_errors
def get_notification(notification_id: str, request: Request, response: Response):
    user, _ = _scope(request)
    _private(response)
    service = NotificationService()
    record = service.get(user, notification_id)
    if record is None:
        raise HTTPException(404, "notification_not_found")
    return service.public_record(record)


@router.get("/records/{notification_id}/explanation")
@_errors
def explain_notification(notification_id: str, request: Request, response: Response):
    from adaos.services.notifications.source_controls import explain_record
    user, subnet = _scope(request)
    _private(response)
    explanation = explain_record(NotificationService(), user, subnet, notification_id)
    if explanation is None:
        raise HTTPException(404, "notification_not_found")
    return explanation


@router.post("/records/{notification_id}/state")
@_errors
def recipient_command(notification_id: str, body: RecipientBody, request: Request, response: Response):
    user, _ = _scope(request, write=True)
    _private(response)
    return NotificationService().recipient_command(user, notification_id, **body.model_dump())
