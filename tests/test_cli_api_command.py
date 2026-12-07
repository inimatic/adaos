import asyncio


import json


import os


import sys


import types


from pathlib import Path


import pytest


from adaos.apps.cli.commands.api import (
    _advertise_base,
    _configure_runtime_endpoint_env,
    _find_matching_server_pids,
    _is_local_url,
    _parse_windows_dynamic_port_range,
    _parse_windows_tcp_excluded_ranges,
    _probe_api_bind_availability,
    _process_matches_bind,
    _prune_stale_api_pidfiles,
    _resolve_stop_bind,
    _resolve_bind,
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
