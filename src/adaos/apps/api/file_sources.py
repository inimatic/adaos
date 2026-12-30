"""Desktop picker and node-owner controls for system file sources."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, SecretStr

from adaos.apps.api.desktop_access import require_desktop_caller
from adaos.domain.distributed_runtime import PARTITION_READ_ID_PATTERN
from adaos.services.agent_context import get_ctx
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.distributed_runtime.runtime import get_distributed_runtime
from adaos.services.integrations.ingress import (
    PUBLIC_CONNECTED_ENVIRONMENT_REF, bind_ingress_materialization, ingress_environment_for_http_route,
)
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.providers.google_gmail import GoogleGmailProviderError
from adaos.services.providers.yandex_disk import YandexDiskOAuthError
from adaos.services.reliability import hub_member_connection_state_snapshot
from adaos.services.storage.cloud_connections import CloudConnections
from adaos.services.storage.file_mounts import FileMountError, MAX_RELATIVE_PATH
from adaos.services.storage.file_source_providers import CLOUD_PROVIDERS, file_source_owner_ref, source_display_name
from adaos.services.storage.file_sources import FileSources


router = APIRouter(prefix="/file-sources", dependencies=[Depends(require_desktop_caller)])
Provider = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
Connection = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Relative = Annotated[str, Field(max_length=MAX_RELATIVE_PATH)]
PartitionId = Annotated[str, Field(pattern=PARTITION_READ_ID_PATTERN)]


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
        include_device_inventory=False,
    )
    members = [*topology.get("known_members", ()), *topology.get("members", ())]
    labels = {}
    connections = {}
    for row in members:
        node_id = row.get("node_id")
        if not node_id:
            continue
        choices = [row.get("effective_name"), row.get("primary_name"), *(row.get("node_names") or ()),
                   row.get("label"), labels.get(node_id), row.get("hostname"), row.get("node_compact_label")]
        label = next((name for choice in choices if (name := source_display_name(choice, node_id))), None)
        if label:
            labels[node_id] = label
        connections[node_id] = connections.get(node_id, False) or row.get("connected") is True
    connections[config.node_id] = True
    if config.node_names:
        labels[config.node_id] = config.node_names[0]
    return FileSources(get_distributed_runtime(), subnet_id=config.subnet_id_value,
                       node_labels=labels, node_connections=connections)


def _connections() -> CloudConnections:
    ctx = get_ctx()
    return CloudConnections(ctx.paths.state_dir(), owner_ref=file_source_owner_ref(ctx.config.node_id))


def _conflict(exc: Exception, fallback: str) -> HTTPException:
    detail = str(exc)
    if isinstance(exc, GoogleGmailProviderError):
        code = {
            "google_oauth_not_configured": "file_source_google_configuration_missing",
            "public_ingress_not_configured": "file_source_google_callback_unavailable",
            "credential_vault_unavailable": "file_source_google_client_unavailable",
        }.get(exc.code, fallback)
        return HTTPException(409, code)
    if not isinstance(exc, (FileMountError, YandexDiskOAuthError)) or not detail.startswith(("file_source_", "file_mount_")):
        detail = fallback
    return HTTPException(409, detail)


@router.get("")
def browse(request: Request, webspace_id: str, scenario_id: str,
           cursor: Annotated[str | None, Query(max_length=512)] = None):
    manage = _scope(request, webspace_id, scenario_id)
    try:
        return {**_sources().catalog(cursor=cursor), "manage": manage,
                "providers": [asdict(provider) for provider in CLOUD_PROVIDERS.values()] if manage else []}
    except (OSError, ValueError, RuntimeError) as exc:
        raise _conflict(exc, "file_source_catalog_unavailable") from exc


class Address(BaseModel):
    webspace_id: str = Field(min_length=1, max_length=128)
    scenario_id: str = Field(min_length=1, max_length=128)


class SourceName(Address):
    label: str = Field(min_length=1, max_length=128)


@router.patch("/{partition_id}")
def rename(request: Request, partition_id: PartitionId, body: SourceName):
    _scope(request, body.webspace_id, body.scenario_id, manage=True)
    try:
        return {"source": _sources().rename(partition_id, body.label)}
    except (OSError, ValueError, RuntimeError) as exc:
        raise _conflict(exc, "file_source_partition_unavailable") from exc


@router.post("/{partition_id}/disconnect")
def disconnect(request: Request, partition_id: PartitionId, body: Address):
    _scope(request, body.webspace_id, body.scenario_id, manage=True)
    try:
        _sources().disconnect(partition_id)
        return {"ok": True}
    except (OSError, ValueError, RuntimeError) as exc:
        raise _conflict(exc, "file_source_partition_unavailable") from exc


class WebdavConnection(Address):
    url: str = Field(max_length=2048)
    username: str = Field(default="", max_length=255)
    password: SecretStr = Field(default=SecretStr(""), max_length=4096)


@router.get("/cloud/{provider}/accounts")
def accounts(request: Request, provider: Provider, webspace_id: str, scenario_id: str):
    _scope(request, webspace_id, scenario_id, manage=True)
    try:
        return {"items": _connections().accounts(provider)}
    except (OSError, ValueError, RuntimeError) as exc:
        raise _conflict(exc, "file_source_account_unavailable") from exc


@router.post("/cloud/webdav/connect")
def connect_webdav(request: Request, body: WebdavConnection):
    _scope(request, body.webspace_id, body.scenario_id, manage=True)
    try:
        return {"account": _connections().connect_webdav(url=body.url, username=body.username,
                                                         password=body.password.get_secret_value())}
    except (OSError, ValueError, RuntimeError) as exc:
        raise _conflict(exc, "file_source_webdav_connection_failed") from exc


@router.post("/cloud/{provider}/authorize")
def start(request: Request, provider: Provider, body: Address):
    _scope(request, body.webspace_id, body.scenario_id, manage=True)
    try:
        environment = ingress_environment_for_http_route(request.headers)
        zone_id = getattr(get_ctx().config, "zone_id", None) if environment == PUBLIC_CONNECTED_ENVIRONMENT_REF else None
        with bind_ingress_materialization(environment, zone_id=zone_id):
            return _connections().start(provider)
    except (OSError, ValueError, RuntimeError) as exc:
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
    except (OSError, ValueError, RuntimeError) as exc:
        raise _conflict(exc, "file_source_connection_unavailable") from exc


@router.post("/cloud/{provider}/{connection_id}/cancel")
def cancel(request: Request, provider: Provider, connection_id: Connection, body: Address):
    _scope(request, body.webspace_id, body.scenario_id, manage=True)
    try:
        _connections().cancel(provider, connection_id)
        return {"ok": True}
    except (OSError, ValueError, RuntimeError) as exc:
        raise _conflict(exc, "file_source_connection_unavailable") from exc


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
