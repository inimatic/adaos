"""Short-lived browser playback for an exact, admitted tool attachment."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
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
MEDIA_TYPES = {".mp3": "audio/mpeg", ".wav": "audio/wav"}
_COOKIE = "adaos_attachment_playback"
_TTL_SECONDS = 900
_MAX_PLAYBACKS = 256
_PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


@dataclass(frozen=True)
class Playback:
    secret: str
    path: Path
    media_type: str
    verify_access: Callable[[], None]
    file_state: tuple[int, int, int, int]
    deadline: float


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


def issue_playback(request: Request, path: Path, verify_access: Callable[[], None]) -> JSONResponse:
    if not same_host_origin(request):
        raise HTTPException(403, "attachment_playback_origin_mismatch")
    media_type = MEDIA_TYPES.get(path.suffix.lower())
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
        _playbacks[identifier] = Playback(secret, path, media_type, verify_access, file_state, now + _TTL_SECONDS)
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
    return FileResponse(playback.path, media_type=playback.media_type, headers=_PRIVATE)
