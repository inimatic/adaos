"""Bound new deferrable work while preserving realtime and durable settlements.

The sampler is an independent, lightweight thread, not another job in the
runtime's general executor. Observations are local process/host facts; no
application payloads or authorization decisions are cached here.
"""
from __future__ import annotations

import os
from pathlib import Path
import threading
import time
from typing import Any

from adaos.services.runtime_executor import runtime_default_executor_snapshot


DEFERRABLE_OWNERS = frozenset({
    "builder.work_plan", "builder.trial_rework",
    "builder.detached_execution", "builder.catalog_metadata",
    "applications.registry_sync", "applications.auto_update", "applications.publication",
    "applications.materialization_background",
})


def _work_budget() -> int:
    try:
        return max(1, min(2, int(os.getenv("ADAOS_RUNTIME_DEFERRABLE_ACTIVE_LIMIT", "1"))))
    except ValueError:
        return 1


class RuntimePressureGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._state = "not_observed"
        self._observed_at: float | None = None
        self._reasons: tuple[str, ...] = ()
        self._sample: dict[str, Any] = {}
        self._shared_state_dir: Path | None = None
        self._shared_closed = False
        self._shared_publication = "not_configured"
        self._publish_lock = threading.Lock()
        self._high = self._healthy = self._deferrals = 0

    def start(self, *, shared_state_dir: Path | None = None) -> None:
        with self._lock:
            self._running = True
            self._state = "warming"
            self._observed_at = None
            self._high = self._healthy = self._deferrals = 0
            self._reasons = ()
            self._sample = {}
            self._shared_state_dir = shared_state_dir
            self._shared_closed = False
            self._shared_publication = "warming" if shared_state_dir else "not_configured"

    def stop(self) -> None:
        self.close_shared_admission()
        with self._lock:
            self._running = False
            self._state = "not_observed"
            self._shared_state_dir = None

    def observe(self, sample: dict[str, Any], reasons: tuple[str, ...], *, now: float | None = None) -> None:
        with self._lock:
            if not self._running:
                return
            self._observed_at = time.monotonic() if now is None else now
            self._sample = dict(sample)
            self._reasons = reasons
            if reasons:
                self._high += 1
                self._healthy = 0
                # Admission/revocation backlog or stale loop evidence is an
                # immediate reserve breach. Host utilization uses hysteresis.
                if self._high >= 2 or any(reason.startswith(("control:", "loop:")) for reason in reasons):
                    self._state = "protecting"
            else:
                self._high = 0
                self._healthy += 1
                if self._healthy >= (2 if self._state == "warming" else 5):
                    self._state = "normal"

    def admit(self, *, active_deferrable: int, now: float | None = None) -> bool:
        with self._lock:
            if not self._running:
                return True  # Offline CLI/test fixtures are not serving a node.
            current = time.monotonic() if now is None else now
            fresh = self._observed_at is not None and current - self._observed_at <= 4.0
            allowed = self._state == "normal" and fresh and not self._shared_closed and active_deferrable < _work_budget()
            if not allowed:
                self._deferrals += 1
            return allowed

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            age = None if self._observed_at is None else max(0.0, time.monotonic() - self._observed_at)
            state = "observation_stale" if self._running and age is not None and age > 4.0 else self._state
            return {"schema": "adaos.runtime_resource_admission.v1", "state": state,
                    "observed_age_s": age, "reasons": list(self._reasons), "sample": dict(self._sample),
                    "deferrable_active_limit": _work_budget(), "deferred_total": self._deferrals,
                    "shared_observation": self._shared_publication}

    def shared_state_dir(self) -> Path | None:
        with self._lock:
            return self._shared_state_dir

    def record_shared_deferral(self) -> None:
        with self._lock:
            self._deferrals += 1

    def publish_shared_observation(self) -> None:
        from adaos.services.runtime_identity import runtime_instance_id, runtime_shared_state_write_authorized
        from adaos.services.runtime_work_budget import publish_observation
        import psutil

        if not self._publish_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                directory = self._shared_state_dir
                state = "draining" if self._shared_closed else self._state
                if self._observed_at is None or time.monotonic() - self._observed_at > 4.0:
                    state = "draining" if self._shared_closed else "observation_stale"
                loop_progress = self._sample.get("loop_progress_monotonic")
            if directory is None or not runtime_shared_state_write_authorized():
                return
            try:
                published = publish_observation(directory, state=state, limit=_work_budget(),
                    runtime_instance_id=runtime_instance_id(), creation_time=psutil.Process().create_time(),
                    supervised=str(os.getenv("ADAOS_SUPERVISOR_ENABLED") or "").lower() in {"1", "true", "yes"},
                    loop_progress_monotonic=loop_progress)
                publication = "published" if published else "authority_unavailable"
            except (OSError, TimeoutError, psutil.Error):
                # A missing/stale receipt closes new cross-process admission.
                # The active Core must not depend on a successful disk write.
                publication = "unavailable"
            with self._lock:
                self._shared_publication = publication
        finally:
            self._publish_lock.release()

    def close_shared_admission(self) -> None:
        with self._lock:
            if self._shared_state_dir is None or self._shared_closed:
                return
            self._shared_closed = True
        self.publish_shared_observation()


GATE = RuntimePressureGate()


class RuntimePressureMonitor:
    def __init__(self, *, observe_event_loop: bool = True, shared_state_dir: Path | None = None) -> None:
        self._observe_event_loop = observe_event_loop
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="adaos-resource-pressure", daemon=True)
        self._previous_rejected: dict[str, int] = {}
        self._previous_disk: tuple[float, int, int, int | None, int, int] | None = None
        self._shared_state_dir = shared_state_dir

    def start(self) -> None:
        GATE.start(shared_state_dir=self._shared_state_dir)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        GATE.stop()

    def _observe(self) -> tuple[dict[str, Any], tuple[str, ...]]:
        import psutil
        from adaos.services.reliability import runtime_event_loop_lag_snapshot

        now = time.monotonic()
        executor = runtime_default_executor_snapshot()
        reasons: list[str] = []
        sample: dict[str, Any] = {}
        control = {}
        for lane in ("system_control", "attachment_control", "revocation_control", "browser_control"):
            pending = int(executor[f"{lane}_pending"])
            workers = int(executor[f"{lane}_configured_workers"])
            rejected = int(executor[f"{lane}_rejected_total"])
            if (workers and pending > workers) or rejected > self._previous_rejected.get(lane, rejected):
                reasons.append("control:" + lane)
            self._previous_rejected[lane] = rejected
            control[lane] = {"pending": pending, "workers": workers, "rejected_total": rejected}
        sample["control"] = control
        lag = runtime_event_loop_lag_snapshot()
        age = lag.get("last_sample_ago_s")
        lag_ms = lag.get("last_lag_ms")
        if self._observe_event_loop and (
            age is None or float(age) > max(2.5, float(lag.get("interval_sec") or 1.0) * 2.5)
            or float(lag_ms or 0) >= 200.0
        ):
            reasons.append("loop:late_or_unobserved")
        sample["loop_lag_ms"] = lag_ms
        sample["loop_sample_age_s"] = age
        # This is the timestamp of a callback executed by the Core event
        # loop, not the independent sampler thread's own heartbeat.
        if self._observe_event_loop:
            sample["loop_progress_monotonic"] = lag.get("last_sample_monotonic")
        cpu = float(psutil.cpu_percent(interval=None))
        memory = psutil.virtual_memory()
        sample["host_cpu_percent"] = cpu
        sample["available_memory_bytes"] = int(memory.available)
        if cpu >= 90.0:
            reasons.append("host_cpu_saturated")
        if memory.available < min(1024**3, max(256 * 1024**2, int(memory.total * 0.05))):
            reasons.append("host_memory_reserve")
        try:
            io = psutil.disk_io_counters()
            if io is not None:
                busy = getattr(io, "busy_time", None)
                current = (now, int(io.read_bytes), int(io.write_bytes), int(busy) if busy is not None else None,
                           int(io.read_count + io.write_count), int(io.read_time + io.write_time))
                if self._previous_disk:
                    previous = self._previous_disk
                    delta = max(0.001, now - previous[0])
                    sample["disk_read_bytes_per_s"] = max(0, current[1] - previous[1]) / delta
                    sample["disk_write_bytes_per_s"] = max(0, current[2] - previous[2]) / delta
                    # Bytes alone are not contention. Only use measured
                    # busy-time where the operating system supplies it.
                    if current[3] is not None and previous[3] is not None:
                        sample["disk_busy_ms_per_s"] = max(0, current[3] - previous[3]) / delta
                    operations = current[4] - previous[4]
                    if operations >= 4 and current[5] >= previous[5]:
                        mean_ms = (current[5] - previous[5]) / operations
                        sample["disk_io_service_ms_mean"] = mean_ms
                        if mean_ms >= 40.0:
                            reasons.append("host_disk_contended")
                self._previous_disk = current
        except (OSError, RuntimeError):
            sample["disk_observation"] = "unavailable"
        return sample, tuple(reasons)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                sample, reasons = self._observe()
            except Exception:
                sample, reasons = {}, ("host_sample_unavailable",)
            GATE.observe(sample, reasons)
            GATE.publish_shared_observation()
            self._stop.wait(1.0)
