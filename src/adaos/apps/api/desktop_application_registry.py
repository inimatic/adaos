"""Owner-Desktop Application observations on the shared registry read port."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.responses import JSONResponse

from adaos.apps.api.desktop_access import current_verified_desktop_principal, require_desktop_caller
from adaos.domain.personalization_access import ActorContext, ScopeRef, SubjectRef
from adaos.ports.resource_registry import (
    DEFAULT_REGISTRY_PAGE_ITEMS, MAX_REGISTRY_CURSOR_LENGTH, MAX_REGISTRY_PAGE_ITEMS,
    RegistryCursorCodec, RegistryPage, RegistryPolicyObservation, RegistryReadConstraint,
)
from adaos.services.applications.registry_read import ApplicationRegistryReadProvider
from adaos.services.bootstrap import load_config
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.personalization_runtime import current_subnet_id
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.root_mcp.opaque_cursor import decode_opaque_cursor, encode_opaque_cursor


router = APIRouter(
    prefix="/yjs/webspaces/{webspace_id}/application-registry",
    dependencies=[Depends(require_desktop_caller)],
)
_NO_STORE = {"Cache-Control": "private, no-store"}


def _read(
    principal: DesktopPrincipal, webspace_id: str, *,
    query: dict[str, Any] | None = None, application_id: str | None = None, view: str = "summary",
) -> RegistryPage[dict[str, Any]]:
    if str(load_config().role or "").lower() != "hub":
        raise HTTPException(status_code=409, detail="hub_role_required")
    policy = DesktopAccessService()
    scope = ScopeRef("webspace", webspace_id)
    actor = ActorContext(actor=principal.actor, session=SubjectRef("session", principal.session_id)
                         if principal.session_id else None)

    def authorize(requested_actor: ActorContext, requested_scope: ScopeRef) -> RegistryPolicyObservation:
        if (actor, scope) != (requested_actor, requested_scope):
            return RegistryPolicyObservation(False)
        try:
            if principal.session_id:
                policy.require_owner_session_attachment(principal, webspace_id)
            elif principal.actor == policy.access.owner:
                policy.require_attachment(principal, webspace_id)
            else:
                return RegistryPolicyObservation(False)
        except CallerAccessDenied:
            return RegistryPolicyObservation(False)
        return RegistryPolicyObservation(True, "owner_application_browser")

    provider = ApplicationRegistryReadProvider(
        authority_ref=ScopeRef("subnet", current_subnet_id()).ref(), authorize=authorize,
        cursor_codec=RegistryCursorCodec(encode_opaque_cursor, decode_opaque_cursor),
    )
    kwargs = {"actor": actor, "scope": scope, "read": RegistryReadConstraint()}
    if application_id is not None:
        return provider.get(f"application:{application_id}", view=view, **kwargs)
    return provider.query(query or {}, **kwargs)


def _principal() -> DesktopPrincipal:
    principal = current_verified_desktop_principal()
    if principal is None:
        raise HTTPException(status_code=401, detail="desktop_authentication_required")
    return principal


def _require_ready(page: RegistryPage[dict[str, Any]]) -> None:
    if page.status == "ready":
        return
    code = {"denied": 403, "not_found": 404, "invalid": 422,
            "unsupported": 422, "resync_required": 409}.get(page.status, 503)
    raise HTTPException(status_code=code, detail={"status": page.status, "reason_code": page.reason_code},
                        headers={**_NO_STORE, **({"Retry-After": "1"} if code == 503 else {})})


def _card(model: Mapping[str, Any]) -> dict[str, Any]:
    def fields(source: Mapping[str, Any] | None, *names: str) -> dict[str, Any]:
        return {name: source[name] for name in names if source and name in source}

    application = model["application"]
    return {
        "application": {
            "application_id": application["application_id"],
            "display": fields(application.get("display"), "title", "summary", "categories"),
            "publisher": fields(application.get("publisher"), "display_name"),
            **fields(application, "updated_at", "icon"),
        },
        "installed": bool(model.get("installed")),
        "active_release": fields(model.get("active_release"), "version"),
        "marketplace_release": fields(model.get("marketplace_release"), "version", "published_at"),
        "attention": fields(model.get("attention"), "status", "icon", "color"),
        "release_cycle": fields(model.get("release_cycle"), "label"),
        "home": {"pinned": bool((model.get("home") or {}).get("pinned"))},
        "update_available": bool(model.get("update_available")),
    }


@router.get("/catalog")
async def desktop_application_catalog(
    webspace_id: str,
    view: Literal["installed", "marketplace"] = "installed",
    limit: Annotated[int, Query(ge=1, le=MAX_REGISTRY_PAGE_ITEMS)] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str, Query(max_length=MAX_REGISTRY_CURSOR_LENGTH)] = "",
    title: Annotated[str, Query(max_length=200)] = "",
    installed: Literal["", "all", "true", "false"] = "all",
    sort: Literal["", "application", "updated"] = "updated",
) -> JSONResponse:
    query: dict[str, Any] = {"webspace_id": webspace_id, "limit": limit, "cursor": cursor}
    if view == "marketplace":
        query.update(view=view, title=title, installed=(installed == "true") if installed in ("true", "false") else None,
                     sort=sort or "updated")
    else:
        if title or installed != "all" or sort != "updated":
            raise HTTPException(status_code=422, detail="marketplace_filter_requires_marketplace_view")
        query["installed_only"] = True
    page = await asyncio.to_thread(_read, _principal(), webspace_id, query=query)
    _require_ready(page)
    return JSONResponse({
        "items": [_card(record.value) for record in page.records],
        "pagination": {"cursor": cursor, "next_cursor": page.next_cursor, "has_more": page.next_cursor is not None},
    }, headers=_NO_STORE)


@router.get("/{application_id}/cbs")
async def desktop_application_cbs(
    webspace_id: str,
    application_id: Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9_.-]{0,127}$")],
) -> JSONResponse:
    page = await asyncio.to_thread(_read, _principal(), webspace_id, application_id=application_id, view="cbs")
    _require_ready(page)
    return JSONResponse(page.records[0].value, headers=_NO_STORE)


@router.get("/{application_id}/dashboard")
async def desktop_application_dashboard(
    webspace_id: str,
    application_id: Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9_.-]{0,127}$")],
) -> JSONResponse:
    principal = _principal()
    page = await asyncio.to_thread(_read, principal, webspace_id, application_id=application_id,
                                   view="desktop_dashboard")
    _require_ready(page)
    # A Desktop session can observe the dashboard. The legacy action
    # controls require the separately authenticated local node credential.
    value = {**page.records[0].value, "administrative_controls": principal.session_id is None}
    return JSONResponse(value, headers=_NO_STORE)
