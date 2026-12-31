"""Short-lived browser playback for an exact, admitted tool attachment."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import re
import secrets
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from adaos.domain.invocation import InvocationAdmissionError

router = APIRouter()
PLAYBACK_PATH = "/api/tools/attachment-playback/"
PLAYBACK_QUERY = "range"
MEDIA_TYPES = {
    ".avif": "image/avif",
    ".gif": "image/gif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}
_COOKIE = "adaos_attachment_playback"
_TTL_SECONDS = 900
_MAX_PLAYBACKS = 256
_PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def owned_dev_preview(ctx, principal, webspace_id: str, skill_name: str) -> tuple[str, int, str, str]:
    """The owner's preview is scoped by its Core relation and current DEV source."""
    import yaml

    from adaos.services.agent_context import use_ctx
    from adaos.services.core_update_policy import current_env_type
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.scenario.validation import _dependency_ids
    from adaos.services.workspaces.relations import BUILDER_PROJECT_PREVIEW, WebspaceRelationshipRegistry

    if principal is None or current_env_type() != "dev":
        raise PermissionError("development playback requires the preview owner")
    with use_ctx(ctx):
        policy = DesktopAccessService()
        if principal.session_id:
            policy.require_owner_session_attachment(principal, webspace_id)
        elif principal.actor != policy.access.owner:
            raise PermissionError("development playback requires the preview owner")
        workspace = policy.require_attachment_manifest(principal, webspace_id)
        relation = WebspaceRelationshipRegistry().get_incoming(webspace_id)
        if not workspace.is_dev or relation is None or relation.purpose != BUILDER_PROJECT_PREVIEW:
            raise PermissionError("development playback requires a Builder project preview")
        policy.require(principal, relation.source_webspace_id, administer=True)
        policy.require_attachment(principal, relation.source_webspace_id)
        scenario_id = str(relation.metadata.get("scenario_id") or "")
        if (scenario_id != workspace.effective_home_scenario
                or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", scenario_id)):
            raise PermissionError("development playback requires the registered preview scenario")
        scenarios = Path(ctx.paths.dev_scenarios_dir()).resolve()
        declaration = (scenarios / scenario_id / "scenario.yaml").resolve(strict=True)
        if declaration.parent != scenarios / scenario_id:
            raise PermissionError("development playback preview moved")
        manifest = yaml.safe_load(declaration.read_bytes())
        if not isinstance(manifest, dict) or skill_name not in _dependency_ids(manifest):
            raise PermissionError("development playback skill is outside the preview")
        return relation.relation_id, relation.generation, scenario_id, workspace.selection_revision or ""


@dataclass(frozen=True)
class Playback:
    secret: str
    path: Path
    media_type: str
    verify_access: Callable[[], None]
    file_state: tuple[int, int, int, int]
    deadline: float
    download_name: str | None = None


_lock = Lock()
_playbacks: dict[str, Playback] = {}


def playback_cors(request: Request) -> bool:
    path = request.url.path
    if not (path.startswith(PLAYBACK_PATH) or (
        path.startswith("/api/tools/") and "/attachments/" in path
        and request.query_params.get("playback") == PLAYBACK_QUERY
    )):
        return False
    return same_host_origin(request)


def same_host_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
        return (parsed.scheme == request.url.scheme and parsed.hostname is not None
                and parsed.hostname == request.url.hostname)
    except ValueError:
        return False


def _file_state(path: Path) -> tuple[int, int, int, int]:
    if path.resolve(strict=True) != path:
        raise FileNotFoundError("attachment moved")
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def issue_playback(
    request: Request, path: Path, verify_access: Callable[[], None], *,
    filename: str | None = None, download: bool = False,
) -> JSONResponse:
    if not same_host_origin(request):
        raise HTTPException(403, "attachment_playback_origin_mismatch")
    name = filename or path.name
    media_type = "application/octet-stream" if download else MEDIA_TYPES.get(Path(name).suffix.lower())
    if not media_type:
        raise HTTPException(415, "attachment_playback_format_unsupported")
    try:
        file_state = _file_state(path)
    except OSError as exc:
        raise HTTPException(404, "attachment not found") from exc
    identifier = secrets.token_urlsafe(24)
    secret = secrets.token_urlsafe(32)
    now = monotonic()
    with _lock:
        for key in [key for key, entry in _playbacks.items() if entry.deadline <= now]:
            del _playbacks[key]
        if len(_playbacks) >= _MAX_PLAYBACKS:
            raise HTTPException(503, "attachment_playback_capacity")
        _playbacks[identifier] = Playback(
            secret, path, media_type, verify_access, file_state, now + _TTL_SECONDS, name if download else None,
        )
    url = f"{PLAYBACK_PATH}{identifier}"
    response = JSONResponse({"url": url, "expires_in": _TTL_SECONDS}, headers=_PRIVATE)
    response.set_cookie(_COOKIE, secret, max_age=_TTL_SECONDS, path=url, httponly=True,
                        secure=request.url.scheme == "https", samesite="strict")
    return response


def _require_current(playback: Playback) -> None:
    playback.verify_access()
    if _file_state(playback.path) != playback.file_state:
        raise FileNotFoundError("attachment changed")


@router.api_route(PLAYBACK_PATH.removeprefix("/api") + "{identifier}", methods=["GET", "HEAD"])
async def play_attachment(identifier: str, request: Request) -> FileResponse:
    with _lock:
        playback = _playbacks.get(identifier)
    secret = request.cookies.get(_COOKIE, "")
    if (playback is None or playback.deadline <= monotonic() or not same_host_origin(request)
            or not secret.isascii() or not secrets.compare_digest(playback.secret, secret)):
        raise HTTPException(404, "attachment_playback_unavailable", headers=_PRIVATE)
    try:
        await asyncio.to_thread(_require_current, playback)
    except (OSError, ValueError, InvocationAdmissionError) as exc:
        with _lock:
            _playbacks.pop(identifier, None)
        raise HTTPException(404, "attachment_playback_unavailable", headers=_PRIVATE) from exc
    return FileResponse(playback.path, media_type=playback.media_type, filename=playback.download_name, headers=_PRIVATE)
