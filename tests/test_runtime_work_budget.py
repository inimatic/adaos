from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import psutil
import pytest

from adaos.services import runtime_lifecycle
from adaos.services.runtime_pressure import GATE
from adaos.services.runtime_work_budget import (
    observation_path,
    observe_runtime_loop_progress,
    publish_observation,
    try_acquire_shared_work,
)


@pytest.fixture(autouse=True)
def isolated_runtime_admission(monkeypatch):
    GATE.stop()
    runtime_lifecycle.reset_runtime_lifecycle()
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "fixture-core")
    yield
    GATE.stop()
    runtime_lifecycle.reset_runtime_lifecycle()


def publish(state_dir, *, instance="fixture-core", state="normal", limit=1, supervised=False):
    return publish_observation(state_dir, state=state, limit=limit, runtime_instance_id=instance,
                               creation_time=psutil.Process().create_time(), supervised=supervised)


def supervisor_status(state_dir, instance, *, stopping=False, sidecar=None, runtime_state="ready"):
    path = state_dir / "supervisor/runtime.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"runtime_instance_id": instance, "desired_running": True,
        "managed_alive": True, "runtime_state": runtime_state, "stopping": stopping,
        "sidecar": sidecar}), encoding="utf-8")


def test_budget_requires_fresh_current_supervised_authority(tmp_path):
    assert try_acquire_shared_work(tmp_path) is None
    assert publish(tmp_path)
    assert try_acquire_shared_work(tmp_path, require_supervisor=True) is None
    supervisor_status(tmp_path, "fixture-core")
    assert publish(tmp_path, supervised=True)
    lease = try_acquire_shared_work(tmp_path, require_supervisor=True)
    assert lease is not None
    lease.release()
    supervisor_status(tmp_path, "fixture-core", sidecar={"enabled": True, "process": {
        "managed_alive": False, "listener_running": False}})
    assert try_acquire_shared_work(tmp_path) is None
    assert publish(tmp_path, supervised=True)
    assert json.loads(observation_path(tmp_path).read_text())["state"] == "node_not_ready"
    supervisor_status(tmp_path, "fixture-core", sidecar={"enabled": False})
    assert publish(tmp_path, supervised=True)
    lease = try_acquire_shared_work(tmp_path)
    assert lease is not None
    lease.release()
    marker = tmp_path / "supervisor/operator-stop.json"
    marker.write_text("{}")
    assert try_acquire_shared_work(tmp_path) is None
    marker.unlink()
    supervisor_status(tmp_path, "new-core")
    assert try_acquire_shared_work(tmp_path) is None
    assert not publish(tmp_path, supervised=True)  # an old owner cannot renew
    assert publish(tmp_path, instance="new-core", supervised=True)
    supervisor_status(tmp_path, "new-core", stopping=True)
    assert try_acquire_shared_work(tmp_path) is None
    supervisor_status(tmp_path, "new-core")
    path = observation_path(tmp_path)
    value = json.loads(path.read_text())
    value["observed_monotonic"] -= 5
    path.write_text(json.dumps(value))
    assert try_acquire_shared_work(tmp_path) is None


def test_fresh_loop_progress_is_diagnostic_not_an_admission_grant(tmp_path, monkeypatch):
    from adaos.services.reliability import record_runtime_event_loop_lag_sample
    from adaos.services.runtime_pressure import RuntimePressureMonitor

    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    supervisor_status(tmp_path, "fixture-core", runtime_state="starting")
    sample = record_runtime_event_loop_lag_sample(lag_ms=300, interval_sec=1, threshold_ms=250)
    observed, reasons = RuntimePressureMonitor()._observe()
    assert observed["loop_progress_monotonic"] == sample["last_sample_monotonic"]
    GATE.start(shared_state_dir=tmp_path)
    GATE.observe(observed, reasons)
    GATE.publish_shared_observation()
    witness = observe_runtime_loop_progress(tmp_path, expected_instance="fixture-core", managed_pid=os.getpid())
    assert witness is not None
    assert witness["admission_state"] == "protecting"
    assert try_acquire_shared_work(tmp_path, require_supervisor=True) is None
    GATE.close_shared_admission()
    assert observe_runtime_loop_progress(tmp_path, expected_instance="fixture-core", managed_pid=os.getpid()) is None


@pytest.mark.parametrize("change", [
    {"loop_progress_monotonic": None},
    {"state": "observation_stale"},
    {"state": "draining"},
    {"supervised": False},
    {"runtime_instance_id": "retired-core"},
    {"create_time": -1},
    {"pid": -1},
    {"loop_progress_monotonic": "invalid"},
])
def test_loop_progress_rejects_unqualified_observation(tmp_path, change):
    supervisor_status(tmp_path, "fixture-core")
    assert publish_observation(
        tmp_path, state="protecting", limit=1, runtime_instance_id="fixture-core",
        creation_time=psutil.Process().create_time(), supervised=True, loop_progress_monotonic=time.monotonic(),
    )
    path = observation_path(tmp_path)
    value = json.loads(path.read_text())
    value.update(change)
    path.write_text(json.dumps(value))
    assert observe_runtime_loop_progress(tmp_path, expected_instance="fixture-core", managed_pid=os.getpid()) is None


def test_loop_progress_needs_both_fresh_publication_and_callback_for_managed_process(tmp_path):
    supervisor_status(tmp_path, "fixture-core")
    assert publish_observation(
        tmp_path, state="protecting", limit=1, runtime_instance_id="fixture-core",
        creation_time=psutil.Process().create_time(), supervised=True, loop_progress_monotonic=time.monotonic(),
    )
    def observe(pid=os.getpid()):
        return observe_runtime_loop_progress(tmp_path, expected_instance="fixture-core", managed_pid=pid)
    assert observe() is not None
    parent = psutil.Process().parent()
    assert parent is not None and observe(parent.pid) is not None
    assert observe(-1) is None
    path = observation_path(tmp_path)
    value = json.loads(path.read_text())
    for changed in (
        {"observed_monotonic": value["observed_monotonic"] - 5},
        {"loop_progress_monotonic": value["loop_progress_monotonic"] - 6},
        {"loop_progress_monotonic": value["observed_monotonic"] + 1},
    ):
        path.write_text(json.dumps({**value, **changed}))
        assert observe() is None
    path.write_text(json.dumps(value))
    supervisor_status(tmp_path, "new-core")
    assert observe() is None


def test_detached_lease_survives_replacement_core_and_preserves_control(tmp_path, monkeypatch):
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "0")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "replacement-core")
    monkeypatch.setenv("ADAOS_RUNTIME_DEFERRABLE_ACTIVE_LIMIT", "1")
    assert publish(tmp_path, instance="retired-core")
    marker = tmp_path / "child-ready"
    code = """
from pathlib import Path
import sys
from adaos.services.runtime_work_budget import try_acquire_shared_work
lease = try_acquire_shared_work(Path(sys.argv[1]))
Path(sys.argv[2]).write_text('acquired' if lease else 'denied')
if lease:
    sys.stdin.read(1)
    lease.release()
"""
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(tmp_path), str(marker)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=tmp_path,
        env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src")),
    )
    try:
        deadline = time.monotonic() + 15
        while (not marker.exists() or not marker.read_text()) and time.monotonic() < deadline:
            assert publish(tmp_path, instance="retired-core")
            time.sleep(0.25)
        assert marker.read_text() == "acquired"
        GATE.start(shared_state_dir=tmp_path)
        GATE.observe({}, ())
        GATE.observe({}, ())
        GATE.publish_shared_observation()
        with runtime_lifecycle.admit_runtime_work("applications.registry_sync", "new") as allowed:
            assert not allowed
        with runtime_lifecycle.admit_runtime_work("applications.materialization_addressed", "desktop") as allowed:
            assert allowed
        # Abrupt Core replacement did not manufacture a free slot. When the
        # actual detached owner settles, the replacement can admit work.
        process.communicate(input=b"x", timeout=10)
        assert process.returncode == 0
        GATE.observe({}, ())
        GATE.publish_shared_observation()
        with runtime_lifecycle.admit_runtime_work("applications.registry_sync", "new") as allowed:
            assert allowed
        runtime_lifecycle.request_drain(reason="fixture")
        assert try_acquire_shared_work(tmp_path) is None
    finally:
        GATE.stop()
        runtime_lifecycle.reset_runtime_lifecycle()
        if process.poll() is None:
            process.communicate(input=b"x", timeout=10)


def test_shrinking_shared_budget_does_not_overlap_already_admitted_work(tmp_path):
    assert publish(tmp_path, limit=2)
    first = try_acquire_shared_work(tmp_path)
    second = try_acquire_shared_work(tmp_path)
    assert first is not None and second is not None
    try:
        assert try_acquire_shared_work(tmp_path) is None
        assert publish(tmp_path, limit=1)
        first.release()
        assert try_acquire_shared_work(tmp_path) is None
        second.release()
        lease = try_acquire_shared_work(tmp_path)
        assert lease is not None
        lease.release()
    finally:
        first.release()
        second.release()


def test_detached_builder_waits_without_claiming_task_while_core_is_offline(tmp_path, monkeypatch):
    from adaos.services.builder.automation_worker import _run_until_settled
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    current = {"status": "queued", "current_task_id": "fixture-task"}
    calls = []
    def run(session_id):
        calls.append(session_id)
        current["status"] = "completed"
    service = SimpleNamespace(state_dir=tmp_path, _find_session_by_id=lambda _: dict(current),
                              _run_worker=run, settle_worker_session=lambda session: session)
    def wait(_seconds):
        assert not calls
        supervisor_status(tmp_path, "fixture-core")
        assert publish(tmp_path, supervised=True)
    result = _run_until_settled(service, "fixture-session", sleep=wait)
    assert calls == ["fixture-session"] and result["status"] == "completed"


@pytest.mark.asyncio
async def test_cancelled_async_admission_releases_the_actual_acquired_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "0")
    GATE.start(shared_state_dir=tmp_path)
    GATE.observe({}, ())
    GATE.observe({}, ())
    GATE.publish_shared_observation()
    started, release = threading.Event(), threading.Event()
    original = runtime_lifecycle.try_acquire_shared_work

    def acquire(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(runtime_lifecycle, "try_acquire_shared_work", acquire)
    async def work():
        async with runtime_lifecycle.admit_runtime_work_async("applications.materialization_background", "room"):
            pytest.fail("cancelled ambient work must not be dispatched")

    task = asyncio.create_task(work())
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not runtime_lifecycle.runtime_lifecycle_snapshot()["active_work"]
        lease = try_acquire_shared_work(tmp_path)
        assert lease is not None
        lease.release()
    finally:
        release.set()
        GATE.stop()
