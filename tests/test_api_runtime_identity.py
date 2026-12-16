from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import types

import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import Response
from starlette.middleware.gzip import GZipMiddleware

if "y_py" not in sys.modules:
    sys.modules["y_py"] = types.SimpleNamespace(
        YDoc=type("YDoc", (), {}),
        encode_state_vector=lambda *args, **kwargs: b"",
        encode_state_as_update=lambda *args, **kwargs: b"",
        apply_update=lambda *args, **kwargs: None,
    )
if "ypy_websocket.ystore" not in sys.modules:
    ystore_module = types.ModuleType("ypy_websocket.ystore")
    ystore_module.BaseYStore = type("BaseYStore", (), {})
    ystore_module.YDocNotFound = type("YDocNotFound", (Exception,), {})
    sys.modules["ypy_websocket.ystore"] = ystore_module
if "ypy_websocket" not in sys.modules:
    pkg = types.ModuleType("ypy_websocket")
    pkg.ystore = sys.modules["ypy_websocket.ystore"]
    sys.modules["ypy_websocket"] = pkg

from adaos.apps.api import server as api_server
from adaos.apps.api import node_api
from adaos.apps.api.response_work import WorkerGZipMiddleware
from adaos.services.system_model import service as system_model_service


def test_api_compresses_large_json_responses() -> None:
    middleware = [
        item
        for item in api_server.app.user_middleware
        if issubclass(item.cls, GZipMiddleware)
    ]

    assert len(middleware) == 1
    assert middleware[0].cls is WorkerGZipMiddleware
    assert middleware[0].kwargs["minimum_size"] == 1024
    assert middleware[0].kwargs["compresslevel"] == 5


def test_artifact_activation_observation_has_event_timestamp(monkeypatch) -> None:
    published = []
    ctx = types.SimpleNamespace(
        bus=types.SimpleNamespace(publish=published.append),
    )
    monkeypatch.setattr(api_server.time, "time", lambda: 1234.5)

    api_server._publish_artifact_activation_observation(
        ctx,
        {"observation_id": "observation-1", "status": "failed"},
    )

    assert len(published) == 1
    event = published[0]
    assert event.type == "artifact.activation.observed"
    assert event.source == "artifact.activation"
    assert event.ts == 1234.5
    assert event.payload == {
        "observation_id": "observation-1",
        "status": "failed",
    }


def test_current_node_object_does_not_enter_diagnostic_io(monkeypatch) -> None:
    monkeypatch.setattr(
        system_model_service,
        "load_config",
        lambda: types.SimpleNamespace(
            node_id="hub-identity",
            subnet_id="subnet-identity",
            role="hub",
            node_names=["homepoint"],
            primary_node_name="homepoint",
            owner_id="owner-identity",
        ),
    )
    monkeypatch.setattr(system_model_service, "route_info", lambda _role: ("hub", None))
    monkeypatch.setattr(
        system_model_service,
        "runtime_lifecycle_snapshot",
        lambda: {"node_state": "ready", "draining": False},
    )
    monkeypatch.setattr(system_model_service, "is_ready", lambda: True)

    def _unexpected_diagnostic_io(*_args, **_kwargs):
        raise AssertionError("canonical node identity must not load runtime diagnostics")

    monkeypatch.setattr(system_model_service, "runtime_environment_payload", _unexpected_diagnostic_io)
    monkeypatch.setattr(system_model_service, "current_base_dir", _unexpected_diagnostic_io)
    monkeypatch.setattr(system_model_service, "_node_status_supervisor_runtime", _unexpected_diagnostic_io)
    monkeypatch.setattr(system_model_service, "_node_status_sidecar_runtime", _unexpected_diagnostic_io)

    node = system_model_service.current_node_object()

    assert node.id == "hub:hub-identity"
    assert node.status == "online"


def test_dev_api_serve_ignores_stale_supervisor_runtime(tmp_path, monkeypatch) -> None:
    runtime_path = tmp_path / "state" / "supervisor" / "runtime.json"
    runtime_path.parent.mkdir(parents=True)
    runtime_path.write_text(
        json.dumps({"runtime_url": "http://127.0.0.1:8778", "pid": 23964}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ADAOS_RUNTIME_LAUNCH_MODE", "api_serve")
    monkeypatch.delenv("ADAOS_SUPERVISOR_ENABLED", raising=False)
    monkeypatch.setattr(system_model_service, "read_core_update_status", lambda: {})

    payload = system_model_service._node_status_supervisor_runtime(tmp_path)

    assert payload["available"] is False
    assert payload["enabled"] is False
    assert payload["stale_runtime_ignored"] is True
    assert payload["runtime"] == {}
    assert payload["runtime_url"] is None


def test_ping_discovery_binds_node_and_root_zone_without_exposing_credentials(monkeypatch) -> None:
    config = types.SimpleNamespace(node_id="node-1", subnet_id="sn_test", zone_id="RU", owner_token="private")
    monkeypatch.setattr(api_server, "get_ctx", lambda: types.SimpleNamespace(config=config))

    payload = asyncio.run(api_server.ping())

    assert payload["node_id"] == "node-1"
    assert payload["subnet_id"] == "sn_test"
    assert payload["root_zone_id"] == "ru"
    assert "private" not in json.dumps(payload)
    assert "owner_token" not in payload


def test_ping_remains_available_before_node_context_initialization(monkeypatch) -> None:
    def unavailable():
        raise RuntimeError("context initializing")
    monkeypatch.setattr(api_server, "get_ctx", unavailable)

    payload = asyncio.run(api_server.ping())

    assert payload["ok"] is True
    assert "node_id" not in payload


def test_checkout_ping_does_not_read_unrelated_slot_state(monkeypatch) -> None:
    from adaos import build_info

    monkeypatch.setenv("ADAOS_SUPERVISOR_SOURCE_MODE", "checkout")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "rt-checkout")
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    calls = []
    monkeypatch.setattr(api_server, "active_slot", lambda: calls.append("slot") or "B")
    monkeypatch.setattr(build_info, "_active_slot_manifest", lambda: calls.append("manifest") or {})
    payload = asyncio.run(api_server.ping())
    assert payload["runtime"]["slot"] is None
    assert payload["runtime"]["source"]["mode"] == "checkout"
    assert payload["runtime"]["runtime_instance_id"] == "rt-checkout"
    assert payload["runtime"]["shared_state_write_authorized"] is True
    assert calls == []


def test_ping_exposes_runtime_identity_for_candidate(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "rt-b-c-12345678")
    monkeypatch.setenv("ADAOS_ACTIVE_CORE_SLOT", "B")
    monkeypatch.setenv("ADAOS_RUNTIME_PORT", "8778")
    monkeypatch.setattr(
        api_server.app.state,
        "runtime_boot_readiness",
        {"state": "starting", "ready": False, "started_at": 1.0, "completed_at": None},
        raising=False,
    )

    payload = asyncio.run(api_server.ping())

    assert payload["ok"] is True
    assert payload["service"] == "adaos-runtime"
    assert payload["runtime"]["transition_role"] == "candidate"
    assert payload["runtime"]["runtime_instance_id"] == "rt-b-c-12345678"
    assert payload["runtime"]["slot"] == "B"
    assert payload["runtime"]["runtime_port"] == 8778
    assert payload["runtime"]["admin_mutation_allowed"] is False
    assert payload["readiness"]["ready"] is False


def test_boot_sequence_readiness_changes_only_after_boot_completes(monkeypatch) -> None:
    release = asyncio.Event()

    async def _boot(_app) -> None:
        await release.wait()

    monkeypatch.setattr(api_server, "run_boot_sequence", _boot)

    async def _run() -> tuple[dict, dict]:
        task = asyncio.create_task(api_server._run_boot_sequence_logged(api_server.app))
        await asyncio.sleep(0)
        starting = api_server._runtime_boot_readiness_payload()
        release.set()
        await task
        return starting, api_server._runtime_boot_readiness_payload()

    starting, ready = asyncio.run(_run())

    assert starting["state"] == "starting"
    assert starting["ready"] is False
    assert ready["state"] == "ready"
    assert ready["ready"] is True
    assert ready["completed_at"] >= ready["started_at"]


def test_candidate_defers_post_boot_migration_until_promotion(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setattr(api_server.app.state, "runtime_boot_task", None, raising=False)
    monkeypatch.setattr(
        api_server.app.state,
        "runtime_boot_readiness",
        {"state": "ready", "ready": True, "started_at": 1.0, "completed_at": 2.0},
        raising=False,
    )
    monkeypatch.setattr(api_server.app.state, "skill_runtime_migration_started", False, raising=False)
    monkeypatch.setattr(
        api_server.app.state,
        "skill_runtime_migration_deferred_for_promotion",
        False,
        raising=False,
    )

    payload = asyncio.run(
        api_server._start_post_boot_skill_runtime_migration(
            api_server.app,
            reason="test.post_boot",
        )
    )

    assert payload == {"ok": True, "started": False, "reason": "candidate_deferred"}
    assert api_server.app.state.skill_runtime_migration_started is False
    assert api_server.app.state.skill_runtime_migration_deferred_for_promotion is True


def test_post_boot_migration_does_not_mark_rejected_worker_as_started(monkeypatch) -> None:
    import adaos.services.core_slots as core_slots
    import adaos.services.skill.runtime_migration_worker as migration_worker

    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_TESTING", "1")
    monkeypatch.setattr(api_server.app.state, "runtime_boot_task", None, raising=False)
    monkeypatch.setattr(
        api_server.app.state,
        "runtime_boot_readiness",
        {"state": "ready", "ready": True, "started_at": 1.0, "completed_at": 2.0},
        raising=False,
    )
    monkeypatch.setattr(api_server.app.state, "skill_runtime_migration_started", False, raising=False)
    monkeypatch.setattr(api_server.app.state, "skill_runtime_migration_starting", False, raising=False)
    monkeypatch.setattr(
        core_slots,
        "active_slot_manifest",
        lambda: {"skill_runtime_migration": {"deferred": True, "background_required": True}},
    )

    async def _rejected(*_args, **_kwargs):
        return {"ok": True, "accepted": False, "retryable": True, "reason": "global_migration_running"}

    monkeypatch.setattr(migration_worker, "start_background_migration", _rejected)

    payload = asyncio.run(
        api_server._start_post_boot_skill_runtime_migration(
            api_server.app,
            reason="test.post_boot",
        )
    )

    assert payload["started"] is False
    assert payload["reason"] == "global_migration_running"
    assert api_server.app.state.skill_runtime_migration_started is False
    assert api_server.app.state.skill_runtime_migration_starting is False


def test_post_boot_migration_retries_until_core_update_is_terminal(monkeypatch, tmp_path) -> None:
    import adaos.services.core_slots as core_slots
    import adaos.services.skill.runtime_migration_worker as migration_worker

    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_TESTING", "1")
    monkeypatch.setattr(api_server.app.state, "runtime_boot_task", None, raising=False)
    monkeypatch.setattr(
        api_server.app.state,
        "runtime_boot_readiness",
        {"state": "ready", "ready": True, "started_at": 1.0, "completed_at": 2.0},
        raising=False,
    )
    monkeypatch.setattr(api_server.app.state, "skill_runtime_migration_started", False, raising=False)
    monkeypatch.setattr(api_server.app.state, "skill_runtime_migration_starting", False, raising=False)
    monkeypatch.setattr(
        core_slots,
        "active_slot_manifest",
        lambda: {"skill_runtime_migration": {"deferred": True, "background_required": True}},
    )
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(paths=types.SimpleNamespace(workspace_dir=lambda: tmp_path)),
    )
    calls = 0

    async def _eventually_accepted(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"ok": True, "accepted": False, "retryable": True, "reason": "core_update_active"}
        return {"ok": True, "accepted": True, "status": {"state": "scheduled"}}

    async def _no_delay(_seconds: float) -> None:
        return None

    monkeypatch.setattr(migration_worker, "start_background_migration", _eventually_accepted)
    monkeypatch.setattr(api_server.asyncio, "sleep", _no_delay)

    payload = asyncio.run(
        api_server._start_post_boot_skill_runtime_migration(
            api_server.app,
            reason="core_update_post_boot",
        )
    )

    assert payload["started"] is True
    assert calls == 2


@pytest.mark.parametrize(
    ("workspace_lock_present", "expected_sync_workspace"),
    [(False, True), (True, False)],
)
def test_post_boot_migration_syncs_legacy_sparse_workspace(
    monkeypatch,
    tmp_path,
    workspace_lock_present: bool,
    expected_sync_workspace: bool,
) -> None:
    import adaos.services.core_slots as core_slots
    import adaos.services.skill.runtime_migration_worker as migration_worker

    if workspace_lock_present:
        lock_path = tmp_path / ".adaos" / "workspace.lock.json"
        lock_path.parent.mkdir(parents=True)
        lock_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_TESTING", "1")
    monkeypatch.setattr(api_server.app.state, "runtime_boot_task", None, raising=False)
    monkeypatch.setattr(
        api_server.app.state,
        "runtime_boot_readiness",
        {"state": "ready", "ready": True, "started_at": 1.0, "completed_at": 2.0},
        raising=False,
    )
    monkeypatch.setattr(api_server.app.state, "skill_runtime_migration_started", False, raising=False)
    monkeypatch.setattr(api_server.app.state, "skill_runtime_migration_starting", False, raising=False)
    monkeypatch.setattr(
        core_slots,
        "active_slot_manifest",
        lambda: {"skill_runtime_migration": {"deferred": True, "background_required": True}},
    )
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(paths=types.SimpleNamespace(workspace_dir=lambda: tmp_path)),
    )
    calls: list[dict] = []

    async def _accepted(*_args, **kwargs):
        calls.append(dict(kwargs))
        return {"ok": True, "accepted": True, "status": {"state": "scheduled"}}

    monkeypatch.setattr(migration_worker, "start_background_migration", _accepted)

    payload = asyncio.run(
        api_server._start_post_boot_skill_runtime_migration(
            api_server.app,
            reason="test.post_boot",
        )
    )

    assert payload["started"] is True
    assert calls[0]["sync_workspace"] is expected_sync_workspace


def test_background_boot_defaults_to_supervisor_or_autostart(monkeypatch) -> None:
    monkeypatch.delenv("ADAOS_RUNTIME_BACKGROUND_BOOT", raising=False)
    monkeypatch.delenv("ADAOS_SUPERVISOR_ENABLED", raising=False)
    monkeypatch.delenv("ADAOS_AUTOSTART_MODE", raising=False)

    assert api_server._background_boot_enabled() is False

    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    assert api_server._background_boot_enabled() is True

    monkeypatch.delenv("ADAOS_SUPERVISOR_ENABLED", raising=False)
    monkeypatch.setenv("ADAOS_AUTOSTART_MODE", "true")
    assert api_server._background_boot_enabled() is True


def test_background_boot_explicit_env_overrides_managed_mode(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setenv("ADAOS_AUTOSTART_MODE", "1")

    monkeypatch.setenv("ADAOS_RUNTIME_BACKGROUND_BOOT", "0")
    assert api_server._background_boot_enabled() is False

    monkeypatch.setenv("ADAOS_RUNTIME_BACKGROUND_BOOT", "yes")
    assert api_server._background_boot_enabled() is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_type", "flag", "send_status", "expected"),
    [
        ("dev", "1", 202, api_server.ReadinessStatus.UNKNOWN),
        ("development", "yes", 202, api_server.ReadinessStatus.UNKNOWN),
        ("dev", None, 202, api_server.ReadinessStatus.READY),
        ("dev", "0", 202, api_server.ReadinessStatus.READY),
        ("prod", "1", 202, api_server.ReadinessStatus.READY),
        ("prod", "1", 503, api_server.ReadinessStatus.DEGRADED),
    ],
)
async def test_local_refresh_can_omit_telegram_startup_notice_without_claiming_delivery(
    monkeypatch, env_type, flag, send_status, expected,
) -> None:
    import requests

    if flag is None:
        monkeypatch.delenv("ADAOS_LOCAL_CORE_REFRESH_SILENT_BOOT", raising=False)
    else:
        monkeypatch.setenv("ADAOS_LOCAL_CORE_REFRESH_SILENT_BOOT", flag)
    # The serving runtime's explicit environment wins over a shell default.
    monkeypatch.setenv("ENV_TYPE", "dev")
    sessions = []
    sent = []
    readiness = []

    class Session:
        def __init__(self):
            sessions.append(self)
            self.trust_env = True

        def post(self, url, *, json, timeout):
            assert self.trust_env is False
            sent.append((url, json, timeout))
            return types.SimpleNamespace(status_code=send_status, text="")

        def close(self):
            pass

    monkeypatch.setattr(requests, "Session", Session)
    monkeypatch.setattr(api_server, "load_subnet_alias", lambda **_kwargs: "Test Hub")
    monkeypatch.setattr(api_server, "display_subnet_alias", lambda alias, _subnet: alias)
    monkeypatch.setattr(
        api_server, "set_integration_readiness",
        lambda name, **signal: readiness.append((name, signal)),
    )
    await api_server._observe_telegram_startup_delivery(
        FastAPI(),
        settings=types.SimpleNamespace(env_type=env_type, default_hub=None),
        subnet_id="sn-test",
        api_base="https://root.invalid",
        link_url="https://root.invalid/io/tg/pair/link",
    )

    assert len(readiness) == 1
    name, signal = readiness[0]
    assert name == "telegram"
    assert signal["status"] is expected
    if expected is api_server.ReadinessStatus.UNKNOWN:
        assert sessions == []
        assert sent == []
        assert signal["details"]["binding_validated"] is True
        assert signal["details"]["delivery_validated"] is False
        assert signal["details"]["startup_notice"] == "suppressed"
    else:
        assert len(sessions) == len(sent) == 1
        url, payload, timeout = sent[0]
        assert url == "https://root.invalid/io/tg/send"
        assert payload["hub_id"] == "sn-test"
        assert payload["text"].startswith("[Test Hub]: ")
        assert timeout == (1.5, 1.5)
        assert signal["details"]["status"] == send_status


def test_runtime_retire_shutdown_skips_subnet_lifecycle(monkeypatch) -> None:
    emitted: list[str] = []

    async def _emit(event_type: str, _payload: dict, *, drain_timeout: float) -> bool:
        emitted.append(event_type)
        return True

    monkeypatch.setattr(api_server, "request_drain", lambda **_kwargs: None)
    monkeypatch.setattr(api_server, "_emit_shutdown_event", _emit)
    monkeypatch.setattr(api_server, "_write_runtime_profile_shutdown_debug", lambda _payload: None)
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn_test")),
    )
    monkeypatch.setattr(api_server.app.state, "shutdown_requested", False, raising=False)
    monkeypatch.setattr(api_server.app.state, "shutdown_reason", "signal", raising=False)
    monkeypatch.setattr(api_server.app.state, "shutdown_drain_timeout", 5.0, raising=False)
    monkeypatch.setattr(api_server.app.state, "shutdown_lifecycle_scope", "subnet", raising=False)
    monkeypatch.setattr(api_server.app.state, "shutdown_stopping_emitted", False, raising=False)
    background = BackgroundTasks()

    response = asyncio.run(
        api_server.admin_shutdown(
            api_server.ShutdownRequest(
                reason="supervisor.fast_cutover.old_active_stop",
                drain_timeout_sec=5.0,
                signal_delay_sec=0.25,
                lifecycle_scope="runtime_retire",
            ),
            background,
        )
    )

    assert response.accepted is True
    assert str(response.shutdown_request_id).startswith("api.shutdown.")
    assert api_server.app.state.shutdown_request_id == response.shutdown_request_id
    assert emitted == []
    assert api_server.app.state.shutdown_lifecycle_scope == "runtime_retire"
    assert api_server.app.state.shutdown_stopping_emitted is True
    assert len(background.tasks) == 1


def test_application_registry_start_rejects_supervisor_forced_stop_marker(
    monkeypatch, tmp_path,
) -> None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    state_dir = tmp_path / "node-state"
    service = ApplicationRegistryProjection(state_dir)
    previous_epoch = service.start_epoch(runtime_instance_id="runtime.forced")
    service.seal_epoch(previous_epoch["epoch_id"], shutdown_request_id="shutdown.forced")
    marker = tmp_path / "supervisor" / "application-registry-forced-stop.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps({
            "schema": "adaos.supervisor.forced_runtime_stop.v1",
            "runtime_instance_id": "runtime.forced",
            "stage": "forced_kill",
            "reason": "test.forced_stop",
            "marked_at": 10.0,
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ADAOS_RUNTIME_FORCED_STOP_MARKER", str(marker))
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(
            paths=types.SimpleNamespace(state_dir=lambda: str(state_dir)),
        ),
    )
    monkeypatch.setattr(
        api_server,
        "_runtime_identity_public_payload",
        lambda: {"runtime_instance_id": "runtime.next"},
    )

    startup = api_server._start_application_registry_projection_epoch(FastAPI())
    runtime_start_trust = ApplicationRegistryProjection(state_dir).runtime_start_snapshot_trust_state()
    diagnostics = ApplicationRegistryProjection(state_dir).diagnostics()

    assert startup["previous_snapshot_trust"]["trusted_snapshot"] is False
    assert startup["previous_snapshot_trust"]["reason"] == "supervisor_forced_termination"
    assert startup["previous_snapshot_trust"]["supervisor_forced_stop"]["stage"] == "forced_kill"
    assert runtime_start_trust["trusted_snapshot"] is False
    assert runtime_start_trust["reason"] == "supervisor_forced_termination"
    assert diagnostics["startup_status"] == "untrusted_rebuild"
    assert diagnostics["startup_status_reason"] == "supervisor_forced_termination"
    assert diagnostics["runtime_start_snapshot_trust"]["projection_status"] == "untrusted_rebuild"
    assert diagnostics["runtime_start_snapshot_trust"]["reason"] == "supervisor_forced_termination"
    assert marker.exists() is False


@pytest.mark.parametrize("later_stop_during_startup", [False, True])
def test_registry_start_preserves_forced_stop_witnesses_for_both_runtimes(
    monkeypatch, tmp_path, later_stop_during_startup,
) -> None:
    from adaos.apps import supervisor
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))
    marker = tmp_path / "supervisor" / "application-registry-forced-stop.json"
    monkeypatch.setenv("ADAOS_RUNTIME_FORCED_STOP_MARKER", str(marker))
    monkeypatch.setattr(supervisor, "_runtime_forced_stop_marker_path", lambda: marker)
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8777, token=None)
    service = ApplicationRegistryProjection(tmp_path / "state")
    predecessor = service.start_epoch(runtime_instance_id="runtime.previous")
    service.seal_epoch(predecessor["epoch_id"], shutdown_request_id="shutdown.previous")
    monkeypatch.setattr(api_server, "_application_registry_projection_service", lambda: service)
    monkeypatch.setattr(api_server, "_runtime_identity_public_payload", lambda: {"runtime_instance_id": "runtime.next"})

    def mark(instance, stage):
        manager._record_forced_runtime_stop_marker(reason="test.forced_stop", stage=stage,
            proc=types.SimpleNamespace(pid=101, _adaos_runtime_instance_id=instance))

    mark("runtime.previous", "forced_kill")
    if later_stop_during_startup:
        start_epoch = service.start_epoch

        def mark_then_start(**kwargs):
            mark("runtime.next", "forced_terminate")
            return start_epoch(**kwargs)

        monkeypatch.setattr(service, "start_epoch", mark_then_start)
    else:
        mark("runtime.next", "forced_terminate")

    startup = api_server._start_application_registry_projection_epoch(FastAPI())
    prior = startup["previous_snapshot_trust"]
    assert prior["reason"] == "supervisor_forced_termination"
    assert prior["supervisor_forced_stop"]["runtime_instance_id"] == "runtime.previous"
    assert prior["supervisor_forced_stop"]["stage"] == "forced_kill"
    assert json.loads(marker.read_text(encoding="utf-8"))["runtime_instance_id"] == "runtime.next"


def test_serving_core_requires_current_registry_even_if_epoch_open_fails(monkeypatch):
    from adaos.services.agent_context import get_ctx

    app = FastAPI()
    app.state.ctx = get_ctx()
    assert app.state.ctx.application_registry_profile_required is False

    def unavailable():
        raise OSError("controlled projection open failure")

    monkeypatch.setattr(api_server, "_application_registry_projection_service", unavailable)
    with pytest.raises(OSError, match="controlled projection open failure"):
        api_server._start_application_registry_projection_epoch(app)
    assert app.state.ctx.application_registry_profile_required is True


@pytest.mark.parametrize("transition_role", ["candidate", "active"])
def test_passive_runtime_preserves_the_predecessors_registry_proof(monkeypatch, tmp_path, transition_role):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    service = ApplicationRegistryProjection(tmp_path / "state")
    predecessor = service.start_epoch(runtime_instance_id="runtime.old")
    service.seal_epoch(predecessor["epoch_id"], shutdown_request_id="shutdown.previous")
    marker = tmp_path / "forced-stop.json"
    marker.write_text(json.dumps({
        "schema": "adaos.supervisor.forced_runtime_stop.v1", "runtime_instance_id": "runtime.old",
        "stage": "forced_kill", "reason": "test.passive_registry", "marked_at": 10.0,
    }), encoding="utf-8")
    monkeypatch.setenv("ADAOS_RUNTIME_FORCED_STOP_MARKER", str(marker))
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", transition_role)
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "0")
    monkeypatch.setattr(api_server, "_application_registry_projection_service", lambda: service)
    monkeypatch.setattr(api_server, "_runtime_identity_public_payload", lambda: {"runtime_instance_id": "runtime.next"})
    app = FastAPI()
    app.state.ctx = types.SimpleNamespace(application_registry_profile_required=False)

    assert api_server._start_application_registry_projection_epoch(app) is None
    assert app.state.ctx.application_registry_profile_required and marker.exists()
    assert service.latest_epoch()["epoch_id"] == predecessor["epoch_id"]
    assert service.snapshot_trust_state()["trusted_snapshot"]

    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    committed = api_server._start_application_registry_projection_epoch(app)
    assert committed["epoch"]["runtime_instance_id"] == "runtime.next"
    assert committed["previous_snapshot_trust"]["reason"] == "supervisor_forced_termination"
    assert not marker.exists()


def test_application_registry_start_reports_a_snapshot_discarded_after_preflight(monkeypatch, tmp_path):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    service = ApplicationRegistryProjection(tmp_path)
    epoch_id = service.start_epoch(runtime_instance_id="runtime.previous")["epoch_id"]
    service.seal_epoch(epoch_id)
    start_epoch = service.start_epoch

    def discard_then_start(**kwargs):
        assert kwargs["previous_snapshot_trust"]["trusted_snapshot"] is True
        assert service.discard_snapshot(epoch_id)["status"] == "discarded"
        return start_epoch(**kwargs)

    monkeypatch.setattr(service, "start_epoch", discard_then_start)
    monkeypatch.setattr(api_server, "_application_registry_projection_service", lambda: service)
    monkeypatch.setattr(api_server, "_runtime_identity_public_payload", lambda: {"runtime_instance_id": "runtime.next"})
    monkeypatch.delenv("ADAOS_RUNTIME_FORCED_STOP_MARKER", raising=False)
    app = FastAPI()
    startup = api_server._start_application_registry_projection_epoch(app)
    persisted = service.runtime_start_snapshot_trust_state()

    assert startup["previous_snapshot_trust"]["trusted_snapshot"] is False
    assert startup["previous_snapshot_trust"]["reason"] == persisted["reason"] == "discarded_by_operator"
    assert app.state.application_registry_projection_previous_snapshot_trust == startup["previous_snapshot_trust"]
    assert persisted["projection_status"] == "untrusted_rebuild"


def test_application_registry_start_consumes_stale_forced_stop_marker_without_distrust(
    monkeypatch, tmp_path,
) -> None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    state_dir = tmp_path / "node-state"
    service = ApplicationRegistryProjection(state_dir)
    previous_epoch = service.start_epoch(runtime_instance_id="runtime.previous")
    service.seal_epoch(previous_epoch["epoch_id"], shutdown_request_id="shutdown.previous")
    marker = tmp_path / "supervisor" / "application-registry-forced-stop.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps({
            "schema": "adaos.supervisor.forced_runtime_stop.v1",
            "runtime_instance_id": "runtime.older",
            "stage": "forced_terminate",
            "reason": "test.stale_marker",
            "marked_at": 10.0,
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("ADAOS_RUNTIME_FORCED_STOP_MARKER", str(marker))
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(
            paths=types.SimpleNamespace(state_dir=lambda: str(state_dir)),
        ),
    )
    monkeypatch.setattr(
        api_server,
        "_runtime_identity_public_payload",
        lambda: {"runtime_instance_id": "runtime.next"},
    )

    startup = api_server._start_application_registry_projection_epoch(FastAPI())
    runtime_start_trust = ApplicationRegistryProjection(state_dir).runtime_start_snapshot_trust_state()

    assert startup["previous_snapshot_trust"]["trusted_snapshot"] is True
    assert runtime_start_trust["trusted_snapshot"] is True
    assert marker.exists() is False


def test_shutdown_request_defaults_to_subnet_lifecycle() -> None:
    assert api_server.ShutdownRequest().lifecycle_scope == "subnet"


def test_admin_lifecycle_exposes_delayed_verification_worker(monkeypatch) -> None:
    monkeypatch.setattr(api_server, "runtime_lifecycle_snapshot", lambda: {"node_state": "ready"})
    monkeypatch.setattr(
        api_server,
        "_runtime_identity_public_payload",
        lambda: {"runtime_instance_id": "rt-test"},
    )

    async def _probe() -> dict:
        task = asyncio.create_task(asyncio.sleep(60))
        monkeypatch.setattr(
            api_server.app.state,
            "artifact_delayed_verification_task",
            task,
            raising=False,
        )
        try:
            return await api_server.admin_lifecycle()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    payload = asyncio.run(_probe())

    assert payload["artifact_delayed_verification"] == {
        "status": "running",
        "poll_seconds": api_server._artifact_observation_poll_seconds(),
    }


def test_node_status_exposes_runtime_environment(monkeypatch) -> None:
    monkeypatch.setattr(
        system_model_service,
        "runtime_environment_payload",
        lambda: {
            "envType": "dev",
            "mode": "dev",
            "debug": True,
            "source": "settings.env_type",
        },
    )

    payload = node_api._node_status_payload()

    assert payload["environment"]["envType"] == "dev"
    assert payload["environment"]["debug"] is True
    assert payload["runtime"]["environment"]["envType"] == "dev"


def test_node_status_probe_profile_avoids_diagnostic_payload(monkeypatch) -> None:
    probe_payload = {
        "node_id": "hub-1",
        "subnet_id": "sn-1",
        "role": "hub",
        "ready": True,
        "status_profile": "probe",
        "runtime": {"runtime_url": "http://127.0.0.1:8777"},
        "environment": {"envType": "prod"},
    }

    def _unexpected_diagnostic_payload():
        raise AssertionError("probe status must not build diagnostic status")

    monkeypatch.setattr(node_api, "_node_status_payload", _unexpected_diagnostic_payload)
    monkeypatch.setattr(node_api, "current_node_probe_status_payload", lambda: probe_payload)

    payload = asyncio.run(node_api.node_status(diagnostics=False, profile="probe")).model_dump()

    assert payload["status_profile"] == "probe"
    assert payload["node_id"] == "hub-1"
    assert payload["runtime"] == {"runtime_url": "http://127.0.0.1:8777"}
    assert len(json.dumps(payload).encode("utf-8")) < 2 * 1024


def test_current_node_probe_status_uses_live_state_without_supervisor_or_sidecar_io(monkeypatch) -> None:
    monkeypatch.setattr(
        system_model_service,
        "current_node_identity_status_payload",
        lambda: {
            "node_id": "hub-1",
            "subnet_id": "sn-1",
            "role": "hub",
            "ready": True,
            "node_state": "ready",
        },
    )
    monkeypatch.setattr(system_model_service, "runtime_port_http_base_from_env", lambda: "http://127.0.0.1:8778")
    monkeypatch.setattr(system_model_service, "runtime_environment_payload", lambda: {"envType": "prod"})

    def _unexpected_diagnostic_io(*_args, **_kwargs):
        raise AssertionError("probe status must not read supervisor or sidecar diagnostics")

    monkeypatch.setattr(system_model_service, "_node_status_supervisor_runtime", _unexpected_diagnostic_io)
    monkeypatch.setattr(system_model_service, "_node_status_sidecar_runtime", _unexpected_diagnostic_io)

    payload = system_model_service.current_node_probe_status_payload()

    assert payload["status_profile"] == "probe"
    assert payload["runtime"]["runtime_url"] == "http://127.0.0.1:8778"
    assert payload["runtime"]["runtime_state"] == "ready"


def test_node_status_push_excludes_recursive_diagnostics(monkeypatch) -> None:
    full_payload = {
        "node_id": "hub-1",
        "subnet_id": "sn-1",
        "role": "hub",
        "ready": True,
        "environment": {"envType": "dev"},
        "runtime": {
            "environment": {"envType": "dev"},
            "supervisor_available": True,
            "supervisor_runtime": {
                "available": True,
                "status": {
                    "state": "preparing",
                    "phase": "prewarm",
                    "action": "update",
                    "planned_reason": "minimum_update_period",
                    "candidate_prewarm_state": "ready",
                    "manifest": {"history": "x" * (300 * 1024)},
                },
                "attempt": {
                    "state": "recovering",
                    "target_version": "0.1.817",
                    "planned_reason": "minimum_update_period",
                    "last_status": {"incident_history": "x" * (300 * 1024)},
                },
                "runtime": {
                    "runtime_state": "ready",
                    "managed_alive": True,
                    "monitor": {"history": "x" * (300 * 1024)},
                },
            },
            "sidecar_runtime": {
                "status": "ready",
                "session_state": "remote_active",
                "last_diag": {"history": "x" * (300 * 1024)},
            },
            "service_skills": {
                "schema": "adaos.skill_service_supervisor.runtime.v1",
                "state": "running",
                "initialized": True,
                "discovered_count": 6,
                "tasks": {
                    "health": {"state": "failed", "error_type": "RuntimeError", "error": "health loop stopped"},
                    "watchdog": {"state": "running"},
                },
                "distributed": [
                    {
                        "skill": "media_library_agent",
                        "process_running": True,
                        "health_ok": True,
                        "health_source": "http",
                        "membership": {
                            "enabled": True,
                            "ok": True,
                            "state": "reported",
                            "group_id": "media-library-home",
                            "authority": "hub",
                            "observed_at": "2026-08-21T09:00:00+00:00",
                            "private": "drop-me",
                        },
                    }
                ],
                "private": {"history": "x" * (300 * 1024)},
            },
            "core_update_status": {
                "state": "preparing",
                "phase": "prewarm",
                "candidate_prewarm_state": "ready",
                "manifest": {"history": "x" * (300 * 1024)},
            },
        },
    }
    monkeypatch.setattr(system_model_service, "current_node_status_payload", lambda: full_payload)

    payload = system_model_service.current_node_status_push_payload(updated_at=1.0)

    assert payload["runtime"]["supervisor_runtime"]["attempt"] == {
        "state": "recovering",
        "target_version": "0.1.817",
        "planned_reason": "minimum_update_period",
    }
    assert payload["runtime"]["supervisor_runtime"]["status"] == {
        "state": "preparing",
        "phase": "prewarm",
        "action": "update",
        "planned_reason": "minimum_update_period",
        "candidate_prewarm_state": "ready",
    }
    assert payload["runtime"]["supervisor_runtime"]["runtime"] == {
        "managed_alive": True,
        "runtime_state": "ready",
    }
    assert payload["runtime"]["sidecar_runtime"] == {
        "status": "ready",
        "session_state": "remote_active",
    }
    assert payload["runtime"]["service_skills"] == {
        "schema": "adaos.skill_service_supervisor.runtime.v1",
        "state": "running",
        "initialized": True,
        "discovered_count": 6,
        "tasks": {
            "health": {
                "state": "failed",
                "error_type": "RuntimeError",
                "error": "health loop stopped",
            },
            "watchdog": {"state": "running"},
        },
        "distributed": [
            {
                "skill": "media_library_agent",
                "process_running": True,
                "health_ok": True,
                "health_source": "http",
                "membership": {
                    "enabled": True,
                    "ok": True,
                    "state": "reported",
                    "group_id": "media-library-home",
                    "authority": "hub",
                    "observed_at": "2026-08-21T09:00:00+00:00",
                },
            }
        ],
    }
    assert payload["runtime"]["core_update_status"] == {
        "state": "preparing",
        "phase": "prewarm",
        "candidate_prewarm_state": "ready",
    }
    assert payload["_meta"] == {
        "projection": "adaos.node_status.transport.v1",
        "diagnostics_truncated": True,
    }
    assert len(json.dumps(payload).encode("utf-8")) < 32 * 1024


def test_node_status_overlays_fresh_sidecar_runtime(monkeypatch) -> None:
    fresh_sidecar = {
        "enabled": True,
        "status": "ready",
        "route_tunnel_contract": {
            "ws": {"current_owner": "sidecar", "handoff_ready": True},
            "yws": {"current_owner": "sidecar", "handoff_ready": True},
        },
    }

    monkeypatch.setattr(
        system_model_service,
        "_node_status_supervisor_runtime",
        lambda _base_dir: {
            "available": True,
            "runtime": {
                "runtime_state": "ready",
                "sidecar": {"enabled": False, "status": "stale"},
            },
            "status": {},
        },
    )
    monkeypatch.setattr(
        system_model_service,
        "sidecar_runtime_snapshot",
        lambda **_kwargs: fresh_sidecar,
    )

    payload = node_api._node_status_payload()

    assert payload["runtime"]["sidecar_runtime"] == fresh_sidecar
    supervisor_runtime = payload["runtime"]["supervisor_runtime"]
    assert supervisor_runtime["runtime"]["sidecar"] == fresh_sidecar
    assert supervisor_runtime["runtime"]["sidecar_source"] == "reliability.sidecar_runtime_snapshot"


def test_node_status_endpoint_defaults_to_bounded_projection(monkeypatch) -> None:
    full_payload = {
        "node_id": "hub-1",
        "subnet_id": "sn-1",
        "role": "hub",
        "ready": True,
        "runtime": {
            "supervisor_available": True,
            "supervisor_runtime": {
                "available": True,
                "status": {
                    "state": "preparing",
                    "phase": "prewarm",
                    "manifest": {"history": "x" * (300 * 1024)},
                },
                "attempt": {"state": "active", "last_status": {"history": "x" * (300 * 1024)}},
                "runtime": {"runtime_url": "http://127.0.0.1:8778", "runtime_state": "ready"},
            },
            "core_update_status": {
                "state": "preparing",
                "manifest": {"history": "x" * (300 * 1024)},
            },
        },
        "environment": {"envType": "dev"},
    }
    monkeypatch.setattr(node_api, "_node_status_payload", lambda: full_payload)

    compact = asyncio.run(node_api.node_status(diagnostics=False)).model_dump()
    full = asyncio.run(node_api.node_status(diagnostics=True)).model_dump()

    assert compact["runtime"]["supervisor_runtime"]["status"] == {
        "state": "preparing",
        "phase": "prewarm",
    }
    assert compact["runtime"]["supervisor_runtime"]["attempt"] == {"state": "active"}
    assert len(json.dumps(compact).encode("utf-8")) < 32 * 1024
    assert full["runtime"]["supervisor_runtime"]["status"]["manifest"]["history"]


def test_subnet_identity_is_distinct_from_hub_node_identity(monkeypatch) -> None:
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(
            config=types.SimpleNamespace(
                subnet_id="sn_92ffc943",
                node_names=["homepoint"],
                primary_node_name="homepoint",
            )
        ),
    )
    monkeypatch.setattr(
        api_server,
        "load_subnet_alias",
        lambda *, subnet_id=None: "ruhub" if subnet_id == "sn_92ffc943" else None,
    )

    payload = asyncio.run(api_server.get_alias())

    assert payload == {
        "ok": True,
        "schema": "adaos.subnet.identity.v1",
        "subnet_id": "sn_92ffc943",
        "subnet_names": ["ruhub"],
        "primary_subnet_name": "ruhub",
        "alias": "ruhub",
    }
    assert "node_names" not in payload
    assert "primary_node_name" not in payload


def test_set_subnet_alias_acknowledges_durable_identity_before_projection(monkeypatch) -> None:
    saved: list[tuple[str, str]] = []
    bus = types.SimpleNamespace(publish=lambda _event: None)
    config = types.SimpleNamespace(subnet_id="sn_92ffc943")
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=config, bus=bus),
    )
    monkeypatch.setattr(
        api_server,
        "save_subnet_alias",
        lambda alias, *, subnet_id=None: saved.append((alias, subnet_id)),
    )
    monkeypatch.setattr(
        api_server,
        "load_subnet_alias",
        lambda *, subnet_id=None: "ruhub" if subnet_id == "sn_92ffc943" else None,
    )
    background = BackgroundTasks()

    payload = asyncio.run(
        api_server.set_alias(
            api_server.SetAliasRequest(alias="ruhub"),
            background,
        )
    )

    assert saved == [("ruhub", "sn_92ffc943")]
    assert payload["primary_subnet_name"] == "ruhub"
    assert payload["projection_refreshed"] is False
    assert payload["projection_refresh_scheduled"] is True
    assert len(background.tasks) == 1
    assert background.tasks[0].args[1] is bus


def test_subnet_alias_background_refresh_publishes_timestamped_event(monkeypatch) -> None:
    from adaos.services import named_entity_projection

    published: list[object] = []

    async def _request_projection(**_kwargs):
        return {"pending": False}

    monkeypatch.setattr(named_entity_projection, "default_webspace_id", lambda: "default")
    monkeypatch.setattr(named_entity_projection, "request_named_entity_projection", _request_projection)
    bus = types.SimpleNamespace(publish=published.append)
    event_payload = {
        "alias": "ruhub",
        "subnet_id": "sn_92ffc943",
        "webspace_id": None,
    }

    asyncio.run(api_server._refresh_subnet_alias_dependents(event_payload, bus))

    assert len(published) == 1
    event = published[0]
    assert event.type == "subnet.alias.changed"
    assert event.payload == event_payload
    assert event.source == "api"
    assert isinstance(event.ts, float)


@pytest.mark.parametrize("origin", ["https://inimatic.web.app", "https://inimatic.com"])
def test_private_network_access_middleware_allows_cross_origin_loopback_probe(origin: str) -> None:
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "OPTIONS",
        "scheme": "http",
        "path": "/api/ping",
        "raw_path": b"/api/ping",
        "query_string": b"",
        "headers": [
            (b"origin", origin.encode("ascii")),
            (b"access-control-request-method", b"GET"),
            (b"access-control-request-private-network", b"true"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8777),
    }

    async def _call_next(_request):
        return Response(status_code=599)

    response = asyncio.run(
        api_server.private_network_access_middleware(Request(scope), _call_next)
    )

    assert response.status_code == 204
    assert response.headers["Access-Control-Allow-Origin"] == origin
    assert response.headers["Access-Control-Allow-Methods"] == "GET"
    assert response.headers["Access-Control-Allow-Private-Network"] == "true"
    assert response.headers["Vary"] == "Origin"


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/node/status", "GET"),
        ("/api/tools/call", "POST"),
        ("/api/node/yjs/webspaces/desktop/toggle-install", "POST"),
    ],
)
def test_runtime_cors_preflight_allows_local_browser_headers(path: str, method: str) -> None:
    client = TestClient(api_server.app)

    response = client.options(
        path,
        headers={
            "Origin": "http://localhost:4200",
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": (
                "content-type,x-adaos-token,x-adaos-trace-id,"
                "x-adaos-device-id,authorization"
            ),
        },
    )

    assert response.status_code in {200, 204}
    assert response.headers["Access-Control-Allow-Origin"] in {"*", "http://localhost:4200"}
    allowed_headers = response.headers.get("Access-Control-Allow-Headers", "").lower()
    assert "x-adaos-trace-id" in allowed_headers
    assert "x-adaos-device-id" in allowed_headers


def test_runtime_cors_preflight_allows_private_network_tool_call() -> None:
    client = TestClient(api_server.app)

    response = client.options(
        "/api/tools/call",
        headers={
            "Origin": "http://localhost:4200",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-adaos-token,x-adaos-trace-id",
            "Access-Control-Request-Private-Network": "true",
        },
    )

    assert response.status_code == 204
    assert response.headers["Access-Control-Allow-Origin"] == "http://localhost:4200"
    assert response.headers["Access-Control-Allow-Private-Network"] == "true"
    assert "x-adaos-trace-id" in response.headers.get("Access-Control-Allow-Headers", "").lower()


def test_admin_root_mcp_call_allows_live_nlu_probe(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class _Resp:
        ok = True

        def to_dict(self) -> dict[str, object]:
            return {
                "ok": True,
                "status": "ok",
                "result": {"check": {"intent": "desktop.open_modal"}},
            }

    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn-test")),
    )

    def _invoke(tool_id, **kwargs):
        calls.append({"tool_id": tool_id, **kwargs})
        return _Resp()

    monkeypatch.setattr(api_server, "invoke_root_mcp_tool", _invoke)

    payload = asyncio.run(
        api_server.admin_root_mcp_call(
            api_server.AdminRootMcpCallRequest(
                tool_id="nlu_authoring.check_phrase",
                arguments={"text": "Покажи медиа сервер"},
                request_id="req-1",
                trace_id="trace-1",
            )
        )
    )

    assert payload["ok"] is True
    assert payload["scope"]["subnet_id"] == "sn-test"
    assert payload["scope"]["target_id"] == "hub:sn-test"
    assert calls[0]["tool_id"] == "nlu_authoring.check_phrase"
    assert calls[0]["actor"] == "user:local-owner"
    assert calls[0]["auth_method"] == "root_token"
    assert calls[0]["scope"]["target_id"] == "hub:sn-test"


def test_admin_root_mcp_call_delegates_companion_profile_to_skill_actor(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class _Resp:
        ok = True

        def to_dict(self) -> dict[str, object]:
            return {"ok": True, "status": "ok", "result": {"context": {}}}

    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn-test")),
    )
    monkeypatch.setattr(
        api_server,
        "invoke_root_mcp_tool",
        lambda requested_tool_id, **kwargs: calls.append(
            {"tool_id": requested_tool_id, **kwargs}
        )
        or _Resp(),
    )

    payload = asyncio.run(
        api_server.admin_root_mcp_call(
            api_server.AdminRootMcpCallRequest(
                tool_id="companion.context.get",
                capability_profile="CompanionOperator",
                actor="skill:conversation_companions",
            )
        )
    )

    assert payload["ok"] is True
    assert calls[0]["actor"] == "skill:conversation_companions"
    assert calls[0]["auth_context"]["capability_profile"] == "CompanionOperator"
    assert calls[0]["auth_context"]["grant_source"] == "local_capability_profile"
    assert calls[0]["auth_context"]["local_control_authenticated"] is True
    assert "companion.read" in calls[0]["auth_context"]["capabilities"]
    assert "companion.execute" in calls[0]["auth_context"]["capabilities"]


def test_admin_root_mcp_call_uses_least_privilege_application_reader_profile(
    monkeypatch,
) -> None:
    calls: list[dict[str, object]] = []

    class _Resp:
        ok = True

        def to_dict(self) -> dict[str, object]:
            return {"ok": True, "status": "ok", "result": {"applications": []}}

    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn-test")),
    )
    monkeypatch.setattr(
        api_server,
        "invoke_root_mcp_tool",
        lambda requested_tool_id, **kwargs: calls.append(
            {"tool_id": requested_tool_id, **kwargs}
        )
        or _Resp(),
    )

    payload = asyncio.run(
        api_server.admin_root_mcp_call(
            api_server.AdminRootMcpCallRequest(
                tool_id="applications.list",
                arguments={"view": "summary", "read": {"mode": "current"}},
                capability_profile="ApplicationsCatalogReader",
                actor="skill:mail_reader",
            )
        )
    )

    assert payload["ok"] is True
    assert calls[0]["actor"] == "skill:mail_reader"
    assert calls[0]["auth_context"]["capabilities"] == ["applications.read"]
    assert calls[0]["auth_context"]["capability_profile"] == "ApplicationsCatalogReader"
    assert calls[0]["auth_context"]["grant_source"] == "local_capability_profile"
    assert calls[0]["auth_context"]["local_control_authenticated"] is True


def test_admin_root_mcp_call_uses_least_privilege_subnet_observer_profile(
    monkeypatch,
) -> None:
    calls: list[dict[str, object]] = []

    class _Resp:
        ok = True

        def to_dict(self) -> dict[str, object]:
            return {"ok": True, "status": "ok", "result": {"nodes": []}}

    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn-test")),
    )
    monkeypatch.setattr(
        api_server,
        "invoke_root_mcp_tool",
        lambda requested_tool_id, **kwargs: calls.append(
            {"tool_id": requested_tool_id, **kwargs}
        )
        or _Resp(),
    )

    payload = asyncio.run(
        api_server.admin_root_mcp_call(
            api_server.AdminRootMcpCallRequest(
                tool_id="subnet.nodes.list",
                arguments={"limit": 10, "read": {"mode": "current"}},
                capability_profile="SubnetObserver",
                actor="skill:node_reader",
            )
        )
    )

    assert payload["ok"] is True
    assert calls[0]["actor"] == "skill:node_reader"
    assert calls[0]["auth_context"]["capabilities"] == ["subnet.nodes.read"]
    assert calls[0]["auth_context"]["capability_profile"] == "SubnetObserver"
    assert calls[0]["auth_context"]["grant_source"] == "local_capability_profile"
    assert calls[0]["auth_context"]["local_control_authenticated"] is True


def test_admin_root_mcp_http_bridge_authenticates_before_subnet_dispatch(
    monkeypatch,
) -> None:
    monkeypatch.setenv("ADAOS_TOKEN", "fixture-local-token")
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn-test")),
    )
    calls: list[dict[str, object]] = []

    class _Resp:
        ok = True

        def to_dict(self) -> dict[str, object]:
            return {"ok": True, "status": "ok", "result": {"nodes": []}}

    monkeypatch.setattr(
        api_server,
        "invoke_root_mcp_tool",
        lambda requested_tool_id, **kwargs: calls.append(
            {"tool_id": requested_tool_id, **kwargs}
        )
        or _Resp(),
    )
    client = TestClient(api_server.app)
    body = {
        "tool_id": "subnet.nodes.list",
        "arguments": {"limit": 10, "read": {"mode": "current"}},
        "capability_profile": "SubnetObserver",
        "actor": "skill:node_reader",
    }

    denied = client.post("/api/admin/root_mcp/call", json=body)
    assert denied.status_code == 401
    assert calls == []

    accepted = client.post(
        "/api/admin/root_mcp/call",
        headers={"X-AdaOS-Token": "fixture-local-token"},
        json=body,
    )

    assert accepted.status_code == 200
    assert accepted.json()["ok"] is True
    assert calls[0]["tool_id"] == "subnet.nodes.list"
    assert calls[0]["actor"] == "skill:node_reader"
    assert calls[0]["scope"] == {"subnet_id": "sn-test", "target_id": "hub:sn-test"}
    assert calls[0]["auth_context"]["capabilities"] == ["subnet.nodes.read"]
    assert calls[0]["auth_context"]["grant_source"] == "local_capability_profile"
    assert calls[0]["auth_context"]["local_control_authenticated"] is True


def test_admin_root_mcp_call_rejects_non_skill_delegated_actor() -> None:
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api_server.admin_root_mcp_call(
                api_server.AdminRootMcpCallRequest(
                    tool_id="companion.context.get",
                    capability_profile="CompanionOperator",
                    actor="user:spoofed",
                )
            )
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["code"] == "invalid_local_actor"


def test_admin_root_mcp_call_runs_tool_off_event_loop(monkeypatch) -> None:
    main_thread_id = threading.get_ident()
    invoked_on: list[int] = []

    class _Resp:
        ok = True

        def to_dict(self) -> dict[str, object]:
            return {"ok": True, "status": "ok", "result": {"items": []}}

    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn-test")),
    )

    def _invoke(_tool_id, **_kwargs):
        invoked_on.append(threading.get_ident())
        return _Resp()

    monkeypatch.setattr(api_server, "invoke_root_mcp_tool", _invoke)

    payload = asyncio.run(
        api_server.admin_root_mcp_call(
            api_server.AdminRootMcpCallRequest(tool_id="applications.list", arguments={})
        )
    )

    assert payload["ok"] is True
    assert invoked_on and invoked_on[0] != main_thread_id


def test_users_access_summary_keeps_interactive_worker_free_and_joins_retry(monkeypatch) -> None:
    from adaos.services import runtime_executor

    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    class Response:
        ok = True

        def to_dict(self) -> dict[str, object]:
            return {"ok": True}

    def invoke_summary(tool_id, *, scope, **_kwargs):
        assert tool_id == "users_access.summary"
        calls.append(scope["target_id"])
        if len(calls) == 1:
            entered.set()
            assert release.wait(timeout=5)
        return Response()

    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn-test")),
    )
    monkeypatch.setattr(api_server, "current_user_id", lambda _: "owner-test")
    monkeypatch.setattr(api_server, "invoke_root_mcp_tool", invoke_summary)
    monkeypatch.setenv("ADAOS_RUNTIME_INTERACTIVE_EXECUTOR_WORKERS", "2")
    runtime_executor._reset_runtime_default_executor_for_tests()

    async def run() -> None:
        def request(target_id):
            return api_server.AdminRootMcpCallRequest(
                tool_id="users_access.summary",
                arguments={"sections": ["people"]},
                request_id="browser-read-1",
                scope={"target_id": target_id},
            )

        body = request("hub:first")
        first = asyncio.create_task(api_server.admin_root_mcp_call(body))
        tasks = [first]
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first

            retry = asyncio.create_task(api_server.admin_root_mcp_call(body))
            other_scope = asyncio.create_task(api_server.admin_root_mcp_call(request("hub:second")))
            abandoned = asyncio.create_task(api_server.admin_root_mcp_call(request("hub:abandoned")))
            tasks.extend((retry, other_scope, abandoned))
            await asyncio.sleep(0)
            abandoned.cancel()
            with pytest.raises(asyncio.CancelledError):
                await abandoned

            assert await asyncio.wait_for(runtime_executor.run_runtime_interactive(lambda: "ready"), 2) == "ready"
            assert runtime_executor.runtime_default_executor_snapshot()["interactive_submitted_total"] == 2
            assert calls == ["hub:first"]
            assert not retry.done() and not other_scope.done()
            release.set()
            assert (await retry)["scope"]["target_id"] == "hub:first"
            assert (await other_scope)["scope"]["target_id"] == "hub:second"
            assert calls == ["hub:first", "hub:second"]
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    try:
        asyncio.run(run())
    finally:
        runtime_executor._reset_runtime_default_executor_for_tests()


@pytest.mark.parametrize(
    "tool_id",
    ["development.search_descriptors", "development.get_descriptor_item"],
)
def test_admin_root_mcp_call_allows_read_only_descriptor_tools(monkeypatch, tool_id) -> None:
    calls: list[dict[str, object]] = []

    class _Resp:
        ok = True

        def to_dict(self) -> dict[str, object]:
            return {"ok": True, "status": "ok", "result": {"items": []}}

    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn-test")),
    )
    monkeypatch.setattr(
        api_server,
        "invoke_root_mcp_tool",
        lambda requested_tool_id, **kwargs: calls.append(
            {"tool_id": requested_tool_id, **kwargs}
        )
        or _Resp(),
    )

    payload = asyncio.run(
        api_server.admin_root_mcp_call(
            api_server.AdminRootMcpCallRequest(tool_id=tool_id, arguments={})
        )
    )

    assert payload["ok"] is True
    assert calls[0]["tool_id"] == tool_id
    assert calls[0]["auth_context"]["capabilities"] == ["development.read.descriptors"]


@pytest.mark.parametrize(
    ("tool_id", "capability"),
    [
        ("applications.list", "applications.read"),
        ("applications.changes", "applications.read"),
        ("dev_ticket.list", "development.read.tickets"),
        ("dev_ticket.show", "development.read.tickets"),
        ("dev_ticket.events", "development.read.tickets"),
        ("dev_ticket.create", "development.write.tickets"),
        ("dev_ticket.operate", "development.write.tickets"),
        ("applications.list_components", "applications.read"),
        ("applications.list_placements", "applications.read"),
        ("applications.assess_updates", "applications.read"),
        ("applications.plan_updates", "applications.plan"),
        ("applications.get_update_batch", "applications.read"),
        ("applications.apply_updates", "applications.apply"),
        ("applications.show", "applications.read"),
        ("applications.reorder_home", "applications.apply"),
        ("applications.access.show", "applications.read"),
        ("applications.access.users", "applications.read"),
        ("applications.access.reviews", "applications.read"),
        ("applications.access.privacy", "applications.read"),
        ("applications.access.simulate", "applications.read"),
        ("applications.access.grant", "applications.apply"),
        ("applications.access.change", "applications.apply"),
        ("applications.access.revoke", "applications.apply"),
        ("applications.access.export", "applications.read"),
        ("applications.access.import", "applications.apply"),
        ("applications.access.connected_account", "applications.apply"),
        ("applications.access.update_review", "applications.read"),
        ("applications.access.profile", "applications.read"),
        ("applications.access.verify_release", "applications.plan"),
        ("applications.list_releases", "applications.read"),
        ("applications.list_operations", "applications.read"),
        ("applications.setup.show", "applications.read"),
        ("applications.setup.configure", "applications.apply"),
        ("applications.setup.credential", "applications.apply"),
        ("applications.setup.provider", "applications.apply"),
        ("applications.list_development_reports", "applications.report"),
        ("applications.list_development_report_intakes", "applications.publisher.read"),
        ("applications.development.list_operations", "applications.develop"),
        ("applications.development.get_operation", "applications.develop"),
        ("applications.development.reconcile_operation", "applications.recover"),
        ("applications.development.delete", "applications.develop"),
        ("applications.development.materialize", "applications.develop"),
        ("applications.development.preview", "applications.develop"),
        ("applications.development.create_trial", "applications.develop"),
        ("applications.development.decide_trial", "applications.develop"),
        ("applications.development.publish_link_trial", "applications.publish"),
        ("applications.development.publish_prerelease", "applications.publish"),
        ("applications.development.promote_stable", "applications.publish"),
        ("applications.development.publish_to_registry", "applications.publish"),
        ("applications.development.publish_stable_source", "applications.publish"),
        ("applications.plan", "applications.plan"),
        ("applications.apply", "applications.apply"),
    ],
)
def test_admin_root_mcp_call_allows_application_workbench_tools(monkeypatch, tool_id, capability) -> None:
    calls: list[dict[str, object]] = []

    class _Resp:
        ok = True

        def to_dict(self) -> dict[str, object]:
            return {"ok": True, "status": "ok", "result": {}}

    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn-test")),
    )
    monkeypatch.setattr(
        api_server,
        "invoke_root_mcp_tool",
        lambda requested_tool_id, **kwargs: calls.append(
            {"tool_id": requested_tool_id, **kwargs}
        )
        or _Resp(),
    )

    payload = asyncio.run(
        api_server.admin_root_mcp_call(
            api_server.AdminRootMcpCallRequest(tool_id=tool_id, arguments={})
        )
    )

    assert payload["ok"] is True
    assert calls[0]["auth_context"]["capabilities"] == [capability]


@pytest.mark.parametrize(
    ("tool_id", "capability"),
    [
        ("users_access.summary", "users_access.read"),
        ("applications.get_operation", "applications.read"),
        ("applications.review_development_reports", "applications.publisher.triage"),
        ("applications.development.work_plan", "applications.develop"),
        ("applications.development.list_planning_applications", "applications.develop"),
        ("applications.development.change_work_plan", "applications.develop"),
        ("users_access.current_profile", "profile.read.self"),
        ("users_access.update_current_profile", "profile.write.self"),
        ("users_access.grant_role", "users_access.manage"),
        ("users_access.create_invite", "users_access.invite"),
        ("users_access.create_device_pairing", "users_access.manage"),
        ("users_access.create_admin_recovery", "users_access.manage"),
        ("users_access.revoke_invite", "users_access.manage"),
        ("users_access.revoke_device", "users_access.manage"),
        ("users_access.revoke_session", "users_access.manage"),
    ],
)
def test_admin_root_mcp_call_projects_local_owner_for_users_access(monkeypatch, tool_id, capability) -> None:
    calls: list[dict[str, object]] = []

    class _Resp:
        ok = True

        def to_dict(self) -> dict[str, object]:
            return {"ok": True, "status": "ok", "result": {}}

    context = types.SimpleNamespace(
        config=types.SimpleNamespace(subnet_id="sn-test"),
        settings=types.SimpleNamespace(owner_id="owner-test"),
    )
    monkeypatch.setattr(api_server, "get_ctx", lambda: context)
    monkeypatch.setattr(
        api_server,
        "invoke_root_mcp_tool",
        lambda requested_tool_id, **kwargs: calls.append(
            {"tool_id": requested_tool_id, **kwargs}
        )
        or _Resp(),
    )

    payload = asyncio.run(
        api_server.admin_root_mcp_call(
            api_server.AdminRootMcpCallRequest(tool_id=tool_id, arguments={})
        )
    )

    assert payload["ok"] is True
    assert calls[0]["actor"] == "user:owner-test"
    assert calls[0]["auth_context"]["actor"] == "user:owner-test"
    assert calls[0]["auth_context"]["capabilities"] == [capability]


def test_admin_root_mcp_call_blocks_non_allowlisted_tool() -> None:
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api_server.admin_root_mcp_call(
                api_server.AdminRootMcpCallRequest(tool_id="nlu_authoring.apply_template_patch")
            )
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "tool_not_allowed"


@pytest.mark.parametrize(
    ("callable_name", "body"),
    [
        ("admin_update_start", lambda: api_server.CoreUpdateStartRequest(reason="test.update")),
        ("admin_update_cancel", lambda: api_server.CoreUpdateCancelRequest(reason="test.cancel")),
        ("admin_update_rollback", lambda: api_server.CoreUpdateRollbackRequest(reason="test.rollback")),
    ],
)
def test_candidate_runtime_rejects_mutating_update_calls(monkeypatch, callable_name, body) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "rt-b-c-12345678")
    monkeypatch.setenv("ADAOS_ACTIVE_CORE_SLOT", "B")
    monkeypatch.setenv("ADAOS_RUNTIME_PORT", "8778")

    fn = getattr(api_server, callable_name)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(fn(body()))

    detail = exc_info.value.detail
    assert exc_info.value.status_code == 409
    assert detail["error"] == "candidate_runtime_is_passive"
    assert detail["runtime"]["transition_role"] == "candidate"
    assert detail["runtime"]["runtime_instance_id"] == "rt-b-c-12345678"
    assert detail["runtime"]["admin_mutation_allowed"] is False


def test_admin_update_start_forwards_to_supervisor_when_autostart_managed(monkeypatch) -> None:
    monkeypatch.setenv("ENV_TYPE", "dev")
    monkeypatch.setenv("ADAOS_AUTOSTART_MANAGED", "1")
    monkeypatch.setenv("ADAOS_SUPERVISOR_HOST", "127.0.0.1")
    monkeypatch.setenv("ADAOS_SUPERVISOR_PORT", "8776")
    monkeypatch.setenv("ADAOS_TOKEN", "dev-token")
    monkeypatch.setenv("ADAOS_DEV_ALLOW_CORE_UPDATE", "1")
    calls: list[tuple[str, str, str]] = []

    class _Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"ok": True, "accepted": True, "_served_by": "supervisor"}

    def _post(url: str, headers=None, json=None, timeout=None):
        calls.append((url, headers["X-AdaOS-Token"], json["target_version"]))
        return _Resp()

    monkeypatch.setattr("requests.post", _post)

    payload = asyncio.run(
        api_server.admin_update_start(
            api_server.CoreUpdateStartRequest(
                target_rev="rev2026",
                target_version="abc123",
                reason="test.supervisor",
            )
        )
    )

    assert payload["_served_by"] == "supervisor"
    assert calls == [("http://127.0.0.1:8776/api/supervisor/update/start", "dev-token", "abc123")]


def test_admin_update_start_does_not_block_runtime_event_loop(monkeypatch) -> None:
    monkeypatch.setenv("ENV_TYPE", "dev")
    monkeypatch.setenv("ADAOS_AUTOSTART_MANAGED", "1")
    monkeypatch.setenv("ADAOS_SUPERVISOR_HOST", "127.0.0.1")
    monkeypatch.setenv("ADAOS_SUPERVISOR_PORT", "8776")
    monkeypatch.setenv("ADAOS_TOKEN", "dev-token")
    monkeypatch.setenv("ADAOS_DEV_ALLOW_CORE_UPDATE", "1")

    class _Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"ok": True, "accepted": True, "_served_by": "supervisor"}

    def _slow_post(*_args, **_kwargs):
        time.sleep(0.2)
        return _Resp()

    monkeypatch.setattr("requests.post", _slow_post)

    async def _exercise() -> dict[str, object]:
        task = asyncio.create_task(
            api_server.admin_update_start(
                api_server.CoreUpdateStartRequest(reason="test.supervisor.nonblocking")
            )
        )
        started = asyncio.get_running_loop().time()
        await asyncio.sleep(0.03)
        assert asyncio.get_running_loop().time() - started < 0.12
        assert not task.done()
        return await task

    payload = asyncio.run(_exercise())

    assert payload["_served_by"] == "supervisor"


def test_admin_update_start_refuses_runtime_fallback_when_supervisor_unavailable(monkeypatch) -> None:
    monkeypatch.setenv("ENV_TYPE", "dev")
    monkeypatch.setenv("ADAOS_AUTOSTART_MANAGED", "1")
    monkeypatch.setenv("ADAOS_SUPERVISOR_HOST", "127.0.0.1")
    monkeypatch.setenv("ADAOS_SUPERVISOR_PORT", "8776")
    monkeypatch.setenv("ADAOS_TOKEN", "dev-token")
    monkeypatch.setenv("ADAOS_DEV_ALLOW_CORE_UPDATE", "1")
    calls: list[str] = []

    def _post(url: str, headers=None, json=None, timeout=None):
        calls.append(url)
        raise TimeoutError("supervisor unavailable")

    async def _write_status(_payload):
        raise AssertionError("runtime fallback must not write local update status")

    monkeypatch.setattr("requests.post", _post)
    monkeypatch.setattr(api_server, "write_core_update_status_async", _write_status)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api_server.admin_update_start(
                api_server.CoreUpdateStartRequest(
                    target_rev="rev2026",
                    target_version="abc123",
                    reason="test.supervisor.unavailable",
                )
            )
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["error"] == "supervisor_update_route_unavailable"
    assert exc_info.value.detail["action"] == "update.start"
    assert calls == ["http://127.0.0.1:8776/api/supervisor/update/start"]


def test_admin_update_start_refuses_detached_runtime_without_restart_authority(monkeypatch) -> None:
    monkeypatch.setenv("ENV_TYPE", "dev")
    monkeypatch.setenv("ADAOS_DEV_ALLOW_CORE_UPDATE", "1")
    monkeypatch.setattr(api_server, "_try_forward_update_start_to_supervisor", lambda _body: None)

    async def _write_status(_payload):
        raise AssertionError("detached runtime must not write an update status or shutdown plan")

    monkeypatch.setattr(api_server, "write_core_update_status_async", _write_status)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api_server.admin_update_start(
                api_server.CoreUpdateStartRequest(
                    target_rev="rev2026",
                    target_version="abc123",
                    reason="test.detached",
                )
            )
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["error"] == "update_restart_authority_unavailable"
    assert exc_info.value.detail["action"] == "update.start"


def test_admin_update_rollback_forwards_to_supervisor_when_autostart_managed(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_AUTOSTART_MANAGED", "1")
    monkeypatch.setenv("ADAOS_SUPERVISOR_HOST", "127.0.0.1")
    monkeypatch.setenv("ADAOS_SUPERVISOR_PORT", "8776")
    monkeypatch.setenv("ADAOS_TOKEN", "dev-token")
    monkeypatch.setenv("ADAOS_DEV_ALLOW_CORE_UPDATE", "1")
    calls: list[tuple[str, str]] = []

    class _Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"ok": True, "accepted": True, "_served_by": "supervisor"}

    def _post(url: str, headers=None, json=None, timeout=None):
        calls.append((url, json["reason"]))
        return _Resp()

    monkeypatch.setattr("requests.post", _post)

    payload = asyncio.run(
        api_server.admin_update_rollback(
            api_server.CoreUpdateRollbackRequest(reason="test.rollback.supervisor")
        )
    )

    assert payload["_served_by"] == "supervisor"
    assert calls == [("http://127.0.0.1:8776/api/supervisor/update/rollback", "test.rollback.supervisor")]


def test_admin_update_rollback_refuses_detached_runtime_without_restart_authority(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_DEV_ALLOW_CORE_UPDATE", "1")
    monkeypatch.setattr(api_server, "_try_forward_update_rollback_to_supervisor", lambda _body: None)

    async def _write_status(_payload):
        raise AssertionError("detached runtime must not write a rollback status or shutdown plan")

    monkeypatch.setattr(api_server, "write_core_update_status_async", _write_status)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api_server.admin_update_rollback(
                api_server.CoreUpdateRollbackRequest(reason="test.rollback.detached")
            )
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["error"] == "update_restart_authority_unavailable"
    assert exc_info.value.detail["action"] == "update.rollback"


def test_admin_update_status_includes_runtime_identity(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "rt-b-c-abcdef12")
    monkeypatch.setenv("ADAOS_ACTIVE_CORE_SLOT", "B")
    monkeypatch.setenv("ADAOS_RUNTIME_PORT", "8778")
    owner_thread = threading.get_ident()
    read_threads: list[int] = []

    def _read(value):
        def _inner():
            read_threads.append(threading.get_ident())
            return value

        return _inner

    monkeypatch.setattr(api_server, "read_core_update_status", _read({"state": "idle"}))
    monkeypatch.setattr(api_server, "read_core_update_last_result", _read({"state": "succeeded"}))
    monkeypatch.setattr(api_server, "read_core_update_plan", _read(None))
    monkeypatch.setattr(api_server, "core_slot_status", _read({"active_slot": "B"}))
    monkeypatch.setattr(api_server, "active_slot_manifest", _read({"slot": "B"}))

    payload = asyncio.run(api_server.admin_update_status())

    assert payload["status"]["state"] == "idle"
    assert payload["runtime"]["transition_role"] == "candidate"
    assert payload["runtime"]["slot"] == "B"
    assert payload["runtime"]["runtime_port"] == 8778
    assert payload["runtime"]["admin_mutation_allowed"] is False
    assert len(read_threads) == 5
    assert all(thread_id != owner_thread for thread_id in read_threads)






@pytest.mark.parametrize("concurrent_retry", [False, True])
def test_candidate_runtime_can_be_promoted_to_active(monkeypatch, concurrent_retry) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "0")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "rt-b-c-abcdef12")
    monkeypatch.setenv("ADAOS_ACTIVE_CORE_SLOT", "B")
    monkeypatch.setenv("ADAOS_RUNTIME_PORT", "8778")
    monkeypatch.setattr(
        api_server.app.state,
        "runtime_boot_readiness",
        {"state": "ready", "ready": True, "started_at": 1.0, "completed_at": 2.0},
        raising=False,
    )

    reconnect_calls: list[tuple[str | None, str | None, bool]] = []
    service_start_reasons: list[str] = []
    call_order: list[str] = []
    reconnect_entered = asyncio.Event()
    finish_reconnect = asyncio.Event()
    monkeypatch.setattr(api_server.app.state, "runtime_promotion_lock", asyncio.Lock(), raising=False)
    from adaos.services import autostart

    class _ServiceSupervisor:
        async def start_all(self) -> None:
            call_order.append("services")

    async def _refresh_checkpoints():
        call_order.append("checkpoints")
        assert api_server.runtime_transition_role() == "candidate"
        assert api_server.runtime_shared_state_write_authorized() is False
        return {"ok": True, "refreshed_total": 1}

    monkeypatch.setattr(api_server, "_refresh_candidate_yjs_checkpoints", _refresh_checkpoints)

    async def _reconnect(
        *,
        transport: str | None = None,
        url_override: str | None = None,
        wait_for_authority: bool = False,
    ):
        call_order.append("reconnect")
        assert api_server.runtime_transition_role() == "active"
        assert api_server.runtime_shared_state_write_authorized() is False
        reconnect_calls.append((transport, url_override, wait_for_authority))
        if concurrent_retry:
            reconnect_entered.set()
            await finish_reconnect.wait()
        return {"ok": True, "accepted": True, "authority": {"required": True, "ready": True}}

    monkeypatch.setattr(api_server, "get_service_supervisor", lambda: _ServiceSupervisor())
    monkeypatch.setattr(
        autostart,
        "ensure_linux_process_handoff_unit",
        lambda: {"ok": True, "changed": False, "kill_mode": "process"},
    )
    monkeypatch.setattr(api_server, "request_hub_root_reconnect", _reconnect)
    monkeypatch.setattr(
        api_server,
        "_schedule_promoted_runtime_service_start",
        lambda reason: service_start_reasons.append(reason) or {"background": True, "scheduled": True},
    )
    monkeypatch.setattr(api_server, "_promote_project_deployment_authority", lambda: None)

    def open_projection(_app):
        assert api_server.runtime_shared_state_write_authorized()
        call_order.append("projection")

    monkeypatch.setattr(api_server, "_start_application_registry_projection_epoch", open_projection)

    body = api_server.RuntimePromoteActiveRequest(reason="test.cutover", reconnect_hub_root=True)

    async def promote():
        if not concurrent_retry:
            return await api_server.admin_runtime_promote_active(body)
        first = asyncio.create_task(api_server.admin_runtime_promote_active(body))
        await asyncio.wait_for(reconnect_entered.wait(), timeout=5.0)
        retry_started = asyncio.Event()

        async def retry():
            retry_started.set()
            return await api_server.admin_runtime_promote_active(body)

        second = asyncio.create_task(retry())
        await asyncio.wait_for(retry_started.wait(), timeout=5.0)
        assert not second.done()
        finish_reconnect.set()
        result, repeated = await asyncio.gather(first, second)
        assert repeated["ok"] and repeated["accepted"] is False
        assert repeated["runtime"]["shared_state_write_authorized"] is True
        return result

    payload = asyncio.run(promote())

    assert payload["ok"] is True
    assert payload["accepted"] is True
    assert payload["runtime"]["transition_role"] == "active"
    assert payload["runtime"]["shared_state_write_authorized"] is True
    assert payload["runtime"]["runtime_instance_id"] == "rt-b-c-abcdef12"
    assert payload["runtime"]["admin_mutation_allowed"] is True
    assert payload["reconnect"]["ok"] is True
    assert payload["service_start"]["background"] is True
    assert payload["service_start"]["scheduled"] is True
    assert payload["supervisor_handoff_unit"]["kill_mode"] == "process"
    assert reconnect_calls == [(None, None, True)]
    assert service_start_reasons == ["test.cutover"]
    assert payload["yjs_checkpoint_refresh"]["ok"] is True
    assert call_order == ["checkpoints", "reconnect", "projection"]


def test_candidate_promotion_does_not_admit_traffic_when_checkpoint_refresh_fails(monkeypatch):
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "0")
    monkeypatch.setattr(api_server, "_runtime_boot_readiness_payload", lambda: {"ready": True})
    monkeypatch.setattr("adaos.services.autostart.ensure_linux_process_handoff_unit", lambda: {"ok": True})

    async def fail_refresh():
        raise RuntimeError("test_checkpoint_read_failed")

    async def unexpected_reconnect(**_kwargs):
        pytest.fail("Root must not admit an unreconciled candidate")

    monkeypatch.setattr(api_server, "_refresh_candidate_yjs_checkpoints", fail_refresh)
    monkeypatch.setattr(api_server, "request_hub_root_reconnect", unexpected_reconnect)
    with pytest.raises(HTTPException) as failure:
        asyncio.run(api_server.admin_runtime_promote_active(api_server.RuntimePromoteActiveRequest()))
    assert failure.value.status_code == 503
    assert failure.value.detail["error"] == "candidate_yjs_checkpoint_refresh_failed"
    assert api_server.runtime_transition_role() == "candidate"
    assert api_server.runtime_shared_state_write_authorized() is False


def test_candidate_checkpoint_refresh_waits_for_prewarm_hydration(monkeypatch):
    from adaos.services.yjs import gateway
    order = []
    monkeypatch.setattr(api_server.app.state, "post_ready_catalog_materialization_prewarm", {"state": "running"}, raising=False)

    async def exercise():
        async def hydrate():
            await asyncio.sleep(0)
            order.append("hydration_complete")

        async def refresh():
            order.append("checkpoint_refresh")
            return {"ok": True, "refreshed_total": 1}

        monkeypatch.setattr(api_server.app.state, "webspace_materialization_hydration_task", asyncio.create_task(hydrate()), raising=False)
        monkeypatch.setattr(gateway, "refresh_candidate_yjs_checkpoints", refresh)
        return await api_server._refresh_candidate_yjs_checkpoints()

    assert asyncio.run(exercise())["ok"] is True
    assert order == ["hydration_complete", "checkpoint_refresh"]


def test_candidate_checkpoint_refresh_does_not_wait_for_interactive_first_paint(monkeypatch):
    from adaos.services.yjs import gateway

    async def exercise():
        first_paint = asyncio.Event()
        waiting = asyncio.create_task(first_paint.wait())
        monkeypatch.setattr(api_server.app.state, "webspace_materialization_hydration_task", waiting, raising=False)
        monkeypatch.setattr(api_server.app.state, "post_ready_catalog_materialization_prewarm", {"state": "waiting"}, raising=False)

        async def refresh():
            assert not first_paint.is_set()
            assert waiting.cancelled()
            return {"ok": True, "refreshed_total": 1}

        monkeypatch.setattr(gateway, "refresh_candidate_yjs_checkpoints", refresh)
        result = await asyncio.wait_for(api_server._refresh_candidate_yjs_checkpoints(), timeout=1)
        assert api_server.app.state.webspace_materialization_hydration_task is None
        return result

    assert asyncio.run(exercise())["ok"] is True


def test_candidate_promotion_runs_deferred_sys_ready_after_service_start(monkeypatch) -> None:
    from adaos.services import node_maintenance
    from adaos.services.node_maintenance import worker as maintenance_worker
    monkeypatch.setenv("ADAOS_RUNTIME_PROMOTION_READY_EVENT_DELAY_S", "0")
    call_order: list[object] = []
    maintenance = object()
    monkeypatch.setattr(node_maintenance, "from_context", lambda: maintenance)
    monkeypatch.setattr(maintenance_worker, "ensure_worker", lambda service: call_order.append("maintenance")
                        if service is maintenance else pytest.fail("Wrong maintenance authority"))

    class _ServiceSupervisor:
        async def start_all(self) -> None:
            call_order.append("services")

    async def _emit(event_type, payload, **kwargs) -> None:
        call_order.append((event_type, payload, kwargs))

    async def _commit(_reason: str) -> dict[str, object]:
        call_order.append("materialization")
        return {"ok": True, "accepted": False}

    monkeypatch.setattr(api_server, "get_service_supervisor", lambda: _ServiceSupervisor())
    monkeypatch.setattr(api_server, "_read_core_update_status_async", lambda: asyncio.sleep(0, result={"state": "idle"}))
    monkeypatch.setattr(api_server.sdk_data_bus, "emit", _emit)
    monkeypatch.setattr(api_server, "_commit_startup_materializations_after_promotion", _commit)
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: (_ for _ in ()).throw(AssertionError("raw AgentContext bus must not be used as the SDK bus")),
    )

    asyncio.run(api_server._start_service_skills_after_promotion("test.cutover"))

    assert set(call_order[:3]) == {"maintenance", "services", "materialization"}
    event_type, payload, kwargs = call_order[-1]
    assert event_type == "sys.ready"
    assert payload["promoted"] is True
    assert payload["reason"] == "test.cutover"
    assert kwargs == {"source": "lifecycle.promotion", "actor": "system"}


def test_candidate_promotion_waits_for_hydration_before_cached_commit(monkeypatch) -> None:
    order: list[str] = []
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")

    async def _exercise() -> dict[str, object]:
        async def _hydrate() -> None:
            await asyncio.sleep(0)
            order.append("hydrated")

        async def _commit() -> dict[str, object]:
            order.append("committed")
            return {"ok": True, "accepted": True, "committed_total": 1}

        task = asyncio.create_task(_hydrate())
        monkeypatch.setattr(
            api_server.app.state,
            "webspace_materialization_hydration_task",
            task,
            raising=False,
        )
        monkeypatch.setattr(
            "adaos.services.scenario.webspace_runtime.commit_cached_startup_materializations_after_promotion",
            _commit,
        )
        return await api_server._commit_startup_materializations_after_promotion("test.cutover")

    result = asyncio.run(_exercise())

    assert result["committed_total"] == 1
    assert order == ["hydrated", "committed"]
    assert api_server.app.state.promoted_materialization_commit_status["state"] == "complete"


def test_candidate_promotion_defers_service_start_until_core_update_finishes(monkeypatch) -> None:
    from adaos.services import node_maintenance
    from adaos.services.node_maintenance import worker as maintenance_worker
    monkeypatch.setenv("ADAOS_RUNTIME_PROMOTION_READY_EVENT_DELAY_S", "0")
    statuses = iter(
        [
            {"state": "restarting", "phase": "launch"},
            {"state": "applying", "phase": "root_promotion"},
            {"state": "failed", "phase": "root_promotion"},
        ]
    )
    calls: list[str] = []
    maintenance = object()
    monkeypatch.setattr(node_maintenance, "from_context", lambda: maintenance)
    monkeypatch.setattr(maintenance_worker, "ensure_worker", lambda service: calls.append("maintenance")
                        if service is maintenance else pytest.fail("Wrong maintenance authority"))

    class _ServiceSupervisor:
        async def start_all(self) -> None:
            calls.append("services")

    async def _read_status() -> dict[str, str]:
        value = next(statuses)
        calls.append(f"status:{value['state']}:{value['phase']}")
        return value

    async def _sleep(_delay: float) -> None:
        calls.append("wait")

    async def _emit(*_args, **_kwargs) -> None:
        calls.append("ready")

    monkeypatch.setattr(api_server, "get_service_supervisor", lambda: _ServiceSupervisor())
    monkeypatch.setattr(api_server, "_read_core_update_status_async", _read_status)
    monkeypatch.setattr(api_server.asyncio, "sleep", _sleep)
    monkeypatch.setattr(api_server.sdk_data_bus, "emit", _emit)

    asyncio.run(api_server._start_service_skills_after_promotion("test.cutover"))

    assert calls == [
        "status:restarting:launch",
        "wait",
        "status:applying:root_promotion",
        "wait",
        "status:failed:root_promotion",
        "maintenance",
        "services",
        "ready",
    ]
    assert api_server._promoted_service_start_status_payload()["state"] == "ready"
    assert api_server._promoted_service_start_status_payload()["update_state"] == "failed"


def test_service_start_refreshes_discovery_force(monkeypatch) -> None:
    calls: list[object] = []

    class _ServiceSupervisor:
        async def refresh_discovered(self, *, force: bool = False) -> None:
            calls.append(("refresh", force))

        async def start(self, name: str) -> None:
            calls.append(("start", name))

    monkeypatch.setattr(api_server, "get_service_supervisor", lambda: _ServiceSupervisor())

    payload = asyncio.run(api_server.start_service("slideshow_skill"))

    assert payload == {"ok": True}
    assert calls == [("refresh", True), ("start", "slideshow_skill")]


def test_service_restart_refreshes_discovery_force(monkeypatch) -> None:
    calls: list[object] = []

    class _ServiceSupervisor:
        async def refresh_discovered(self, *, force: bool = False) -> None:
            calls.append(("refresh", force))

        async def restart(self, name: str) -> None:
            calls.append(("restart", name))

    monkeypatch.setattr(api_server, "get_service_supervisor", lambda: _ServiceSupervisor())

    payload = asyncio.run(api_server.restart_service("slideshow_skill"))

    assert payload == {"ok": True}
    assert calls == [("refresh", True), ("restart", "slideshow_skill")]


def test_promote_active_is_idempotent_for_active_runtime(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "rt-a-a-abcdef12")
    monkeypatch.setenv("ADAOS_ACTIVE_CORE_SLOT", "A")
    monkeypatch.setenv("ADAOS_RUNTIME_PORT", "8777")

    payload = asyncio.run(
        api_server.admin_runtime_promote_active(
            api_server.RuntimePromoteActiveRequest(reason="test.cutover", reconnect_hub_root=True)
        )
    )

    assert payload["ok"] is True
    assert payload["accepted"] is False
    assert payload["runtime"]["transition_role"] == "active"
    assert payload["runtime"]["admin_mutation_allowed"] is True


def test_promote_active_reports_an_incomplete_authority_handoff(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "0")
    with pytest.raises(HTTPException) as pending:
        asyncio.run(api_server.admin_runtime_promote_active(api_server.RuntimePromoteActiveRequest()))
    assert pending.value.status_code == 503
    assert pending.value.detail["error"] == "runtime_authority_promotion_pending"


def test_candidate_runtime_promotion_rejects_missing_hub_root_authority(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "0")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "rt-b-c-abcdef12")
    monkeypatch.setenv("ADAOS_ACTIVE_CORE_SLOT", "B")
    monkeypatch.setenv("ADAOS_RUNTIME_PORT", "8778")
    monkeypatch.setattr(
        api_server.app.state,
        "runtime_boot_readiness",
        {"state": "ready", "ready": True, "started_at": 1.0, "completed_at": 2.0},
        raising=False,
    )
    from adaos.services import autostart

    async def _reconnect(**_kwargs):
        return {
            "ok": False,
            "authority": {
                "required": True,
                "ready": False,
                "error": "hub_root_authority_timeout",
            },
        }

    monkeypatch.setattr(
        autostart,
        "ensure_linux_process_handoff_unit",
        lambda: {"ok": True, "changed": False, "kill_mode": "process"},
    )
    monkeypatch.setattr(api_server, "request_hub_root_reconnect", _reconnect)

    with pytest.raises(api_server.HTTPException) as exc_info:
        asyncio.run(
            api_server.admin_runtime_promote_active(
                api_server.RuntimePromoteActiveRequest(reason="test.cutover", reconnect_hub_root=True)
            )
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["error"] == "hub_root_authority_not_ready"
    assert api_server.runtime_transition_role() == "candidate"
    assert api_server.runtime_shared_state_write_authorized() is False
    assert os.environ["ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED"] == "0"


def test_candidate_runtime_promotion_rejects_incomplete_boot(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "0")
    monkeypatch.setattr(
        api_server.app.state,
        "runtime_boot_readiness",
        {"state": "starting", "ready": False, "started_at": 1.0, "completed_at": None},
        raising=False,
    )

    with pytest.raises(api_server.HTTPException) as exc_info:
        asyncio.run(
            api_server.admin_runtime_promote_active(
                api_server.RuntimePromoteActiveRequest(reason="test.cutover", reconnect_hub_root=True)
            )
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["error"] == "runtime_boot_not_ready"
    assert api_server.runtime_transition_role() == "candidate"


def test_member_candidate_promotion_does_not_claim_hub_root_authority(monkeypatch, tmp_path) -> None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    registry = ApplicationRegistryProjection(tmp_path / "state")
    monkeypatch.setattr(api_server, "_application_registry_projection_service", lambda: registry)
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "0")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "rt-b-c-abcdef12")
    monkeypatch.setenv("ADAOS_ACTIVE_CORE_SLOT", "B")
    monkeypatch.setenv("ADAOS_RUNTIME_PORT", "8778")
    monkeypatch.setattr(
        api_server.app.state,
        "runtime_boot_readiness",
        {"state": "ready", "ready": True, "started_at": 1.0, "completed_at": 2.0},
        raising=False,
    )
    from adaos.services import autostart

    wait_values: list[bool] = []
    member_reconnect_forces: list[bool] = []

    async def _reconnect(*, wait_for_authority: bool, **_kwargs):
        wait_values.append(wait_for_authority)
        return {"ok": True, "authority": {"required": False, "ready": None}}

    monkeypatch.setattr(api_server, "get_ctx", lambda: types.SimpleNamespace(config=types.SimpleNamespace(role="member")))
    monkeypatch.setattr(
        autostart,
        "ensure_linux_process_handoff_unit",
        lambda: {"ok": True, "changed": False, "kill_mode": "process"},
    )
    monkeypatch.setattr(api_server, "request_hub_root_reconnect", _reconnect)

    async def _member_reconnect(*, force: bool = False):
        member_reconnect_forces.append(force)
        return {"ok": True, "accepted": True, "role": "member"}

    monkeypatch.setattr(api_server, "request_member_hub_reconnect", _member_reconnect)
    monkeypatch.setattr(
        api_server,
        "_schedule_promoted_runtime_service_start",
        lambda _reason: {"background": True, "scheduled": True},
    )
    monkeypatch.setattr(api_server, "_promote_project_deployment_authority", lambda: None)

    payload = asyncio.run(
        api_server.admin_runtime_promote_active(
            api_server.RuntimePromoteActiveRequest(reason="test.member.cutover", reconnect_hub_root=True)
        )
    )

    assert payload["ok"] is True
    assert payload["reconnect"]["role"] == "member"
    assert payload["reconnect"]["authority"] == {
        "kind": "member_hub",
        "required": False,
        "ready": None,
    }
    assert member_reconnect_forces == [True]
    assert wait_values == []
    assert registry.latest_epoch()["runtime_instance_id"] == payload["runtime"]["runtime_instance_id"]


def test_admin_root_mcp_logs_returns_local_logs_by_default(monkeypatch) -> None:
    monkeypatch.setattr(api_server, "normalize_log_category", lambda category: "adaos")
    monkeypatch.setattr(api_server, "get_ctx", lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn_local")))
    monkeypatch.setattr(
        api_server,
        "list_local_logs",
        lambda **kwargs: {
            "category": kwargs["category"],
            "source_mode": kwargs["source_mode"],
            "items": [{"name": "adaos.log"}],
        },
    )

    payload = asyncio.run(api_server.admin_root_mcp_logs("adaos", limit=2, lines=50))

    assert payload["ok"] is True
    assert payload["logs"]["category"] == "adaos"
    assert payload["logs"]["source_mode"] == "node_local_logs_dir"
    assert payload["logs"]["items"][0]["name"] == "adaos.log"


def test_admin_root_mcp_logs_aggregates_active_subnet_logs(monkeypatch) -> None:
    monkeypatch.setattr(api_server, "normalize_log_category", lambda category: "yjs")
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: types.SimpleNamespace(config=types.SimpleNamespace(subnet_id="sn_92ffc943")),
    )

    async def _aggregate_subnet_logs(**kwargs):
        assert kwargs["category"] == "yjs"
        assert kwargs["subnet_id"] == "sn_92ffc943"
        assert kwargs["limit"] == 4
        assert kwargs["lines"] == 120
        assert kwargs["contains"] == "desktop"
        assert kwargs["include_hub"] is False
        return {
            "category": "yjs",
            "scope": "subnet_active",
            "nodes": [{"node_id": "member:alpha", "ok": True}],
        }

    monkeypatch.setattr(api_server, "aggregate_subnet_logs", _aggregate_subnet_logs)

    payload = asyncio.run(
        api_server.admin_root_mcp_logs(
            "yjs",
            limit=4,
            lines=120,
            contains="desktop",
            scope="subnet_active",
            include_hub=False,
        )
    )

    assert payload["ok"] is True
    assert payload["logs"]["category"] == "yjs"
    assert payload["logs"]["scope"] == "subnet_active"
    assert payload["logs"]["nodes"][0]["node_id"] == "member:alpha"
