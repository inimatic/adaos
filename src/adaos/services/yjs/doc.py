from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import threading
import time
from contextlib import contextmanager, asynccontextmanager
from collections.abc import Mapping, Sequence
from typing import Iterator, AsyncIterator, Awaitable, Optional, TypeVar, Callable, Any

import y_py as Y

from adaos.services.agent_context import get_ctx
from adaos.services.yjs.scenario_projection import effective_branch, effective_map_snapshot
from adaos.services.yjs.sidecar_authority import (
    SidecarYjsAuthorityError,
    select_sidecar_authority,
    sidecar_authority_eligible,
)
from adaos.services.yjs.sidecar_doc import async_sidecar_ydoc, sidecar_ydoc
from adaos.services.yjs.store import (
    YDocNotFound,
    YStoreSnapshotValidationDeferred,
    current_ystore_write_metadata,
    get_ystore_for_webspace,
    ystore_write_metadata,
    ystore_write_metadata_sync,
)
from adaos.services.yjs.update_origin import mark_backend_room_update

T = TypeVar("T")
_log = logging.getLogger("adaos.yjs.doc")
_LIVE_MAP_VALUE_CACHE_TTL_S = 10.0
_LIVE_MAP_VALUE_CACHE_MAX = 128
_LIVE_MAP_VALUE_CACHE: dict[tuple[str, str, str], tuple[float, Any]] = {}
_LIVE_MAP_VALUE_SAFE_KEYS = {
    ("ui", "current_scenario"),
    ("runtime", "environment"),
}
_EMPTY_Y_UPDATE = b"\x00\x00"
_LIVE_ROOM_GENERATION_LOCK = threading.RLock()
_LIVE_ROOM_GENERATION_SEQ = 0
_LIVE_ROOM_COMMAND_DIAGNOSTICS_LOCK = threading.RLock()
_LIVE_ROOM_COMMAND_DIAGNOSTICS: dict[str, Any] = {
    "submitted_total": 0,
    "applied_total": 0,
    "unchanged_total": 0,
    "pending_room_total": 0,
    "rejected_total": 0,
    "error_total": 0,
    "direct_total": 0,
    "owner_handoff_total": 0,
    "last_result": None,
}
_DETACHED_MUTATION_DIAGNOSTICS_LOCK = threading.RLock()
_DETACHED_MUTATION_DIAGNOSTICS: dict[str, Any] = {
    "submitted_total": 0,
    "completed_total": 0,
    "failed_total": 0,
    "cancel_wait_total": 0,
    "active_total": 0,
    "max_active_total": 0,
    "max_duration_ms": 0.0,
    "last_result": None,
}


def _elapsed_ms(started: float) -> float:
    return round(max(0.0, time.perf_counter() - started) * 1000.0, 3)


def reset_live_room_command_diagnostics() -> None:
    with _LIVE_ROOM_COMMAND_DIAGNOSTICS_LOCK:
        _LIVE_ROOM_COMMAND_DIAGNOSTICS.update(
            {
                "submitted_total": 0,
                "applied_total": 0,
                "unchanged_total": 0,
                "pending_room_total": 0,
                "rejected_total": 0,
                "error_total": 0,
                "direct_total": 0,
                "owner_handoff_total": 0,
                "last_result": None,
            }
        )


def live_room_command_diagnostics_snapshot() -> dict[str, Any]:
    with _LIVE_ROOM_COMMAND_DIAGNOSTICS_LOCK:
        result = dict(_LIVE_ROOM_COMMAND_DIAGNOSTICS)
        last_result = result.get("last_result")
        result["last_result"] = dict(last_result) if isinstance(last_result, dict) else None
    result["schema"] = "adaos.yjs.live-room-command-diagnostics.v1"
    result["updated_at"] = time.time()
    return result


def detached_mutation_diagnostics_snapshot() -> dict[str, Any]:
    with _DETACHED_MUTATION_DIAGNOSTICS_LOCK:
        result = dict(_DETACHED_MUTATION_DIAGNOSTICS)
        last_result = result.get("last_result")
        result["last_result"] = dict(last_result) if isinstance(last_result, dict) else None
    result["schema"] = "adaos.yjs.detached-mutation-diagnostics.v1"
    result["updated_at"] = time.time()
    return result


def reset_detached_mutation_diagnostics() -> None:
    with _DETACHED_MUTATION_DIAGNOSTICS_LOCK:
        _DETACHED_MUTATION_DIAGNOSTICS.update(
            {
                "submitted_total": 0,
                "completed_total": 0,
                "failed_total": 0,
                "cancel_wait_total": 0,
                "active_total": 0,
                "max_active_total": 0,
                "max_duration_ms": 0.0,
                "last_result": None,
            }
        )


def _record_live_room_command(result: dict[str, Any]) -> None:
    public_result = {
        key: value
        for key, value in result.items()
        if key not in {"mutator_result"}
    }
    with _LIVE_ROOM_COMMAND_DIAGNOSTICS_LOCK:
        diagnostics = _LIVE_ROOM_COMMAND_DIAGNOSTICS
        diagnostics["submitted_total"] = int(diagnostics.get("submitted_total") or 0) + 1
        if result.get("applied"):
            counter = "applied_total" if result.get("changed") else "unchanged_total"
            diagnostics[counter] = int(diagnostics.get(counter) or 0) + 1
        elif result.get("reason") == "room_not_ready":
            diagnostics["pending_room_total"] = int(diagnostics.get("pending_room_total") or 0) + 1
        elif result.get("reason") == "error":
            diagnostics["error_total"] = int(diagnostics.get("error_total") or 0) + 1
        else:
            diagnostics["rejected_total"] = int(diagnostics.get("rejected_total") or 0) + 1
        handoff = str(result.get("handoff") or "")
        if handoff == "direct":
            diagnostics["direct_total"] = int(diagnostics.get("direct_total") or 0) + 1
        elif handoff == "owner_loop":
            diagnostics["owner_handoff_total"] = int(
                diagnostics.get("owner_handoff_total") or 0
            ) + 1
        diagnostics["last_result"] = public_result


def _cacheable_live_map_value(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def invalidate_live_map_value_cache(
    webspace_id: str | None = None,
    *,
    map_name: str | None = None,
    key: str | None = None,
) -> int:
    target_webspace = str(webspace_id or "").strip()
    target_map = str(map_name or "").strip()
    target_key = str(key or "").strip()
    removed = 0
    for cache_key in list(_LIVE_MAP_VALUE_CACHE.keys()):
        cached_webspace, cached_map, cached_key = cache_key
        if target_webspace and cached_webspace != target_webspace:
            continue
        if target_map and cached_map != target_map:
            continue
        if target_key and cached_key != target_key:
            continue
        _LIVE_MAP_VALUE_CACHE.pop(cache_key, None)
        removed += 1
    return removed


def _invalidate_live_map_value_cache_for_roots(webspace_id: str, root_names: list[str] | None) -> None:
    roots = {str(item or "").strip() for item in list(root_names or []) if str(item or "").strip()}
    if not roots:
        invalidate_live_map_value_cache(webspace_id)
        return
    for root in roots:
        invalidate_live_map_value_cache(webspace_id, map_name=root)


def _create_yjs_update_message(update: bytes) -> bytes | None:
    try:
        from ypy_websocket import yutils as _ypy_yutils  # pylint: disable=import-outside-toplevel

        create_update_message = getattr(_ypy_yutils, "create_update_message", None)
        if not callable(create_update_message):
            return None
        return bytes(create_update_message(bytes(update or b"")))
    except Exception:
        _log.debug("failed to create Yjs update message for live-room broadcast", exc_info=True)
        return None


async def _send_live_room_client_update(client: Any, message: bytes) -> None:
    send = getattr(client, "send", None)
    if not callable(send):
        return
    result = send(message)
    if inspect.isawaitable(result):
        await result


def _schedule_live_room_client_broadcast(
    room: Any,
    update: bytes | bytearray | memoryview | None,
) -> dict[str, Any]:
    update_bytes = bytes(update or b"")
    result: dict[str, Any] = {
        "direct_client_broadcast_clients": 0,
        "direct_client_broadcast_scheduled": 0,
        "direct_client_broadcast_bytes": len(update_bytes),
        "direct_client_broadcast_reason": None,
        "direct_client_broadcast_error": None,
    }
    if not update_bytes:
        result["direct_client_broadcast_reason"] = "empty_update"
        return result
    clients = list(getattr(room, "clients", []) or [])
    result["direct_client_broadcast_clients"] = len(clients)
    if not clients:
        result["direct_client_broadcast_reason"] = "no_clients"
        return result
    message = _create_yjs_update_message(update_bytes)
    if not message:
        result["direct_client_broadcast_reason"] = "message_unavailable"
        return result

    tracked_client_send = getattr(room, "_tracked_client_send", None)
    task_group = getattr(room, "_task_group", None)
    start_soon = getattr(task_group, "start_soon", None)
    if callable(tracked_client_send) and callable(start_soon):
        scheduled = 0
        for client in clients:
            try:
                start_soon(tracked_client_send, client, message, len(update_bytes))
                scheduled += 1
            except Exception as exc:
                result["direct_client_broadcast_error"] = f"{type(exc).__name__}: {exc}"
                _log.debug("failed scheduling tracked live-room client broadcast", exc_info=True)
        result["direct_client_broadcast_scheduled"] = scheduled
        result["direct_client_broadcast_reason"] = "task_group"
        return result

    loop = getattr(room, "_loop", None)
    if loop is None or not getattr(loop, "is_running", lambda: False)():
        result["direct_client_broadcast_reason"] = "loop_not_running"
        return result

    scheduled = 0
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    for client in clients:
        try:
            if current_loop is loop:
                loop.create_task(_send_live_room_client_update(client, message))
            else:
                loop.call_soon_threadsafe(
                    lambda target=client: loop.create_task(
                        _send_live_room_client_update(target, message)
                    )
                )
            scheduled += 1
        except Exception as exc:
            result["direct_client_broadcast_error"] = f"{type(exc).__name__}: {exc}"
            _log.debug("failed scheduling live-room client broadcast", exc_info=True)
    result["direct_client_broadcast_scheduled"] = scheduled
    result["direct_client_broadcast_reason"] = "loop"
    return result


def _resolve_yjs_write_owner() -> str:
    try:
        current = getattr(get_ctx(), "skill_ctx", None)
        if current is not None:
            active = current.get()
            name = str(getattr(active, "name", "") or "").strip()
            if name:
                return f"skill:{name}"
    except Exception:
        pass
    return "core"


_SYNC_GET_YDOC_GUARD_LOCK = threading.RLock()
_SYNC_GET_YDOC_ACTIVE_BY_WEBSPACE: dict[str, int] = {}
_SYNC_GET_YDOC_SESSION_LOCKS: dict[str, threading.Lock] = {}


def _sync_get_ydoc_max_active_per_webspace() -> int:
    raw = str(os.getenv("ADAOS_YJS_SYNC_GET_YDOC_MAX_ACTIVE_PER_WEBSPACE") or "").strip()
    if not raw:
        return 4
    try:
        value = int(raw)
    except ValueError:
        return 4
    return max(0, min(128, value))


def _sync_get_ydoc_owner_label() -> str:
    owner = _resolve_yjs_write_owner()
    thread_name = threading.current_thread().name
    if owner:
        return f"{owner}/{thread_name}"
    return thread_name


def _acquire_sync_get_ydoc_slot(webspace_id: str) -> str | None:
    limit = _sync_get_ydoc_max_active_per_webspace()
    if limit <= 0:
        return None
    key = str(webspace_id or "default")
    with _SYNC_GET_YDOC_GUARD_LOCK:
        active = int(_SYNC_GET_YDOC_ACTIVE_BY_WEBSPACE.get(key, 0) or 0)
        if active >= limit:
            _log.warning(
                "sync get_ydoc rejected by concurrency guard webspace=%s active=%s limit=%s owner=%s",
                key,
                active,
                limit,
                _sync_get_ydoc_owner_label(),
            )
            raise RuntimeError("sync_get_ydoc_overload")
        _SYNC_GET_YDOC_ACTIVE_BY_WEBSPACE[key] = active + 1
    return key


def _release_sync_get_ydoc_slot(key: str | None) -> None:
    if not key:
        return
    with _SYNC_GET_YDOC_GUARD_LOCK:
        active = int(_SYNC_GET_YDOC_ACTIVE_BY_WEBSPACE.get(key, 0) or 0)
        if active <= 1:
            _SYNC_GET_YDOC_ACTIVE_BY_WEBSPACE.pop(key, None)
        else:
            _SYNC_GET_YDOC_ACTIVE_BY_WEBSPACE[key] = active - 1


def _acquire_sync_get_ydoc_session(
    webspace_id: str,
    *,
    timeout_s: float,
) -> tuple[str | None, threading.Lock]:
    """Reserve and serialize a detached sync YDoc session per webspace.

    ``y_py`` documents are native objects.  Replaying the same cached YStore
    from several worker threads at once has caused process-level access
    violations on Windows, which Python cannot catch.  Keep the existing
    bounded waiter guard, but let accepted callers run one at a time for a
    given webspace.  Locks remain cached just like the corresponding YStores;
    removing an unlocked entry would race a waiter that already references it.
    """
    slot_key = _acquire_sync_get_ydoc_slot(webspace_id)
    key = str(webspace_id or "default")
    with _SYNC_GET_YDOC_GUARD_LOCK:
        session_lock = _SYNC_GET_YDOC_SESSION_LOCKS.setdefault(key, threading.Lock())
    try:
        if timeout_s > 0:
            acquired = session_lock.acquire(timeout=timeout_s)
        else:
            session_lock.acquire()
            acquired = True
    except BaseException:
        _release_sync_get_ydoc_slot(slot_key)
        raise
    if not acquired:
        _release_sync_get_ydoc_slot(slot_key)
        _log.warning(
            "sync get_ydoc timed out waiting for webspace session webspace=%s timeout_s=%s owner=%s",
            key,
            timeout_s,
            _sync_get_ydoc_owner_label(),
        )
        raise RuntimeError("sync_get_ydoc_session_timeout")
    return slot_key, session_lock


def _release_sync_get_ydoc_session(slot_key: str | None, session_lock: threading.Lock) -> None:
    try:
        session_lock.release()
    finally:
        _release_sync_get_ydoc_slot(slot_key)


async def _acquire_async_get_ydoc_session(
    webspace_id: str,
    *,
    timeout_s: float,
) -> threading.Lock:
    """Serialize detached async replay with sync worker-thread replay.

    The cached YStore is shared by the main event loop and synchronous worker
    loops.  Acquiring the same threading lock with a non-blocking poll keeps
    the event loop responsive and, unlike ``run_in_executor(lock.acquire)``,
    cannot leak an acquired lock when the awaiting task is cancelled.
    """
    key = str(webspace_id or "default")
    with _SYNC_GET_YDOC_GUARD_LOCK:
        session_lock = _SYNC_GET_YDOC_SESSION_LOCKS.setdefault(key, threading.Lock())
    deadline = time.monotonic() + timeout_s if timeout_s > 0 else None
    while not session_lock.acquire(blocking=False):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _log.warning(
                    "async get_ydoc timed out waiting for detached webspace session "
                    "webspace=%s timeout_s=%s",
                    key,
                    timeout_s,
                )
                raise RuntimeError("async_get_ydoc_session_timeout")
            await asyncio.sleep(min(0.01, remaining))
        else:
            await asyncio.sleep(0.01)
    return session_lock


def _sync_get_ydoc_operation_timeout_s() -> float:
    raw = str(os.getenv("ADAOS_YJS_SYNC_GET_YDOC_OPERATION_TIMEOUT_S") or "").strip()
    if not raw:
        return 8.0
    try:
        value = float(raw)
    except ValueError:
        return 8.0
    return max(0.0, min(300.0, value))


def _record_doc_timing(timings: dict[str, float] | None, key: str, started_at: float, *, prefix: str = "") -> float:
    value = round((time.perf_counter() - started_at) * 1000.0, 3)
    if timings is not None:
        token = f"{prefix}{str(key or '').strip()}" if prefix else str(key or "").strip()
        if token:
            timings[token] = value
    return value


def _set_doc_timing(timings: dict[str, float] | None, key: str, value: float, *, prefix: str = "") -> float:
    if timings is not None:
        token = f"{prefix}{str(key or '').strip()}" if prefix else str(key or "").strip()
        if token:
            timings[token] = round(float(value), 3)
    return round(float(value), 3)


async def _discard_corrupt_ystore_state(ystore: Any, webspace_id: str, exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit, YStoreSnapshotValidationDeferred)):
        raise exc
    discard = getattr(ystore, "discard_corrupt_state", None)
    if not callable(discard):
        return {}
    try:
        result = discard(delete_snapshot=True)
        if inspect.isawaitable(result):
            result = await result
        _log.warning(
            "discarded corrupt YStore state webspace=%s error_type=%s result=%s",
            webspace_id,
            type(exc).__name__,
            json.dumps(result if isinstance(result, dict) else {}, ensure_ascii=True, sort_keys=True)[:1000],
        )
        return dict(result) if isinstance(result, dict) else {}
    except Exception:
        _log.warning("failed to discard corrupt YStore state webspace=%s", webspace_id, exc_info=True)
        return {}


async def _fresh_ydoc_after_corrupt_replay(ystore: Any, webspace_id: str, exc: BaseException) -> Y.YDoc:
    """Drop a partially mutated native doc and replay only recovered state."""

    await _discard_corrupt_ystore_state(ystore, webspace_id, exc)
    recovered = Y.YDoc()
    try:
        await ystore.apply_updates(recovered)
    except BaseException as replay_exc:
        if not _is_empty_ystore(replay_exc):
            await _discard_corrupt_ystore_state(ystore, webspace_id, replay_exc)
        recovered = Y.YDoc()
    return recovered


def _is_empty_ystore(exc: BaseException) -> bool:
    return isinstance(exc, YDocNotFound)


def _run_blocking(coro: Awaitable[T], *, timeout_s: float | None = None) -> T:
    """
    Execute an async YStore operation from synchronous code.
    Falls back to asyncio.run when no loop is active.
    """
    async def _await_coro() -> T:
        if timeout_s is not None and timeout_s > 0:
            return await asyncio.wait_for(coro, timeout=timeout_s)
        return await coro

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_await_coro())
    close = getattr(coro, "close", None)
    if callable(close):
        close()
    raise RuntimeError("get_ydoc() cannot be used inside an active event loop; use async_get_ydoc().")


def _resolve_live_room(webspace_id: str):
    """
    Try to resolve an active YRoom for the given webspace id, if the Y websocket
    server is running in-process. Import is lazy to avoid circular deps.
    """
    try:
        from adaos.services.yjs.gateway import y_server  # pylint: disable=import-outside-toplevel
    except Exception:
        return None
    return y_server.rooms.get(webspace_id)


def _live_room_pipeline_ready(room: Any) -> bool:
    """
    Return True when backend mutations on this room will be broadcast and persisted.

    Live-room fast paths are only safe while the room task group is running.
    Otherwise we could mutate an in-memory doc and accidentally skip the normal
    YStore writeback path.
    """
    if room is None or getattr(room, "ydoc", None) is None:
        return False
    if getattr(room, "_task_group", None) is None:
        return False
    if getattr(room, "ystore", None) is None:
        return False
    started = getattr(room, "started", None)
    if started is None:
        return True
    is_set = getattr(started, "is_set", None)
    if not callable(is_set):
        return True
    try:
        return bool(is_set())
    except Exception:
        return False


def _live_room_generation(room: Any) -> int | str:
    """Return a process-local identity that changes with the live room instance."""
    global _LIVE_ROOM_GENERATION_SEQ
    current = getattr(room, "_adaos_room_generation", None)
    if isinstance(current, int) and current > 0:
        return current
    with _LIVE_ROOM_GENERATION_LOCK:
        current = getattr(room, "_adaos_room_generation", None)
        if isinstance(current, int) and current > 0:
            return current
        _LIVE_ROOM_GENERATION_SEQ += 1
        current = _LIVE_ROOM_GENERATION_SEQ
        try:
            setattr(room, "_adaos_room_generation", current)
        except Exception:
            ydoc = getattr(room, "ydoc", None)
            return f"object:{id(room):x}:ydoc:{id(ydoc):x}"
        return current


def live_room_generation(webspace_id: str) -> int | str | None:
    """Return the current ready room generation without touching its YDoc."""
    if sidecar_authority_eligible(webspace_id):
        # A process-local generation cannot qualify a remotely owned room.
        return None
    room = _resolve_live_room(webspace_id)
    if not _live_room_pipeline_ready(room):
        return None
    return _live_room_generation(room)


def _can_access_live_room_directly(room: Any) -> bool:
    """
    Return True when the caller already runs on the room owner thread/loop.

    Direct room reuse is intentionally conservative: we only touch the live
    YDoc in-place when we know we are already executing in the same runtime
    context that owns the room. Other callers fall back to the isolated
    store-backed YDoc session.
    """
    if not _live_room_pipeline_ready(room):
        return False
    owner_thread = getattr(room, "_thread_id", None)
    current_thread = threading.get_ident()
    if owner_thread is not None and owner_thread != current_thread:
        return False
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    room_loop = getattr(room, "_loop", None)
    if room_loop is not None and current_loop is not None and room_loop is not current_loop:
        return False
    return True


def try_read_live_map_value(webspace_id: str, map_name: str, key: str) -> tuple[bool, Any]:
    """
    Best-effort fast path for reading a value from the in-memory live room.

    The helper only reads directly when the current thread already owns the
    room, so it stays non-blocking and safe for hot-path diagnostics.
    """
    if sidecar_authority_eligible(webspace_id):
        return False, None
    cache_key = (str(webspace_id or ""), str(map_name or ""), str(key or ""))
    now = time.monotonic()
    cached = _LIVE_MAP_VALUE_CACHE.get(cache_key)
    if cached is not None and (now - cached[0]) <= _LIVE_MAP_VALUE_CACHE_TTL_S:
        return True, cached[1]
    safe_key = (cache_key[1], cache_key[2])
    if safe_key not in _LIVE_MAP_VALUE_SAFE_KEYS:
        return False, None

    room = _resolve_live_room(cache_key[0])
    if not _can_access_live_room_directly(room):
        return False, None
    try:
        value = effective_branch(room.ydoc, cache_key[1], cache_key[2])
        if _cacheable_live_map_value(value):
            if len(_LIVE_MAP_VALUE_CACHE) >= _LIVE_MAP_VALUE_CACHE_MAX:
                _LIVE_MAP_VALUE_CACHE.pop(next(iter(_LIVE_MAP_VALUE_CACHE)), None)
            _LIVE_MAP_VALUE_CACHE[cache_key] = (now, value)
        return True, value
    except Exception:
        return True, None


def read_live_maps_snapshot_sync(
    webspace_id: str,
    map_names: list[str] | tuple[str, ...],
    *,
    timeout_s: float = 2.0,
    keys_by_map: Mapping[str, Sequence[str]] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Copy selected live YDoc maps on the room owner thread.

    Synchronous control-report builders run in worker threads.  Returning
    plain JSON from an owner-loop callback lets those readers consume current
    state without replaying the shared YStore or moving native ``y_py``
    objects across threads.
    """
    if sidecar_authority_eligible(webspace_id):
        # Let the normal authority-aware read path take a fenced snapshot.
        return False, {}
    room = _resolve_live_room(webspace_id)
    if not _live_room_pipeline_ready(room):
        return False, {}
    names = tuple(dict.fromkeys(str(name or "").strip() for name in map_names if str(name or "").strip()))
    if not names:
        return True, {}
    completed = threading.Event()
    result: dict[str, Any] = {}
    error: list[BaseException] = []

    def _capture() -> None:
        try:
            for name in names:
                keys = keys_by_map.get(name) if keys_by_map is not None else None
                if keys is None:
                    values = effective_map_snapshot(room.ydoc, name)
                else:
                    values = {key: effective_branch(room.ydoc, name, key) for key in keys}
                result[name] = json.loads(json.dumps(values, default=lambda item: json.loads(item.to_json())))
        except BaseException as exc:
            error.append(exc)
        finally:
            completed.set()

    owner_thread = getattr(room, "_thread_id", None)
    if owner_thread is None or owner_thread == threading.get_ident():
        _capture()
    else:
        owner_loop = getattr(room, "_loop", None)
        if owner_loop is None or not owner_loop.is_running():
            return False, {}
        try:
            owner_loop.call_soon_threadsafe(_capture)
        except RuntimeError:
            return False, {}
        if not completed.wait(timeout=max(0.0, float(timeout_s))):
            _log.warning(
                "timed out reading live YDoc maps on owner loop webspace=%s maps=%s timeout_s=%s",
                webspace_id,
                names,
                timeout_s,
            )
            return False, {}
    if error:
        _log.warning(
            "failed reading live YDoc maps on owner loop webspace=%s maps=%s error=%s",
            webspace_id,
            names,
            error[0],
        )
        return False, {}
    return True, result


def _schedule_room_update(
    webspace_id: str,
    update: Optional[bytes],
    *,
    already_persisted: bool = False,
    source: str = "yjs.doc.room_update",
    owner: str | None = None,
    channel: str | None = None,
) -> None:
    """
    Apply the given Yjs update to the active room (if any) so connected clients
    receive the change immediately. Falls back silently if no room is active.
    """
    if not update:
        return
    if sidecar_authority_eligible(webspace_id) and not already_persisted:
        return
    room = _resolve_live_room(webspace_id)
    if not room:
        return

    def _apply() -> None:
        try:
            if already_persisted:
                blocked, snapshot = _backend_update_breaks_effective_contract(room, update)
                if blocked:
                    _log.warning(
                        "blocked backend YRoom update that would break effective contract webspace=%s bytes=%s source=%s owner=%s channel=%s snapshot=%s",
                        webspace_id,
                        len(update or b""),
                        source,
                        owner,
                        channel,
                        json.dumps(snapshot, ensure_ascii=True, sort_keys=True)[:1000],
                    )
                    return
            if already_persisted:
                mark_backend_room_update(
                    webspace_id,
                    update,
                    source=source,
                    owner=owner,
                    channel=channel,
                    already_persisted=True,
                    governed=True,
                )
            Y.apply_update(room.ydoc, update)
            _schedule_live_room_client_broadcast(room, update)
            _invalidate_live_map_value_cache_for_roots(webspace_id, None)
        except Exception:
            pass

    _run_on_room_thread(room, _apply)


def _run_on_room_thread(room, fn: Callable[[], None]) -> bool:
    owner_thread = getattr(room, "_thread_id", None)
    loop = getattr(room, "_loop", None)
    current = threading.get_ident()

    if owner_thread is not None and owner_thread == current:
        fn()
        return True

    if loop and loop.is_running():
        try:
            loop.call_soon_threadsafe(fn)
            return True
        except RuntimeError:
            return False

    if owner_thread is None:
        fn()
        return True

    return False


def _encode_diff(ydoc: Y.YDoc, before: bytes | None) -> bytes | None:
    try:
        if before is not None:
            return Y.encode_state_as_update(ydoc, before)
        return Y.encode_state_as_update(ydoc)
    except Exception:
        return None


def _backend_update_breaks_effective_contract(room: Any, update: bytes) -> tuple[bool, dict[str, Any]]:
    """
    Preflight a detached backend diff before it is applied to a live shared room.

    A detached writer may be working from a stale/partial YStore state. If its
    diff would turn an already materialized/effective room into a non-ready one,
    applying it to the live room makes browsers briefly lose required state
    before the room repair loop can publish a corrective update. Blocking that
    destructive diff at the live-room boundary keeps the browser doc stable
    while still allowing normal narrow backend updates through.
    """
    if not update:
        return False, {}
    try:
        from adaos.services.yjs.gateway_ws import _room_effective_branch_snapshot  # pylint: disable=import-outside-toplevel

        before = _room_effective_branch_snapshot(room.ydoc)
        if not bool(before.get("ready")):
            return False, before
        probe = Y.YDoc()
        current = Y.encode_state_as_update(room.ydoc)
        if current:
            Y.apply_update(probe, current)
        Y.apply_update(probe, update)
        after = _room_effective_branch_snapshot(probe)
        return not bool(after.get("ready")), after
    except Exception as exc:
        return False, {"ready": True, "error": f"{type(exc).__name__}: {exc}"}


def _state_changed(
    ydoc: Y.YDoc,
    before: bytes | None,
    timings: dict[str, float] | None,
    *,
    prefix: str = "",
) -> bool:
    if before is None:
        return True
    stage_started = time.perf_counter()
    try:
        after = Y.encode_state_vector(ydoc)
        _record_doc_timing(timings, "encode_state_vector_after", stage_started, prefix=prefix)
        return after != before
    except Exception:
        _record_doc_timing(timings, "encode_state_vector_after", stage_started, prefix=prefix)
        return True


@contextmanager
def get_ydoc(
    webspace_id: str,
    *,
    read_only: bool = False,
    timings: dict[str, float] | None = None,
    timing_prefix: str = "",
    load_mark_roots: list[str] | tuple[str, ...] | None = None,
    governed: bool = False,
    write_source: str | None = None,
    write_owner: str | None = None,
    write_channel: str | None = None,
    write_update_callback: Callable[[dict[str, Any]], None] | None = None,
    raise_flush_errors: bool = False,
) -> Iterator[Y.YDoc]:
    """
    Synchronously load a webspace-backed YDoc, applying persisted updates on
    entry and writing the resulting state back on exit.
    """
    _log.debug("get_ydoc enter webspace=%s", webspace_id)
    eligible_authority = sidecar_authority_eligible(webspace_id)
    room = None if eligible_authority else _resolve_live_room(webspace_id)
    if _live_room_pipeline_ready(room) and not _can_access_live_room_directly(room):
        # A cached YStore belongs to the owner runtime. Replaying it through a
        # worker thread's private asyncio loop has produced uncatchable native
        # access violations on Windows. Callers that need a synchronous read
        # while a room is live must use read_live_maps_snapshot_sync().
        raise RuntimeError("sync_get_ydoc_live_room_requires_owner_handoff")
    # Keep the live-owner handoff error stable, but reject active loops before
    # allocating an unsendable native document or acquiring a detached session.
    # Late rejection leaves native objects in traceback/coroutine frames which
    # can be collected by another thread without any explicit native handoff.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("get_ydoc() cannot be used inside an active event loop; use async_get_ydoc().")
    session_started = time.perf_counter()
    inherited_write_meta = current_ystore_write_metadata()
    source_for_session = (
        str(write_source or "").strip()
        or str(inherited_write_meta.get("source") or "").strip()
        or "get_ydoc"
    )
    owner_for_session = (
        str(write_owner or "").strip()
        or str(inherited_write_meta.get("owner") or "").strip()
        or _resolve_yjs_write_owner()
    )
    channel_for_session = (
        str(write_channel or "").strip()
        or str(inherited_write_meta.get("channel") or "").strip()
        or "yjs.doc.sync"
    )
    if read_only:
        owner_for_session = ""
    if eligible_authority:
        authority = select_sidecar_authority(webspace_id)
        if authority is not None:
            with sidecar_ydoc(
                authority, read_only=read_only,
                roots=[str(name or "").strip() for name in (load_mark_roots or ()) if str(name or "").strip()],
                owner=owner_for_session, source=source_for_session, channel=channel_for_session,
                governed=governed, callback=write_update_callback,
            ) as authority_doc:
                try:
                    yield authority_doc
                finally:
                    authority_doc = None
            return
        room = _resolve_live_room(webspace_id)
        if _live_room_pipeline_ready(room) and not _can_access_live_room_directly(room):
            raise RuntimeError("sync_get_ydoc_live_room_requires_owner_handoff")
    operation_timeout_s = _sync_get_ydoc_operation_timeout_s()
    wait_started = time.perf_counter()
    sync_slot_key, sync_session_lock = _acquire_sync_get_ydoc_session(
        webspace_id,
        timeout_s=operation_timeout_s,
    )
    _record_doc_timing(timings, "session_wait", wait_started, prefix=timing_prefix)
    try:
        # Create native objects only after this worker owns the webspace
        # session.  Their complete lifetime, including final flush and stop,
        # therefore stays outside concurrent sync replay for the same store.
        ystore = get_ystore_for_webspace(webspace_id)
        ydoc = Y.YDoc()
    except BaseException:
        _release_sync_get_ydoc_session(sync_slot_key, sync_session_lock)
        raise

    async def _load() -> bytes | None:
        nonlocal ydoc
        stage_started = time.perf_counter()
        await ystore.start()
        _record_doc_timing(timings, "ystore_start", stage_started, prefix=timing_prefix)
        try:
            stage_started = time.perf_counter()
            await ystore.apply_updates(ydoc)
            _record_doc_timing(timings, "ystore_apply_updates", stage_started, prefix=timing_prefix)
        except YStoreSnapshotValidationDeferred as exc:
            ydoc = None
            detail = str(exc)
            exc.__traceback__ = None
            raise YStoreSnapshotValidationDeferred(detail) from None
        except BaseException as exc:
            _record_doc_timing(timings, "ystore_apply_updates", stage_started, prefix=timing_prefix)
            if not _is_empty_ystore(exc):
                # Y.apply_update may mutate a document before raising. Never
                # continue with that partially applied native object.
                ydoc = await _fresh_ydoc_after_corrupt_replay(ystore, webspace_id, exc)
        if read_only:
            return None
        stage_started = time.perf_counter()
        before = await ystore.current_state_vector()
        if before is not None:
            _set_doc_timing(timings, "encode_state_vector", 0.0, prefix=timing_prefix)
            return before
        try:
            before = Y.encode_state_vector(ydoc)
            _record_doc_timing(timings, "encode_state_vector", stage_started, prefix=timing_prefix)
            return before
        except Exception:
            _record_doc_timing(timings, "encode_state_vector", stage_started, prefix=timing_prefix)
            return None

    try:
        before = _run_blocking(_load(), timeout_s=operation_timeout_s)
    except BaseException:
        ydoc = None
        _release_sync_get_ydoc_session(sync_slot_key, sync_session_lock)
        raise
    tracked_load_mark_roots = [str(name or "").strip() for name in (load_mark_roots or ()) if str(name or "").strip()]
    try:
        yield ydoc
    finally:
        async def _flush() -> bytes | None:
            update: bytes | None = None
            if not read_only:
                if _state_changed(ydoc, before, timings, prefix=timing_prefix):
                    stage_started = time.perf_counter()
                    update = _encode_diff(ydoc, before)
                    _record_doc_timing(timings, "encode_diff", stage_started, prefix=timing_prefix)
                    owner = owner_for_session or _resolve_yjs_write_owner()
                    try:
                        from adaos.services.yjs.governance import govern_primary_doc_write_sync

                        if not governed and not govern_primary_doc_write_sync(
                            webspace_id=webspace_id,
                            owner=owner,
                            root_names=tracked_load_mark_roots,
                            path=",".join(tracked_load_mark_roots) or "primary_shared_doc",
                            source=source_for_session,
                            channel=channel_for_session,
                            update_bytes=len(update or b""),
                        ):
                            _set_doc_timing(timings, "ystore_write_update", 0.0, prefix=timing_prefix)
                            _set_doc_timing(timings, "room_update", 0.0, prefix=timing_prefix)
                            return None
                    except Exception:
                        _log.debug("failed to apply sync YJS primary-doc governance webspace=%s", webspace_id, exc_info=True)
                    persisted = False
                    try:
                        stage_started = time.perf_counter()
                        async with ystore_write_metadata(
                            root_names=tracked_load_mark_roots,
                            source=source_for_session,
                            owner=owner,
                            channel=channel_for_session,
                            governed=True,
                        ):
                            if update:
                                persisted = bool(await ystore.write_update(update, update_kind="diff"))
                            else:
                                persisted = bool(await ystore.write_update(b"", update_kind="diff"))
                        _record_doc_timing(timings, "ystore_write_update", stage_started, prefix=timing_prefix)
                    except SidecarYjsAuthorityError:
                        raise
                    except Exception:
                        _record_doc_timing(timings, "ystore_write_update", stage_started, prefix=timing_prefix)
                        if raise_flush_errors:
                            raise
                    stage_started = time.perf_counter()
                    _schedule_room_update(
                        webspace_id,
                        update,
                        already_persisted=persisted,
                        source=source_for_session,
                        owner=owner,
                        channel=channel_for_session,
                    )
                    _record_doc_timing(timings, "room_update", stage_started, prefix=timing_prefix)
                    if update and write_update_callback is not None:
                        write_update_callback(
                            {
                                "webspace_id": webspace_id,
                                "update_bytes": len(update),
                                "source": source_for_session,
                                "owner": owner,
                                "channel": channel_for_session,
                                "root_names": tracked_load_mark_roots,
                                "live_room": False,
                                "persisted": persisted,
                            }
                        )
                else:
                    _set_doc_timing(timings, "encode_diff", 0.0, prefix=timing_prefix)
                    _set_doc_timing(timings, "ystore_write_update", 0.0, prefix=timing_prefix)
                    _set_doc_timing(timings, "room_update", 0.0, prefix=timing_prefix)
            return update

        try:
            _run_blocking(_flush(), timeout_s=operation_timeout_s)
        except SidecarYjsAuthorityError:
            raise
        except Exception as exc:
            _log.warning("get_ydoc flush failed for webspace=%s: %s", webspace_id, exc, exc_info=True)
            if raise_flush_errors:
                raise
        finally:
            stage_started = time.perf_counter()
            try:
                stop_result = ystore.stop()
                if inspect.isawaitable(stop_result):
                    _run_blocking(stop_result, timeout_s=operation_timeout_s)
            except Exception:
                pass
            _record_doc_timing(timings, "ystore_stop", stage_started, prefix=timing_prefix)
            _record_doc_timing(timings, "total", session_started, prefix=timing_prefix)
            # ``_load`` and ``_flush`` close over this cell.  Letting the
            # completed generator/coroutine cycle retain the native wrapper
            # allows a later GC pass on an arbitrary caller thread to perform
            # its final decref.  y_py wrappers are unsendable, so release the
            # cell explicitly while this session still owns the worker.
            ydoc = None
            _release_sync_get_ydoc_session(sync_slot_key, sync_session_lock)


async def run_detached_ydoc_mutation(
    webspace_id: str,
    mutator: Callable[[Y.YDoc], T],
    *,
    load_mark_roots: list[str] | tuple[str, ...] | None = None,
    governed: bool = False,
    write_source: str | None = None,
    write_owner: str | None = None,
    write_channel: str | None = None,
    write_update_callback: Callable[[dict[str, Any]], None] | None = None,
) -> T:
    """Run a complete detached YDoc mutation without blocking the caller loop.

    ``y_py`` objects are thread-affine, so document creation, replay, mutation,
    diff encoding, and flush all execute in the same worker thread. Cancellation
    waits for a started worker to finish because Python cannot cancel native
    work already running in a thread.
    """

    selected_webspace = str(webspace_id or "").strip() or "default"
    selected_owner = str(write_owner or "").strip() or _resolve_yjs_write_owner()
    selected_source = str(write_source or "").strip() or "detached_ydoc_mutation"
    selected_channel = str(write_channel or "").strip() or "yjs.doc.detached_worker"
    started = time.perf_counter()
    with _DETACHED_MUTATION_DIAGNOSTICS_LOCK:
        diagnostics = _DETACHED_MUTATION_DIAGNOSTICS
        diagnostics["submitted_total"] = int(diagnostics.get("submitted_total") or 0) + 1
        diagnostics["active_total"] = int(diagnostics.get("active_total") or 0) + 1
        diagnostics["max_active_total"] = max(
            int(diagnostics.get("max_active_total") or 0),
            int(diagnostics["active_total"]),
        )

    def _run_native() -> T:
        with ystore_write_metadata_sync(
            root_names=load_mark_roots,
            source=selected_source,
            owner=selected_owner,
            channel=selected_channel,
            governed=governed,
        ):
            with get_ydoc(
                selected_webspace,
                load_mark_roots=load_mark_roots,
                governed=governed,
                write_source=selected_source,
                write_owner=selected_owner,
                write_channel=selected_channel,
                write_update_callback=write_update_callback,
                raise_flush_errors=True,
            ) as ydoc:
                return mutator(ydoc)

    def _run() -> T:
        try:
            result = _run_native()
        except BaseException as exc:
            # A traceback from the native frame retains its local YDoc and
            # would move that object back to the caller loop with the Future.
            # Recreate the exception only after the native frame is gone.
            try:
                sanitized = type(exc)(*exc.args)
            except Exception:
                sanitized = RuntimeError(f"{type(exc).__name__}: {exc}")
            exc.__traceback__ = None
            exc.__cause__ = None
            exc.__context__ = None
            raise sanitized from None
        native_types = tuple(
            native_type
            for native_type in (
                getattr(Y, "YDoc", None),
                getattr(Y, "YMap", None),
                getattr(Y, "YArray", None),
                getattr(Y, "YText", None),
                getattr(Y, "YTransaction", None),
                getattr(Y, "YXmlElement", None),
                getattr(Y, "YXmlText", None),
            )
            if isinstance(native_type, type)
        )

        def _contains_native(value: Any) -> bool:
            pending = [value]
            seen: set[int] = set()
            while pending:
                item = pending.pop()
                if native_types and isinstance(item, native_types):
                    return True
                if not isinstance(item, (dict, list, tuple, set, frozenset)):
                    continue
                identity = id(item)
                if identity in seen:
                    continue
                seen.add(identity)
                if isinstance(item, dict):
                    pending.extend(item.keys())
                    pending.extend(item.values())
                else:
                    pending.extend(item)
            return False

        if _contains_native(result):
            del result
            raise TypeError("detached YDoc mutator must not return or contain a y_py object")
        return result

    task = asyncio.create_task(
        asyncio.to_thread(_run),
        name=f"yjs-detached-mutation:{selected_webspace}",
    )
    error: BaseException | None = None
    cancelled = False
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled = True
        with _DETACHED_MUTATION_DIAGNOSTICS_LOCK:
            _DETACHED_MUTATION_DIAGNOSTICS["cancel_wait_total"] = int(
                _DETACHED_MUTATION_DIAGNOSTICS.get("cancel_wait_total") or 0
            ) + 1
        try:
            await asyncio.shield(task)
        except BaseException as exc:
            error = exc
        raise
    except BaseException as exc:
        error = exc
        raise
    finally:
        duration_ms = _elapsed_ms(started)
        with _DETACHED_MUTATION_DIAGNOSTICS_LOCK:
            diagnostics = _DETACHED_MUTATION_DIAGNOSTICS
            diagnostics["active_total"] = max(0, int(diagnostics.get("active_total") or 0) - 1)
            counter = "failed_total" if error is not None else "completed_total"
            diagnostics[counter] = int(diagnostics.get(counter) or 0) + 1
            diagnostics["max_duration_ms"] = max(
                float(diagnostics.get("max_duration_ms") or 0.0),
                duration_ms,
            )
            diagnostics["last_result"] = {
                "webspace_id": selected_webspace,
                "owner": selected_owner,
                "source": selected_source,
                "channel": selected_channel,
                "duration_ms": duration_ms,
                "cancelled": cancelled,
                "error": type(error).__name__ if error is not None else None,
                "finished_at": time.time(),
            }
        if duration_ms >= 1000.0:
            _log.warning(
                "detached YDoc mutation slow but isolated webspace=%s owner=%s source=%s duration_ms=%.1f cancelled=%s",
                selected_webspace,
                selected_owner,
                selected_source,
                duration_ms,
                cancelled,
            )


@asynccontextmanager
async def async_get_ydoc(
    webspace_id: str,
    *,
    read_only: bool = False,
    prefer_live_room: bool = False,
    publish_live_room: bool = True,
    timings: dict[str, float] | None = None,
    timing_prefix: str = "",
    load_mark_roots: list[str] | tuple[str, ...] | None = None,
    governed: bool = False,
    write_source: str | None = None,
    write_owner: str | None = None,
    write_channel: str | None = None,
    write_update_callback: Callable[[dict[str, Any]], None] | None = None,
) -> AsyncIterator[Y.YDoc]:
    """
    Async counterpart of :func:`get_ydoc` for use inside running event loops.
    """
    # Debug log omitted to reduce noise in dev logs.
    session_started = time.perf_counter()
    eligible_authority = sidecar_authority_eligible(webspace_id)
    room = _resolve_live_room(webspace_id) if prefer_live_room and not eligible_authority else None
    use_live_room = _can_access_live_room_directly(room)
    inherited_write_meta = current_ystore_write_metadata()
    source_for_session = (
        str(write_source or "").strip()
        or str(inherited_write_meta.get("source") or "").strip()
        or "async_get_ydoc"
    )
    owner_for_session = (
        str(write_owner or "").strip()
        or str(inherited_write_meta.get("owner") or "").strip()
        or _resolve_yjs_write_owner()
    )
    channel_for_session = (
        str(write_channel or "").strip()
        or str(inherited_write_meta.get("channel") or "").strip()
        or "yjs.doc.async"
    )
    live_source_for_session = (
        source_for_session
        if source_for_session.endswith(".live_room")
        else f"{source_for_session}.live_room"
    )
    live_channel_for_session = (
        channel_for_session
        if channel_for_session.endswith(".live_room")
        else f"{channel_for_session}.live_room"
    )
    if read_only:
        owner_for_session = ""
    if eligible_authority:
        authority = await asyncio.to_thread(select_sidecar_authority, webspace_id)
        if authority is not None:
            async with async_sidecar_ydoc(
                authority, read_only=read_only,
                roots=[str(name or "").strip() for name in (load_mark_roots or ()) if str(name or "").strip()],
                owner=owner_for_session, source=source_for_session, channel=channel_for_session,
                governed=governed, callback=write_update_callback,
            ) as authority_doc:
                try:
                    yield authority_doc
                finally:
                    authority_doc = None
            return
    ystore = get_ystore_for_webspace(webspace_id)
    if use_live_room and not read_only and not governed:
        try:
            from adaos.services.yjs.governance import govern_primary_doc_write

            if not await govern_primary_doc_write(
                webspace_id=webspace_id,
                owner=owner_for_session,
                root_names=[str(name or "").strip() for name in (load_mark_roots or ()) if str(name or "").strip()],
                path=",".join(str(name or "").strip() for name in (load_mark_roots or ()) if str(name or "").strip()) or "primary_shared_doc",
                source=live_source_for_session,
                channel=live_channel_for_session,
            ):
                use_live_room = False
        except Exception:
            _log.debug("failed to apply live-room admission YJS primary-doc governance webspace=%s", webspace_id, exc_info=True)
    ydoc = room.ydoc if use_live_room else None
    detached_session_lock: threading.Lock | None = None
    if use_live_room:
        _set_doc_timing(timings, "ystore_start", 0.0, prefix=timing_prefix)
        _set_doc_timing(timings, "ystore_apply_updates", 0.0, prefix=timing_prefix)
    else:
        detached_session_lock = await _acquire_async_get_ydoc_session(
            webspace_id,
            timeout_s=_sync_get_ydoc_operation_timeout_s(),
        )
        stage_started = time.perf_counter()
        try:
            await ystore.start()
            ydoc = Y.YDoc()
        except BaseException:
            ydoc = None
            detached_session_lock.release()
            detached_session_lock = None
            raise
        _record_doc_timing(timings, "ystore_start", stage_started, prefix=timing_prefix)
    try:
        if not use_live_room:
            try:
                stage_started = time.perf_counter()
                await ystore.apply_updates(ydoc)
                _record_doc_timing(timings, "ystore_apply_updates", stage_started, prefix=timing_prefix)
            except YStoreSnapshotValidationDeferred as exc:
                ydoc = None
                detail = str(exc)
                exc.__traceback__ = None
                raise YStoreSnapshotValidationDeferred(detail) from None
            except BaseException as exc:
                _record_doc_timing(timings, "ystore_apply_updates", stage_started, prefix=timing_prefix)
                if not _is_empty_ystore(exc):
                    # Y.apply_update may leave orphaned native items behind.
                    # Replace the doc before projection/writeback.
                    ydoc = await _fresh_ydoc_after_corrupt_replay(ystore, webspace_id, exc)
        before = None
        persist_before = None
        tracked_load_mark_roots = [str(name or "").strip() for name in (load_mark_roots or ()) if str(name or "").strip()]
        if not read_only:
            stage_started = time.perf_counter()
            if use_live_room:
                try:
                    before = Y.encode_state_vector(ydoc)
                    _record_doc_timing(timings, "encode_state_vector", stage_started, prefix=timing_prefix)
                except Exception:
                    _record_doc_timing(timings, "encode_state_vector", stage_started, prefix=timing_prefix)
                    before = None
                stage_started = time.perf_counter()
                try:
                    persist_before = await ystore.current_state_vector()
                    _record_doc_timing(timings, "ystore_state_vector", stage_started, prefix=timing_prefix)
                except Exception:
                    _record_doc_timing(timings, "ystore_state_vector", stage_started, prefix=timing_prefix)
                    persist_before = None
            else:
                before = await ystore.current_state_vector()
                if before is not None:
                    _set_doc_timing(timings, "encode_state_vector", 0.0, prefix=timing_prefix)
                else:
                    try:
                        before = Y.encode_state_vector(ydoc)
                        _record_doc_timing(timings, "encode_state_vector", stage_started, prefix=timing_prefix)
                    except Exception:
                        _record_doc_timing(timings, "encode_state_vector", stage_started, prefix=timing_prefix)
                        before = None
        yield ydoc
        if not read_only:
            if _state_changed(ydoc, before, timings, prefix=timing_prefix):
                if use_live_room:
                    # Active YRoom instances already fan backend mutations into
                    # websocket broadcast. Persist the same diff explicitly so
                    # disk snapshots and restart recovery do not depend on the
                    # room observer seeing backend-owned in-process changes.
                    stage_started = time.perf_counter()
                    update = _encode_diff(ydoc, persist_before)
                    _record_doc_timing(timings, "encode_diff", stage_started, prefix=timing_prefix)
                    persisted = False
                    broadcast_scheduled = False
                    if update:
                        try:
                            stage_started = time.perf_counter()
                            async with ystore_write_metadata(
                                root_names=tracked_load_mark_roots,
                                source=live_source_for_session,
                                owner=owner_for_session or _resolve_yjs_write_owner(),
                                channel=live_channel_for_session,
                                governed=True,
                            ):
                                try:
                                    persisted = bool(await ystore.write_update(update, update_kind="diff", notify=False))
                                except TypeError:
                                    persisted = bool(await ystore.write_update(update, update_kind="diff"))
                            _record_doc_timing(timings, "ystore_write_update", stage_started, prefix=timing_prefix)
                        except Exception as exc:
                            _record_doc_timing(timings, "ystore_write_update", stage_started, prefix=timing_prefix)
                            _log.warning("async_get_ydoc live-room write_update failed for webspace=%s: %s", webspace_id, exc, exc_info=True)
                        mark_backend_room_update(
                            webspace_id,
                            update,
                            source=live_source_for_session,
                            owner=owner_for_session or _resolve_yjs_write_owner(),
                            channel=live_channel_for_session,
                            root_names=tracked_load_mark_roots,
                            already_persisted=persisted,
                            governed=True,
                        )
                        stage_started = time.perf_counter()
                        _schedule_live_room_client_broadcast(room, update)
                        _record_doc_timing(timings, "room_update", stage_started, prefix=timing_prefix)
                        broadcast_scheduled = True
                        if write_update_callback is not None:
                            try:
                                write_update_callback(
                                    {
                                        "webspace_id": webspace_id,
                                        "update_bytes": len(update or b""),
                                        "source": live_source_for_session,
                                        "owner": owner_for_session or _resolve_yjs_write_owner(),
                                        "channel": live_channel_for_session,
                                        "root_names": tracked_load_mark_roots,
                                        "live_room": True,
                                        "persisted": persisted,
                                    }
                                )
                            except Exception:
                                _log.debug("async_get_ydoc write update callback failed", exc_info=True)
                    else:
                        _set_doc_timing(timings, "ystore_write_update", 0.0, prefix=timing_prefix)
                    if not broadcast_scheduled:
                        _set_doc_timing(timings, "room_update", 0.0, prefix=timing_prefix)
                else:
                    stage_started = time.perf_counter()
                    update = _encode_diff(ydoc, before)
                    _record_doc_timing(timings, "encode_diff", stage_started, prefix=timing_prefix)
                    owner = _resolve_yjs_write_owner()
                    try:
                        from adaos.services.yjs.governance import govern_primary_doc_write

                        if not governed and not await govern_primary_doc_write(
                            webspace_id=webspace_id,
                            owner=owner,
                            root_names=tracked_load_mark_roots,
                            path=",".join(tracked_load_mark_roots) or "primary_shared_doc",
                            source=source_for_session,
                            channel=channel_for_session,
                            update_bytes=len(update or b""),
                        ):
                            _set_doc_timing(timings, "ystore_write_update", 0.0, prefix=timing_prefix)
                            _set_doc_timing(timings, "room_update", 0.0, prefix=timing_prefix)
                            return
                    except Exception:
                        _log.debug("failed to apply async YJS primary-doc governance webspace=%s", webspace_id, exc_info=True)
                    persisted = False
                    try:
                        stage_started = time.perf_counter()
                        async with ystore_write_metadata(
                            root_names=tracked_load_mark_roots,
                            source=source_for_session,
                            owner=owner,
                            channel=channel_for_session,
                            governed=True,
                        ):
                            if update:
                                await ystore.write_update(update, update_kind="diff")
                            else:
                                await ystore.write_update(b"", update_kind="diff")
                        persisted = True
                        _record_doc_timing(timings, "ystore_write_update", stage_started, prefix=timing_prefix)
                    except SidecarYjsAuthorityError:
                        raise
                    except Exception as exc:
                        _record_doc_timing(timings, "ystore_write_update", stage_started, prefix=timing_prefix)
                        _log.warning("async_get_ydoc write_update failed for webspace=%s: %s", webspace_id, exc, exc_info=True)
                    if update and write_update_callback is not None:
                        try:
                            write_update_callback(
                                {
                                    "webspace_id": webspace_id,
                                    "update_bytes": len(update or b""),
                                    "source": source_for_session,
                                    "owner": owner,
                                    "channel": channel_for_session,
                                    "root_names": tracked_load_mark_roots,
                                    "live_room": False,
                                    "persisted": persisted,
                                }
                            )
                        except Exception:
                            _log.debug("async_get_ydoc write update callback failed", exc_info=True)
                    if publish_live_room:
                        stage_started = time.perf_counter()
                        _schedule_room_update(
                            webspace_id,
                            update,
                            already_persisted=persisted,
                            source=source_for_session,
                            owner=owner,
                            channel=channel_for_session,
                        )
                        _record_doc_timing(timings, "room_update", stage_started, prefix=timing_prefix)
                    else:
                        _set_doc_timing(timings, "room_update", 0.0, prefix=timing_prefix)
            else:
                _set_doc_timing(timings, "encode_diff", 0.0, prefix=timing_prefix)
                _set_doc_timing(timings, "ystore_write_update", 0.0, prefix=timing_prefix)
                _set_doc_timing(timings, "room_update", 0.0, prefix=timing_prefix)
    finally:
        try:
            if use_live_room:
                _set_doc_timing(timings, "ystore_stop", 0.0, prefix=timing_prefix)
            else:
                stage_started = time.perf_counter()
                try:
                    ystore.stop()
                except Exception:
                    pass
                _record_doc_timing(timings, "ystore_stop", stage_started, prefix=timing_prefix)
            _record_doc_timing(timings, "total", session_started, prefix=timing_prefix)
        finally:
            try:
                # Keep the last native decref on the event-loop/thread that
                # created (or directly owns) this document instead of leaving
                # it to cyclic GC on a downstream executor.
                ydoc = None
            finally:
                if detached_session_lock is not None:
                    detached_session_lock.release()


@asynccontextmanager
async def async_read_ydoc(
    webspace_id: str,
    *,
    prefer_live_room: bool = True,
    timings: dict[str, float] | None = None,
    timing_prefix: str = "",
) -> AsyncIterator[Y.YDoc]:
    async with async_get_ydoc(
        webspace_id,
        read_only=True,
        prefer_live_room=prefer_live_room,
        timings=timings,
        timing_prefix=timing_prefix,
    ) as ydoc:
        yield ydoc


def _execute_live_room_mutation(
    room: Any,
    webspace_id: str,
    mutator: Callable[[Y.YDoc, Any], Any],
    *,
    root_names: list[str] | None,
    source: str,
    owner: str | None,
    channel: str,
    governed: bool,
    update_callback: Callable[[dict[str, Any]], None] | None,
    submitted_at: float,
    handoff: str,
    expected_room_generation: int | str | None,
) -> dict[str, Any]:
    execution_started = time.perf_counter()
    owner_token = owner or _resolve_yjs_write_owner()
    result: dict[str, Any] = {
        "accepted": True,
        "applied": False,
        "changed": False,
        "reason": "error",
        "webspace_id": webspace_id,
        "source": source,
        "owner": owner_token,
        "channel": channel,
        "root_names": list(root_names or []),
        "handoff": handoff,
        "room_generation": _live_room_generation(room),
        "expected_room_generation": expected_room_generation,
        "queue_ms": round(max(0.0, execution_started - submitted_at) * 1000.0, 3),
        "apply_ms": 0.0,
        "total_ms": 0.0,
        "update_bytes": 0,
        "encode_mode": "transaction_diff",
        "mutator_result": None,
        "error": None,
        "direct_client_broadcast_clients": 0,
        "direct_client_broadcast_scheduled": 0,
        "direct_client_broadcast_bytes": 0,
        "direct_client_broadcast_reason": None,
        "direct_client_broadcast_error": None,
    }
    current_room = _resolve_live_room(webspace_id)
    if (
        current_room is not room
        or not _live_room_pipeline_ready(room)
        or (
            expected_room_generation is not None
            and result["room_generation"] != expected_room_generation
        )
    ):
        result["accepted"] = False
        result["reason"] = "room_generation_changed"
        result["total_ms"] = _elapsed_ms(submitted_at)
        return result
    try:
        from adaos.services.yjs.governance import govern_primary_doc_write_sync

        if not governed and not govern_primary_doc_write_sync(
            webspace_id=webspace_id,
            owner=owner_token,
            root_names=list(root_names or []),
            path=(
                ",".join(
                    str(item or "").strip()
                    for item in list(root_names or [])
                    if str(item or "").strip()
                )
                or "primary_shared_doc"
            ),
            source=source,
            channel=channel,
        ):
            result["reason"] = "governance_rejected"
            result["total_ms"] = _elapsed_ms(submitted_at)
            return result
    except Exception:
        _log.debug(
            "failed to apply live-room YJS primary-doc governance webspace=%s",
            webspace_id,
            exc_info=True,
        )

    apply_started = time.perf_counter()
    before: bytes | None = None
    update: bytes | None = None
    try:
        with ystore_write_metadata_sync(
            root_names=list(root_names or []),
            source=source,
            owner=owner_token,
            channel=channel,
            governed=True,
        ):
            with room.ydoc.begin_transaction() as txn:
                diff_v1 = getattr(txn, "diff_v1", None)
                state_vector_v1 = getattr(txn, "state_vector_v1", None)
                if callable(diff_v1) and callable(state_vector_v1):
                    before = bytes(state_vector_v1() or b"")
                else:
                    result["encode_mode"] = "state_vector_fallback"
                    before = Y.encode_state_vector(room.ydoc)
                result["mutator_result"] = mutator(room.ydoc, txn)
                if result["encode_mode"] == "transaction_diff":
                    update = bytes(diff_v1(before) or b"")
        if result["encode_mode"] == "state_vector_fallback":
            update = _encode_diff(room.ydoc, before)
        if bytes(update or b"") == _EMPTY_Y_UPDATE:
            update = None
        result["update_bytes"] = len(update or b"")
        result["changed"] = bool(update)
        result["applied"] = True
        result["reason"] = "applied" if update else "unchanged"
        if update:
            if update_callback is not None:
                try:
                    update_callback(
                        {
                            "webspace_id": webspace_id,
                            "update_bytes": len(update),
                            "source": source,
                            "owner": owner_token,
                            "channel": channel,
                            "root_names": list(root_names or []),
                            "live_room": True,
                        }
                    )
                except Exception:
                    _log.debug("live-room command update callback failed", exc_info=True)
            mark_backend_room_update(
                webspace_id,
                update,
                source=source,
                owner=owner_token,
                channel=channel,
                root_names=list(root_names or []),
                already_persisted=False,
                governed=True,
            )
            result.update(_schedule_live_room_client_broadcast(room, update))
            _invalidate_live_map_value_cache_for_roots(webspace_id, root_names)
    except Exception as exc:
        result["reason"] = "error"
        result["error"] = f"{type(exc).__name__}: {exc}"
        _log.warning(
            "live-room YJS command failed webspace=%s source=%s: %s",
            webspace_id,
            source,
            exc,
            exc_info=True,
        )
    result["apply_ms"] = _elapsed_ms(apply_started)
    result["total_ms"] = _elapsed_ms(submitted_at)
    return result


async def submit_live_room_mutation(
    webspace_id: str,
    mutator: Callable[[Y.YDoc, Any], Any],
    *,
    root_names: list[str] | None = None,
    source: str = "yjs.doc.submit_live_room_mutation",
    owner: str | None = None,
    channel: str = "core.yjs.live_room.command",
    governed: bool = False,
    update_callback: Callable[[dict[str, Any]], None] | None = None,
    expected_room_generation: int | str | None = None,
) -> dict[str, Any]:
    """Submit a mutation to the active room owner and await its completion."""
    submitted_at = time.perf_counter()
    if sidecar_authority_eligible(webspace_id):
        authority = await asyncio.to_thread(select_sidecar_authority, webspace_id)
        if authority is not None:
            generation = f"sidecar:{authority.generation}"
            if expected_room_generation is not None and expected_room_generation != generation:
                raise SidecarYjsAuthorityError("sidecar_authority_room_generation_changed")
            receipt: dict[str, Any] = {}

            def _capture_receipt(value: dict[str, Any]) -> None:
                receipt.update(value)
                if update_callback is not None:
                    update_callback(value)

            async with async_sidecar_ydoc(
                authority, read_only=False, roots=list(root_names or []),
                owner=owner or _resolve_yjs_write_owner(), source=source, channel=channel,
                governed=governed, callback=_capture_receipt,
            ) as authority_doc:
                try:
                    with authority_doc.begin_transaction() as txn:
                        mutator_result = mutator(authority_doc, txn)
                finally:
                    txn = None
                    authority_doc = None
            result = {
                "accepted": True, "applied": True, "changed": bool(receipt),
                "reason": "applied" if receipt else "unchanged",
                "webspace_id": webspace_id, "source": source, "owner": owner, "channel": channel,
                "root_names": list(root_names or []), "handoff": "sidecar_authority",
                "room_generation": generation, "expected_room_generation": expected_room_generation,
                "queue_ms": 0.0, "apply_ms": _elapsed_ms(submitted_at), "total_ms": _elapsed_ms(submitted_at),
                "update_bytes": int(receipt.get("update_bytes") or 0), "encode_mode": "fenced_diff",
                "mutator_result": mutator_result, "error": None,
                "direct_client_broadcast_clients": 0, "direct_client_broadcast_scheduled": 0,
                "direct_client_broadcast_bytes": 0, "direct_client_broadcast_reason": "sidecar_authority",
                "direct_client_broadcast_error": None,
            }
            _record_live_room_command(result)
            return result
        # The configured Python canary does not use the unfenced live-room
        # mutation fast path. Existing callers can use detached access.
        room = None
    else:
        room = _resolve_live_room(webspace_id)
    if not _live_room_pipeline_ready(room):
        result = {
            "accepted": False,
            "applied": False,
            "changed": False,
            "reason": "room_not_ready",
            "webspace_id": webspace_id,
            "source": source,
            "owner": owner,
            "channel": channel,
            "root_names": list(root_names or []),
            "handoff": "none",
            "room_generation": None,
            "expected_room_generation": expected_room_generation,
            "queue_ms": 0.0,
            "apply_ms": 0.0,
            "total_ms": _elapsed_ms(submitted_at),
            "update_bytes": 0,
            "encode_mode": "none",
            "mutator_result": None,
            "error": None,
            "direct_client_broadcast_clients": 0,
            "direct_client_broadcast_scheduled": 0,
            "direct_client_broadcast_bytes": 0,
            "direct_client_broadcast_reason": None,
            "direct_client_broadcast_error": None,
        }
        _record_live_room_command(result)
        return result

    owner_thread = getattr(room, "_thread_id", None)
    owner_loop = getattr(room, "_loop", None)
    current_thread = threading.get_ident()
    current_loop = asyncio.get_running_loop()
    direct = owner_thread in {None, current_thread} and owner_loop in {None, current_loop}

    def _execute(handoff: str) -> dict[str, Any]:
        return _execute_live_room_mutation(
            room,
            webspace_id,
            mutator,
            root_names=root_names,
            source=source,
            owner=owner,
            channel=channel,
            governed=governed,
            update_callback=update_callback,
            submitted_at=submitted_at,
            handoff=handoff,
            expected_room_generation=expected_room_generation,
        )

    if direct:
        result = _execute("direct")
    elif owner_loop is not None and owner_loop.is_running():
        async def _execute_on_owner() -> dict[str, Any]:
            return _execute("owner_loop")

        future = asyncio.run_coroutine_threadsafe(_execute_on_owner(), owner_loop)
        result = await asyncio.wrap_future(future)
    else:
        result = {
            "accepted": False,
            "applied": False,
            "changed": False,
            "reason": "owner_loop_not_running",
            "webspace_id": webspace_id,
            "source": source,
            "owner": owner,
            "channel": channel,
            "root_names": list(root_names or []),
            "handoff": "none",
            "room_generation": None,
            "expected_room_generation": expected_room_generation,
            "queue_ms": 0.0,
            "apply_ms": 0.0,
            "total_ms": _elapsed_ms(submitted_at),
            "update_bytes": 0,
            "encode_mode": "none",
            "mutator_result": None,
            "error": "owner_loop_not_running",
            "direct_client_broadcast_clients": 0,
            "direct_client_broadcast_scheduled": 0,
            "direct_client_broadcast_bytes": 0,
            "direct_client_broadcast_reason": None,
            "direct_client_broadcast_error": None,
        }
    _record_live_room_command(result)
    return result


def mutate_live_room(
    webspace_id: str,
    mutator: Callable[[Y.YDoc, Any], Any],
    *,
    root_names: list[str] | None = None,
    source: str = "yjs.doc.mutate_live_room",
    owner: str | None = None,
    channel: str = "core.yjs.live_room.sync",
    governed: bool = False,
    update_callback: Callable[[dict[str, Any]], None] | None = None,
) -> bool:
    """
    Attempt to mutate the active YDoc directly so connected clients receive the change.
    Returns False if the webspace is not currently hosted in-process.
    """
    if sidecar_authority_eligible(webspace_id):
        return False
    room = _resolve_live_room(webspace_id)
    if not _live_room_pipeline_ready(room):
        return False

    def _apply() -> None:
        _execute_live_room_mutation(
            room,
            webspace_id,
            mutator,
            root_names=root_names,
            source=source,
            owner=owner,
            channel=channel,
            governed=governed,
            update_callback=update_callback,
            submitted_at=time.perf_counter(),
            handoff="legacy_schedule",
            expected_room_generation=None,
        )

    return _run_on_room_thread(room, _apply)


def apply_update_to_live_room(
    webspace_id: str,
    update: bytes,
    *,
    root_names: list[str] | None = None,
    source: str = "yjs.doc.apply_update_to_live_room",
    owner: str | None = None,
    channel: str = "core.yjs.live_room.update",
) -> bool:
    """
    Apply a raw Yjs update to the active in-process room (if any).
    Returns False if the webspace is not currently hosted in-process.
    """
    if not update or sidecar_authority_eligible(webspace_id):
        return False
    room = _resolve_live_room(webspace_id)
    if not _live_room_pipeline_ready(room):
        return False

    def _apply() -> None:
        try:
            owner_token = owner or _resolve_yjs_write_owner()
            with ystore_write_metadata_sync(
                root_names=list(root_names or []),
                source=source,
                owner=owner_token,
                channel=channel,
            ):
                Y.apply_update(room.ydoc, update)
            mark_backend_room_update(
                webspace_id,
                update,
                source=source,
                owner=owner_token,
                channel=channel,
                root_names=list(root_names or []),
                already_persisted=False,
                governed=False,
            )
            _schedule_live_room_client_broadcast(room, update)
            _invalidate_live_map_value_cache_for_roots(webspace_id, root_names)
        except Exception:
            pass

    return _run_on_room_thread(room, _apply)


__all__ = [
    "get_ydoc",
    "async_get_ydoc",
    "async_read_ydoc",
    "detached_mutation_diagnostics_snapshot",
    "try_read_live_map_value",
    "read_live_maps_snapshot_sync",
    "invalidate_live_map_value_cache",
    "live_room_generation",
    "live_room_command_diagnostics_snapshot",
    "mutate_live_room",
    "reset_detached_mutation_diagnostics",
    "reset_live_room_command_diagnostics",
    "run_detached_ydoc_mutation",
    "submit_live_room_mutation",
    "apply_update_to_live_room",
]
