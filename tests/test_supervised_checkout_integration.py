"""Opt-in real checkout Supervisor/Core/sidecar lifecycle on isolated ports."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import psutil
import pytest
import requests


pytestmark = pytest.mark.skipif(
    os.getenv("ADAOS_E2E_SUPERVISED_CHECKOUT") != "1",
    reason="opt-in isolated process integration",
)
ROOT = Path(__file__).resolve().parents[1]
TOKEN = "isolated-supervisor-fixture-token"


def free_ports(count: int) -> list[int]:
    sockets = []
    try:
        for _ in range(count):
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            sockets.append(sock)
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def wait_until(read, predicate, *, seconds=150, label="condition"):
    deadline = time.monotonic() + seconds
    result = None
    while time.monotonic() < deadline:
        try:
            result = read()
            if predicate(result):
                return result
        except (requests.RequestException, ValueError, OSError):
            pass
        time.sleep(0.25)
    raise AssertionError(f"{label} did not converge: {result}")


def fixture_environment(base: Path, ports: list[int], dotenv: Path) -> dict[str, str]:
    # Do not inherit workstation credentials, Root URLs, node state, proxy
    # settings or the operator's selected control interpreter.
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE",
               "LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMDATA", "LANG", "LC_ALL", "TZ",
               "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432", "NUMBER_OF_PROCESSORS", "COMSPEC", "PATHEXT"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    sup, core, nats, control, ws, yws, media, root = ports
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "ADAOS_BASE_DIR": str(base),
        "ADAOS_SHARED_DOTENV_PATH": str(dotenv),
        "ADAOS_TOKEN": TOKEN,
        "ADAOS_TESTING": "1",
        "ENV_TYPE": "dev",
        "ADAOS_SUPERVISOR_SOURCE_MODE": "checkout",
        "ADAOS_SUPERVISOR_ENABLED": "1",
        "ADAOS_SUPERVISOR_HOST": "127.0.0.1",
        "ADAOS_SUPERVISOR_PORT": str(sup),
        "ADAOS_SUPERVISOR_URL": f"http://127.0.0.1:{sup}",
        "ADAOS_RUNTIME_HOST": "127.0.0.1",
        "ADAOS_RUNTIME_PORT": str(core),
        "ADAOS_REALTIME_ENABLE": "1",
        "ADAOS_REALTIME_HOST": "127.0.0.1",
        "ADAOS_REALTIME_PORT": str(nats),
        "ADAOS_REALTIME_CONTROL_PORT": str(control),
        "ADAOS_REALTIME_ROUTE_PROXY_HOST": "127.0.0.1",
        "ADAOS_REALTIME_ROUTE_WS_PORT": str(ws),
        "ADAOS_REALTIME_ROUTE_YWS_PORT": str(yws),
        "ADAOS_REALTIME_MEDIA_PROXY_PORT": str(media),
        "ADAOS_REALTIME_MEDIA_PROXY_ENABLE": "0",
        "ADAOS_REALTIME_REMOTE_WS_URL": f"ws://127.0.0.1:{root}/nats",
        "HUB_NATS_WS_URL": f"ws://127.0.0.1:{root}/nats",
        "ADAOS_SIDECAR_LIFECYCLE_REPORT_ENABLE": "0",
        "ADAOS_REALTIME_CODE_UPGRADE_POLICY": "maintenance",
        "ADAOS_REALTIME_DIAG_EVERY_S": "0.2",
        "ADAOS_REALTIME_DIAG_FILE": str(base / "sidecar.jsonl"),
        "ADAOS_REALTIME_LOG": str(base / "sidecar.log"),
        "ADAOS_RUNTIME_BACKGROUND_BOOT": "1",
        "ADAOS_RUNTIME_ASGI_DRAIN_TIMEOUT_SEC": "10",
        "ADAOS_DISABLE_ACTIVE_SLOT_PYTHON_REEXEC": "1",
        "ADAOS_DISABLE_ACTIVE_SLOT_ENV_APPLY": "1",
        "ADAOS_DISABLE_PREFERRED_PYTHON_REEXEC": "1",
    })
    return env


def _prepare_node(env: dict[str, str], core: int, root: int):
    # This process creates exactly one disposable node, with no Root cert or
    # real remote settings. ADAOS_TESTING skips remote repository setup.
    code = """
from adaos.apps.bootstrap import init_ctx
from adaos.services.node_config import NodeConfig, RootSettings, save_config
import sys
init_ctx()
save_config(NodeConfig(node_id='hub:isolated-supervised-checkout', subnet_id='sn_isolated_checkout',
    role='hub', token=sys.argv[1], hub_url=sys.argv[2], local_api_url=sys.argv[2],
    root_settings=RootSettings(base_url=sys.argv[3])))
"""
    subprocess.run([sys.executable, "-B", "-c", code, TOKEN, f"http://127.0.0.1:{core}",
                    f"http://127.0.0.1:{root}"], cwd=ROOT, env=env, check=True,
                   capture_output=True, timeout=60)


def _stop_test_family(process):
    # Only this test's own child tree is eligible for cleanup.
    try:
        parent = psutil.Process(process.pid)
        children = parent.children(recursive=True)
    except psutil.Error:
        return
    for child in reversed(children):
        try:
            child.terminate()
        except psutil.Error:
            pass
    try:
        parent.terminate()
    except psutil.Error:
        pass
    _, alive = psutil.wait_procs([*children, parent], timeout=5.0)
    for item in alive:
        try:
            item.kill()
        except psutil.Error:
            pass


def test_real_supervised_checkout_process_continuity(tmp_path):
    ports = free_ports(8)
    sup, core, nats, control, ws, yws, media, root = ports
    base = tmp_path / "node"
    base.mkdir()
    dotenv = tmp_path / "isolated.env"
    dotenv.write_text("", encoding="utf-8")
    env = fixture_environment(base, ports, dotenv)
    _prepare_node(env, core, root)
    url = f"http://127.0.0.1:{sup}/api/supervisor"
    http = requests.Session()
    http.trust_env = False
    http.headers.update({"X-AdaOS-Token": TOKEN})

    def status():
        result = http.get(url + "/status", timeout=3)
        result.raise_for_status()
        return result.json()

    def post(path):
        response = http.post(url + path, json={"reason": "fixture.lifecycle"}, timeout=180)
        assert response.status_code == 200, response.text[:1000]

    def sidecar_binding(value):
        proc = (value.get("sidecar") or {}).get("process") or {}
        if not proc.get("listener_running") or not proc.get("managed_alive"):
            return None
        try:
            rows = (base / "sidecar.jsonl").read_bytes().splitlines()
            diagnostic = json.loads(rows[-1])
            pid = int(diagnostic["pid"])
            epoch = diagnostic["transport_epoch"]
            children = psutil.Process(process.pid).children(recursive=True)
            if epoch and pid in {child.pid for child in children}:
                return (pid, epoch)
        except (OSError, ValueError, IndexError, KeyError, psutil.Error):
            pass
        return None

    def sidecar_pid(value):
        binding = sidecar_binding(value)
        return binding[0] if binding else None

    def ready(value):
        return (value.get("runtime_state") == "ready" and value.get("managed_matches_source") is True
                and value.get("runtime_instance_id") and sidecar_pid(value))

    def evidence(value):
        binding = sidecar_binding(value)
        return {"core_pid": value.get("managed_pid"), "runtime_instance_id": value.get("runtime_instance_id"),
                "sidecar_pid": binding[0] if binding else None,
                "sidecar_epoch": binding[1] if binding else None, "source_profile": value.get("source_profile"),
                "runtime_state": value.get("runtime_state"), "managed_matches_source": value.get("managed_matches_source")}

    receipt = {"profile": "supervised_checkout", "steps": []}
    with (tmp_path / "supervisor.log").open("ab") as log:
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "adaos.apps.supervisor", "--host", "127.0.0.1", "--port", str(core),
             "--checkout", str(ROOT), "--checkout-python", sys.executable],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        try:
            initial = wait_until(status, ready, label="initial checkout readiness")
            receipt["steps"].append(evidence(initial))
            assert initial["active_slot"] is None
            binding = sidecar_binding(initial)
            sidecar, epoch = binding
            previous = initial
            for _ in range(2):
                started = time.monotonic()
                post("/runtime/restart")
                current = wait_until(status, lambda value: ready(value) and
                                     value["runtime_instance_id"] != previous["runtime_instance_id"],
                                     label="new Core identity")
                assert sidecar_binding(current) == binding
                receipt["steps"].append({**evidence(current), "restart_seconds": time.monotonic() - started})
                previous = current

            # Kill only the actual fixture-owned child listener. The common
            # monitor must heal that transport independently of Core.
            child = psutil.Process(sidecar)
            parent = psutil.Process(process.pid)
            assert child.pid in {value.pid for value in parent.children(recursive=True)}
            child.terminate()
            child.wait(timeout=10)
            recovered = wait_until(status, lambda value: ready(value) and sidecar_pid(value) != sidecar,
                                   seconds=90, label="isolated sidecar self-heal")
            assert recovered["runtime_instance_id"] == previous["runtime_instance_id"]
            assert sidecar_binding(recovered)[1] != epoch
            receipt["steps"].append(evidence(recovered))
            post("/node/stop")
            stopped = wait_until(status, lambda value: not value.get("desired_running") and not value.get("managed_alive"),
                                 seconds=30, label="full-node stop")
            assert not ((stopped.get("sidecar") or {}).get("process") or {}).get("managed_alive")
            receipt["steps"].append(evidence(stopped))
            post("/node/start")
            again = wait_until(status, ready, label="same Supervisor node restart")
            assert again["runtime_instance_id"] != recovered["runtime_instance_id"]
            receipt["steps"].append(evidence(again))
            post("/node/stop")
            receipt["ok"] = True
        finally:
            (tmp_path / "supervised-qualification.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
            _stop_test_family(process)
