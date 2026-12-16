from __future__ import annotations

import asyncio
import threading
import time

import pytest

from adaos.services import incident_registry, reliability
from adaos.services import runtime_event_loop_watchdog as watchdog_module
from adaos.services.skill import subscription_execution


class _UnresponsiveLoop:
    def call_soon_threadsafe(self, _callback) -> None:
        return None


class _ResponsiveLoop:
    def call_soon_threadsafe(self, callback) -> None:
        callback()


class _DelayedLoop:
    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s

    def call_soon_threadsafe(self, callback) -> None:
        threading.Timer(self.delay_s, callback).start()


@pytest.mark.asyncio
async def test_lag_sampling_continues_while_diagnostic_worker_is_blocked(monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()
    samples = []

    def evidence(**kwargs):
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_lag", evidence)
    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_lag_sample", lambda **kw: samples.append(kw))
    monitor = asyncio.create_task(watchdog_module.monitor_runtime_event_loop_lag(
        interval_sec=.01, threshold_ms=5, report_interval_sec=30,
    ))
    try:
        await asyncio.sleep(.02)
        time.sleep(.06)  # one bounded synthetic scheduling stall
        assert await asyncio.to_thread(started.wait, 3)
        before = len(samples)
        deadline = asyncio.get_running_loop().time() + 2
        while len(samples) < before + 3 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(.01)
        assert len(samples) >= before + 3
        assert not release.is_set()
    finally:
        release.set()
        monitor.cancel()
        with pytest.raises(asyncio.CancelledError):
            await monitor


def test_watchdog_ack_timestamp_excludes_slow_observer_and_evidence(monkeypatch) -> None:
    observed = threading.Event()
    evidence_started = threading.Event()
    evidence_release = threading.Event()
    probes = []
    callbacks = []

    class HeldLoop:
        def call_soon_threadsafe(self, callback):
            callbacks.append(callback)

    def sample_stack(_thread_id):
        # The owner executes the pending ACK while the observer is sampling.
        # Further observer work must not be counted as owner-loop latency.
        if callbacks:
            callbacks.pop(0)()
        time.sleep(.15)
        return [{"filename": "fixture.py", "lineno": 1, "function": "held"}]

    def report(**kwargs):
        evidence_started.set()
        assert evidence_release.wait(5)

    def probe(**kwargs):
        probes.append(kwargs)
        if kwargs.get("completed_stall"):
            observed.set()

    monkeypatch.setattr(watchdog_module, "_stack_frames", sample_stack)
    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_stall", report)
    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_watchdog_probe", probe)
    monkeypatch.setattr(watchdog_module, "latest_process_activity_sample", lambda: {})
    monkeypatch.setattr(watchdog_module, "set_runtime_event_loop_watchdog_state", lambda **kw: {})
    watchdog = watchdog_module.RuntimeEventLoopWatchdog(
        loop=HeldLoop(), loop_thread_id=threading.get_ident(),  # type: ignore[arg-type]
        config=watchdog_module.RuntimeEventLoopWatchdogConfig(interval_sec=.05, threshold_ms=10),
    )
    watchdog.start()
    try:
        assert observed.wait(3)
        assert evidence_started.wait(3)
        completed = next(p for p in probes if p.get("completed_stall"))
        assert completed["observer_delay_ms"] >= 100
        assert completed["elapsed_ms"] < completed["observer_delay_ms"]
        assert not evidence_release.is_set()
    finally:
        evidence_release.set()
        watchdog.stop()


def test_event_loop_telemetry_does_not_wait_for_channel_projection_lock() -> None:
    completed = threading.Event()

    def sample():
        reliability.record_runtime_event_loop_lag_sample(lag_ms=1, interval_sec=1, threshold_ms=250)
        reliability.record_runtime_event_loop_watchdog_probe(elapsed_ms=1, stalled=False)
        completed.set()

    with reliability._LOCK:
        thread = threading.Thread(target=sample)
        thread.start()
        assert completed.wait(3)
    thread.join(3)
    assert not thread.is_alive()


def test_watchdog_captures_loop_stack_while_probe_is_unacknowledged(monkeypatch) -> None:
    incident_recorded = threading.Event()
    recorded: dict = {}
    states: list[dict] = []

    monkeypatch.setattr(
        watchdog_module,
        "latest_process_activity_sample",
        lambda: {"top_activity": [{"pid": 42, "domain": "skill:test_skill"}]},
    )

    def record_stall(**kwargs):
        recorded.update(kwargs)
        incident_recorded.set()
        return kwargs

    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_stall", record_stall)
    monkeypatch.setattr(watchdog_module, "set_runtime_event_loop_watchdog_state", lambda **kwargs: states.append(kwargs))
    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_watchdog_probe", lambda **_kwargs: {})

    watchdog = watchdog_module.RuntimeEventLoopWatchdog(
        loop=_UnresponsiveLoop(),  # type: ignore[arg-type]
        loop_thread_id=threading.get_ident(),
        config=watchdog_module.RuntimeEventLoopWatchdogConfig(
            interval_sec=0.05,
            threshold_ms=10.0,
            report_interval_sec=1.0,
        ),
    )
    watchdog.start()
    try:
        assert incident_recorded.wait(1.0)
    finally:
        watchdog.stop()

    assert recorded["stall_ms"] >= 10.0
    assert recorded["loop_thread_id"] == threading.get_ident()
    assert recorded["stack_frames"]
    assert recorded["process_sample"]["top_activity"][0]["pid"] == 42
    assert states[0]["running"] is True
    assert states[-1]["running"] is False


def test_stack_sampling_parses_faulthandler_without_live_frame_access(monkeypatch) -> None:
    target = threading.get_ident()

    def dump_traceback(*, file, all_threads: bool) -> None:
        assert all_threads is True
        file.write(
            f'Thread 0x{target:x} (most recent call first):\n'
            '  File "worker.py", line 42 in blocked_call\n'
            '  File "runtime.py", line 7 in run\n\n'
            'Current thread 0x123 (most recent call first):\n'
            '  File "watchdog.py", line 1 in sample\n'
        )

    monkeypatch.setattr(watchdog_module.faulthandler, "dump_traceback", dump_traceback)

    assert watchdog_module._stack_frames(target) == [
        {"filename": "runtime.py", "lineno": 7, "function": "run"},
        {"filename": "worker.py", "lineno": 42, "function": "blocked_call"},
    ]


def test_thread_stack_text_formats_plain_parsed_frames(monkeypatch) -> None:
    monkeypatch.setattr(
        watchdog_module,
        "_stack_frames",
        lambda _thread_id, *, limit: [
            {"filename": "owner.py", "lineno": 17, "function": "mutate"},
            {"filename": "loop.py", "lineno": 29, "function": "run"},
        ][:limit],
    )

    assert watchdog_module.thread_stack_text(123, limit=1) == (
        '  File "owner.py", line 17, in mutate'
    )


def test_watchdog_acks_responsive_loop_without_stall(monkeypatch) -> None:
    probe_recorded = threading.Event()
    probes: list[dict] = []

    monkeypatch.setattr(watchdog_module, "set_runtime_event_loop_watchdog_state", lambda **_kwargs: {})
    monkeypatch.setattr(
        watchdog_module,
        "record_runtime_event_loop_watchdog_probe",
        lambda **kwargs: (probes.append(kwargs), probe_recorded.set()),
    )
    monkeypatch.setattr(
        watchdog_module,
        "record_runtime_event_loop_stall",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected stall")),
    )

    watchdog = watchdog_module.RuntimeEventLoopWatchdog(
        loop=_ResponsiveLoop(),  # type: ignore[arg-type]
        loop_thread_id=threading.get_ident(),
        config=watchdog_module.RuntimeEventLoopWatchdogConfig(interval_sec=0.05, threshold_ms=10.0),
    )
    watchdog.start()
    try:
        assert probe_recorded.wait(1.0)
    finally:
        watchdog.stop()

    assert probes[0]["stalled"] is False
    # This fake loop calls the callback on the watchdog thread. It cannot
    # establish an observation of the requested actual loop thread's CPU.
    assert probes[0]["owner_thread_window"] is None


def test_owner_ack_window_preserves_actual_interval_and_unavailable_clock() -> None:
    current, window = watchdog_module._owner_ack_window(None, 10.0, 1_000_000)
    assert current == (10.0, 1_000_000) and window is None
    current, window = watchdog_module._owner_ack_window(current, 10.5, 21_000_000)
    assert window == {"basis": "consecutive_owner_acknowledgements", "wall_ms": 500.0,
                      "cpu_ms": 20.0, "non_cpu_ms": 480.0}
    assert watchdog_module._owner_ack_window(current, 11.0, None) == (None, None)
    assert watchdog_module._owner_ack_window(current, 11.0, 1_000_000) == ((11.0, 1_000_000), None)


@pytest.mark.asyncio
async def test_watchdog_owner_cpu_window_distinguishes_actual_loop_cpu_and_wait(monkeypatch) -> None:
    loop = asyncio.get_running_loop()
    pending_probe = threading.Event()
    probes: list[dict] = []

    class ProbedLoop:
        def call_soon_threadsafe(self, callback):
            pending_probe.set()

            def on_owner():
                pending_probe.clear()
                callback()

            loop.call_soon_threadsafe(on_owner)

    monkeypatch.setattr(watchdog_module, "set_runtime_event_loop_watchdog_state", lambda **_kw: {})
    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_watchdog_probe", lambda **kw: probes.append(kw))
    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_watchdog_stall_evidence", lambda **_kw: {})
    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_stall", lambda **_kw: {})
    monkeypatch.setattr(watchdog_module, "latest_process_activity_sample", lambda: {})
    monkeypatch.setattr(watchdog_module, "_stack_frames", lambda *_a: [{"filename": "fixture.py", "lineno": 1, "function": "owner"}])
    monkeypatch.setattr(subscription_execution, "capture_active_skill_handlers_for_stack", lambda *_a: [])
    monkeypatch.setattr(subscription_execution, "correlate_runtime_event_loop_stall", lambda **_kw: [])
    watchdog = watchdog_module.RuntimeEventLoopWatchdog(
        loop=ProbedLoop(), loop_thread_id=threading.get_ident(),  # type: ignore[arg-type]
        config=watchdog_module.RuntimeEventLoopWatchdogConfig(interval_sec=.05, threshold_ms=10),
    )

    async def find_after(start, predicate):
        deadline = loop.time() + 5
        while loop.time() < deadline:
            for index, row in enumerate(probes[start:], start):
                if predicate(row):
                    return index, row
            await asyncio.sleep(.01)
        pytest.fail("actual owner acknowledgement window not observed")

    def normal(row):
        return not row.get("completed_stall") and not row["stalled"] and row.get("owner_thread_window")

    def completed(row):
        return row.get("completed_stall") and row.get("owner_thread_window")

    watchdog.start()
    try:
        await find_after(0, normal)
        start = len(probes)
        # Keep the actual event-loop thread waiting until the next probe is
        # queued, then hold it in a non-CPU sleep. No guessed thread CPU.
        assert pending_probe.wait(2)
        time.sleep(.12)
        index, waiting = await find_after(start, completed)
        await find_after(index + 1, normal)
        start = len(probes)
        assert pending_probe.wait(2)
        until_cpu = time.thread_time_ns() + 100_000_000
        while time.thread_time_ns() < until_cpu:
            pass
        _, computing = await find_after(start, completed)
        idle, busy = waiting["owner_thread_window"], computing["owner_thread_window"]
        assert idle["basis"] == busy["basis"] == "consecutive_owner_acknowledgements"
        assert idle["wall_ms"] >= 100 and idle["non_cpu_ms"] >= 80
        assert busy["cpu_ms"] >= 80 and busy["cpu_ms"] > idle["cpu_ms"]
        assert waiting["elapsed_ms"] <= idle["wall_ms"] + 1
        assert computing["elapsed_ms"] <= busy["wall_ms"] + 1
    finally:
        watchdog.stop()


def test_watchdog_preserves_skill_attribution_until_stall_completion(monkeypatch) -> None:
    correlated = threading.Event()
    captured = [
        {
            "handler_key": "demo\0topic\0handler",
            "skill": "demo_skill",
            "topic": "topic",
            "handler": "handler",
        }
    ]
    correlation: dict = {}

    monkeypatch.setattr(watchdog_module, "set_runtime_event_loop_watchdog_state", lambda **_kwargs: {})
    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_watchdog_probe", lambda **_kwargs: {})
    monkeypatch.setattr(watchdog_module, "record_runtime_event_loop_stall", lambda **_kwargs: {})
    monkeypatch.setattr(watchdog_module, "latest_process_activity_sample", lambda: {})
    monkeypatch.setattr(
        subscription_execution,
        "capture_active_skill_handlers_for_stack",
        lambda _frames: captured,
    )

    def correlate(**kwargs):
        correlation.update(kwargs)
        correlated.set()
        return []

    monkeypatch.setattr(subscription_execution, "correlate_runtime_event_loop_stall", correlate)

    watchdog = watchdog_module.RuntimeEventLoopWatchdog(
        loop=_DelayedLoop(0.06),  # type: ignore[arg-type]
        loop_thread_id=threading.get_ident(),
        config=watchdog_module.RuntimeEventLoopWatchdogConfig(
            interval_sec=0.05,
            threshold_ms=10.0,
            report_interval_sec=1.0,
        ),
    )
    watchdog.start()
    try:
        assert correlated.wait(1.0)
    finally:
        watchdog.stop()

    assert correlation["candidates"] == captured
    assert correlation["stall_ms"] >= 50.0


def test_watchdog_reliability_signal_tracks_stalls() -> None:
    reliability.reset_reliability_runtime_state()
    reliability.set_runtime_event_loop_watchdog_state(
        running=True,
        watchdog_thread_id=11,
        loop_thread_id=22,
        interval_sec=0.5,
        threshold_ms=250.0,
    )
    reliability.record_runtime_event_loop_watchdog_probe(elapsed_ms=251.5, stalled=True)
    window = {"basis": "consecutive_owner_acknowledgements", "wall_ms": 2500.0,
              "cpu_ms": 50.0, "non_cpu_ms": 2450.0}
    reliability.record_runtime_event_loop_watchdog_probe(
        elapsed_ms=2104.25,
        stalled=False,
        completed_stall=True,
        owner_thread_window=window,
    )

    snapshot = reliability.runtime_event_loop_watchdog_snapshot()

    assert snapshot["running"] is True
    assert snapshot["status"] == "watching"
    assert snapshot["stall_total"] == 1
    assert snapshot["last_stall_ms"] == 2104.25
    assert snapshot["max_stall_ms"] == 2104.25
    assert snapshot["last_completed_stall_owner_thread_window"] == window
    reliability.record_runtime_event_loop_watchdog_probe(elapsed_ms=1, stalled=False)
    after = reliability.runtime_event_loop_watchdog_snapshot()
    assert after["last_owner_thread_window"] is None
    assert after["last_completed_stall_owner_thread_window"] == window


def test_watchdog_reliability_preserves_stall_stack_transitions() -> None:
    reliability.reset_reliability_runtime_state()
    initial = [{"filename": "skill_env.py", "lineno": 200, "function": "write_env"}]
    final = [{"filename": "sqlite.py", "lineno": 500, "function": "durable_state_write"}]
    candidate = [{"skill": "demo_skill", "topic": "state.changed", "handler": "handlers.on_state"}]
    window = {"basis": "consecutive_owner_acknowledgements", "wall_ms": 1750.0,
              "cpu_ms": 48.0, "non_cpu_ms": 1702.0}

    reliability.record_runtime_event_loop_watchdog_stall_evidence(
        phase="detected",
        elapsed_ms=250.0,
        stack_frames=initial,
    )
    reliability.record_runtime_event_loop_watchdog_stall_evidence(
        phase="sample",
        elapsed_ms=750.0,
        stack_frames=final,
        skill_candidates=candidate,
    )
    reliability.record_runtime_event_loop_watchdog_stall_evidence(
        phase="completed",
        elapsed_ms=1250.0,
        stack_frames=final,
        skill_candidates=candidate,
        owner_thread_window=window,
    )

    snapshot = reliability.runtime_event_loop_watchdog_snapshot()
    completed = snapshot["last_completed_stall"]
    assert snapshot["current_stall"] is None
    assert completed["duration_ms"] == 1250.0
    assert completed["initial_stack"][-1]["function"] == "write_env"
    assert completed["last_stack"][-1]["function"] == "durable_state_write"
    assert completed["skill_candidates"] == candidate
    assert len(completed["samples"]) == 3
    assert snapshot["recent_stalls"][-1]["sample_total"] == 3
    recent = snapshot["recent_stalls"][-1]
    assert recent["initial_stack_signature"][-1]["function"] == "write_env"
    assert recent["last_stack_signature"][-1]["function"] == "durable_state_write"
    assert completed["owner_thread_window"] == recent["owner_thread_window"] == window


def test_stall_incident_completion_updates_duration_without_double_count(monkeypatch) -> None:
    incident_registry.reset_incident_registry()
    monkeypatch.setattr(incident_registry, "process_activity_history_snapshot", lambda limit=8: {})
    kwargs = {
        "threshold_ms": 250.0,
        "interval_sec": 0.5,
        "stack_frames": [
            {
                "filename": "/root/.adaos/workspace/skills/.runtime/demo_skill/v1/handlers/main.py",
                "lineno": 42,
                "function": "refresh",
            }
        ],
        "loop_thread_id": 11,
        "watchdog_thread_id": 22,
        "process_sample": {},
    }

    incident_registry.record_runtime_event_loop_stall(stall_ms=250.0, **kwargs)
    window = {"basis": "consecutive_owner_acknowledgements", "wall_ms": 2700.0,
              "cpu_ms": 80.0, "non_cpu_ms": 2620.0}
    completed = incident_registry.record_runtime_event_loop_stall(
        stall_ms=2200.0,
        increment_occurrence=False,
        owner_thread_window=window,
        **kwargs,
    )

    assert completed["occurrence_count"] == 1
    assert completed["latest_evidence"]["stall_ms"] == 2200.0
    assert "2200.0 ms" in completed["summary"]
    assert completed["latest_evidence"]["owner_thread_window"] == window


def test_stall_incident_attributes_runtime_skill_stack(monkeypatch) -> None:
    incident_registry.reset_incident_registry()
    monkeypatch.setattr(incident_registry, "process_activity_history_snapshot", lambda limit=8: {"sample_total": 1})

    recorded = incident_registry.record_runtime_event_loop_stall(
        stall_ms=750.0,
        threshold_ms=250.0,
        interval_sec=0.5,
        stack_frames=[
            {
                "filename": "/root/.adaos/workspace/skills/.runtime/downloader_skill/v1/handlers/main.py",
                "lineno": 42,
                "function": "download",
            }
        ],
        loop_thread_id=11,
        watchdog_thread_id=22,
        process_sample={"system_delta": {"network_recv_bytes_delta": 1024}},
    )

    assert recorded["class"] == "runtime_event_loop_stall"
    assert recorded["domain"] == "skill:downloader_skill"
    assert recorded["latest_evidence"]["stack_frames"][0]["function"] == "download"
