from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from typer.testing import CliRunner

from adaos.apps import supervisor
from adaos.apps.cli import supervised_node
from adaos.apps.cli.commands import api as api_cmd, dev as dev_cmd
from adaos.apps.supervisor_runtime.source import CheckoutRuntimeSource
from adaos.services import core_update_policy


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    python = tmp_path / "selected-python"
    python.touch()
    return CheckoutRuntimeSource(root, python)


@pytest.mark.parametrize("checkout_profile", [True, False])
def test_controller_self_restart_preserves_exact_source_profile(monkeypatch, checkout, tmp_path, checkout_profile):
    from adaos.services import autostart

    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))
    source = checkout if checkout_profile else None
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                           token="fixture", checkout_source=source)
    context = object()
    spec = object()
    observed = {}

    def make_spec(ctx, **kwargs):
        assert ctx is context
        observed.update(kwargs)
        return spec

    def refresh(ctx, value):
        assert ctx is context and value is spec
        return {"ok": True}

    monkeypatch.setattr(supervisor, "get_ctx", lambda: context)
    monkeypatch.setattr(autostart, "default_spec", make_spec)
    monkeypatch.setattr(autostart, "refresh_wrapper", refresh)
    assert manager._refresh_autostart_wrapper(reason="fixture.restart")["ok"] is True
    assert observed["checkout"] is source


def test_checkout_launch_does_not_consult_historical_slots(monkeypatch, checkout, tmp_path):
    def unexpected(*args, **kwargs):
        pytest.fail("checkout must not read an A/B slot")
    for name in ("active_slot", "active_slot_manifest", "core_slot_status", "read_slot_manifest"):
        monkeypatch.setattr(supervisor, name, unexpected)
    monkeypatch.setenv("ADAOS_ACTIVE_CORE_SLOT", "B")
    monkeypatch.setenv("ADAOS_SLOT_REPO_ROOT", "obsolete")
    monkeypatch.setenv("ADAOS_GIT_COMMIT", "obsolete")
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                           token="test", checkout_source=checkout)
    argv, command, env, cwd, instance, role = manager._runtime_launch_spec(profile_mode="normal")
    assert argv == [str(checkout.python), "-m", "adaos.apps.checkout_runner",
                    "--host", "127.0.0.1", "--port", "8877"]
    assert command is None and cwd == str(checkout.repo_root)
    assert env["PYTHONPATH"] == str(checkout.repo_root / "src")
    assert env["ADAOS_RUNTIME_INSTANCE_ID"] == instance
    assert env["ADAOS_SUPERVISOR_ENABLED"] == "1" and role == "active"
    assert env["ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED"] == "1"
    assert env["ADAOS_SUPERVISOR_SOURCE_MODE"] == "checkout"
    assert env["ADAOS_SKIP_PENDING_CORE_UPDATE"] == "1"
    assert all(key not in env for key in ("ADAOS_ACTIVE_CORE_SLOT", "ADAOS_SLOT_REPO_ROOT", "ADAOS_GIT_COMMIT"))
    assert manager.active_runtime_slot() is None
    assert manager.source_profile()["checkout"] == checkout.identity()
    monkeypatch.setenv("ADAOS_SUPERVISOR_SOURCE_MODE", "checkout")
    monkeypatch.setenv("ADAOS_DEV_ALLOW_CORE_UPDATE", "1")
    assert core_update_policy.core_update_reactions_disabled_reason() == "supervised_checkout_core_update_disabled"
    with pytest.raises(HTTPException) as error:
        manager._require_slot_profile()
    assert error.value.status_code == 409


@pytest.mark.parametrize("indexed", [False, True])
def test_installed_supervisor_reads_the_running_packages_access_link_format(monkeypatch, tmp_path, indexed):
    from adaos.adapters.db import access_link_store

    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877, token="fixture")
    package = tmp_path / "Lib" / "site-packages" / "adaos"
    marker = package / "abi" / "access-link-store-format.v1.json"
    marker.parent.mkdir(parents=True)
    marker.write_text('{"format":"indexed-v1"}', encoding="utf-8")
    monkeypatch.setattr(supervisor, "__file__", str(package / "apps" / "supervisor.py"))
    monkeypatch.setattr(access_link_store, "indexed_access_link_store_active", lambda _sql: indexed)
    monkeypatch.setattr(access_link_store, "export_legacy_registry_for_offline_rollback",
                        lambda _sql: pytest.fail("installed first boot must not export the access store"))

    env = {access_link_store.ACCESS_LINK_FORMAT_ENV: "stale"}
    manager._prepare_access_link_runtime_format(env, None, passive=False)
    assert env[access_link_store.ACCESS_LINK_FORMAT_ENV] == access_link_store.ACCESS_LINK_FORMAT_INDEXED

    marker.unlink()
    with pytest.raises(RuntimeError, match="access_link_store_target_source_unverified"):
        manager._prepare_access_link_runtime_format(env, None, passive=False)
    assert access_link_store.ACCESS_LINK_FORMAT_ENV not in env


def test_explicit_legacy_source_keeps_its_cold_rollback_format(monkeypatch, tmp_path):
    from adaos.adapters.db import access_link_store

    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877, token="fixture")
    legacy = tmp_path / "legacy-checkout"
    (legacy / "src" / "adaos").mkdir(parents=True)
    monkeypatch.setattr(access_link_store, "indexed_access_link_store_active", lambda _sql: True)
    exports = []
    monkeypatch.setattr(access_link_store, "export_legacy_registry_for_offline_rollback", exports.append)

    env = {access_link_store.ACCESS_LINK_FORMAT_ENV: "stale"}
    manager._prepare_access_link_runtime_format(env, str(legacy), passive=False)
    assert len(exports) == 1
    assert access_link_store.ACCESS_LINK_FORMAT_ENV not in env


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_operator_stop_intent_survives_control_owner_recreation(monkeypatch, checkout, confirmed):
    path = checkout.repo_root / "operator-stop.json"
    monkeypatch.setattr(supervisor, "_operator_stop_intent_path", lambda: path)
    monkeypatch.setattr(supervisor, "_listener_running", lambda *_args: False)
    monkeypatch.setattr(supervisor, "realtime_sidecar_listener_snapshot", lambda *_args, **_kwargs: {"listener_running": False})
    monkeypatch.setattr(supervisor, "_register_core_update_status_sink", lambda _: None)
    original = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                            token="test", checkout_source=checkout)
    profile = {**original.source_profile(), "node_id": "fixture-node", "subnet_id": "fixture-subnet"}
    monkeypatch.setattr(original, "source_profile", lambda: profile)
    original._record_operator_stop("operator.fixture", confirmed=confirmed)
    replacement = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                               token="test", checkout_source=checkout)
    monkeypatch.setattr(replacement, "source_profile", lambda: profile)
    monkeypatch.setattr(replacement._runtime_event_publisher, "start", Mock())
    monkeypatch.setattr(replacement, "_persist_runtime_state", Mock())
    snapshot = Mock()
    monkeypatch.setattr(replacement, "_refresh_status_snapshot", snapshot)
    start_node = AsyncMock()
    monkeypatch.setattr(replacement, "start_node", start_node)
    await replacement.start()
    start_node.assert_not_awaited()
    assert replacement._desired_running is False
    assert replacement._operator_stop_receipt["state"] == ("confirmed" if confirmed else "requested")
    if confirmed:
        replacement._persist_runtime_state.assert_called_once()
    else:
        assert replacement._last_error.startswith("operator_stop_unconfirmed")
        snapshot.assert_called_once_with(reason="operator_stop_requires_reconciliation", persist=False)
        replacement._persist_runtime_state.assert_not_called()
    await replacement.start(explicit_start=True)
    start_node.assert_awaited_once_with(reason="supervisor.start")


@pytest.mark.asyncio
async def test_core_restarts_and_full_node_stop_share_lifecycle(monkeypatch, checkout):
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                           token="test", checkout_source=checkout)
    receipt = {**checkout.identity(), "commit": "test-commit", "version": "test"}
    prepare = AsyncMock(return_value=receipt)
    monkeypatch.setattr(manager, "_prepare_checkout_source", prepare)
    monkeypatch.setattr(supervisor, "_listener_running", lambda *a: False)
    monkeypatch.setattr(manager, "_transition_continuity_guard_decision", lambda **kw: None)
    monkeypatch.setattr(manager, "_persist_runtime_state", Mock())
    monkeypatch.setattr(manager, "_runtime_state_payload", lambda: {})
    monkeypatch.setattr(supervisor, "_yjs_authority_handoff_guard_path", lambda: checkout.repo_root / "no-guard")
    monkeypatch.setattr(supervisor, "_operator_stop_intent_path", lambda: checkout.repo_root / "fixture-stop-receipt.json")
    profile = {**manager.source_profile(), "node_id": "fixture-node", "subnet_id": "fixture-subnet"}
    monkeypatch.setattr(manager, "source_profile", lambda: profile)
    stop_scopes = []
    started = []
    sidecar = SimpleNamespace(pid=10, poll=lambda: None)

    async def start_sidecar(**kwargs):
        manager._process_supervisor.track_sidecar(sidecar)

    async def spawn_runtime(*, prepared_checkout=None, **kwargs):
        assert prepared_checkout == receipt or manager._proc is not None
        if manager._proc is None:
            proc = SimpleNamespace(pid=20 + len(started), poll=lambda: None)
            started.append(proc)
            manager._process_supervisor.track_active(proc)

    async def retire(*, proc, graceful, reason, lifecycle_scope="subnet", **kwargs):
        stop_scopes.append(lifecycle_scope)
        manager._process_supervisor.track_active(None)

    async def monitor():
        await asyncio.Event().wait()

    async def stopped_transport(proc):
        proc.poll = lambda: 0
    stop_sidecar = AsyncMock(side_effect=stopped_transport)
    monkeypatch.setattr(manager, "_spawn_sidecar_locked", start_sidecar)
    monkeypatch.setattr(manager, "_spawn_runtime_locked", spawn_runtime)
    monkeypatch.setattr(manager, "_terminate_proc_locked", retire)
    monkeypatch.setattr(manager, "_terminate_candidate_proc_locked", AsyncMock())
    monkeypatch.setattr(manager, "monitor_forever", monitor)
    monkeypatch.setattr(supervisor, "stop_realtime_sidecar_subprocess", stop_sidecar)
    await manager.start_node()
    await manager.start_node()
    assert len(started) == 1
    monitor_task = manager._process_supervisor.monitor_task
    for _ in range(2):
        await manager.restart_runtime()
        assert manager._sidecar_proc is sidecar
        assert manager._process_supervisor.monitor_task is monitor_task
    assert len(started) == 3
    assert stop_scopes == ["runtime_retire", "runtime_retire"]
    stop_sidecar.assert_not_awaited()
    prepare.side_effect = RuntimeError("invalid selected source")
    current = manager._proc
    with pytest.raises(RuntimeError, match="invalid selected source"):
        await manager.restart_runtime()
    assert manager._proc is current and manager._sidecar_proc is sidecar
    assert len(stop_scopes) == 2
    await manager.stop_node()
    assert manager._operator_stop_intent()["state"] == "confirmed"
    assert stop_scopes[-1] == "subnet"
    stop_sidecar.assert_awaited_once_with(sidecar)
    assert manager._proc is None and manager._sidecar_proc is None
    assert not manager._desired_running
    assert monitor_task.done()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [True, False])
async def test_startup_timeout_rechecks_current_runtime_after_checkout_preflight(monkeypatch, checkout, recovered):
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                           token="test", checkout_source=checkout)
    manager._managed_runtime_instance_id = "rt-booting"
    manager._desired_running = True
    manager._last_error = "startup deadline elapsed"
    prepared = AsyncMock(return_value={"commit": "test-commit"})
    stopped = AsyncMock()
    spawned = AsyncMock()

    def confirmation(*, probe_timeout):
        prepared.assert_awaited_once()
        assert probe_timeout == 10.0
        return None if recovered else {"reason": "supervisor.runtime.startup_timeout"}

    monkeypatch.setattr(manager, "_transition_continuity_guard_decision_async", AsyncMock(return_value=None))
    monkeypatch.setattr(supervisor, "_yjs_authority_handoff_guard_path", lambda: checkout.repo_root / "no-guard")
    monkeypatch.setattr(manager, "_prepare_checkout_source", prepared)
    monkeypatch.setattr(manager, "_runtime_self_heal_decision", confirmation)
    monkeypatch.setattr(manager, "_terminate_proc_locked", stopped)
    monkeypatch.setattr(manager, "_spawn_runtime_locked", spawned)
    monkeypatch.setattr(manager, "_persist_runtime_state", Mock())
    monkeypatch.setattr(manager, "_runtime_state_payload", lambda: {"restart_count": manager._restart_count})

    result = await manager.restart_runtime(reason="supervisor.runtime.startup_timeout",
                                           expected_runtime_instance_id="rt-booting")

    if recovered:
        assert result["restart_count"] == 0
        assert manager._last_error is None
        stopped.assert_not_awaited()
        spawned.assert_not_awaited()
    else:
        assert result["restart_count"] == 1
        stopped.assert_awaited_once()
        spawned.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("responding_instance", ["rt-active", "rt-other", None])
async def test_api_unready_restart_checks_current_owner_after_preflight(monkeypatch, checkout, responding_instance):
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                           token="test", checkout_source=checkout)
    manager._process_supervisor.track_active(SimpleNamespace(pid=112, poll=lambda: None))
    manager._managed_runtime_instance_id = "rt-active"
    manager._managed_checkout_receipt = {"commit": "test-commit"}
    manager._desired_running = True
    prepared = AsyncMock(return_value=manager._managed_checkout_receipt)
    stopped = AsyncMock()
    spawned = AsyncMock()

    def probe(base_url, *, token, timeout):
        prepared.assert_awaited_once()
        assert base_url == "http://127.0.0.1:8877" and timeout == 10.0
        return {"ready": responding_instance is not None, "runtime": {
            "runtime_instance_id": responding_instance, "runtime_port": 8877,
            "transition_role": "active", "shared_state_write_authorized": True,
            "source": {"mode": "checkout", "commit": "test-commit"},
        }}

    monkeypatch.setattr(manager, "_transition_continuity_guard_decision_async", AsyncMock(return_value=None))
    monkeypatch.setattr(supervisor, "_yjs_authority_handoff_guard_path", lambda: checkout.repo_root / "no-guard")
    monkeypatch.setattr(supervisor, "_runtime_api_probe", probe)
    monkeypatch.setattr(manager, "_prepare_checkout_source", prepared)
    monkeypatch.setattr(manager, "_terminate_proc_locked", stopped)
    monkeypatch.setattr(manager, "_spawn_runtime_locked", spawned)
    monkeypatch.setattr(manager, "_persist_runtime_state", Mock())
    monkeypatch.setattr(manager, "_runtime_state_payload", lambda: {"restart_count": manager._restart_count})

    result = await manager.restart_runtime(reason="supervisor.runtime.api_unready",
                                           expected_runtime_instance_id="rt-active")

    if responding_instance == "rt-active":
        assert result["restart_count"] == 0
        stopped.assert_not_awaited()
        spawned.assert_not_awaited()
    else:
        assert result["restart_count"] == 1
        stopped.assert_awaited_once()
        spawned.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_checkout_runtime_does_not_touch_sidecar(monkeypatch, checkout):
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                           token="test", checkout_source=checkout)
    monkeypatch.setattr(supervisor, "_yjs_authority_handoff_guard_path", lambda: checkout.repo_root / "none")
    monkeypatch.setattr(supervisor, "_listener_running", lambda *args: True)
    monkeypatch.setattr(manager, "_adopt_active_runtime_listener", lambda **kwargs: False)
    spawn = AsyncMock()
    monkeypatch.setattr(manager, "_spawn_sidecar_locked", spawn)
    with pytest.raises(RuntimeError, match="not_owned"):
        await manager.start_node()
    assert manager._operator_stop_intent() is None
    spawn.assert_not_awaited()


@pytest.mark.parametrize("boot_commit", ["commit-during-start", None])
def test_checkout_health_uses_instance_identity_when_head_changes(monkeypatch, checkout, boot_commit):
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                           token="test", checkout_source=checkout)
    manager._process_supervisor.track_active(SimpleNamespace(pid=4242, poll=lambda: None))
    manager._managed_checkout_receipt = {**checkout.identity(), "commit": "commit-before-start"}
    manager._managed_runtime_instance_id = "new-boot"
    manager._managed_transition_role = "active"
    manager._managed_runtime_boot_pending = True
    manager._desired_running = True
    identity = {"runtime_instance_id": "new-boot", "slot": None, "transition_role": "active",
                "shared_state_write_authorized": True, "runtime_port": 8877,
                "source": {"mode": "checkout", "commit": boot_commit, "version": "test", "source_dirty": True}}
    monkeypatch.setattr(supervisor, "_listener_running", lambda *_: True)
    monkeypatch.setattr(supervisor, "_runtime_api_probe", lambda *a, **k: {"ready": True, "runtime": identity})

    assert manager._runtime_self_heal_decision() is None
    assert manager._managed_runtime_api_identity_verified is True
    assert manager._managed_runtime_boot_pending is False
    binding = supervisor._read_json(supervisor._supervisor_state_dir() / "realtime-binding.json")
    assert binding["ready"] is True
    assert binding["runtime_instance_id"] == "new-boot"
    status = manager.status()
    assert status["managed_matches_source"] is True
    running_checkout = status["source_profile"]["running_checkout"]
    assert running_checkout == {**checkout.identity(), "commit": boot_commit, "version": "test", "source_dirty": True}

    for changes in ({"slot": "B"}, {"runtime_instance_id": "old-boot"},
                    {"source": {"mode": "managed_slot", "commit": boot_commit}}, {"transition_role": "candidate"},
                    {"shared_state_write_authorized": False}):
        assert manager._refresh_managed_runtime_api_identity(
            current_slot=None, probe={"runtime": {**identity, **changes}}) is False
    assert manager.source_profile()["running_checkout"] == running_checkout


@pytest.mark.parametrize("invalid_proof, retained_commit", [
    (None, "preflight"), (None, None), ("node", "preflight"), ("instance", "preflight"),
])
def test_checkout_adoption_uses_previous_owner_identity(monkeypatch, checkout, invalid_proof, retained_commit):
    node = {"node_id": "fixture-node", "subnet_id": "fixture-subnet"}
    monkeypatch.setattr(supervisor, "load_config", lambda: SimpleNamespace(**node))
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                           token="fixture", checkout_source=checkout)
    running_checkout = checkout.identity()
    if retained_commit:
        running_checkout["commit"] = retained_commit
    profile = {**manager.source_profile(), "running_checkout": running_checkout}
    persisted = {"source_profile": profile, "runtime_instance_id": "checkout-boot"}
    proc = SimpleNamespace(pid=4242, cwd=str(checkout.repo_root), launch_instance_id="checkout-boot")
    identity = {"runtime_instance_id": "other-boot" if invalid_proof == "instance" else "checkout-boot",
                "transition_role": "active", "shared_state_write_authorized": True, "runtime_port": 8877,
                "source": {"mode": "checkout", "commit": "boot-commit"}}
    node_probe = {**node, "node_id": "other-node"} if invalid_proof == "node" else node

    def get(url, **kwargs):
        response = Mock()
        response.json.return_value = node_probe if "/api/node/status" in url else {"runtime": identity}
        return supervisor.contextlib.nullcontext(response)

    monkeypatch.setattr(supervisor, "_listener_owner_pid", lambda *_: proc.pid)
    monkeypatch.setattr(supervisor, "_runtime_api_ready", lambda *a, **k: True)
    monkeypatch.setattr(supervisor, "_AdoptedProcess", lambda _pid: proc)
    monkeypatch.setattr(supervisor, "_read_json", lambda _path: persisted)
    monkeypatch.setattr(supervisor.requests, "get", get)
    monkeypatch.setattr(manager, "_reset_memory_baseline_scope", lambda **kwargs: None)

    if invalid_proof:
        with pytest.raises(RuntimeError, match="checkout_runtime_listener_not_owned"):
            manager._adopt_active_runtime_listener(reason="test")
        assert manager._proc is None
        return
    assert manager._adopt_active_runtime_listener(reason="test") is True
    assert manager._proc is proc
    assert manager._managed_runtime_api_identity_verified is True
    assert manager.source_profile()["running_checkout"]["commit"] == "boot-commit"


def test_installed_package_identity_proves_current_writer_before_first_slot(monkeypatch, tmp_path):
    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877, token="fixture")
    monkeypatch.setattr(manager, "active_runtime_slot", lambda: None)
    monkeypatch.setattr(manager, "runtime_slot_manifest", lambda: None)
    monkeypatch.setattr(supervisor, "read_core_update_status", lambda: {})
    monkeypatch.setattr(supervisor, "_listener_running", lambda *_: True)
    proc = SimpleNamespace(pid=4242, poll=lambda: None, args=[
        supervisor.sys.executable, "-m", "adaos.apps.autostart_runner", "--host", "127.0.0.1", "--port", "8877",
    ], _adaos_runtime_instance_id="installed-boot")
    manager._process_supervisor.track_active(proc)
    manager._managed_runtime_instance_id = "installed-boot"
    manager._managed_transition_role = "active"
    manager._managed_runtime_port = 8877
    identity = {"runtime_instance_id": "installed-boot", "slot": None, "transition_role": "active",
                "shared_state_write_authorized": True, "runtime_port": 8877, "source": {"mode": "package"}}
    probe = {"ready": True, "runtime": identity}
    monkeypatch.setattr(supervisor, "_runtime_api_probe", lambda *a, **k: probe)
    binding_path = supervisor._supervisor_state_dir() / "realtime-binding.json"

    manager._runtime_self_heal_decision()
    binding = supervisor._read_json(binding_path)
    assert binding["ready"] is True
    assert binding["runtime_instance_id"] == "installed-boot"
    assert binding["authority_state"] == "verified"

    for changes in ({"slot": "B"}, {"runtime_instance_id": "old-boot"}, {"runtime_port": 8878},
                    {"transition_role": "candidate"}, {"source": {"mode": "checkout"}},
                    {"source": {"mode": "package", "slot": "B"}}, {"shared_state_write_authorized": False}):
        assert manager._refresh_managed_runtime_api_identity(
            current_slot=None, probe={"runtime": {**identity, **changes}}) is False
    proc.args[2] = "unknown.runner"
    assert manager._refresh_managed_runtime_api_identity(current_slot=None, probe=probe) is False
    manager._process_supervisor.track_active(None)
    assert manager._refresh_managed_runtime_api_identity(current_slot=None, probe=probe) is False


@pytest.mark.parametrize("invalid_proof", [None, "launch", "receipt", "listener"])
def test_installed_package_adoption_checks_previous_owner_and_listener_identity(monkeypatch, tmp_path, invalid_proof):
    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877, token="fixture")
    profile = {**manager.source_profile(), "node_id": "fixture-node", "subnet_id": "fixture-subnet"}
    monkeypatch.setattr(manager, "source_profile", lambda: profile)
    monkeypatch.setattr(manager, "active_runtime_slot", lambda: None)
    monkeypatch.setattr(supervisor, "_listener_owner_pid", lambda *_: 4242)
    monkeypatch.setattr(supervisor, "_runtime_api_ready", lambda *a, **k: True)
    monkeypatch.setattr(manager, "_reset_memory_baseline_scope", lambda **kwargs: None)
    proc = SimpleNamespace(pid=4242, poll=lambda: None, cwd=str(tmp_path), launch_instance_id="installed-boot", args=[
        supervisor.sys.executable, "-m", "adaos.apps.autostart_runner", "--host", "127.0.0.1", "--port", "8877",
    ])
    receipt = {"source_profile": profile, "runtime_instance_id": "installed-boot", "transition_role": "active",
               "managed_slot": None, "managed_runtime_port": 8877}
    identity = {"runtime_instance_id": "installed-boot", "slot": None, "transition_role": "active",
                "shared_state_write_authorized": True, "runtime_port": 8877, "source": {"mode": "package"}}
    if invalid_proof == "launch":
        proc.launch_instance_id = "other-boot"
    if invalid_proof == "receipt":
        receipt["managed_slot"] = "B"
    if invalid_proof == "listener":
        identity["source"] = {"mode": "checkout"}
    monkeypatch.setattr(supervisor, "_AdoptedProcess", lambda _pid: proc)
    monkeypatch.setattr(supervisor, "_read_json", lambda _path: receipt)
    response = Mock()
    response.json.return_value = {"runtime": identity}
    monkeypatch.setattr(supervisor.requests, "get", lambda *a, **k: supervisor.contextlib.nullcontext(response))

    if invalid_proof:
        with pytest.raises(supervisor.RuntimeOwnershipConflict, match="installed_package_listener_owner_unverified"):
            manager._adopt_active_runtime_listener(reason="test")
        assert manager._proc is None
        return
    assert manager._adopt_active_runtime_listener(reason="test") is True
    assert manager._proc is proc
    assert manager._refresh_managed_runtime_api_identity(current_slot=None, probe={"runtime": identity}) is True


def test_runtime_shutdown_checks_owned_listener_and_instance(monkeypatch, checkout):
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                           token="test", checkout_source=checkout)
    proc = SimpleNamespace(pid=987654, poll=lambda: None)
    monkeypatch.setattr(supervisor, "_listener_owner_pid", lambda *_: 123456)
    assert not manager._runtime_shutdown_owner_matches(proc, "http://127.0.0.1:8877", "expected")
    monkeypatch.setattr(supervisor, "_listener_owner_pid", lambda *_: proc.pid)
    assert manager._runtime_shutdown_owner_matches(proc, "http://127.0.0.1:8877", "expected")
    assert not manager._runtime_shutdown_owner_matches(proc, "http://127.0.0.1:8877", "")
    monkeypatch.setattr(supervisor, "_listener_owner_pid", lambda *_: None)
    monkeypatch.setattr(supervisor, "_runtime_api_probe", lambda *a, **k: {"runtime": {"runtime_instance_id": "other"}})
    assert not manager._runtime_shutdown_owner_matches(proc, "http://127.0.0.1:8877", "expected")


def test_sidecar_recovery_retains_the_original_companion_launcher(monkeypatch, checkout):
    manager = supervisor.SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877,
                                           token="test", checkout_source=checkout)
    profile = {**manager.source_profile(), "node_id": "fixture-node", "subnet_id": "fixture-subnet"}
    monkeypatch.setattr(manager, "source_profile", lambda: profile)
    record = {"source_profile": profile, "sidecar": {"process": {
        "managed_pid": 100, "managed_created_at": 123.0, "listener_pid": 101,
    }}}
    monkeypatch.setattr(supervisor, "_read_json", lambda _path: record)
    process = SimpleNamespace(create_time=lambda: 123.0, children=lambda **kwargs: [SimpleNamespace(pid=102)])
    monkeypatch.setattr(supervisor, "psutil", SimpleNamespace(Process=lambda pid: process))
    # The primary may have independently restarted while the launcher lived.
    assert manager._persisted_sidecar_owner(102) == 100
    assert manager._persisted_sidecar_owner(999) is None
    process.create_time = lambda: 124.0
    assert manager._persisted_sidecar_owner(102) is None


@pytest.mark.asyncio
async def test_shutdown_body_cannot_retire_replacement_instance(monkeypatch):
    from adaos.apps.api import server
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "replacement")
    monkeypatch.setattr(server, "request_drain", lambda **kw: pytest.fail("must not drain replacement"))
    with pytest.raises(HTTPException) as error:
        await server.admin_shutdown(server.ShutdownRequest(expected_runtime_instance_id="retired"), None)
    assert error.value.status_code == 409


def test_cli_serve_delegates_one_supervisor_profile(monkeypatch):
    call = Mock()
    monkeypatch.setattr(api_cmd, "serve_supervised_node", call)
    monkeypatch.setenv("ENV_TYPE", "dev")
    runner = CliRunner()
    assert runner.invoke(dev_cmd.app, ["serve", "--port", "8877"]).exit_code == 0
    assert call.call_args.kwargs["checkout"] is True
    assert call.call_args.kwargs["port"] == 8877
    assert runner.invoke(api_cmd.app, ["serve"]).exit_code == 0
    assert call.call_args.kwargs["checkout"] is True
    monkeypatch.setenv("ENV_TYPE", "prod")
    assert runner.invoke(api_cmd.app, ["serve"]).exit_code == 0
    assert call.call_args.kwargs["checkout"] is False


def test_root_node_lifecycle_reuses_the_same_supervisor(monkeypatch, tmp_path):
    from adaos.apps.cli import app as cli_app

    monkeypatch.setenv("ENV_TYPE", "dev")
    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setattr(cli_app, "init_ctx", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli_app, "ensure_environment", lambda: None)
    monkeypatch.setattr(api_cmd, "load_config", lambda: SimpleNamespace(
        role="hub", local_api_url="http://127.0.0.1:8877",
    ))
    manager = Mock()
    manager.start.return_value = {"runtime_state": "ready", "runtime_url": "http://127.0.0.1:8877"}
    manager.restart.return_value = manager.start.return_value
    monkeypatch.setattr(supervised_node, "LocalSupervisor", lambda **kwargs: manager)
    source = object()
    monkeypatch.setattr(supervised_node, "checkout_source", lambda: source)
    runner = CliRunner()
    for args in (["start"], ["restart"], ["stop"]):
        result = runner.invoke(cli_app.app, args)
        assert result.exit_code == 0, result.output
    manager.start.assert_called_once_with(source=source, host="127.0.0.1", port=8877, foreground=False)
    manager.restart.assert_called_once_with()
    manager.stop.assert_called_once_with()


@pytest.mark.parametrize("environment,explicit,use_checkout", [
    ("dev", None, True), ("prod", None, False), ("prod", True, True), ("dev", False, False),
])
def test_autostart_source_selection_is_shared(monkeypatch, environment, explicit, use_checkout):
    from adaos.apps.cli.commands import setup

    ctx = SimpleNamespace(settings=SimpleNamespace(env_type=environment))
    source = object()
    monkeypatch.setattr(supervised_node, "checkout_source", lambda: source)
    spec = Mock()
    monkeypatch.setattr(setup, "default_autostart_spec", spec)
    setup._selected_autostart_spec(ctx, checkout=explicit)
    spec.assert_called_once_with(ctx, checkout=source if use_checkout else None)


def test_local_supervisor_checks_identity_and_delegates(monkeypatch, checkout, tmp_path):
    monkeypatch.setattr(supervised_node, "current_base_dir", lambda: tmp_path)
    monkeypatch.setattr(supervised_node, "load_config", lambda: SimpleNamespace(node_id="node", subnet_id="net"))
    monkeypatch.setattr(supervised_node, "resolve_control_token", lambda **kw: "test-token")
    monkeypatch.setattr(supervised_node, "supervisor_host_from_env", lambda: "127.0.0.1")
    monkeypatch.setattr(supervised_node, "supervisor_port_from_env", lambda: 8876)
    client = supervised_node.LocalSupervisor()
    status = {"source_profile": {"base_dir": str(tmp_path), "node_id": "node", "subnet_id": "net",
                                  "mode": "checkout", "checkout": checkout.identity()},
              "runtime_url": "http://127.0.0.1:8877", "runtime_instance_id": "initial",
              "runtime_state": "ready", "desired_running": True, "managed_matches_source": True}
    response = Mock(status_code=200)
    response.json.return_value = status
    monkeypatch.setattr(client.session, "get", Mock(return_value=response))
    post = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(client.session, "post", post)

    assert client.start(source=checkout, host="127.0.0.1", port=8877) == status
    assert post.call_args.args[0].endswith("/node/start")
    with pytest.raises(RuntimeError, match="endpoint differs"):
        client.start(source=checkout, host="127.0.0.1", port=8878)
    status["source_profile"]["node_id"] = "foreign"
    with pytest.raises(RuntimeError, match="different or unverified"):
        client.restart()
    assert post.call_count == 1
