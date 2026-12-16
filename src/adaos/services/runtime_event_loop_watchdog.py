from __future__ import annotations

import asyncio
import faulthandler
import logging
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any

from adaos.services.incident_registry import (
    latest_process_activity_sample,
    record_runtime_event_loop_lag,
    record_runtime_event_loop_stall,
)
from adaos.services.diagnostic_work import DiagnosticWorkLane
from adaos.services.reliability import (
    record_runtime_event_loop_lag_sample,
    record_runtime_event_loop_watchdog_probe,
    record_runtime_event_loop_watchdog_stall_evidence,
    set_runtime_event_loop_watchdog_state,
)


_LOG = logging.getLogger("adaos.runtime.event_loop_watchdog")
_LAG_LOG = logging.getLogger("adaos.runtime")


async def monitor_runtime_event_loop_lag(*, interval_sec: float, threshold_ms: float,
                                        report_interval_sec: float = 30.0) -> None:
    """Measure scheduling, never await the evidence renderer in the ticker."""
    loop = asyncio.get_running_loop()
    monitor_started_at = time.time()
    next_tick = loop.time() + interval_sec
    last_warning_at = float("-inf")
    evidence = DiagnosticWorkLane("adaos-loop-lag-evidence", max_pending=1)
    try:
        while True:
            await asyncio.sleep(max(0.0, next_tick - loop.time()))
            observed = loop.time()
            lag_ms = max(0.0, (observed - next_tick) * 1000.0)
            # Advance from the actual callback observation, not from the
            # completion of unrelated diagnostic worker work.
            next_tick = observed + interval_sec if observed - next_tick > interval_sec else next_tick + interval_sec
            record_runtime_event_loop_lag_sample(
                lag_ms=lag_ms, interval_sec=interval_sec,
                threshold_ms=threshold_ms, monitor_started_at=monitor_started_at,
                diagnostic_work=evidence.snapshot(),
            )
            if lag_ms >= threshold_ms and observed - last_warning_at >= report_interval_sec:
                last_warning_at = observed
                _LAG_LOG.warning(
                    "runtime event loop lag exceeded threshold lag_ms=%.1f threshold_ms=%.1f interval_sec=%.3f",
                    lag_ms, threshold_ms, interval_sec,
                )
                evidence.submit("lag", record_runtime_event_loop_lag,
                                lag_ms=lag_ms, threshold_ms=threshold_ms, interval_sec=interval_sec)
    finally:
        evidence.close()


_THREAD_HEADER_RE = re.compile(r"^(?:Current thread|Thread) 0x([0-9a-fA-F]+)")
_FAULT_FRAME_RE = re.compile(r'^\s*File "(?P<filename>.*)", line (?P<lineno>\d+) in (?P<function>.*)$')


def _stack_frames(thread_id: int, *, limit: int = 40) -> list[dict[str, Any]]:
    """Sample a thread stack without transferring live frame locals across threads."""
    try:
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as output:
            faulthandler.dump_traceback(file=output, all_threads=True)
            output.flush()
            output.seek(0)
            dump = output.read()
    except Exception:
        return []

    target_thread_id = int(thread_id)
    current_thread_id: int | None = None
    newest_first: list[dict[str, Any]] = []
    for line in dump.splitlines():
        header = _THREAD_HEADER_RE.match(line)
        if header:
            try:
                current_thread_id = int(header.group(1), 16)
            except ValueError:
                current_thread_id = None
            if newest_first and current_thread_id != target_thread_id:
                break
            continue
        if current_thread_id != target_thread_id:
            continue
        frame = _FAULT_FRAME_RE.match(line)
        if frame:
            newest_first.append(
                {
                    "filename": str(frame.group("filename") or ""),
                    "lineno": int(frame.group("lineno") or 0),
                    "function": str(frame.group("function") or ""),
                }
            )

    capped = newest_first[: max(1, min(int(limit), 80))]
    capped.reverse()
    return capped


def thread_stack_text(thread_id: int, *, limit: int = 40) -> str:
    """Return a traceback-style stack without borrowing another thread's frames.

    ``sys._current_frames()`` hands live frame objects to the inspecting thread.
    Those frames can retain thread-affine native values such as ``y_py.YDoc``
    and make their final decref happen on the inspector. The faulthandler-based
    sampler used here crosses the thread boundary as plain text only.
    """

    return "\n".join(
        f'  File "{frame["filename"]}", line {frame["lineno"]}, in {frame["function"]}'
        for frame in _stack_frames(thread_id, limit=limit)
    )


@dataclass(frozen=True)
class RuntimeEventLoopWatchdogConfig:
    interval_sec: float = 0.5
    threshold_ms: float = 250.0
    report_interval_sec: float = 30.0


def _owner_ack_window(previous: tuple[float, int] | None, executed_at: float,
                      cpu_ns: int | None) -> tuple[tuple[float, int] | None, dict[str, Any] | None]:
    """CPU and elapsed time between actual callbacks on the same owner thread.

    The interval includes the normal heartbeat gap, not just the delayed
    probe. Non-CPU time includes ordinary idle/IO wait or descheduling; it
    cannot identify scheduler or blocking-function causality by itself.
    """
    if cpu_ns is None:
        return None, None
    current = (executed_at, cpu_ns)
    if previous is None or executed_at <= previous[0] or cpu_ns < previous[1]:
        return current, None
    wall_ms = (executed_at - previous[0]) * 1000.0
    cpu_ms = (cpu_ns - previous[1]) / 1_000_000.0
    return current, {
        "basis": "consecutive_owner_acknowledgements",
        "wall_ms": round(wall_ms, 3),
        "cpu_ms": round(cpu_ms, 3),
        # OS thread CPU clocks can have coarser resolution than monotonic
        # wall time. Preserve observed CPU and avoid a negative remainder.
        "non_cpu_ms": round(max(0.0, wall_ms - cpu_ms), 3),
    }


class RuntimeEventLoopWatchdog:
    """Observe event-loop responsiveness from a thread outside that loop."""

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        loop_thread_id: int,
        config: RuntimeEventLoopWatchdogConfig,
    ) -> None:
        self._loop = loop
        self._loop_thread_id = int(loop_thread_id)
        self._interval_sec = max(0.05, min(float(config.interval_sec), 30.0))
        self._threshold_sec = max(0.01, min(float(config.threshold_ms) / 1000.0, 60.0))
        self._report_interval_sec = max(1.0, min(float(config.report_interval_sec), 3600.0))
        self._stop = threading.Event()
        self._evidence = DiagnosticWorkLane("adaos-loop-watchdog-evidence", max_pending=2)
        self._thread = threading.Thread(
            target=self._run,
            name="adaos-event-loop-watchdog",
            daemon=True,
        )
        self._started = False

    @property
    def thread(self) -> threading.Thread:
        return self._thread

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._thread.start()

    def stop(self, *, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._started and self._thread.is_alive() and threading.get_ident() != self._thread.ident:
            self._thread.join(timeout=max(0.0, float(timeout)))
        self._evidence.close(timeout=min(.5, max(0.0, float(timeout))))
        set_runtime_event_loop_watchdog_state(
            running=False,
            watchdog_thread_id=self._thread.ident,
            loop_thread_id=self._loop_thread_id,
            interval_sec=self._interval_sec,
            threshold_ms=self._threshold_sec * 1000.0,
        )

    def _run(self) -> None:
        watchdog_thread_id = threading.get_ident()
        set_runtime_event_loop_watchdog_state(
            running=True,
            watchdog_thread_id=watchdog_thread_id,
            loop_thread_id=self._loop_thread_id,
            interval_sec=self._interval_sec,
            threshold_ms=self._threshold_sec * 1000.0,
        )
        last_report_at = 0.0
        active_stall_started: float | None = None
        last_owner_ack: tuple[float, int] | None = None
        try:
            while not self._stop.wait(self._interval_sec):
                acknowledged = threading.Event()
                ack_at: list[float | None] = [None]
                ack_cpu: list[int | None] = [None]
                probe_started = time.monotonic()

                def acknowledge(event=acknowledged, timestamp=ack_at, cpu=ack_cpu) -> None:
                    # This is the actual callback execution time. The
                    # observing thread may itself be delayed by diagnostics.
                    timestamp[0] = time.monotonic()
                    if threading.get_ident() == self._loop_thread_id:
                        try:
                            cpu[0] = time.thread_time_ns()
                        except (AttributeError, OSError, RuntimeError):
                            pass
                    event.set()

                try:
                    self._loop.call_soon_threadsafe(acknowledge)
                except RuntimeError:
                    break
                if acknowledged.wait(self._threshold_sec):
                    executed_at = ack_at[0]
                    assert executed_at is not None
                    observed_at = time.monotonic()
                    elapsed_ms = (executed_at - probe_started) * 1000.0
                    late_ack = elapsed_ms >= self._threshold_sec * 1000.0
                    last_owner_ack, owner_window = _owner_ack_window(last_owner_ack, executed_at, ack_cpu[0])
                    if late_ack:
                        record_runtime_event_loop_watchdog_probe(elapsed_ms=elapsed_ms, stalled=True)
                    record_runtime_event_loop_watchdog_probe(
                        elapsed_ms=elapsed_ms,
                        stalled=False,
                        completed_stall=late_ack,
                        observer_delay_ms=(observed_at - executed_at) * 1000.0,
                        diagnostic_work=self._evidence.snapshot(),
                        owner_thread_window=owner_window,
                    )
                    continue

                observed_at = time.monotonic()
                active_stall_started = probe_started
                stall_ms = max(
                    self._threshold_sec * 1000.0,
                    ((ack_at[0] if ack_at[0] is not None else observed_at) - probe_started) * 1000.0,
                )
                record_runtime_event_loop_watchdog_probe(elapsed_ms=stall_ms, stalled=True)
                frames = _stack_frames(self._loop_thread_id)
                last_frames = frames
                skill_stall_candidates: list[dict[str, str]] = []
                try:
                    from adaos.services.skill.subscription_execution import (
                        capture_active_skill_handlers_for_stack,
                    )

                    skill_stall_candidates = capture_active_skill_handlers_for_stack(frames)
                except Exception:
                    _LOG.exception("event-loop stall skill attribution capture failed")
                candidate_by_key = {
                    (
                        str(item.get("skill") or ""),
                        str(item.get("topic") or ""),
                        str(item.get("handler") or ""),
                    ): dict(item)
                    for item in skill_stall_candidates
                }
                record_runtime_event_loop_watchdog_stall_evidence(
                    phase="detected",
                    elapsed_ms=stall_ms,
                    stack_frames=frames,
                    skill_candidates=skill_stall_candidates,
                )
                process_sample: dict[str, Any] = {}
                report_incident = observed_at - last_report_at >= self._report_interval_sec
                if report_incident:
                    last_report_at = observed_at
                    try:
                        process_sample = latest_process_activity_sample()
                    except Exception as exc:
                        process_sample = {"available": False, "error": type(exc).__name__}
                    self._evidence.submit(
                        "stall-detected", record_runtime_event_loop_stall,
                            stall_ms=stall_ms,
                            threshold_ms=self._threshold_sec * 1000.0,
                            interval_sec=self._interval_sec,
                            stack_frames=frames,
                            loop_thread_id=self._loop_thread_id,
                            watchdog_thread_id=watchdog_thread_id,
                            process_sample=process_sample,
                    )
                    top = frames[-1] if frames else {}
                    _LOG.warning(
                        "runtime event loop unresponsive stall_ms=%.1f threshold_ms=%.1f frame=%s:%s function=%s",
                        stall_ms,
                        self._threshold_sec * 1000.0,
                        top.get("filename") or "missing",
                        top.get("lineno") or 0,
                        top.get("function") or "unknown",
                    )

                while not self._stop.is_set() and not acknowledged.wait(self._interval_sec):
                    sampled_stall_ms = ((ack_at[0] if ack_at[0] is not None else time.monotonic()) - probe_started) * 1000.0
                    sampled_frames = _stack_frames(self._loop_thread_id)
                    if sampled_frames:
                        last_frames = sampled_frames
                    try:
                        from adaos.services.skill.subscription_execution import (
                            capture_active_skill_handlers_for_stack,
                        )

                        for item in capture_active_skill_handlers_for_stack(sampled_frames):
                            key = (
                                str(item.get("skill") or ""),
                                str(item.get("topic") or ""),
                                str(item.get("handler") or ""),
                            )
                            candidate_by_key[key] = dict(item)
                    except Exception:
                        _LOG.exception("event-loop stall skill attribution refresh failed")
                    record_runtime_event_loop_watchdog_stall_evidence(
                        phase="sample",
                        elapsed_ms=sampled_stall_ms,
                        stack_frames=last_frames,
                        skill_candidates=list(candidate_by_key.values()),
                    )
                if acknowledged.is_set():
                    executed_at = ack_at[0]
                    assert executed_at is not None
                    observed_at = time.monotonic()
                    completed_stall_ms = (executed_at - probe_started) * 1000.0
                    last_owner_ack, owner_window = _owner_ack_window(last_owner_ack, executed_at, ack_cpu[0])
                    record_runtime_event_loop_watchdog_probe(
                        elapsed_ms=completed_stall_ms,
                        stalled=False,
                        completed_stall=True,
                        observer_delay_ms=(observed_at - executed_at) * 1000.0,
                        diagnostic_work=self._evidence.snapshot(),
                        owner_thread_window=owner_window,
                    )
                    record_runtime_event_loop_watchdog_stall_evidence(
                        phase="completed",
                        elapsed_ms=completed_stall_ms,
                        stack_frames=last_frames,
                        skill_candidates=list(candidate_by_key.values()),
                        owner_thread_window=owner_window,
                    )
                    try:
                        from adaos.services.skill.subscription_execution import (
                            correlate_runtime_event_loop_stall,
                        )

                        correlate_runtime_event_loop_stall(
                            stack_frames=last_frames,
                            stall_ms=completed_stall_ms,
                            threshold_ms=self._threshold_sec * 1000.0,
                            candidates=list(candidate_by_key.values()),
                        )
                    except Exception:
                        _LOG.exception("event-loop stall skill correlation failed")
                    initial_top = frames[-1] if frames else {}
                    final_top = last_frames[-1] if last_frames else {}
                    _LOG.warning(
                        "runtime event loop recovered duration_ms=%.1f initial_frame=%s:%s:%s "
                        "final_frame=%s:%s:%s skill_candidates=%s owner_thread_window=%s",
                        completed_stall_ms,
                        initial_top.get("filename") or "missing",
                        initial_top.get("lineno") or 0,
                        initial_top.get("function") or "unknown",
                        final_top.get("filename") or "missing",
                        final_top.get("lineno") or 0,
                        final_top.get("function") or "unknown",
                        list(candidate_by_key.values()),
                        owner_window,
                    )
                    if last_frames and report_incident:
                        self._evidence.submit(
                            "stall-completed", record_runtime_event_loop_stall,
                                stall_ms=completed_stall_ms,
                                threshold_ms=self._threshold_sec * 1000.0,
                                interval_sec=self._interval_sec,
                                stack_frames=last_frames,
                                loop_thread_id=self._loop_thread_id,
                                watchdog_thread_id=watchdog_thread_id,
                                process_sample=process_sample,
                                owner_thread_window=owner_window,
                                increment_occurrence=False,
                        )
                    active_stall_started = None
        finally:
            self._evidence.close()
            if active_stall_started is not None:
                record_runtime_event_loop_watchdog_stall_evidence(
                    phase="aborted",
                    elapsed_ms=(time.monotonic() - active_stall_started) * 1000.0,
                )
            set_runtime_event_loop_watchdog_state(
                running=False,
                watchdog_thread_id=watchdog_thread_id,
                loop_thread_id=self._loop_thread_id,
                interval_sec=self._interval_sec,
                threshold_ms=self._threshold_sec * 1000.0,
            )


__all__ = [
    "RuntimeEventLoopWatchdog",
    "RuntimeEventLoopWatchdogConfig",
    "monitor_runtime_event_loop_lag",
    "thread_stack_text",
]
