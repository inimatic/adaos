"""Bounded plain read model for stream receiver and routing definitions.

A cold metadata lookup must not replay a whole native YDoc on Core's owner
loop. Read its exact authoritative update bytes there, then decode only the
required branches in an isolated process. One projection per webspace/content
version serves all receivers, even when a caller's latency budget expires.
This never mutates a YStore or exports a live native object.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
from collections import OrderedDict
from typing import Any

import anyio

from adaos.services.yjs_projection_worker import (
    _BRANCHES, _MAX_INPUT, _MAX_OUTPUT, _encode_updates, _plain_mapping,
)

_MAX_PENDING = 8
_CACHE_LIMIT = 16
_WORKERS = anyio.CapacityLimiter(2)


def _decode_or_reuse(
    updates: tuple[bytes, ...], previous: tuple[str, dict[str, Any]] | None,
) -> tuple[str, dict[str, Any]]:
    encoded = _encode_updates(updates)
    digest = hashlib.sha256(encoded).hexdigest()
    if previous is not None and previous[0] == digest:
        return previous
    if not encoded:
        return digest, {}
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    result = subprocess.run(
        [sys.executable, "-m", "adaos.services.yjs_projection_worker"],
        input=encoded, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=False, timeout=4.0, **options,
    )
    if result.returncode or len(result.stdout) > _MAX_OUTPUT:
        raise RuntimeError("branch_projection_worker_failed")
    plain = json.loads(result.stdout)
    if not isinstance(plain, dict):
        raise ValueError("invalid_branch_projection")
    return digest, plain


def _live_branch(webspace_id: str, branch: str) -> tuple[bool, dict[str, Any]]:
    from adaos.services.yjs.doc import _can_access_live_room_directly, _resolve_live_room
    from adaos.services.yjs_projection_codec import effective_branch
    from adaos.services.yjs.sidecar_authority import sidecar_authority_eligible

    if sidecar_authority_eligible(webspace_id):
        return False, {}
    room = _resolve_live_room(webspace_id)
    if not _can_access_live_room_directly(room):
        return False, {}
    # Do not convert the entire data map: runtime histories/projections may
    # dominate it. Native values are copied and released on their owner loop.
    return True, _plain_mapping(effective_branch(room.ydoc, "data", branch))


async def _capture_update_bytes(webspace_id: str) -> tuple[bytes, ...]:
    from ypy_websocket.ystore import YDocNotFound
    from adaos.services.yjs.doc import _acquire_async_get_ydoc_session, _sync_get_ydoc_operation_timeout_s
    from adaos.services.yjs.store import get_ystore_for_webspace

    lock = await _acquire_async_get_ydoc_session(webspace_id, timeout_s=_sync_get_ydoc_operation_timeout_s())
    try:
        # read() selects the current sidecar/Python authority and takes a
        # stable plain-byte copy. Do not hand the cached store to a worker.
        updates = []
        size = 0
        async for update, _ in get_ystore_for_webspace(webspace_id).read():
            size += 4 + len(update)
            if size > _MAX_INPUT:
                raise ValueError("branch_projection_input_budget")
            updates.append(bytes(update))
        return tuple(updates)
    except YDocNotFound:
        return ()
    finally:
        lock.release()


class WebioBranchReadModel:
    def __init__(self) -> None:
        self._pending: dict[tuple[asyncio.AbstractEventLoop, int, str], asyncio.Task[dict[str, Any]]] = {}
        self._cache: OrderedDict[tuple[int, str], tuple[str, dict[str, Any]]] = OrderedDict()

    async def read(self, webspace_id: str, branch: str) -> dict[str, Any]:
        if branch not in _BRANCHES:
            raise ValueError("unsupported_webio_branch")
        live, value = _live_branch(webspace_id, branch)
        if live:
            return value
        from adaos.services.agent_context import get_ctx
        context_id = id(get_ctx())
        key = (asyncio.get_running_loop(), context_id, webspace_id)
        task = self._pending.get(key)
        if task is None or task.done():
            if len(self._pending) >= _MAX_PENDING:
                raise RuntimeError("branch_projection_pending_budget")
            task = asyncio.create_task(self._refresh(context_id, webspace_id), name=f"webio-branch-read:{webspace_id}")
            self._pending[key] = task

            def completed(done: asyncio.Task[dict[str, Any]]) -> None:
                if self._pending.get(key) is done:
                    self._pending.pop(key, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(completed)
        # A timed-out stream must not cancel the only shared projection and
        # cause every receiver to launch another native replay.
        projection = await asyncio.shield(task)
        return _plain_mapping(projection.get(branch))

    async def _refresh(self, context_id: int, webspace_id: str) -> dict[str, Any]:
        updates = await _capture_update_bytes(webspace_id)
        key = (context_id, webspace_id)
        result = await anyio.to_thread.run_sync(_decode_or_reuse, updates, self._cache.get(key), limiter=_WORKERS)
        self._cache[key] = result
        self._cache.move_to_end(key)
        while len(self._cache) > _CACHE_LIMIT:
            self._cache.popitem(last=False)
        return result[1]


WEBIO_BRANCHES = WebioBranchReadModel()
