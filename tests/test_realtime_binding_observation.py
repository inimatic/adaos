import asyncio
import json
import os
from pathlib import Path
import time

import pytest

from adaos.services.realtime_runtime_binding import read_active_binding, read_runtime_binding_observation
from adaos.services import realtime_sidecar as sidecar
from adaos.services import runtime_boot_progress
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
from adaos.services.applications.store import ApplicationStore
from adaos.services.runtime_boot_progress import (
    publish_runtime_boot_phase, read_active_runtime_preparation, read_runtime_boot_progress,
)


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def binding_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(sidecar, "current_base_dir", lambda: tmp_path)
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    state = tmp_path / "state" / "supervisor"
    runtime = {"runtime_instance_id": "rt-a", "runtime_port": 8777, "transition_role": "active",
               "runtime_url": "http://127.0.0.1:8777", "desired_running": True,
               "managed_alive": True, "runtime_api_ready": False, "runtime_state": "ready"}
    binding = {"schema": "adaos.realtime.active-binding.v1", "runtime_instance_id": "rt-a",
               "transition_role": "active", "runtime_port": 8777, "runtime_host": "127.0.0.1",
               "ready": True, "shared_state_write_authorized": True, "observed_at": time.time(),
               "authority_state": "verified", "serving_state": "ready"}
    _write(state / "runtime.json", runtime)
    _write(state / "realtime-binding.json", binding)
    return state, runtime, binding


def test_recovering_is_observable_but_not_route_authority(binding_fixture):
    state, runtime, binding = binding_fixture
    path = state / "realtime-binding.json"
    assert read_active_binding(path)["runtime_instance_id"] == "rt-a"
    binding.update(ready=False, shared_state_write_authorized=False,
                   authority_state="last_verified", serving_state="recovering")
    _write(path, binding)
    observation = read_runtime_binding_observation(path)
    assert observation["serving_state"] == "recovering"
    assert observation["authority_state"] == "last_verified"
    assert observation["route_admitted"] is False
    assert read_active_binding(path) is None
    observed = sidecar._sidecar_runtime_lifecycle_state(base_dir=state.parent.parent, probe_readiness=True)
    assert observed["runtime_binding"] is None
    assert observed["runtime_binding_observation"]["serving_state"] == "recovering"
    assert observed["runtime_api_ready"] is False
    assert read_runtime_binding_observation(path, now=binding["observed_at"] + 9) is None


def test_new_route_waits_for_fenced_ready_runtime_and_preserves_transport_epoch(binding_fixture):
    state, runtime, binding = binding_fixture
    path = state / "realtime-binding.json"

    async def run():
        carrier = sidecar.RealtimeSidecarServer(host="127.0.0.1", port=0)
        epoch = carrier._lifecycle_source_epoch
        # A different short status probe cannot undo a verified binding.
        assert carrier._route_tunnel_target_url(requested_path="/yws/desktop") == "ws://127.0.0.1:8777/yws/desktop"
        binding.update(ready=False, authority_state="last_verified", serving_state="recovering",
                       shared_state_write_authorized=False)
        _write(path, binding)
        assert carrier._route_tunnel_target_url(requested_path="/yws/desktop") is None
        with pytest.raises(TimeoutError, match="runtime_binding_unavailable"):
            await carrier._wait_route_tunnel_target(requested_path="/yws/desktop",
                                                    client_done=asyncio.Event(), timeout_s=0.05)
        waiting = asyncio.create_task(carrier._wait_route_tunnel_target(
            requested_path="/yws/desktop", client_done=asyncio.Event(), timeout_s=1))
        runtime.update(runtime_instance_id="rt-b", runtime_port=8778)
        _write(state / "runtime.json", runtime)
        binding.update(ready=True, authority_state="verified", serving_state="ready", shared_state_write_authorized=True)
        _write(path, binding)
        assert carrier._route_tunnel_target_url(requested_path="/yws/desktop") is None
        binding.update(runtime_instance_id="rt-b", runtime_port=8778, observed_at=time.time())
        _write(path, binding)
        assert await waiting == "ws://127.0.0.1:8778/yws/desktop"
        assert carrier._lifecycle_source_epoch == epoch
        runtime["desired_running"] = False
        _write(state / "runtime.json", runtime)
        assert carrier._route_tunnel_target_url(requested_path="/yws/desktop") is None

    asyncio.run(run())


def test_boot_progress_is_bound_to_one_process_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "rt-current")
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    started = time.time()
    publish_runtime_boot_phase("entrypoint")
    state = tmp_path / "state"
    assert read_runtime_boot_progress(state, instance="rt-current", start_at=started)["phase"] == "entrypoint"
    assert read_runtime_boot_progress(state, instance="rt-previous", start_at=started) is None
    publish_runtime_boot_phase("api_start")
    progress = read_runtime_boot_progress(state, instance="rt-current", start_at=started, pid=os.getpid(),
                                          include_history=True)
    assert progress["phase"] == "api_start"
    assert started <= progress["phases"]["entrypoint"] <= progress["phases"]["api_start"]
    assert read_runtime_boot_progress(state, instance="rt-current", start_at=started, pid=os.getpid() + 1) is None


@pytest.mark.parametrize("outcome", ["ready", "cancelled"])
def test_native_registry_rebuild_reports_separate_preparation(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "rt-current")
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    launcher_pid = os.getpid() + 1
    monkeypatch.setattr(runtime_boot_progress, "_runtime_launcher_pid", lambda: launcher_pid)
    state = tmp_path / "state"
    runtime = {"runtime_instance_id": "rt-current", "transition_role": "active", "managed_pid": launcher_pid,
               "last_start_at": time.time(), "managed_alive": True, "desired_running": True, "runtime_api_ready": False}
    publish_runtime_boot_phase("entrypoint")
    publish_runtime_boot_phase("ready")

    def report(sample):
        return sidecar.build_sidecar_lifecycle_report(
            base_dir=tmp_path, transport_snapshot={}, runtime_listener_ready=True,
            source_epoch="sidecar", revision=1, runtime_state=sample,
        )["supervisor"]

    def cancelled():
        supervisor = report(runtime)
        preparation = supervisor["preparation"]
        assert preparation["core"]["phase"] == "ready"
        assert "phases" not in preparation["core"]
        assert preparation["application_registry"]["phase"] == "preparing"
        assert supervisor["runtime"]["runtime_api_ready"] is False
        return outcome == "cancelled"

    navigation = ApplicationRegistryProjection(state).navigation
    store = ApplicationStore(state)
    if outcome == "cancelled":
        with pytest.raises(NavigationProjectionUnavailable, match="rebuild_cancelled"):
            navigation.rebuild(store, cancelled=cancelled)
    else:
        assert navigation.rebuild(store, cancelled=cancelled)["status"] == "ready"

    preparation = report(runtime)["preparation"]
    registry = preparation["application_registry"]
    assert registry["phase"] == outcome
    assert runtime["last_start_at"] <= registry["started_at"] <= registry["observed_at"]
    assert "entrypoint" in read_active_runtime_preparation(state, runtime, include_history=True)["core"]["phases"]
    assert "preparation" not in report({**runtime, "runtime_instance_id": "rt-replacement"})
    assert "preparation" not in report({**runtime, "managed_pid": launcher_pid + 1})
    assert "preparation" not in report({**runtime, "stopping": True})
