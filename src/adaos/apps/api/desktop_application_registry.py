"""Owner-Desktop Application observations on the shared registry read port."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from functools import partial
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from adaos.apps.api.desktop_access import coalesce_owner_observation, current_verified_desktop_principal, require_desktop_caller
from adaos.domain.personalization_access import ActorContext, ScopeRef, SubjectRef
from adaos.ports.resource_registry import (
    DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS, DEFAULT_REGISTRY_PAGE_ITEMS, MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CURSOR_LENGTH, MAX_REGISTRY_PAGE_ITEMS, RegistryChangeBatch, RegistryCursorCodec,
    RegistryCut, RegistryPage, RegistryPolicyObservation, RegistryReadConstraint,
)
from adaos.services.applications.presentation import browser_application_card
from adaos.services.applications.registry_read import (
    ApplicationRegistryReadProvider, BROWSER_CATALOG_OBSERVATION_COLLECTIONS,
    OWNER_APPLICATION_BROWSER, OWNER_DESKTOP_DASHBOARD_CONTROLS,
    application_registry_read_profile,
)
from adaos.services.bootstrap import load_config
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.personalization_runtime import current_subnet_id
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.root_mcp.opaque_cursor import decode_opaque_cursor, decode_opaque_cursor_position, encode_opaque_cursor


router = APIRouter(
    prefix="/yjs/webspaces/{webspace_id}/application-registry",
    dependencies=[Depends(require_desktop_caller)],
)
_NO_STORE = {"Cache-Control": "private, no-store"}
_READ_PROFILE = application_registry_read_profile()
_CATALOG_SNAPSHOTS = {
    "installed": _READ_PROFILE["installed_changes"],
    "marketplace": _READ_PROFILE["public_catalog_changes"],
}
_CATALOG_CHANGE_COLLECTIONS = frozenset(profile["collection_ref"] for profile in _CATALOG_SNAPSHOTS.values()) | frozenset(
    BROWSER_CATALOG_OBSERVATION_COLLECTIONS)


def _reader(
    principal: DesktopPrincipal, webspace_id: str, *, view: str = "summary",
) -> tuple[ApplicationRegistryReadProvider, ActorContext, ScopeRef]:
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
            policy.require_application_catalog_attachment(principal, webspace_id)
        except CallerAccessDenied:
            return RegistryPolicyObservation(False)
        visibility = (OWNER_DESKTOP_DASHBOARD_CONTROLS if view == "desktop_dashboard" and principal.session_id is None
                      else OWNER_APPLICATION_BROWSER)
        return RegistryPolicyObservation(True, visibility)

    provider = ApplicationRegistryReadProvider(
        authority_ref=ScopeRef("subnet", current_subnet_id()).ref(), authorize=authorize,
        cursor_codec=RegistryCursorCodec(encode_opaque_cursor, decode_opaque_cursor, decode_opaque_cursor_position),
    )
    return provider, actor, scope


def _read(
    principal: DesktopPrincipal, webspace_id: str, *,
    query: dict[str, Any] | None = None, application_id: str | None = None, view: str = "summary",
    observe_changes: bool = False,
    observe_home_pins: bool = False,
) -> RegistryPage[dict[str, Any]]:
    provider, actor, scope = _reader(principal, webspace_id, view=view)
    kwargs = {"actor": actor, "scope": scope, "read": RegistryReadConstraint()}
    if application_id is not None:
        return provider.get(f"application:{application_id}", view=view, **kwargs)
    return provider.query(query or {}, observe_changes=observe_changes, observe_home_pins=observe_home_pins, **kwargs)


def _principal() -> DesktopPrincipal:
    principal = current_verified_desktop_principal()
    if principal is None:
        raise HTTPException(status_code=401, detail="desktop_authentication_required")
    return principal


def _require_ready(page: RegistryPage[dict[str, Any]] | RegistryChangeBatch) -> None:
    if page.status == "ready":
        return
    code = {"denied": 403, "not_found": 404, "invalid": 422,
            "unsupported": 422, "resync_required": 409}.get(page.status, 503)
    raise HTTPException(status_code=code, detail={"status": page.status, "reason_code": page.reason_code},
                        headers={**_NO_STORE, **({"Retry-After": "1"} if code == 503 else {})})


@router.get("/catalog")
async def desktop_application_catalog(
    webspace_id: str,
    request: Request,
    view: Literal["installed", "marketplace", "developments"] = "installed",
    limit: Annotated[int, Query(ge=1, le=MAX_REGISTRY_PAGE_ITEMS)] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str, Query(max_length=MAX_REGISTRY_CURSOR_LENGTH)] = "",
    title: Annotated[str, Query(max_length=200)] = "",
    installed: Literal["", "all", "true", "false"] = "all",
    sort: Literal["", "application", "updated"] = "",
    attention: Annotated[str, Query(max_length=32)] = "all",
    observe_changes: bool = False,
    observe_home_pins: bool = False,
) -> JSONResponse:
    query: dict[str, Any] = {"webspace_id": webspace_id, "limit": limit, "cursor": cursor}
    if view != "marketplace" and installed != "all":
        raise HTTPException(status_code=422, detail="marketplace_filter_requires_marketplace_view")
    if view == "marketplace" and attention != "all":
        raise HTTPException(status_code=422, detail="attention_filter_requires_installed_or_developments_view")
    if view == "marketplace":
        query.update(view=view, title=title, installed=(installed == "true") if installed in ("true", "false") else None,
                     sort=sort or "updated")
    elif view == "developments" or attention != "all":
        query.update(view=view, title=title, sort=sort or "updated", attention=attention)
    elif title or sort:
        query.update(view=view, title=title, sort=sort or "updated")
    else:
        query["installed_only"] = True
    principal = _principal()
    read = partial(_read, principal, webspace_id, query=query, observe_changes=observe_changes,
                   observe_home_pins=observe_home_pins)
    if query.get("installed_only") and not cursor:
        scope = ("application-registry-installed", limit, observe_changes, observe_home_pins)
        page, _ = await coalesce_owner_observation(request, webspace_id, principal, scope, read, asyncio.to_thread)
    else:
        page = await asyncio.to_thread(read)
    _require_ready(page)
    items = ([record.value for record in page.records] if view == "developments" or attention != "all"
             else [browser_application_card(record.value) for record in page.records])
    payload = {
        "items": items,
        "pagination": {"cursor": cursor, "next_cursor": page.next_cursor, "has_more": page.next_cursor is not None},
    }
    if page.observation_cut is not None:
        payload["observation_cut"] = asdict(page.observation_cut)
    return JSONResponse(payload, headers=_NO_STORE)


@router.get("/catalog/snapshot")
async def desktop_application_catalog_snapshot(
    webspace_id: str,
    view: Literal["installed", "marketplace"] = "installed",
    limit: Annotated[int, Query(ge=1, le=MAX_REGISTRY_PAGE_ITEMS)] = DEFAULT_REGISTRY_PAGE_ITEMS,
    cursor: Annotated[str, Query(max_length=MAX_REGISTRY_CURSOR_LENGTH)] = "",
) -> JSONResponse:
    """Traverse the current aggregate catalog and return its complete checkpoint."""
    query = {**_CATALOG_SNAPSHOTS[view]["snapshot_query"], "limit": limit, "cursor": cursor}
    page = await asyncio.to_thread(_read, _principal(), webspace_id, query=query)
    _require_ready(page)
    return JSONResponse({
        "items": [{
            "resource_ref": record.resource_ref, "revision": record.revision,
            "application": browser_application_card(record.value)["application"],
        } for record in page.records],
        "pagination": {"next_cursor": page.next_cursor, "has_more": page.next_cursor is not None},
        "change_checkpoint": asdict(page.cut) if page.next_cursor is None and page.cut is not None else None,
    }, headers=_NO_STORE)


class CatalogChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    after: dict[str, str] = Field(min_length=3, max_length=3)
    limit: int = Field(default=DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS, ge=1, le=MAX_REGISTRY_CHANGE_BATCH_ITEMS)


@router.post("/catalog/changes")
async def desktop_application_catalog_changes(webspace_id: str, payload: CatalogChangeRequest) -> JSONResponse:
    """Resume the verified Desktop's own aggregate membership observations."""
    try:
        after = RegistryCut.from_mapping(payload.after)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_registry_checkpoint", headers=_NO_STORE) from exc
    if after.collection_ref not in _CATALOG_CHANGE_COLLECTIONS:
        raise HTTPException(status_code=422, detail="unsupported_catalog_checkpoint", headers=_NO_STORE)

    def observe(principal: DesktopPrincipal) -> RegistryChangeBatch:
        provider, actor, scope = _reader(principal, webspace_id)
        return provider.changes(after=after, actor=actor, scope=scope, limit=payload.limit)

    batch = await asyncio.to_thread(observe, _principal())
    _require_ready(batch)
    return JSONResponse({
        "after": asdict(batch.after), "next_cut": asdict(batch.next_cut),
        "changes": [asdict(item) for item in batch.changes], "has_more": batch.has_more,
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
    page = await asyncio.to_thread(_read, _principal(), webspace_id, application_id=application_id,
                                   view="desktop_dashboard")
    _require_ready(page)
    return JSONResponse(page.records[0].value, headers=_NO_STORE)
