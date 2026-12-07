import asyncio
import json
import os
import sys
import types
from pathlib import Path

import pytest

from adaos.apps.cli.commands.api import (
    ManagedRuntimeConflict,
    _advertise_base,
    _configure_runtime_endpoint_env,
    _ensure_api_serve_dev_sidecar,
    _find_matching_server_pids,
    _is_local_url,
    _missing_runtime_preflight_required_files,
    _parse_windows_dynamic_port_range,
    _parse_windows_tcp_excluded_ranges,
    _probe_api_bind_availability,
    _process_matches_bind,
    _prune_stale_api_pidfiles,
    _run_api_pre_stop_preflight,
    _runtime_import_preflight_timeout_sec,
    _runtime_import_preflight_required,
    _resolve_stop_bind,
    _resolve_bind,
    _resolve_implicit_api_port_fallback,
    _stop_previous_server,
    _write_pidfile,
    app,
)
from adaos.apps.cli.commands import api as api_cmd
from adaos.apps.cli.commands import dev as dev_cmd
from adaos.services.runtime_dotenv import merged_runtime_dotenv_env
from adaos.services.node_config import NodeConfig
from adaos.services import runtime_paths
from adaos.services.root_mcp.logs import root_log_capture
from typer.testing import CliRunner


def test_advertise_base_uses_loopback_for_wildcard_bind():
    assert _advertise_base("0.0.0.0", 8779) == "http://127.0.0.1:8779"
    assert _advertise_base("::", 8779) == "http://127.0.0.1:8779"


def test_write_pidfile_records_server_owner(tmp_path):
    path = tmp_path / "serve.json"

    _write_pidfile(path, host="127.0.0.1", port=8778, advertised_base="http://127.0.0.1:8778", owner="autostart")

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["owner"] == "autostart"
    assert data["port"] == 8778


def test_prune_stale_api_pidfiles_removes_dead_owner_and_keeps_live_runtime(monkeypatch, tmp_path):
    dead = tmp_path / "serve-127.0.0.1-8778.json"
    live = tmp_path / "serve-127.0.0.1-8777.json"
    dead.write_text(json.dumps({"pid": 100}), encoding="utf-8")
    live.write_text(json.dumps({"pid": 200}), encoding="utf-8")
    monkeypatch.setattr(
        api_cmd,
        "_pidfile_has_live_adaos_owner",
        lambda data: int((data or {}).get("pid") or 0) == 200,
    )

    removed = _prune_stale_api_pidfiles(tmp_path)

    assert removed == [dead]
    assert not dead.exists()
    assert live.exists()


def test_resolve_bind_prefers_saved_local_hub_port():
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8779",
        local_api_url="http://127.0.0.1:8779",
        token="t1",
    )
    assert _resolve_bind(conf, "127.0.0.1", 8777) == ("127.0.0.1", 8779)


def test_resolve_bind_ignores_remote_hub_url_for_local_bind():
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="https://api.inimatic.com/hubs/sn_1",
        token="t1",
    )
    assert _resolve_bind(conf, "127.0.0.1", 8777) == ("127.0.0.1", 8777)
    assert not _is_local_url(conf.hub_url)


def test_resolve_bind_keeps_explicit_slot_port_for_supervisor_managed_runtime(monkeypatch):
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8778",
        token="t1",
    )
    assert _resolve_bind(conf, "127.0.0.1", 8777) == ("127.0.0.1", 8777)


def test_resolve_stop_bind_uses_local_hub_url():
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8779",
        local_api_url="http://127.0.0.1:8779",
        token="t1",
    )
    assert _resolve_stop_bind(conf) == ("127.0.0.1", 8779)


def test_runtime_preflight_requires_redevice_sdk(tmp_path):
    missing = _missing_runtime_preflight_required_files(tmp_path)

    assert "src/adaos/sdk/redevice.py" in missing
    assert "src/adaos/apps/api/server.py" in missing


def test_runtime_import_preflight_timeout_allows_slow_user_nodes(monkeypatch):
    monkeypatch.delenv("ADAOS_API_RUNTIME_IMPORT_PREFLIGHT_TIMEOUT_SEC", raising=False)
    assert _runtime_import_preflight_timeout_sec() == 300.0

    monkeypatch.setenv("ADAOS_API_RUNTIME_IMPORT_PREFLIGHT_TIMEOUT_SEC", "10")
    assert _runtime_import_preflight_timeout_sec() == 45.0

    monkeypatch.setenv("ADAOS_API_RUNTIME_IMPORT_PREFLIGHT_TIMEOUT_SEC", "1200")
    assert _runtime_import_preflight_timeout_sec() == 900.0

    monkeypatch.setenv("ADAOS_API_RUNTIME_IMPORT_PREFLIGHT_TIMEOUT_SEC", "invalid")
    assert _runtime_import_preflight_timeout_sec() == 300.0


def test_parse_windows_tcp_excluded_ranges():
    output = """
Protocol tcp Port Exclusion Ranges

Start Port    End Port
----------    --------
      8730        8829
     50000       50059     *
"""

    assert _parse_windows_tcp_excluded_ranges(output) == [(8730, 8829), (50000, 50059)]


def test_parse_windows_dynamic_port_range():
    output = """
Protocol tcp Dynamic Port Range
---------------------------------
Start Port      : 1024
Number of Ports : 13977
"""

    assert _parse_windows_dynamic_port_range(output) == {"start": 1024, "count": 13977, "end": 15000}


def test_bind_preflight_reports_windows_excluded_port(monkeypatch):
    monkeypatch.setattr("adaos.apps.cli.commands.api._tcp_exclusion_for_port", lambda host, port: (8730, 8829))

    result = _probe_api_bind_availability("127.0.0.1", 8777)

    assert result["ok"] is False
    assert result["error"] == "PortExcluded"
    assert result["range"] == [8730, 8829]


def test_diagnostics_and_root_snapshots_follow_node_home(monkeypatch, tmp_path):
    node_home = tmp_path / "node-home"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ADAOS_BASE_DIR", str(node_home))
    monkeypatch.setattr(runtime_paths, "_ctx_path", lambda _: None)

    report = Path(api_cmd._write_api_bind_diagnostic({"port": 8777}))
    with root_log_capture("root.log") as snapshot:
        snapshot.write_text("root log\n", encoding="utf-8")

    assert report.parent.parent == node_home / "diagnostics"
    assert snapshot.parent.parent == node_home / "logs" / "snapshots" / "root"
    assert snapshot.name == "root.log"
    for path in (report, snapshot):
        manifest = path.parent / ".adaos-storage.json"
        assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "complete"
    assert not (tmp_path / ".adaos").exists()


def test_implicit_api_port_repair_precedes_fallback(monkeypatch):
    monkeypatch.setattr(
        api_cmd,
        "_probe_api_bind_availability",
        lambda host, port: {"ok": False, "error": "PortExcluded"} if int(port) == 8777 else {"ok": True},
    )
    monkeypatch.setattr(api_cmd, "_repo_root_for_runtime_preflight", lambda: types.SimpleNamespace())
    monkeypatch.setattr(
        api_cmd,
        "_repair_windows_api_port_exclusion",
        lambda host, port, probe: {"attempted": True, "repaired": True},
    )

    assert _resolve_implicit_api_port_fallback("127.0.0.1", 8777, explicit_port=False) == ("127.0.0.1", 8777)


def test_implicit_api_port_fallback_skips_windows_reserved_port(monkeypatch, tmp_path):
    def _probe(host, port):
        if int(port) == 8779:
            return {"ok": False, "error": "PortExcluded"}
        if int(port) == 8877:
            return {"ok": True}
        return {"ok": False, "error": "PermissionDenied"}

    monkeypatch.setattr("adaos.apps.cli.commands.api._probe_api_bind_availability", _probe)
    monkeypatch.setattr(api_cmd, "current_base_dir", lambda: tmp_path)

    assert _resolve_implicit_api_port_fallback("127.0.0.1", 8779, explicit_port=False) == ("127.0.0.1", 8877)
    assert _resolve_implicit_api_port_fallback("127.0.0.1", 8779, explicit_port=True) == ("127.0.0.1", 8779)


def test_api_preflight_uses_successful_port_repair(monkeypatch, tmp_path):
    calls = {"probe": 0}

    def _probe(host, port):
        calls["probe"] += 1
        if calls["probe"] == 1:
            return {"ok": False, "error": "PortExcluded"}
        return {"ok": True}

    monkeypatch.setattr(api_cmd, "_repo_root_for_runtime_preflight", lambda: tmp_path)
    monkeypatch.setattr(api_cmd, "_missing_runtime_preflight_required_files", lambda repo_root: [])
    monkeypatch.setattr(api_cmd, "_run_native_dependency_preflight", lambda repo_root: {"ok": True})
    monkeypatch.setattr(api_cmd, "_probe_api_bind_availability", _probe)
    monkeypatch.setattr(
        api_cmd,
        "_repair_windows_api_port_exclusion",
        lambda host, port, probe: {"attempted": True, "repaired": True},
    )
    monkeypatch.setattr(api_cmd, "_skills_root_for_runtime_preflight", lambda repo_root: tmp_path / "skills")
    monkeypatch.setattr(api_cmd, "_run_runtime_import_preflight", lambda repo_root, skills_root: {"ok": True})

    result = _run_api_pre_stop_preflight("127.0.0.1", 8777)

    assert result["ok"] is True
    assert calls["probe"] == 2


@pytest.mark.parametrize("include_runtime_import", [True, False])
def test_native_drift_blocks_restart_and_cold_start_before_port_changes(monkeypatch, tmp_path, include_runtime_import):
    monkeypatch.setattr(api_cmd, "_repo_root_for_runtime_preflight", lambda: tmp_path)
    monkeypatch.setattr(api_cmd, "_missing_runtime_preflight_required_files", lambda _: [])
    monkeypatch.setattr(api_cmd, "_run_native_dependency_preflight", lambda _: {
        "ok": False, "errors": [{"phase": "native_dependency", "error": "NativeIntegrityFailed"}]})
    monkeypatch.setattr(api_cmd, "_probe_api_bind_availability",
                        lambda *_: pytest.fail("An invalid runtime must not change port state"))

    result = _run_api_pre_stop_preflight("127.0.0.1", 8777, include_runtime_import=include_runtime_import)

    assert result["ok"] is False
    assert result["errors"][0]["phase"] == "native_dependency"


@pytest.mark.parametrize("outcome", ["ok", "wrong_binary", "timeout"])
def test_native_dependency_preflight_uses_read_only_qualified_verifier(monkeypatch, tmp_path, outcome):
    def verify(command, **kwargs):
        assert command == [sys.executable, str(tmp_path / "tools/install_patched_y_py.py"), "--check"]
        if outcome == "timeout":
            raise api_cmd.subprocess.TimeoutExpired(command, kwargs["timeout"])
        return types.SimpleNamespace(returncode=0 if outcome == "ok" else 1,
                                     stderr="native clock integrity failed", stdout="")
    monkeypatch.setattr(api_cmd.subprocess, "run", verify)

    result = api_cmd._run_native_dependency_preflight(tmp_path)

    assert result["ok"] is (outcome == "ok")
    if outcome != "ok":
        assert result["errors"][0]["phase"] == "native_dependency"


def test_runtime_import_preflight_only_protects_live_replacement(monkeypatch):
    monkeypatch.setattr(
        api_cmd,
        "_probe_api_bind_availability",
        lambda host, port: {"ok": True, "host": host, "port": port},
    )
    assert not _runtime_import_preflight_required(
        "127.0.0.1",
        8777,
        launch_mode="dev_serve",
    )

    monkeypatch.setattr(
        api_cmd,
        "_probe_api_bind_availability",
        lambda host, port: {
            "ok": True,
            "host": host,
            "port": port,
            "occupied_by": 1234,
        },
    )
    assert _runtime_import_preflight_required(
        "127.0.0.1",
        8777,
        launch_mode="dev_serve",
    )
    assert not _runtime_import_preflight_required(
        "127.0.0.1",
        8777,
        launch_mode="api_serve",
    )


@pytest.mark.parametrize("shutdown_scope,adopted", [
    ("subnet", False), ("runtime_retire", False),
    ("subnet", True), ("runtime_retire", True),
])
def test_api_serve_skips_runtime_import_preflight_and_boots_runtime_in_background(
    monkeypatch, tmp_path, shutdown_scope, adopted,
):
    runner = CliRunner()
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8779",
        local_api_url="http://127.0.0.1:8779",
        token="t1",
    )
    stopped: list[tuple[str, int]] = []
    fake_server = types.ModuleType("adaos.apps.api.server")
    fake_app = types.SimpleNamespace(state=types.SimpleNamespace())
    fake_server.app = fake_app
    uvicorn_calls: list[dict[str, object]] = []
    prepared = None if adopted else object()
    replacement = object()
    sidecar_stops: list[object] = []
    preparations: list[str] = []

    async def _prepare_sidecar(*_args, **kwargs):
        preparations.append(kwargs["launch_mode"])
        return prepared

    async def _stop_sidecar(proc):
        sidecar_stops.append(proc)

    def _serve(*args, **kwargs):
        assert fake_app.state.cli_sidecar_prepared is True
        assert fake_app.state.realtime_sidecar_proc is prepared
        # The ordinary restart endpoint can replace the prepared/adopted
        # process during the lifetime. Cleanup must not use an obsolete child.
        fake_app.state.realtime_sidecar_proc = replacement
        fake_app.state.shutdown_lifecycle_scope = shutdown_scope
        uvicorn_calls.append({"args": args, "kwargs": kwargs})

    def _unexpected_runtime_import_preflight(*_args, **_kwargs):
        raise AssertionError("api serve must not duplicate runtime handler imports in preflight")

    monkeypatch.setenv("ADAOS_SELF_BASE_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("ADAOS_RUNTIME_HOST", "localhost")
    monkeypatch.setenv("ADAOS_RUNTIME_PORT", "9999")
    monkeypatch.setenv("ADAOS_RUNTIME_LAUNCH_MODE", "stale")
    monkeypatch.delenv("ADAOS_RUNTIME_BACKGROUND_BOOT", raising=False)
    monkeypatch.delenv("ADAOS_AUTOSTART_MANAGED", raising=False)
    monkeypatch.delenv("ADAOS_SUPERVISOR_ENABLED", raising=False)
    monkeypatch.delenv("ADAOS_AUTOSTART_MODE", raising=False)
    monkeypatch.setitem(sys.modules, "adaos.apps.api.server", fake_server)
    monkeypatch.setattr(api_cmd, "load_config", lambda: conf)
    monkeypatch.setattr(api_cmd, "save_config", lambda _conf: None)
    monkeypatch.setattr(api_cmd, "_repo_root_for_runtime_preflight", lambda: tmp_path)
    monkeypatch.setattr(api_cmd, "_missing_runtime_preflight_required_files", lambda _repo_root: [])
    monkeypatch.setattr(api_cmd, "_run_native_dependency_preflight", lambda _repo_root: {"ok": True})
    monkeypatch.setattr(api_cmd, "_probe_api_bind_availability", lambda host, port: {"ok": True})
    monkeypatch.setattr(api_cmd, "_run_runtime_import_preflight", _unexpected_runtime_import_preflight)
    monkeypatch.setattr(api_cmd, "_stop_previous_server", lambda host, port: stopped.append((host, port)))
    monkeypatch.setattr(api_cmd, "_pidfile_path", lambda host, port: tmp_path / "serve.json")
    monkeypatch.setattr(api_cmd, "_write_pidfile", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_cmd, "_cleanup_pidfile", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_cmd.atexit, "register", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_cmd, "_ensure_api_serve_dev_sidecar", _prepare_sidecar)
    monkeypatch.setattr("adaos.services.realtime_sidecar.stop_realtime_sidecar_subprocess", _stop_sidecar)
    monkeypatch.setattr(api_cmd.uvicorn, "run", _serve)

    result = runner.invoke(app, ["serve", "--host", "127.0.0.1", "--port", "8779"])

    assert result.exit_code == 0
    assert stopped == [("127.0.0.1", 8779)]
    assert os.environ["ADAOS_RUNTIME_BACKGROUND_BOOT"] == "1"
    assert uvicorn_calls
    assert uvicorn_calls[0]["args"][0] is fake_app
    assert "preflight failed" not in result.stdout
    assert preparations == ["api_serve"]
    assert fake_app.state.cli_sidecar_prepared is False
    assert sidecar_stops == ([replacement] if shutdown_scope == "subnet" else [])


def test_api_restart_preflight_failure_keeps_previous_server(monkeypatch):
    runner = CliRunner()
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8779",
        local_api_url="http://127.0.0.1:8779",
        token="t1",
    )
    shutdowns: list[tuple[str, int]] = []
    forced: list[tuple[str, int]] = []

    monkeypatch.setattr("adaos.apps.cli.commands.api.load_config", lambda: conf)
    monkeypatch.setattr(
        "adaos.apps.cli.commands.api._run_api_pre_stop_preflight",
        lambda host, port: {
            "ok": False,
            "errors": [{"phase": "required_files", "error": "MissingRequiredFiles", "message": "bad checkout"}],
        },
    )
    monkeypatch.setattr(
        "adaos.apps.cli.commands.api._request_graceful_shutdown",
        lambda host, port, token=None, reason="cli.stop": shutdowns.append((host, port)) or True,
    )
    monkeypatch.setattr("adaos.apps.cli.commands.api._stop_previous_server", lambda host, port: forced.append((host, port)))

    result = runner.invoke(app, ["restart"])

    assert result.exit_code == 1
    assert shutdowns == []
    assert forced == []
    assert "preflight failed" in result.stdout


def test_api_detached_restart_uses_root_cli_bootstrap(monkeypatch, tmp_path):
    captured: dict[str, object] = {}

    class _Process:
        pid = 4321

    monkeypatch.setattr(api_cmd, "merged_runtime_dotenv_env", lambda env: dict(env))
    log_path = tmp_path / "restart.log"
    monkeypatch.setattr(api_cmd, "_restart_log_path", lambda _host, _port: log_path)
    monkeypatch.setattr(
        api_cmd.subprocess,
        "Popen",
        lambda **kwargs: captured.update(kwargs) or _Process(),
    )

    launch = api_cmd._spawn_detached_server("127.0.0.1", 8777, token="t1", reload=True)

    assert captured["args"] == [
        api_cmd.sys.executable,
        "-m",
        "adaos",
        "api",
        "serve",
        "--host",
        "127.0.0.1",
        "--port",
        "8777",
        "--reload",
        "--token",
        "t1",
    ]
    assert launch.pid == 4321
    assert launch.log_path == log_path
    assert getattr(captured["stdout"], "closed", False) is True
    assert captured["stderr"] is api_cmd.subprocess.STDOUT


def test_api_detached_restart_preserves_repo_runtime_environment(monkeypatch, tmp_path):
    captured: dict[str, object] = {}
    repo_root = tmp_path / "repo"
    repo_python = repo_root / ".venv" / "Scripts" / "python.exe"
    (repo_root / "src").mkdir(parents=True)
    repo_python.parent.mkdir(parents=True)
    repo_python.write_text("", encoding="utf-8")

    class _Process:
        pid = 4321

    monkeypatch.delenv("ADAOS_CLI_SLOT_BOUND", raising=False)
    monkeypatch.setenv("ADAOS_ACTIVE_CORE_SLOT", "A")
    monkeypatch.setenv("ADAOS_SLOT_REPO_ROOT", "stale-slot")
    monkeypatch.setattr(api_cmd.sys, "executable", str(repo_python))
    monkeypatch.setattr(api_cmd, "_repo_root_for_runtime_preflight", lambda: repo_root)
    monkeypatch.setattr(api_cmd, "_repo_runtime_git_commit", lambda: "repo-commit")
    monkeypatch.setattr(api_cmd, "merged_runtime_dotenv_env", lambda env: dict(env))
    monkeypatch.setattr(api_cmd, "_restart_log_path", lambda _host, _port: tmp_path / "restart.log")
    monkeypatch.setattr(
        api_cmd.subprocess,
        "Popen",
        lambda **kwargs: captured.update(kwargs) or _Process(),
    )

    api_cmd._spawn_detached_server("127.0.0.1", 8777, token=None)

    env = captured["env"]
    assert isinstance(env, dict)
    assert env["ADAOS_DISABLE_ACTIVE_SLOT_PYTHON_REEXEC"] == "1"
    assert env["ADAOS_DISABLE_ACTIVE_SLOT_ENV_APPLY"] == "1"
    assert env["ADAOS_DISABLE_PREFERRED_PYTHON_REEXEC"] == "1"
    assert env["ADAOS_GIT_COMMIT"] == "repo-commit"
    assert env["PYTHONPATH"] == str(repo_root / "src")
    assert "ADAOS_ACTIVE_CORE_SLOT" not in env
    assert "ADAOS_SLOT_REPO_ROOT" not in env
    assert captured["cwd"] == str(repo_root.resolve())


def test_api_restart_expected_commit_uses_repo_identity(monkeypatch):
    monkeypatch.setattr(api_cmd, "_api_restart_preserves_repo_runtime", lambda: True)
    monkeypatch.setattr(api_cmd, "_repo_runtime_git_commit", lambda: "repo-commit")

    assert api_cmd._api_restart_expected_git_commit() == "repo-commit"


def test_api_restart_start_timeout_is_bounded_and_configurable(monkeypatch):
    monkeypatch.delenv("ADAOS_API_RESTART_START_TIMEOUT_SEC", raising=False)
    assert api_cmd._api_restart_start_timeout_seconds() == 180.0

    monkeypatch.setenv("ADAOS_API_RESTART_START_TIMEOUT_SEC", "90")
    assert api_cmd._api_restart_start_timeout_seconds() == 90.0

    monkeypatch.setenv("ADAOS_API_RESTART_START_TIMEOUT_SEC", "1")
    assert api_cmd._api_restart_start_timeout_seconds() == 30.0

    monkeypatch.setenv("ADAOS_API_RESTART_START_TIMEOUT_SEC", "invalid")
    assert api_cmd._api_restart_start_timeout_seconds() == 180.0

    monkeypatch.delenv("ADAOS_API_RESTART_STABILITY_SEC", raising=False)
    assert api_cmd._api_restart_stability_seconds() == 10.0
    monkeypatch.setenv("ADAOS_API_RESTART_STABILITY_SEC", "120")
    assert api_cmd._api_restart_stability_seconds() == 60.0

    monkeypatch.delenv("ADAOS_API_RESTART_READINESS_GRACE_SEC", raising=False)
    assert api_cmd._api_restart_readiness_grace_seconds() == 120.0
    monkeypatch.setenv("ADAOS_API_RESTART_READINESS_GRACE_SEC", "300")
    assert api_cmd._api_restart_readiness_grace_seconds() == 300.0


def test_wait_for_server_start_requires_expected_pid_and_ready_health(monkeypatch):
    class _ReadyResponse:
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "adaos": {"git_commit": "abc123"}}

    monkeypatch.setattr(api_cmd, "_find_listening_server_pid", lambda _host, _port: 4321)
    monkeypatch.setattr(api_cmd.requests, "get", lambda *_args, **_kwargs: _ReadyResponse())

    assert api_cmd._wait_for_server_start(
        "127.0.0.1",
        8777,
        timeout=0.5,
        expected_git_commit="abc123",
        stability=0,
    )
    assert not api_cmd._wait_for_server_start(
        "127.0.0.1",
        8777,
        timeout=0.01,
        expected_git_commit="other-build",
        stability=0,
        readiness_grace=0,
    )


def test_wait_for_server_start_rejects_listener_without_ready_health(monkeypatch):
    class _UnreadyResponse:
        status_code = 503

        @staticmethod
        def json():
            return {"detail": "not ready", "adaos": {"git_commit": "abc123"}}

    monkeypatch.setattr(api_cmd, "_find_listening_server_pid", lambda _host, _port: 4321)
    monkeypatch.setattr(api_cmd.requests, "get", lambda *_args, **_kwargs: _UnreadyResponse())

    assert not api_cmd._wait_for_server_start(
        "127.0.0.1",
        8777,
        timeout=0.01,
        expected_git_commit="abc123",
        stability=0,
        readiness_grace=0,
    )


def test_wait_for_server_start_grants_bounded_pre_listener_process_grace(monkeypatch):
    clock = {"now": 0.0}

    monkeypatch.setattr(api_cmd.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        api_cmd.time,
        "sleep",
        lambda seconds: clock.__setitem__("now", clock["now"] + seconds),
    )
    monkeypatch.setattr(api_cmd.psutil, "pid_exists", lambda pid: pid == 4321)
    monkeypatch.setattr(api_cmd, "_find_listening_server_pid", lambda _host, _port: None)

    assert not api_cmd._wait_for_server_start(
        "127.0.0.1",
        8777,
        timeout=0.8,
        expected_pid=4321,
        stability=0,
        readiness_grace=0.2,
    )
    assert clock["now"] >= 1.0


def test_api_restart_uses_configured_start_timeout_and_reports_launch_log(
    monkeypatch,
    tmp_path,
):
    runner = CliRunner()
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8779",
        local_api_url="http://127.0.0.1:8779",
        token="t1",
    )
    observed: dict[str, float] = {}
    shutdown_scopes: list[str] = []
    launch = api_cmd.DetachedServerLaunch(pid=4321, log_path=tmp_path / "restart.log")

    monkeypatch.setattr(api_cmd, "load_config", lambda: conf)
    monkeypatch.setattr(api_cmd, "_ensure_api_pre_stop_preflight_or_exit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(api_cmd, "_restart_autostart_service_for_current_base_dir", lambda _base: None)
    monkeypatch.setattr(api_cmd, "_current_base_dir", lambda: tmp_path)
    monkeypatch.setattr(api_cmd, "_restart_marker_path", lambda _host, _port: tmp_path / "marker.json")
    monkeypatch.setattr(api_cmd, "_write_restart_marker", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(api_cmd, "_clear_restart_marker", lambda _path: None)
    monkeypatch.setattr(api_cmd, "_request_graceful_shutdown", lambda *_args, **kwargs: shutdown_scopes.append(kwargs["lifecycle_scope"]) or True)
    monkeypatch.setattr(api_cmd, "_spawn_detached_server", lambda *_args, **_kwargs: launch)
    monkeypatch.setattr(api_cmd, "_api_restart_start_timeout_seconds", lambda: 75.0)
    monkeypatch.setattr(api_cmd, "_api_restart_expected_git_commit", lambda: "abc123")
    monkeypatch.setattr(
        api_cmd,
        "_wait_for_server_start",
        lambda _host, _port, *, timeout, expected_git_commit, expected_pid: observed.update(
            timeout=timeout,
            expected_git_commit=expected_git_commit,
            expected_pid=expected_pid,
        )
        or False,
    )
    monkeypatch.setattr(api_cmd.psutil, "pid_exists", lambda pid: pid == 4321)

    result = runner.invoke(app, ["restart"])

    assert result.exit_code == 1
    assert shutdown_scopes == ["runtime_retire"]
    assert observed == {"timeout": 75.0, "expected_git_commit": "abc123", "expected_pid": 4321}
    assert "base_timeout=75s" in result.stdout
    assert "readiness_grace=120s" in result.stdout
    assert "alive=true" in result.stdout
    assert "expected_git_commit=abc123" in result.stdout
    assert str(launch.log_path) in result.stdout


def test_resolve_stop_bind_rejects_remote_hub_url():
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="member",
        hub_url="https://api.inimatic.com/hubs/sn_1",
        token="t1",
    )
    assert _resolve_stop_bind(conf) is None


def test_process_matches_bind_with_split_flags():
    proc = types.SimpleNamespace(cmdline=lambda: ["python", "-m", "adaos", "api", "serve", "--host", "127.0.0.1", "--port", "8778"])
    assert _process_matches_bind(proc, "127.0.0.1", 8778)
    assert not _process_matches_bind(proc, "127.0.0.1", 8777)


def test_process_matches_bind_with_equals_flags():
    proc = types.SimpleNamespace(cmdline=lambda: ["python", "-m", "adaos", "api", "serve", "--host=localhost", "--port=8778"])
    assert _process_matches_bind(proc, "127.0.0.1", 8778)


def test_process_matches_bind_defaults_to_loopback_and_8777():
    proc = types.SimpleNamespace(cmdline=lambda: ["python", "-m", "adaos", "api", "serve"])
    assert _process_matches_bind(proc, "127.0.0.1", 8777)
    assert not _process_matches_bind(proc, "127.0.0.1", 8778)


def test_process_matches_bind_for_autostart_runner():
    proc = types.SimpleNamespace(cmdline=lambda: ["python", "-m", "adaos.apps.autostart_runner", "--host", "127.0.0.1", "--port", "8778"])
    assert _process_matches_bind(proc, "127.0.0.1", 8778)


def test_api_serve_uses_api_launch_mode(monkeypatch):
    runner = CliRunner()
    called: dict[str, object] = {}

    def _run(ctx, **kwargs):
        called.update(kwargs)

    monkeypatch.setattr("adaos.apps.cli.commands.api.run_api_runtime", _run)

    result = runner.invoke(app, ["serve", "--host", "127.0.0.1", "--port", "8779"])

    assert result.exit_code == 0
    assert called["host"] == "127.0.0.1"
    assert called["port"] == 8779
    assert called["launch_mode"] == "api_serve"
    assert called["pidfile_owner"] == "api"


def test_configure_runtime_endpoint_env_uses_actual_api_bind(monkeypatch):
    monkeypatch.setenv("ADAOS_SELF_BASE_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("ADAOS_RUNTIME_HOST", "localhost")
    monkeypatch.setenv("ADAOS_RUNTIME_PORT", "9999")
    monkeypatch.setenv("ADAOS_RUNTIME_LAUNCH_MODE", "stale")

    _configure_runtime_endpoint_env(
        advertised_base="http://127.0.0.1:8779",
        launch_mode="api_serve",
    )

    assert os.environ["ADAOS_SELF_BASE_URL"] == "http://127.0.0.1:8779"
    assert os.environ["ADAOS_RUNTIME_HOST"] == "127.0.0.1"
    assert os.environ["ADAOS_RUNTIME_PORT"] == "8779"
    assert os.environ["ADAOS_RUNTIME_LAUNCH_MODE"] == "api_serve"


def test_api_serve_startup_env_exposes_recovery_http_during_boot_by_default(monkeypatch):
    monkeypatch.delenv("ADAOS_RUNTIME_BACKGROUND_BOOT", raising=False)

    api_cmd._configure_api_serve_startup_env(launch_mode="api_serve")

    assert os.environ["ADAOS_RUNTIME_BACKGROUND_BOOT"] == "1"

    monkeypatch.setenv("ADAOS_RUNTIME_BACKGROUND_BOOT", "0")

    api_cmd._configure_api_serve_startup_env(launch_mode="api_serve")

    assert os.environ["ADAOS_RUNTIME_BACKGROUND_BOOT"] == "0"


def test_api_serve_reports_autostart_conflict_without_traceback(monkeypatch):
    runner = CliRunner()
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8777",
        local_api_url="http://127.0.0.1:8777",
        token="t1",
    )

    def _raise_conflict(host, port):
        raise ManagedRuntimeConflict(host=host, port=port, pids=[222])

    monkeypatch.setattr(api_cmd, "load_config", lambda: conf)
    monkeypatch.setattr(api_cmd, "_ensure_api_pre_stop_preflight_or_exit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(api_cmd, "_stop_previous_server", _raise_conflict)

    result = runner.invoke(app, ["serve", "--host", "127.0.0.1", "--port", "8777"])

    assert result.exit_code == 1
    assert "autostart is already running" in result.stdout
    assert "adaos autostart disable" in result.stdout
    assert "Traceback" not in result.stdout


def test_stop_previous_server_refuses_autostart_pidfile_owner(monkeypatch, tmp_path):
    pidfile = tmp_path / "serve.json"
    pidfile.write_text(json.dumps({"pid": 123, "owner": "autostart"}), encoding="utf-8")

    monkeypatch.setattr(api_cmd, "_pidfile_path", lambda _host, _port: pidfile)
    monkeypatch.setattr(api_cmd, "_current_process_family_pids", lambda: set())
    monkeypatch.setattr(api_cmd, "_current_launch_owner", lambda: "api")
    monkeypatch.setattr(api_cmd, "_current_base_dir", lambda: tmp_path)
    monkeypatch.setattr(api_cmd, "_find_listening_server_pid", lambda _host, _port: None)
    monkeypatch.setattr(api_cmd, "_process_running", lambda pid: int(pid) == 123)
    monkeypatch.setattr(
        api_cmd,
        "_env_flag",
        lambda name, default=False: False if name == "ADAOS_API_TAKEOVER_AUTOSTART" else default,
    )

    with pytest.raises(ManagedRuntimeConflict) as excinfo:
        _stop_previous_server("127.0.0.1", 8777)

    assert excinfo.value.pids == (123,)
    assert "autostart disable" in str(excinfo.value)


def test_dev_serve_uses_dev_launch_mode(monkeypatch):
    runner = CliRunner()
    called: dict[str, object] = {}

    def _run(ctx, **kwargs):
        called.update(kwargs)

    monkeypatch.setattr("adaos.apps.cli.commands.api.run_api_runtime", _run)

    result = runner.invoke(dev_cmd.app, ["serve", "--host", "127.0.0.1", "--port", "8779"])

    assert result.exit_code == 0
    assert called["host"] == "127.0.0.1"
    assert called["port"] == 8779
    assert called["launch_mode"] == "dev_serve"
    assert called["pidfile_owner"] == "dev"


def test_api_serve_dev_sidecar_adopts_existing_listener(monkeypatch):
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8777",
        local_api_url="http://127.0.0.1:8777",
        token="t1",
    )
    monkeypatch.delenv("ADAOS_AUTOSTART_MANAGED", raising=False)
    monkeypatch.delenv("ADAOS_SUPERVISOR_ENABLED", raising=False)
    monkeypatch.delenv("ADAOS_AUTOSTART_MODE", raising=False)
    monkeypatch.setattr("adaos.services.realtime_sidecar.realtime_sidecar_enabled", lambda role=None: True)
    monkeypatch.setattr("adaos.services.realtime_sidecar.resolve_realtime_remote_candidates", lambda: ["wss://root/nats"])
    monkeypatch.setattr(
        "adaos.services.realtime_sidecar.realtime_sidecar_listener_snapshot",
        lambda proc=None, role=None: {
            "listener_running": True,
            "listener_pid": 1234,
            "local_url": "nats://127.0.0.1:7422",
            "route_tunnel_contract": {
                "lifecycle_manager": "runtime",
                "ws": {"upstream": {"url": "ws://127.0.0.1:8777/ws"}},
            },
        },
    )

    async def _unexpected_start(*_args, **_kwargs):
        raise AssertionError("existing sidecar listener should be adopted, not replaced")

    monkeypatch.setattr("adaos.services.realtime_sidecar.start_realtime_sidecar_subprocess", _unexpected_start)

    assert asyncio.run(_ensure_api_serve_dev_sidecar(conf, launch_mode="dev_serve")) is None


def test_api_serve_dev_sidecar_replaces_listener_for_stale_runtime(monkeypatch):
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        local_api_url="http://127.0.0.1:8777",
        token="t1",
    )
    monkeypatch.delenv("ADAOS_AUTOSTART_MANAGED", raising=False)
    monkeypatch.delenv("ADAOS_SUPERVISOR_ENABLED", raising=False)
    monkeypatch.delenv("ADAOS_AUTOSTART_MODE", raising=False)
    monkeypatch.setattr("adaos.services.realtime_sidecar.realtime_sidecar_enabled", lambda role=None: True)
    monkeypatch.setattr("adaos.services.realtime_sidecar.resolve_realtime_remote_candidates", lambda: ["wss://root/nats"])
    monkeypatch.setattr(
        "adaos.services.realtime_sidecar.realtime_sidecar_listener_snapshot",
        lambda proc=None, role=None: {
            "listener_running": True,
            "listener_pid": 1234,
            "local_url": "nats://127.0.0.1:7422",
            "route_tunnel_contract": {
                "lifecycle_manager": "supervisor",
                "ws": {"upstream": {"url": "ws://127.0.0.1:8778/ws"}},
            },
        },
    )

    class FakeProc:
        pid = 4321

    calls: dict[str, object] = {}

    async def _start(**kwargs):
        calls["start_kwargs"] = dict(kwargs)
        return FakeProc()

    monkeypatch.setattr("adaos.services.realtime_sidecar.start_realtime_sidecar_subprocess", _start)
    async def _stop(_proc):
        return None

    monkeypatch.setattr("adaos.services.realtime_sidecar.stop_realtime_sidecar_subprocess", _stop)

    assert asyncio.run(_ensure_api_serve_dev_sidecar(conf, launch_mode="api_serve")) is not None
    assert calls["start_kwargs"] == {"role": "hub"}


def test_api_serve_dev_sidecar_leaves_repo_root_to_context(monkeypatch):
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8777",
        token="t1",
    )
    monkeypatch.delenv("ADAOS_AUTOSTART_MANAGED", raising=False)
    monkeypatch.delenv("ADAOS_SUPERVISOR_ENABLED", raising=False)
    monkeypatch.delenv("ADAOS_AUTOSTART_MODE", raising=False)
    monkeypatch.setattr("adaos.services.realtime_sidecar.realtime_sidecar_enabled", lambda role=None: True)
    monkeypatch.setattr("adaos.services.realtime_sidecar.resolve_realtime_remote_candidates", lambda: ["wss://root/nats"])
    monkeypatch.setattr(
        "adaos.services.realtime_sidecar.realtime_sidecar_listener_snapshot",
        lambda proc=None, role=None: {"listener_running": False},
    )

    class FakeProc:
        pid = 4321

        def terminate(self):
            return None

    calls: dict[str, object] = {}

    async def _start(**kwargs):
        calls["start_kwargs"] = dict(kwargs)
        return FakeProc()

    async def _stop(_proc):
        calls["stopped"] = True

    monkeypatch.setattr("adaos.services.realtime_sidecar.start_realtime_sidecar_subprocess", _start)
    monkeypatch.setattr("adaos.services.realtime_sidecar.stop_realtime_sidecar_subprocess", _stop)

    assert asyncio.run(_ensure_api_serve_dev_sidecar(conf, launch_mode="dev_serve")) is not None
    assert calls["start_kwargs"] == {"role": "hub"}


def test_find_matching_server_pids_skips_protected_wrappers(monkeypatch):
    class FakeProc:
        def __init__(self, pid: int, cmdline: list[str]):
            self.info = {"pid": pid, "cmdline": cmdline}
            self._cmdline = cmdline

        def cmdline(self):
            return list(self._cmdline)

    procs = [
        FakeProc(100, ["D:\\git\\adaos\\.venv\\Scripts\\python.exe", "-m", "adaos", "api", "serve", "--host", "127.0.0.1", "--port", "8778"]),
        FakeProc(200, ["C:\\Python311\\python.exe", "-m", "adaos", "api", "serve", "--host", "127.0.0.1", "--port", "8778"]),
        FakeProc(300, ["python", "-m", "adaos", "api", "serve", "--host", "127.0.0.1", "--port", "8779"]),
    ]

    monkeypatch.setattr("adaos.apps.cli.commands.api.psutil.process_iter", lambda *_args, **_kwargs: procs)
    monkeypatch.setattr("adaos.apps.cli.commands.api.os.getpid", lambda: 999)

    assert _find_matching_server_pids("127.0.0.1", 8778, protected_pids={100}) == [200]


def test_api_stop_uses_hub_url_from_node_config(monkeypatch):
    runner = CliRunner()
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8779",
        local_api_url="http://127.0.0.1:8779",
        token="t1",
    )
    called: list[tuple[str, int]] = []

    monkeypatch.setattr("adaos.apps.cli.commands.api.load_config", lambda: conf)
    monkeypatch.setattr("adaos.apps.cli.commands.api._stop_previous_server", lambda host, port: called.append((host, port)))
    monkeypatch.setattr("adaos.apps.cli.commands.api._pidfile_path", lambda host, port: types.SimpleNamespace(exists=lambda: False))
    monkeypatch.setattr("adaos.apps.cli.commands.api._find_listening_server_pid", lambda host, port: None)
    monkeypatch.setattr("adaos.apps.cli.commands.api._find_matching_server_pids", lambda host, port, protected_pids=None: [])
    monkeypatch.setattr("adaos.apps.cli.commands.api._current_process_family_pids", lambda: set())

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 0
    assert called == [("127.0.0.1", 8779)]
    assert "No AdaOS API server running at http://127.0.0.1:8779" in result.stdout


def test_api_stop_prefers_graceful_shutdown(monkeypatch):
    runner = CliRunner()
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="hub",
        hub_url="http://127.0.0.1:8779",
        local_api_url="http://127.0.0.1:8779",
        token="t1",
    )
    forced: list[tuple[str, int]] = []

    monkeypatch.setattr("adaos.apps.cli.commands.api.load_config", lambda: conf)
    monkeypatch.setattr("adaos.apps.cli.commands.api._pidfile_path", lambda host, port: types.SimpleNamespace(exists=lambda: True))
    owner_state = {"calls": 0}

    def _owner_pid(host, port):
        owner_state["calls"] += 1
        return 1234 if owner_state["calls"] == 1 else None

    monkeypatch.setattr("adaos.apps.cli.commands.api._find_listening_server_pid", _owner_pid)
    monkeypatch.setattr("adaos.apps.cli.commands.api._find_matching_server_pids", lambda host, port, protected_pids=None: [])
    monkeypatch.setattr("adaos.apps.cli.commands.api._current_process_family_pids", lambda: set())
    monkeypatch.setattr("adaos.apps.cli.commands.api._request_graceful_shutdown", lambda host, port, token, reason='cli.stop': True)
    monkeypatch.setattr("adaos.apps.cli.commands.api._stop_previous_server", lambda host, port: forced.append((host, port)))

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 0
    assert forced == []
    assert "Stopped AdaOS API gracefully at http://127.0.0.1:8779" in result.stdout


@pytest.mark.parametrize("reply", ["accepted", "lost"])
def test_graceful_shutdown_waits_for_slow_runtime_exit(monkeypatch, reply):
    clock = {"now": 0.0}
    def post(*_args, **_kwargs):
        if reply == "lost":
            raise api_cmd.requests.ReadTimeout("reply lost while draining")
        return types.SimpleNamespace(status_code=202)
    monkeypatch.delenv("ADAOS_API_SHUTDOWN_EXIT_TIMEOUT_SEC", raising=False)
    monkeypatch.setattr(api_cmd.requests, "post", post)
    monkeypatch.setattr(api_cmd.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(api_cmd.time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds))
    monkeypatch.setattr(api_cmd, "_find_listening_server_pid", lambda *_: 1234 if clock["now"] < 30 else None)
    monkeypatch.setattr(api_cmd, "_find_matching_server_pids", lambda *_, **__: [])
    monkeypatch.setattr(api_cmd, "_current_process_family_pids", lambda: set())

    assert api_cmd._request_graceful_shutdown("127.0.0.1", 8779, token="t1") is True
    assert 30 <= clock["now"] < 31


def test_graceful_shutdown_budget_exhaustion_keeps_exit_unconfirmed(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setenv("ADAOS_API_SHUTDOWN_EXIT_TIMEOUT_SEC", "5")
    monkeypatch.setattr(api_cmd.requests, "post", lambda *_, **__: types.SimpleNamespace(status_code=202))
    monkeypatch.setattr(api_cmd.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(api_cmd.time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds))
    monkeypatch.setattr(api_cmd, "_find_listening_server_pid", lambda *_: 1234)
    monkeypatch.setattr(api_cmd, "_find_matching_server_pids", lambda *_, **__: [])
    monkeypatch.setattr(api_cmd, "_current_process_family_pids", lambda: set())

    assert api_cmd._request_graceful_shutdown("127.0.0.1", 8779, token="t1") is False
    assert 5 <= clock["now"] < 6


@pytest.mark.parametrize("error_type", [api_cmd.requests.ReadTimeout, api_cmd.requests.ConnectionError])
def test_api_stop_reconciles_lost_shutdown_ack_without_forcing(monkeypatch, error_type):
    conf = NodeConfig(node_id="n1", subnet_id="sn_1", role="hub",
                      local_api_url="http://127.0.0.1:8779", token="t1")
    owner = {"pid": 1234}

    def lose_ack(*_args, **_kwargs):
        owner["pid"] = None  # The request reached the owner; its reply was lost.
        raise error_type("shutdown response unavailable")

    monkeypatch.setattr(api_cmd, "load_config", lambda: conf)
    monkeypatch.setattr(api_cmd, "_pidfile_path", lambda *_: types.SimpleNamespace(exists=lambda: True))
    monkeypatch.setattr(api_cmd, "_find_listening_server_pid", lambda *_: owner["pid"])
    monkeypatch.setattr(api_cmd, "_find_matching_server_pids", lambda *_, **__: [])
    monkeypatch.setattr(api_cmd, "_current_process_family_pids", lambda: set())
    monkeypatch.setattr(api_cmd.requests, "post", lose_ack)
    monkeypatch.setattr(api_cmd, "_stop_previous_server",
                        lambda *_: pytest.fail("An exited owner must not require a forced stop"))

    result = CliRunner().invoke(app, ["stop"])

    assert result.exit_code == 0
    assert "gracefully" in result.stdout


def test_shutdown_timeout_does_not_claim_exit_while_owner_remains(monkeypatch):
    def lose_ack(*_args, **_kwargs):
        raise api_cmd.requests.ReadTimeout("shutdown response unavailable")

    monkeypatch.setattr(api_cmd.requests, "post", lose_ack)
    monkeypatch.setattr(api_cmd, "_wait_for_server_exit", lambda *_, **__: False)

    assert api_cmd._request_graceful_shutdown("127.0.0.1", 8779, token="t1") is False


@pytest.mark.parametrize("status", [401, 403, 500])
def test_rejected_shutdown_does_not_count_as_graceful_exit(monkeypatch, status):
    monkeypatch.setattr(api_cmd.requests, "post", lambda *_, **__: types.SimpleNamespace(status_code=status))
    monkeypatch.setattr(api_cmd, "_wait_for_server_exit",
                        lambda *_, **__: pytest.fail("A rejected request must retain its failure"))

    assert api_cmd._request_graceful_shutdown("127.0.0.1", 8779, token="t1") is False


def test_takeover_shutdown_uses_runtime_retire_scope(monkeypatch):
    captured: dict[str, object] = {}

    class _Response:
        status_code = 202

    def _post(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return _Response()

    monkeypatch.setattr(api_cmd.requests, "post", _post)
    monkeypatch.setattr(api_cmd, "_wait_for_server_exit", lambda host, port, timeout: True)

    stopped = api_cmd._request_graceful_shutdown(
        "127.0.0.1",
        8778,
        token="t1",
        reason="autostart.takeover",
        lifecycle_scope="runtime_retire",
    )

    assert stopped is True
    assert captured["json"]["lifecycle_scope"] == "runtime_retire"
    assert str(captured["json"]["shutdown_request_id"]).startswith("cli.shutdown.")


def test_api_stop_fails_for_non_local_hub_url(monkeypatch):
    runner = CliRunner()
    conf = NodeConfig(
        node_id="n1",
        subnet_id="sn_1",
        role="member",
        hub_url="https://api.inimatic.com/hubs/sn_1",
        token="t1",
    )

    monkeypatch.setattr("adaos.apps.cli.commands.api.load_config", lambda: conf)

    result = runner.invoke(app, ["stop"])

    assert result.exit_code == 1
    assert "does not contain a local_api_url" in result.stdout


def test_merged_runtime_dotenv_env_prefers_repo_ws_runtime_keys(tmp_path):
    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text(
        "\n".join(
            [
                "HUB_NATS_WS_IMPL=websockets",
                "ADAOS_WIN_SELECTOR_LOOP=0",
                "HUB_NATS_WS_DIAG_FILE=.adaos/diagnostics/nats_ws_diag.jsonl",
                "UNRELATED_KEY=from-dotenv",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    merged = merged_runtime_dotenv_env(
        {
            "HUB_NATS_WS_IMPL": "aiohttp",
            "ADAOS_WIN_SELECTOR_LOOP": "1",
            "UNRELATED_KEY": "from-env",
        },
        dotenv_path=dotenv_path,
    )

    assert merged["HUB_NATS_WS_IMPL"] == "websockets"
    assert merged["ADAOS_WIN_SELECTOR_LOOP"] == "0"
    assert merged["HUB_NATS_WS_DIAG_FILE"] == ".adaos/diagnostics/nats_ws_diag.jsonl"
    assert merged["UNRELATED_KEY"] == "from-env"
