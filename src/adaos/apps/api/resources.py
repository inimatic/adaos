from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from adaos.apps.api.auth import require_token
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.personalization_access import SubjectRef
from adaos.services.resources import ResourceAccessDenied, ResourceConflict, ResourceWorkbenchService
from adaos.services.resources.prototype import PrototypeResourceService
from adaos.services.resources.read_authority import ResourceReadAuthority
from adaos.services.resources.prototype_attachments import MAX_ATTACHMENT_BYTES, PrototypeAttachmentStore


router = APIRouter(tags=["resources"], dependencies=[Depends(require_token)])


def _get_service() -> ResourceWorkbenchService:
    return ResourceWorkbenchService()


def _get_attachment_store() -> PrototypeAttachmentStore:
    return PrototypeAttachmentStore(PrototypeResourceService())


@router.put("/prototypes/{resource_type}/attachments")
async def upload_prototype_attachment(resource_type: str, request: Request, field_id: str, filename: str,
                                      store: PrototypeAttachmentStore = Depends(_get_attachment_store)) -> dict:
    _verified_resource_caller(request)
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(status_code=413, detail="attachment exceeds 10 MiB")
        content.extend(chunk)
    try:
        return await run_in_threadpool(store.put, resource_type, field_id, filename, bytes(content))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="prototype resource not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/prototypes/{resource_type}/attachments/{digest}/{filename}")
def download_prototype_attachment(resource_type: str, digest: str, filename: str, request: Request,
                                  store: PrototypeAttachmentStore = Depends(_get_attachment_store)) -> FileResponse:
    _verified_resource_caller(request)
    try:
        path, media_type = store.get(resource_type, digest, filename)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="prototype attachment not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return FileResponse(path, media_type=media_type, filename=filename,
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600"})


class ResourceQueryRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_: str = Field(default="adaos.resource.query.v1", alias="schema")
    resource_type: str = Field(..., min_length=1)
    filters: dict[str, Any] = Field(default_factory=dict)
    relation_filters: dict[str, Any] = Field(default_factory=dict)
    search: str = ""
    search_fields: list[str] | None = Field(default=None, min_length=1, max_length=24)
    relevance_context: dict[str, Any] = Field(default_factory=dict)
    sort: list[Any] = Field(default_factory=list)
    cursor: str | None = None
    limit: int = Field(default=200, ge=0, le=1000)
    include: list[str] = Field(default_factory=list)
    locale: str = ""


class ResourceOperationRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_: str = Field(default="adaos.resource.operation.v1", alias="schema")
    resource_type: str = Field(..., min_length=1)
    operation_id: str = Field(..., min_length=1)
    record_id: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    delegation: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str = ""
    expected_revision: int | str | None = None
    evidence_refs: list[dict[str, Any]] = Field(default_factory=list)
    locale: str = ""
    context: dict[str, Any] = Field(default_factory=dict)
    resume_ref: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class ResourceOperationRecoveryRequest(BaseModel):
    resource_type: str = Field(..., min_length=1)
    operation_id: str = Field(..., min_length=1)
    idempotency_key: str = Field(..., min_length=1)
    resume_ref: str = Field(..., pattern=r"^[a-f0-9]{32}$")


def _recovery_key(request: Request, idempotency_key: str, resume_ref: str) -> str:
    return canonical_payload_digest({
        "caller": request.state.adaos_verified_caller.ref(),
        "intent": idempotency_key.strip(),
        "resume_ref": resume_ref,
    })


def _verified_resource_caller(request: Request) -> SubjectRef:
    """The Workbench HTTP profile remains an owner-node control surface."""
    if not getattr(request.state, "adaos_owner_node_credential", False):
        raise HTTPException(status_code=403, detail="resource_workbench_owner_required")
    caller = getattr(request.state, "adaos_verified_caller", None)
    if not isinstance(caller, SubjectRef):
        raise HTTPException(status_code=401, detail="verified_caller_required")
    return caller


def _verified_resource_identity(request: Request) -> dict[str, dict[str, str]]:
    caller = _verified_resource_caller(request)
    caller_ref = caller.ref()
    return {
        "actor": {"id": caller_ref, "role": "owner"},
        "subject": {"id": caller_ref, "kind": caller.kind},
    }


def _require_definition(service: ResourceWorkbenchService, resource_type: str) -> dict[str, Any]:
    try:
        definition = service.definition(resource_type)
    except ResourceConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not definition:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"resource_definition_not_found:{resource_type}")
    return definition


@router.get("/definitions")
def list_resource_definitions(
    request: Request,
    resource_type: str | None = None,
    service: ResourceWorkbenchService = Depends(_get_service),
) -> dict[str, Any]:
    _verified_resource_caller(request)
    if resource_type:
        definitions = [_require_definition(service, resource_type)]
    else:
        definitions = service.definitions()
    return {"ok": True, "definitions": definitions, "items": definitions, "count": len(definitions)}


@router.get("/definitions/{resource_type:path}")
def get_resource_definition(
    resource_type: str,
    request: Request,
    service: ResourceWorkbenchService = Depends(_get_service),
) -> dict[str, Any]:
    _verified_resource_caller(request)
    return {"ok": True, "definition": _require_definition(service, resource_type)}


@router.post("/query")
def query_resources(
    body: ResourceQueryRequest,
    request: Request,
    service: ResourceWorkbenchService = Depends(_get_service),
) -> dict[str, Any]:
    try:
        payload = body.model_dump(by_alias=True)
        authority = ResourceReadAuthority.node_owner(_verified_resource_caller(request))
        return service.query(payload, read_authority=authority)
    except ResourceAccessDenied as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ResourceConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/operate")
def operate_resource(
    body: ResourceOperationRequest,
    request: Request,
    service: ResourceWorkbenchService = Depends(_get_service),
) -> dict[str, Any]:
    try:
        payload = body.model_dump(by_alias=True, exclude={"resume_ref"})
        authority = ResourceReadAuthority.node_owner(_verified_resource_caller(request))
        if body.resume_ref:
            return service.operate(payload, recovery_key=_recovery_key(request, body.idempotency_key, body.resume_ref),
                                   operation_authority=authority)
        return service.operate(payload, operation_authority=authority)
    except ResourceAccessDenied as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ResourceConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/operation-outcome")
def observe_resource_operation(
    body: ResourceOperationRequest,
    request: Request,
    service: ResourceWorkbenchService = Depends(_get_service),
) -> dict[str, Any]:
    try:
        payload = body.model_dump(by_alias=True, exclude={"resume_ref"})
        payload.update(_verified_resource_identity(request))
        return service.observe_operation(payload)
    except ResourceAccessDenied as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ResourceConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/operation-recovery")
def recover_resource_operation(
    body: ResourceOperationRecoveryRequest,
    request: Request,
    service: ResourceWorkbenchService = Depends(_get_service),
) -> dict[str, Any]:
    try:
        _verified_resource_caller(request)
        key = _recovery_key(request, body.idempotency_key, body.resume_ref)
        return service.recover_operation(body.resource_type, body.operation_id, key)
    except ResourceAccessDenied as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.get("/traces")
def list_resource_traces(
    request: Request,
    resource_type: str | None = None,
    limit: int = Query(default=100, ge=0, le=1000),
    service: ResourceWorkbenchService = Depends(_get_service),
) -> dict[str, Any]:
    _verified_resource_caller(request)
    traces = service.traces(resource_type=resource_type, limit=limit)
    return {"ok": True, "traces": traces, "items": traces, "count": len(traces)}


@router.get("/events")
def list_resource_events(
    request: Request,
    resource_type: str | None = None,
    limit: int = Query(default=100, ge=0, le=1000),
    service: ResourceWorkbenchService = Depends(_get_service),
) -> dict[str, Any]:
    _verified_resource_caller(request)
    events = service.events(resource_type=resource_type, limit=limit)
    return {"ok": True, "events": events, "items": events, "count": len(events)}
