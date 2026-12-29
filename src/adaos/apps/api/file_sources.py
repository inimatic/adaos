"""Desktop picker and node-owner controls for system file sources."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, SecretStr

from adaos.apps.api.desktop_access import require_desktop_caller
from adaos.services.agent_context import get_ctx
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.distributed_runtime.runtime import get_distributed_runtime
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.reliability import hub_member_connection_state_snapshot
from adaos.services.storage.cloud_connections import CloudConnections
from adaos.services.storage.file_mounts import FileMountError, MAX_RELATIVE_PATH
from adaos.services.storage.file_sources import FileSources


router = APIRouter(prefix="/file-sources", dependencies=[Depends(require_desktop_caller)])
Provider = Literal["drive", "yandex"]
Connection = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Relative = Annotated[str, Field(max_length=MAX_RELATIVE_PATH)]


def _scope(request: Request, webspace_id: str, scenario_id: str, *, manage: bool = False) -> bool:
    actor = request.state.adaos_verified_caller
    principal = getattr(request.state, "adaos_desktop_principal", None) or DesktopPrincipal(actor)
    access = DesktopAccessService()
    try:
        manifest = access.require_attachment_manifest(principal, webspace_id)
        if manifest.current_scenario_overlay != scenario_id:
            raise CallerAccessDenied("file_source_scenario_changed")
        can_manage = bool(getattr(request.state, "adaos_owner_node_credential", False))
        if manage:
            if not can_manage:
                raise CallerAccessDenied("file_source_node_owner_required")
            access.require(principal, webspace_id, administer=True)
        return can_manage
    except CallerAccessDenied as exc:
        raise HTTPException(403, "file_source_access_denied") from exc


def _sources() -> FileSources:
    config = get_ctx().config
    topology = hub_member_connection_state_snapshot(
        node_id=config.node_id, role=config.role, node_names=list(config.node_names or []),
        route_mode=None, connected_to_hub=None,
    )
    members = [row for row in topology.get("known_members", ()) if row.get("node_id")]
    labels = {}
    for row in members:
        node_id = row["node_id"]
        choices = [row.get("label"), row.get("node_compact_label")]
        label = next((name.strip() for name in choices if isinstance(name, str) and name.strip()
                      and name.strip().casefold() != node_id.casefold()), None)
        if label:
            labels[node_id] = label
    connections = {row["node_id"]: row.get("connected") is True for row in members}
    connections[config.node_id] = True
    if config.node_names:
        labels[config.node_id] = config.node_names[0]
    return FileSources(get_distributed_runtime(), subnet_id=config.subnet_id_value,
                       node_labels=labels, node_connections=connections)


def _connections() -> CloudConnections:
    return CloudConnections(get_ctx().paths.state_dir())


def _conflict(exc: Exception, fallback: str) -> HTTPException:
    detail = str(exc)
    if not isinstance(exc, FileMountError) or not detail.startswith(("file_source_", "file_mount_")):
        detail = fallback
    return HTTPException(409, detail)


@router.get("")
def browse(request: Request, webspace_id: str, scenario_id: str,
           cursor: Annotated[str | None, Query(max_length=512)] = None):
    manage = _scope(request, webspace_id, scenario_id)
    try:
        catalog = {**_sources().catalog(cursor=cursor), "manage": manage,
                   "connections": {}, "google_client_configured": False}
        if manage and cursor is None:
            connections = _connections()
            catalog.update(connections=connections.list(), google_client_configured=connections.google_client_configured())
        return catalog
    except (OSError, ValueError, RuntimeError) as exc:
        raise _conflict(exc, "file_source_catalog_unavailable") from exc


class Address(BaseModel):
    webspace_id: str = Field(min_length=1, max_length=128)
    scenario_id: str = Field(min_length=1, max_length=128)


class Authorization(Address):
    client_id: str | None = Field(default=None, max_length=256)
    client_secret: SecretStr | None = None


@router.post("/cloud/{provider}/authorize")
def start(request: Request, provider: Provider, body: Authorization):
    _scope(request, body.webspace_id, body.scenario_id, manage=True)
    try:
        connection = _connections().start(provider, client_id=body.client_id,
                                          client_secret=body.client_secret.get_secret_value() if body.client_secret else None)
        return {"connection_id": connection}
    except (OSError, FileMountError) as exc:
        raise _conflict(exc, "file_source_authorization_failed") from exc


class ExistingConnection(Address):
    config: SecretStr


@router.post("/cloud/{provider}/adopt")
def adopt(request: Request, provider: Provider, body: ExistingConnection):
    _scope(request, body.webspace_id, body.scenario_id, manage=True)
    try:
        connection = _connections().adopt(provider, body.config.get_secret_value())
        return {"connection_id": connection}
    except (OSError, FileMountError) as exc:
        raise _conflict(exc, "file_source_existing_config_invalid") from exc


@router.get("/cloud/{provider}/{connection_id}/authorize")
def status(request: Request, provider: Provider, connection_id: Connection, webspace_id: str, scenario_id: str):
    _scope(request, webspace_id, scenario_id, manage=True)
    try:
        return _connections().status(provider, connection_id)
    except FileMountError as exc:
        raise _conflict(exc, "file_source_connection_unavailable") from exc


@router.post("/cloud/{provider}/{connection_id}/cancel")
def cancel(request: Request, provider: Provider, connection_id: Connection, body: Address):
    _scope(request, body.webspace_id, body.scenario_id, manage=True)
    _connections().cancel(provider, connection_id)
    return {"ok": True}


@router.get("/cloud/{provider}/{connection_id}/folders")
def folders(request: Request, provider: Provider, connection_id: Connection, webspace_id: str, scenario_id: str,
            relative: Annotated[str, Query(max_length=MAX_RELATIVE_PATH)] = "",
            after: Annotated[str | None, Query(max_length=255)] = None):
    _scope(request, webspace_id, scenario_id, manage=True)
    try:
        return _connections().folders(provider, connection_id, relative, after)
    except (OSError, FileMountError) as exc:
        raise _conflict(exc, "file_source_folders_unavailable") from exc


class Selection(Address):
    relative: Relative = ""
    label: str = Field(default="", max_length=128)


@router.post("/cloud/{provider}/{connection_id}/mount")
def mount(request: Request, provider: Provider, connection_id: Connection, body: Selection):
    _scope(request, body.webspace_id, body.scenario_id, manage=True)
    try:
        source = _sources().publish_cloud(_connections(), provider, connection_id, body.relative, body.label)
        return {"source": source}
    except (OSError, ValueError, RuntimeError) as exc:
        raise _conflict(exc, "file_source_provider_unavailable") from exc
