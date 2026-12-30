from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from math import ceil
from typing import Any
from weakref import WeakValueDictionary


_LOCK = threading.Lock()
_EXECUTOR: ThreadPoolExecutor | None = None
_INTERACTIVE_EXECUTOR: ThreadPoolExecutor | None = None
_INTERACTIVE_OBSERVATION_SLOTS: WeakValueDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = WeakValueDictionary()
_CONTROL_EXECUTORS: dict[str, ThreadPoolExecutor] = {}
_CONTROL_LANES = ("system_control", "browser_control", "attachment_control", "revocation_control")
_CONTROL_RETRY_WINDOW_S = 30.0
_CONTROL_RETRY_DEFAULT_MS = 3000
_CONTROL_RETRY_MAX_MS = 30000
_CONTROL_NATIVE_TIMINGS = {lane: deque(maxlen=32) for lane in _CONTROL_LANES}
_CONTROL_DELIVERY_DELAYS = {lane: deque(maxlen=32) for lane in _CONTROL_LANES}
_LOG = logging.getLogger("adaos.runtime.executor")
_STATE: dict[str, Any] = {
    "schema": "adaos.runtime.default_executor.v1",
    "state": "not_installed",
    "configured_workers": 0,
    "live_threads": 0,
    "install_total": 0,
    "installed_at": 0.0,
    "install_duration_ms": None,
    "last_error": None,
    "interactive_configured_workers": 0,
    "interactive_live_threads": 0,
    "interactive_submitted_total": 0,
    "interactive_completed_total": 0,
    "interactive_failed_total": 0,
    "interactive_inflight": 0,
    "interactive_last_queue_wait_ms": None,
    "interactive_max_queue_wait_ms": 0.0,
    "interactive_last_execution_ms": None,
    "interactive_max_execution_ms": 0.0,
}
_CONTROL_METRICS: dict[str, Any] = {
    "configured_workers": 0,
    "live_threads": 0,
    "pending_limit": 0,
    "pending": 0,
    "inflight": 0,
    "submitted_total": 0,
    "completed_total": 0,
    "failed_total": 0,
    "cancelled_total": 0,
    "rejected_total": 0,
    "last_queue_wait_ms": None,
    "max_queue_wait_ms": 0.0,
    "last_execution_ms": None,
    "max_execution_ms": 0.0,
    "last_delivery_delay_ms": None,
    "max_delivery_delay_ms": 0.0,
}
for _lane in _CONTROL_LANES:
    _STATE.update({f"{_lane}_{name}": value for name, value in _CONTROL_METRICS.items()})



class BrowserControlBusy(RuntimeError):
    """Short browser control admission is temporarily saturated, not denied."""


# Minimum retry interval, also used before the control lane has measurements.
BROWSER_CONTROL_BUSY_CLOSE_REASON = f"browser_control_busy;retry_after_ms={_CONTROL_RETRY_DEFAULT_MS}"


def browser_control_busy_close_reason(lane: str = "browser_control") -> str:
    """Estimate when the lane can accept a retry from recent native and owner-loop timings."""
    cutoff = time.perf_counter() - _CONTROL_RETRY_WINDOW_S
    with _LOCK:
        workers = max(1, _STATE[f"{lane}_configured_workers"])
        pending = _STATE[f"{lane}_pending"]
        waves = ceil(pending / workers)
        native_ms = max(
            (max(queued + execution, waves * execution)
             for at, queued, execution in _CONTROL_NATIVE_TIMINGS[lane] if at >= cutoff),
            default=0.0,
        )
        delivery_ms = max((delay for at, delay in _CONTROL_DELIVERY_DELAYS[lane] if at >= cutoff), default=0.0)
    retry_ms = min(_CONTROL_RETRY_MAX_MS, max(_CONTROL_RETRY_DEFAULT_MS, ceil(native_ms + delivery_ms)))
    if retry_ms == _CONTROL_RETRY_DEFAULT_MS:
        return BROWSER_CONTROL_BUSY_CLOSE_REASON
    return f"browser_control_busy;retry_after_ms={retry_ms}"


def runtime_default_executor_workers() -> int:
    try:
        value = int(
            str(os.getenv("ADAOS_RUNTIME_DEFAULT_EXECUTOR_WORKERS") or "8").strip()
        )
    except Exception:
        value = 8
    return min(32, max(2, value))


def runtime_interactive_executor_workers() -> int:
    try:
        value = int(
            str(os.getenv("ADAOS_RUNTIME_INTERACTIVE_EXECUTOR_WORKERS") or "4").strip()
        )
    except Exception:
        value = 4
    return min(8, max(2, value))


def _control_workers(lane: str) -> int:
    minimum, maximum = (1, 2) if lane in {"system_control", "revocation_control"} else (2, 4)
    try:
        value = int(str(os.getenv(f"ADAOS_RUNTIME_{lane.upper()}_WORKERS") or str(minimum)).strip())
    except (TypeError, ValueError):
        value = minimum
    return min(maximum, max(minimum, value))


def _control_pending_limit(lane: str, workers: int) -> int:
    try:
        value = int(str(os.getenv(f"ADAOS_RUNTIME_{lane.upper()}_PENDING_LIMIT") or str(workers * 8)).strip())
    except (TypeError, ValueError):
        value = workers * 8
    return min(64, max(workers, value))


def runtime_default_executor_snapshot() -> dict[str, Any]:
    with _LOCK:
        snapshot = dict(_STATE)
        executor = _EXECUTOR
        interactive = _INTERACTIVE_EXECUTOR
        snapshot["live_threads"] = (
            len(getattr(executor, "_threads", ())) if executor is not None else 0
        )
        snapshot["interactive_live_threads"] = (
            len(getattr(interactive, "_threads", ())) if interactive is not None else 0
        )
        for lane in _CONTROL_LANES:
            control = _CONTROL_EXECUTORS.get(lane)
            snapshot[f"{lane}_live_threads"] = len(getattr(control, "_threads", ())) if control is not None else 0
        installed_at = float(snapshot.get("installed_at") or 0.0)
    snapshot["installed_ago_s"] = (
        round(max(0.0, time.time() - installed_at), 3) if installed_at else None
    )
    return snapshot


def runtime_control_work_pending() -> bool:
    """Cheap scheduling signal; no diagnostic rendering or executor traversal."""
    with _LOCK:
        return bool(_STATE.get("interactive_inflight")) or any(
            bool(_STATE.get(f"{lane}_pending")) for lane in _CONTROL_LANES
        )


def runtime_attachment_pending_limit() -> int:
    with _LOCK:
        configured = int(_STATE.get("attachment_control_pending_limit") or 0)
    return configured or _control_pending_limit("attachment_control", _control_workers("attachment_control"))


async def install_runtime_default_executor() -> dict[str, Any]:
    """Install a fully started executor before runtime readiness is advertised."""

    global _EXECUTOR
    loop = asyncio.get_running_loop()
    workers = runtime_default_executor_workers()
    with _LOCK:
        existing = _EXECUTOR
        reusable = existing is not None and not bool(
            getattr(existing, "_shutdown", False)
        )
        if reusable:
            executor = existing
        else:
            executor = ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="adaos-runtime-io"
            )
            _EXECUTOR = executor
            _STATE.update(
                {
                    "state": "installing",
                    "configured_workers": workers,
                    "install_total": int(_STATE.get("install_total") or 0) + 1,
                    "last_error": None,
                }
            )
    if reusable:
        loop.set_default_executor(executor)
        await install_runtime_interactive_executor()
        await install_runtime_browser_control_executor()
        return runtime_default_executor_snapshot()

    started = time.monotonic()
    release = threading.Event()

    def _hold_worker() -> None:
        release.wait(timeout=30.0)

    futures: list[asyncio.Future[Any]] = []
    try:
        for _ in range(workers):
            futures.append(loop.run_in_executor(executor, _hold_worker))
        loop.set_default_executor(executor)
    except Exception as exc:
        release.set()
        executor.shutdown(wait=False, cancel_futures=True)
        with _LOCK:
            _STATE.update(
                {
                    "state": "error",
                    "install_duration_ms": round(
                        (time.monotonic() - started) * 1000.0, 3
                    ),
                    "last_error": f"{type(exc).__name__}: {exc}",
                }
            )
        raise
    finally:
        release.set()

    await asyncio.gather(*futures)
    duration_ms = round((time.monotonic() - started) * 1000.0, 3)
    with _LOCK:
        _STATE.update(
            {
                "state": "ready",
                "installed_at": time.time(),
                "install_duration_ms": duration_ms,
                "last_error": None,
            }
        )
    await install_runtime_interactive_executor()
    await install_runtime_browser_control_executor()
    return runtime_default_executor_snapshot()


async def install_runtime_interactive_executor() -> dict[str, Any]:
    """Prestart the small UI/control lane independently of background I/O."""

    global _INTERACTIVE_EXECUTOR
    loop = asyncio.get_running_loop()
    workers = runtime_interactive_executor_workers()
    with _LOCK:
        existing = _INTERACTIVE_EXECUTOR
        if existing is not None and not bool(getattr(existing, "_shutdown", False)):
            executor = existing
            reusable = True
        else:
            executor = ThreadPoolExecutor(
                max_workers=workers,
                thread_name_prefix="adaos-interactive-io",
            )
            _INTERACTIVE_EXECUTOR = executor
            _STATE["interactive_configured_workers"] = workers
            reusable = False
    if reusable:
        return runtime_default_executor_snapshot()

    release = threading.Event()

    def _hold_worker() -> None:
        release.wait(timeout=30.0)

    futures = [loop.run_in_executor(executor, _hold_worker) for _ in range(workers)]
    release.set()
    await asyncio.gather(*futures)
    return runtime_default_executor_snapshot()


async def run_runtime_interactive(func, /, *args, **kwargs):
    """Run latency-sensitive local control work outside the background I/O queue.

    ``asyncio.to_thread`` propagates context variables; preserve that contract
    explicitly because Root MCP handlers depend on the active AgentContext.
    """
    return await _run_runtime_interactive(func, args, kwargs, observation=False)


async def run_runtime_interactive_observation(func, /, *args, **kwargs):
    """Leave one worker available for foreground navigation."""
    return await _run_runtime_interactive(func, args, kwargs, observation=True)


async def _run_runtime_interactive(func, args, kwargs, *, observation: bool):
    if _INTERACTIVE_EXECUTOR is None or bool(
        getattr(_INTERACTIVE_EXECUTOR, "_shutdown", False)
    ):
        await install_runtime_interactive_executor()
    with _LOCK:
        executor = _INTERACTIVE_EXECUTOR
        workers = _STATE["interactive_configured_workers"]
    if executor is None:  # pragma: no cover - guarded by installer
        raise RuntimeError("interactive runtime executor is unavailable")
    loop = asyncio.get_running_loop()
    slots = None
    if observation:
        # Runtime HTTP observations run on the serving loop. Active native
        # calls and their waiters retain the loop's admission slots.
        with _LOCK:
            slots = _INTERACTIVE_OBSERVATION_SLOTS.get(loop)
            if slots is None:
                slots = asyncio.Semaphore(workers - 1)
                _INTERACTIVE_OBSERVATION_SLOTS[loop] = slots
        await slots.acquire()
    context = contextvars.copy_context()
    call = partial(func, *args, **kwargs)
    queued_at = time.perf_counter()
    with _LOCK:
        _STATE["interactive_submitted_total"] = int(
            _STATE.get("interactive_submitted_total") or 0
        ) + 1

    def _invoke():
        started_at = time.perf_counter()
        queue_wait_ms = round((started_at - queued_at) * 1000.0, 3)
        with _LOCK:
            _STATE["interactive_inflight"] = int(
                _STATE.get("interactive_inflight") or 0
            ) + 1
            _STATE["interactive_last_queue_wait_ms"] = queue_wait_ms
            _STATE["interactive_max_queue_wait_ms"] = max(
                float(_STATE.get("interactive_max_queue_wait_ms") or 0.0),
                queue_wait_ms,
            )
        failed = False
        try:
            return context.run(call)
        except BaseException:
            failed = True
            raise
        finally:
            execution_ms = round((time.perf_counter() - started_at) * 1000.0, 3)
            with _LOCK:
                _STATE["interactive_inflight"] = max(
                    0,
                    int(_STATE.get("interactive_inflight") or 0) - 1,
                )
                _STATE["interactive_completed_total"] = int(
                    _STATE.get("interactive_completed_total") or 0
                ) + 1
                if failed:
                    _STATE["interactive_failed_total"] = int(
                        _STATE.get("interactive_failed_total") or 0
                    ) + 1
                _STATE["interactive_last_execution_ms"] = execution_ms
                _STATE["interactive_max_execution_ms"] = max(
                    float(_STATE.get("interactive_max_execution_ms") or 0.0),
                    execution_ms,
                )
            if queue_wait_ms >= 250.0 or execution_ms >= 1_000.0:
                _LOG.warning(
                    "interactive runtime call slow function=%s queue_wait_ms=%.3f execution_ms=%.3f failed=%s",
                    getattr(func, "__qualname__", getattr(func, "__name__", type(func).__name__)),
                    queue_wait_ms,
                    execution_ms,
                    failed,
                )

    if slots is None:
        return await loop.run_in_executor(executor, _invoke)
    try:
        future = executor.submit(_invoke)
    except BaseException:
        slots.release()
        raise

    def release_observation_slot(_finished):
        try:
            loop.call_soon_threadsafe(slots.release)
        except RuntimeError:
            # Shutdown can close the serving loop before native work exits.
            pass

    future.add_done_callback(release_observation_slot)
    return await asyncio.wrap_future(future)


async def _install_control_executor(lane: str) -> None:
    loop = asyncio.get_running_loop()
    workers = _control_workers(lane)
    with _LOCK:
        existing = _CONTROL_EXECUTORS.get(lane)
        if existing is not None and not bool(getattr(existing, "_shutdown", False)):
            return
        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="adaos-" + lane.replace("_", "-"))
        _CONTROL_EXECUTORS[lane] = executor
        _STATE[f"{lane}_configured_workers"] = workers
        _STATE[f"{lane}_pending_limit"] = _control_pending_limit(lane, workers)
    release = threading.Event()
    try:
        futures = [loop.run_in_executor(executor, release.wait, 30.0) for _ in range(workers)]
    finally:
        release.set()
    await asyncio.gather(*futures)


async def install_runtime_browser_control_executor() -> dict[str, Any]:
    """Prestart separate first-attachment, admitted-control and revocation reserves."""
    for lane in _CONTROL_LANES:
        await _install_control_executor(lane)
    return runtime_default_executor_snapshot()


async def _run_control(lane: str, func, /, *args, **kwargs):
    """Bound native work until completion, independent of caller cancellation."""
    await _install_control_executor(lane)
    context = contextvars.copy_context()
    call = partial(func, *args, **kwargs)
    queued_at = time.perf_counter()
    native_finished_at: float | None = None

    def key(metric: str) -> str:
        return f"{lane}_{metric}"
    with _LOCK:
        executor = _CONTROL_EXECUTORS.get(lane)
        if executor is None:
            raise RuntimeError("control executor is unavailable")
        pending = int(_STATE[key("pending")])
        if pending >= int(_STATE[key("pending_limit")]):
            _STATE[key("rejected_total")] += 1
            raise BrowserControlBusy(lane + "_busy")
        _STATE[key("pending")] = pending + 1
        _STATE[key("submitted_total")] += 1

    def invoke():
        nonlocal native_finished_at
        started_at = time.perf_counter()
        queue_ms = round((started_at - queued_at) * 1000.0, 3)
        with _LOCK:
            _STATE[key("inflight")] += 1
            _STATE[key("last_queue_wait_ms")] = queue_ms
            _STATE[key("max_queue_wait_ms")] = max(_STATE[key("max_queue_wait_ms")], queue_ms)
        failed = False
        try:
            return context.run(call)
        except BaseException:
            failed = True
            raise
        finally:
            work_finished_at = time.perf_counter()
            execution_ms = round((work_finished_at - started_at) * 1000.0, 3)
            with _LOCK:
                _STATE[key("inflight")] -= 1
                _STATE[key("completed_total")] += 1
                if failed:
                    _STATE[key("failed_total")] += 1
                _STATE[key("last_execution_ms")] = execution_ms
                _STATE[key("max_execution_ms")] = max(_STATE[key("max_execution_ms")], execution_ms)
                _CONTROL_NATIVE_TIMINGS[lane].append((work_finished_at, queue_ms, execution_ms))
            if queue_ms >= 250.0 or execution_ms >= 1_000.0:
                _LOG.warning("realtime control slow lane=%s function=%s queue_wait_ms=%.3f execution_ms=%.3f failed=%s",
                             lane, getattr(func, "__qualname__", type(func).__name__), queue_ms, execution_ms, failed)
            native_finished_at = time.perf_counter()
    try:
        future = executor.submit(invoke)
    except BaseException:
        with _LOCK:
            _STATE[key("pending")] -= 1
            _STATE[key("failed_total")] += 1
        raise

    def finished(completed):
        with _LOCK:
            _STATE[key("pending")] -= 1
            if completed.cancelled():
                _STATE[key("cancelled_total")] += 1
    future.add_done_callback(finished)
    try:
        return await asyncio.wrap_future(future)
    finally:
        if native_finished_at is not None and future.done() and not future.cancelled():
            delivered_at = time.perf_counter()
            delay_ms = round((delivered_at - native_finished_at) * 1000.0, 3)
            with _LOCK:
                _STATE[key("last_delivery_delay_ms")] = delay_ms
                _STATE[key("max_delivery_delay_ms")] = max(_STATE[key("max_delivery_delay_ms")], delay_ms)
                if delay_ms >= 250.0:
                    _CONTROL_DELIVERY_DELAYS[lane].append((delivered_at, delay_ms))
            if delay_ms >= 250.0:
                _LOG.warning("realtime control delivery delayed lane=%s function=%s owner_delay_ms=%.3f",
                             lane, getattr(func, "__qualname__", type(func).__name__), delay_ms)


async def run_runtime_browser_control(func, /, *args, **kwargs):
    """Steady-state admitted commands and per-frame policy checks."""
    return await _run_control("browser_control", func, *args, **kwargs)


async def run_runtime_attachment_control(func, /, *args, **kwargs):
    """New connection identity, admission and bounded first-attachment work."""
    return await _run_control("attachment_control", func, *args, **kwargs)


async def run_runtime_revocation_control(func, /, *args, **kwargs):
    """Reserved current-facts/expiry observations of established attachments."""
    return await _run_control("revocation_control", func, *args, **kwargs)


async def run_runtime_system_control(func, /, *args, **kwargs):
    """Short locally observed lifecycle/health projections, never inventory."""
    return await _run_control("system_control", func, *args, **kwargs)


def _reset_runtime_default_executor_for_tests() -> None:
    global _EXECUTOR, _INTERACTIVE_EXECUTOR
    with _LOCK:
        executor = _EXECUTOR
        interactive = _INTERACTIVE_EXECUTOR
        _EXECUTOR = None
        _INTERACTIVE_EXECUTOR = None
        _INTERACTIVE_OBSERVATION_SLOTS.clear()
        controls = tuple(_CONTROL_EXECUTORS.values())
        _CONTROL_EXECUTORS.clear()
    # The test reset is called between runs. Let all native completion
    # callbacks release their accounting before clearing the counters.
    if executor is not None:
        executor.shutdown(wait=True, cancel_futures=True)
    if interactive is not None:
        interactive.shutdown(wait=True, cancel_futures=True)
    for control in controls:
        control.shutdown(wait=True, cancel_futures=True)
    with _LOCK:
        for lane in _CONTROL_LANES:
            _CONTROL_NATIVE_TIMINGS[lane].clear()
            _CONTROL_DELIVERY_DELAYS[lane].clear()
        _STATE.update(
            {
                "state": "not_installed",
                "configured_workers": 0,
                "live_threads": 0,
                "install_total": 0,
                "installed_at": 0.0,
                "install_duration_ms": None,
                "last_error": None,
                "interactive_configured_workers": 0,
                "interactive_live_threads": 0,
                "interactive_submitted_total": 0,
                "interactive_completed_total": 0,
                "interactive_failed_total": 0,
                "interactive_inflight": 0,
                "interactive_last_queue_wait_ms": None,
                "interactive_max_queue_wait_ms": 0.0,
                "interactive_last_execution_ms": None,
                "interactive_max_execution_ms": 0.0,
            }
        )
        for lane in _CONTROL_LANES:
            _STATE.update({f"{lane}_{name}": value for name, value in _CONTROL_METRICS.items()})
