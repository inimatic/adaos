from __future__ import annotations

import anyio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from adaos.services.agent_context import get_ctx
from adaos.services.root_mcp.hosted_application_registry import invoke_hosted_application_registry_read
from adaos.services.root_mcp_errors import RootMcpToolError


router = APIRouter(tags=["application-registry"])
_NO_STORE = {"Cache-Control": "private, no-store"}
_BODY_LIMIT = 128


class _HostedRegistryTicket(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ticket: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


@router.post("/api/application-registry/hosted-mcp/read")
async def read_hosted_application_registry(request: Request) -> JSONResponse:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _BODY_LIMIT:
            raise HTTPException(413, "registry_read_ticket_too_large", headers=_NO_STORE)
        body.extend(chunk)
    try:
        ticket = _HostedRegistryTicket.model_validate_json(body).ticket
    except ValidationError as exc:
        raise HTTPException(422, "registry_read_ticket_invalid", headers=_NO_STORE) from exc

    limiter = getattr(request.app.state, "hosted_registry_read_limiter", None)
    if limiter is None:
        limiter = request.app.state.hosted_registry_read_limiter = anyio.CapacityLimiter(8)
    if limiter.available_tokens < 1:
        raise HTTPException(503, "registry_read_busy", headers=_NO_STORE)
    try:
        response = await anyio.to_thread.run_sync(
            invoke_hosted_application_registry_read, get_ctx(), ticket, limiter=limiter,
        )
    except RootMcpToolError as exc:
        code = exc.code
        status = {"forbidden": 403, "invalid_request": 400}.get(code, 503)
        return JSONResponse({"ok": False, "error": {"code": code}}, status_code=status, headers=_NO_STORE)
    if response.ok:
        return JSONResponse({"ok": True, "result": response.result}, headers=_NO_STORE)
    assert response.error is not None
    code = response.error.code
    status = 403 if code == "forbidden" else 503 if code == "authority_unavailable" else 200
    return JSONResponse({"ok": False, "error": response.error.to_dict()}, status_code=status, headers=_NO_STORE)
