"""Verified desktop ingress; request payloads never establish identity."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Event
import time
from typing import TypeVar
from fastapi import HTTPException, Request

from adaos.apps.api.auth import _expected_token, resolve_presented_token
from adaos.domain.personalization_access import SubjectRef, ScopeRef
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.policy.caller import CallerAccessDenied, verified_caller

_PRINCIPAL: ContextVar[DesktopPrincipal | None] = ContextVar("http_desktop_principal", default=None)

_ObservationResult = TypeVar("_ObservationResult")


@dataclass(slots=True)
class _OwnerObservation:
    started: Event
    result: asyncio.Task


async def coalesce_owner_observation(
    request: Request, webspace_id: str, principal: DesktopPrincipal, scope: Hashable,
    read: Callable[[], _ObservationResult],
    dispatch: Callable[[Callable[[], _ObservationResult]], Awaitable[_ObservationResult]],
) -> tuple[_ObservationResult, bool]:
    """Share a fresh read between already authenticated requests from the same owner."""
    if principal.session_id is not None or not getattr(request.state, "adaos_owner_node_credential", False):
        return await dispatch(read), False

    state = request.app.state
    flights = getattr(state, "desktop_owner_observations", None)
    if flights is None:
        flights = state.desktop_owner_observations = {}
    key = (asyncio.get_running_loop(), webspace_id, principal, scope)
    previous = flights.get(key)
    if previous is not None and not previous.result.done() and not previous.started.is_set():
        return await asyncio.shield(previous.result), True
    if previous is None and len(flights) >= 64:
        return await dispatch(read), False

    started = Event()

    def observe():
        started.set()
        return read()

    async def dispatch_fresh():
        # A caller arriving during a native read joins its successor.
        if previous is not None and not previous.result.done():
            await asyncio.wait((previous.result,))
        return await dispatch(observe)

    task = asyncio.create_task(dispatch_fresh(), name="desktop-owner-observation")
    flight = _OwnerObservation(started, task)
    flights[key] = flight

    def forget(done: asyncio.Task) -> None:
        if flights.get(key) is flight:
            flights.pop(key)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(forget)
    return await asyncio.shield(task), False


@dataclass(frozen=True, slots=True)
class DesktopIngressTiming:
    started: float
    finished: float
    phases_ms: dict[str, float]


_SWITCH_INGRESS_TIMING: ContextVar[DesktopIngressTiming | None] = ContextVar(
    "switch_observation_ingress_timing", default=None,
)


async def _observed_desktop_thread(timings, phase, function, *args, **kwargs):
    if timings is None:
        return await asyncio.to_thread(function, *args, **kwargs)
    submitted = time.perf_counter()

    def run():
        started = time.perf_counter()
        timings[f"{phase}.queue"] = round((started - submitted) * 1000, 3)
        try:
            return function(*args, **kwargs)
        finally:
            timings[f"{phase}.run"] = round((time.perf_counter() - started) * 1000, 3)

    return await asyncio.to_thread(run)


async def _authenticate_desktop_request(request: Request, timings: dict[str, float] | None):
    principal = await _observed_desktop_thread(timings, "authentication", connection_principal, request)
    if principal is None:
        raise HTTPException(status_code=401, detail='desktop_authentication_required')
    policy = DesktopAccessService()
    request.state.adaos_desktop_principal = principal
    request.state.adaos_verified_caller = principal.actor
    request.state.adaos_owner_node_credential = principal.actor == policy.access.owner
    return principal, policy


@contextmanager
def _desktop_request_scope(principal, desktop, started: float, timings: dict[str, float] | None):
    with verified_caller(principal.actor, ScopeRef('webspace', desktop) if desktop else None):
        binding = _PRINCIPAL.set(principal)
        timing_binding = _SWITCH_INGRESS_TIMING.set(
            DesktopIngressTiming(started, time.perf_counter(), timings) if timings is not None else None
        )
        try:
            yield principal
        except CallerAccessDenied as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        finally:
            _SWITCH_INGRESS_TIMING.reset(timing_binding)
            _PRINCIPAL.reset(binding)


def current_switch_ingress_timing() -> DesktopIngressTiming | None:
    """Process-local attribution only; no caller or credential fields."""
    return _SWITCH_INGRESS_TIMING.get()


def connection_principal(connection) -> DesktopPrincipal | None:
    """Authenticate a node owner or a purpose-bound desktop session credential."""
    headers = connection.headers
    params = connection.query_params
    credential = str(headers.get('X-AdaOS-Desktop-Credential') or params.get('desktop_token') or '')
    token = resolve_presented_token(x_adaos_token=headers.get('X-AdaOS-Token'),
                                    authorization=headers.get('Authorization'), query_token=params.get('token'))
    if not credential and str(token or '').startswith('adaos-desktop-v1.'):
        credential = str(token)
    if credential:
        return DesktopAccessService().authenticate(credential)
    if token and token == _expected_token():
        if headers.get('X-AdaOS-Route-Authenticated') == '1' and headers.get('X-AdaOS-Route-Principal') == 'unverified':
            return None
        from adaos.services.personalization_runtime import current_user_id
        return DesktopPrincipal(SubjectRef('user', current_user_id()))
    return None


async def require_desktop_caller(request: Request):
    observe_switch = request.method == "GET" and (
        request.url.path.endswith("/application-switches")
        or "/application-launchers/" in request.url.path
    )
    ingress_started = time.perf_counter() if observe_switch else 0.0
    timings: dict[str, float] | None = {} if observe_switch else None
    try:
        principal, policy = await _authenticate_desktop_request(request, timings)
        desktop = request.path_params.get('webspace_id')
        home_catalog = request.url.path.endswith('/yjs/home-applications')
        if home_catalog:
            desktop = request.query_params.get('webspace_id')
        suffix = request.url.path.split('/yjs/webspaces', 1)[-1]
        payload = await request.json() if request.method in {'POST', 'PATCH'} and request.headers.get('content-type', '').startswith('application/json') else {}
        permissions = []
        if desktop and request.method in {'POST', 'PATCH'}:
            if suffix.endswith('/desktop/pinned-applications'):
                permissions.append('desktop.applications.pin')
            elif suffix.endswith('/desktop/pinned-widgets'):
                permissions.append('desktop.widgets.pin')
            elif suffix.endswith('/desktop/icon-media'):
                permissions.append('desktop.layout.customize')
            elif request.method == 'PATCH' and suffix.endswith('/desktop') and isinstance(payload, dict):
                fields = {'pinnedApplications': 'desktop.applications.pin', 'pinnedWidgets': 'desktop.widgets.pin',
                          'iconOrder': 'desktop.layout.reorder', 'widgetOrder': 'desktop.layout.reorder',
                          'hiddenSections': 'desktop.layout.customize'}
                if set(payload) - fields.keys():
                    await asyncio.to_thread(policy.require, principal, desktop, administer=True)
                permissions.extend(fields[name] for name in payload if name in fields)
            elif request.method == 'PATCH' and suffix == f'/{desktop}' and isinstance(payload, dict) and set(payload) <= {'title'}:
                permissions.append('desktop.rename')
            elif suffix.endswith('/toggle-install'):
                await asyncio.to_thread(policy.require, principal, desktop, administer=True)
            elif '/endpoints/' in suffix and suffix.endswith('/name'):
                permissions.append('endpoint.rename')
        for permission in set(permissions):
            await asyncio.to_thread(policy.require, principal, desktop, capability=permission)
        administrative = home_catalog or (request.method == 'GET' and suffix.endswith('/access')) or request.method == 'DELETE' or (request.method == 'PATCH' and suffix == f'/{desktop}') or (
            request.method == 'POST' and (not desktop or suffix.endswith((
                '/reload', '/reset', '/restore', '/backup', '/set-home', '/set-home-current',
                '/builder-materialize', '/builder-materialize/observe', '/refresh', '/access', '/access/revoke', '/access/permissions', '/access/invites', '/access/invites/revoke'))))
        if permissions:
            administrative = False
        if desktop or administrative:
            # require_attachment includes the ordinary scoped read decision.
            # Administration is an additional distinct capability, not a
            # reason to evaluate every ordinary read twice.
            if administrative:
                await asyncio.to_thread(policy.require, principal, desktop, administer=True)
            if desktop:
                if request.method == "GET" and suffix == f"/{desktop}/application-switches":
                    from adaos.services.yjs.webspace import coerce_webspace_id

                    if (request.state.adaos_owner_node_credential and principal.session_id is None
                            and desktop == coerce_webspace_id(desktop)):
                        # The next shared observation admits this exact Workspace
                        # just before reading it. Each request authenticated above.
                        request.state.adaos_owner_switch_webspace = desktop
                    else:
                        request.state.adaos_switch_workspace_manifest = await _observed_desktop_thread(
                            timings, "attachment", policy.require_attachment_manifest, principal, desktop,
                        )
                else:
                    await _observed_desktop_thread(timings, "attachment", policy.require_attachment, principal, desktop)
        if request.method in {'POST', 'PATCH'} and request.headers.get('content-type', '').startswith('application/json'):
            if isinstance(payload, dict) and (payload.get('set_home') or payload.get('persist_home') or payload.get('recreate_room')):
                await asyncio.to_thread(policy.require, principal, desktop, administer=True)
    except CallerAccessDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    with _desktop_request_scope(principal, desktop, ingress_started, timings):
        yield principal


async def require_desktop_launch_caller(request: Request):
    """Authenticate the transport. Issuance checks current attachment in its worker."""
    from adaos.services.yjs.webspace import coerce_webspace_id

    started = time.perf_counter()
    timings: dict[str, float] = {}
    desktop = request.path_params['webspace_id']
    try:
        principal, policy = await _authenticate_desktop_request(request, timings)
        if desktop != coerce_webspace_id(desktop):
            # Keep the existing raw-address check for compatibility aliases.
            await _observed_desktop_thread(timings, "attachment", policy.require_attachment, principal, desktop)
    except CallerAccessDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    with _desktop_request_scope(principal, desktop, started, timings):
        yield principal


def current_desktop_principal() -> DesktopPrincipal:
    """HTTP dependencies establish context; direct internal calls are owner work."""
    from adaos.services.personalization_runtime import current_user_id
    from adaos.services.policy.caller import current_caller
    if _PRINCIPAL.get() is not None:
        return _PRINCIPAL.get()
    actor = current_caller() or SubjectRef('user', current_user_id())
    return DesktopPrincipal(actor, actor.id if actor.kind == 'session' else None)


def current_verified_desktop_principal() -> DesktopPrincipal | None:
    """Actual HTTP ingress binding, without the trusted internal owner fallback."""
    return _PRINCIPAL.get()
