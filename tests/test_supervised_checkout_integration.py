"""Opt-in real checkout Supervisor/Core/sidecar lifecycle on isolated ports."""
from __future__ import annotations

import hashlib
import json
import math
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


def qualify_local_carriers_under_load(*, core: int, ws: int, yws: int, read_ingress,
                                      ingress_ready, read_sidecar_observation, seconds: float,
                                      storage_call=None) -> dict:
    """Real read receipts and Yjs sync alongside ordinary diagnostic traffic."""
    from concurrent.futures import ThreadPoolExecutor
    import y_py as Y
    from websockets.sync.client import connect
    from ypy_websocket.yutils import create_sync_step1_message, read_message

    started_at = time.time()
    # CPython 3.11 on Windows can quantize monotonic() measurements to
    # the system tick; perf_counter() measures actual carrier receipts.
    deadline = time.perf_counter() + seconds

    def summarize(samples):
        ordered = sorted(samples)
        return {"count": len(samples), "p50_ms": ordered[(len(ordered) - 1) // 2] if ordered else None,
                "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1] if ordered else None,
                "max_ms": max(ordered, default=None), "samples_ms": samples}

    def commands():
        samples = []
        with connect(f"ws://127.0.0.1:{ws}/ws?token={TOKEN}", proxy=None,
                     open_timeout=5, close_timeout=1) as peer:
            while time.perf_counter() < deadline:
                started = time.perf_counter()
                command_id = f"fixture.p0.{len(samples)}"
                peer.send(json.dumps({"ch": "events", "t": "cmd", "id": command_id,
                                      "kind": "platform.notifications.get", "payload": {"webspace_id": "desktop"}}))
                cutoff = started + 3.0
                while True:
                    message = json.loads(peer.recv(timeout=max(0.01, cutoff - time.perf_counter())))
                    if message.get("ch") == "events" and message.get("t") == "ack" and message.get("id") == command_id:
                        assert message.get("ok") is True
                        samples.append(round((time.perf_counter() - started) * 1000, 2))
                        break
                    assert time.perf_counter() < cutoff, "missing command receipt under load"
                time.sleep(0.25)
        return summarize(samples)

    def sync():
        samples = []
        document = Y.YDoc()
        with connect(f"ws://127.0.0.1:{yws}/yws/desktop?token={TOKEN}&dev=fixture-p0-load",
                     proxy=None, open_timeout=5, close_timeout=1, max_size=64 << 20) as peer:
            while time.perf_counter() < deadline:
                started = time.perf_counter()
                peer.send(create_sync_step1_message(Y.encode_state_vector(document)))
                cutoff = started + 3.0
                while True:
                    message = peer.recv(timeout=max(0.01, cutoff - time.perf_counter()))
                    if isinstance(message, bytes) and message[:2] == b"\x00\x01":
                        Y.apply_update(document, read_message(message[2:]))
                        samples.append(round((time.perf_counter() - started) * 1000, 2))
                        break
                    assert time.perf_counter() < cutoff, "missing Yjs Step2 under load"
                time.sleep(0.75)
        return summarize(samples)

    def discovery():
        samples = []
        states = {"ready": 0, "waiting": 0, "unavailable": 0}
        non_ready = []
        while time.perf_counter() < deadline:
            started = time.perf_counter()
            try:
                contract = read_ingress()
            except (requests.RequestException, ValueError):
                contract = None
            state = "ready" if ingress_ready(contract) else "waiting" if contract else "unavailable"
            states[state] += 1
            samples.append(round((time.perf_counter() - started) * 1000, 2))
            if state != "ready":
                non_ready.append({"at": time.time(), "contract": contract,
                                  "sidecar": read_sidecar_observation()})
            time.sleep(0.25)
        return {**summarize(samples), "states": states, "non_ready": non_ready}

    def diagnostics():
        counts = {"ui_diagnostics": 0, "members": 0, "reliability": 0}
        with requests.Session() as http:
            http.trust_env = False
            http.headers.update({"X-AdaOS-Token": TOKEN})
            base = f"http://127.0.0.1:{core}/api/node"
            events = [{"level": "warning", "source": "ui.modal", "code": "fixture.observation",
                       "message": "Synthetic diagnostic load", "modalId": f"fixture-{index}",
                       "details": {"sample": "x" * 2048}} for index in range(30)]
            while time.perf_counter() < deadline:
                response = http.post(base + "/ui/diagnostics", json={"webspace_id": "desktop", "events": events}, timeout=10)
                response.raise_for_status()
                assert response.json()["accepted"] == len(events)
                counts["ui_diagnostics"] += 1
                response = http.get(base + "/members", timeout=10)
                response.raise_for_status()
                counts["members"] += 1
                if counts["members"] % 4 == 0:
                    response = http.get(base + "/reliability", timeout=10)
                    response.raise_for_status()
                    counts["reliability"] += 1
                time.sleep(0.2)
        return counts

    def storage():
        samples = []
        while time.perf_counter() < deadline:
            started = time.perf_counter()
            storage_call(len(samples) + 1)
            samples.append(round((time.perf_counter() - started) * 1000, 2))
            time.sleep(0.2)
        return summarize(samples)

    result = {"seconds": seconds, "started_at": started_at}
    functions = [
            ("commands", commands), ("sync", sync), ("discovery", discovery), ("diagnostics", diagnostics),
    ]
    if storage_call is not None:
        functions.append(("storage", storage))
    with ThreadPoolExecutor(max_workers=len(functions)) as pool:
        futures = {name: pool.submit(function) for name, function in functions}
        for name, pending in futures.items():
            try:
                result[name] = pending.result()
            except Exception as exc:
                result[name] = {"error": f"{type(exc).__name__}: {exc}"}
    result["completed_at"] = time.time()
    return result


def checkout_snapshot() -> dict:
    def git(*args):
        return subprocess.check_output(["git", "-C", str(ROOT), *args],
                                       text=True, encoding="utf-8", timeout=15).splitlines()
    # A sparse Git operation can hide absent files from git status. Include
    # skip-worktree flags and the presence of critical tracked source files.
    return {
        "head": git("rev-parse", "HEAD"),
        "tracked_changes": git("diff", "--name-only", "--ignore-submodules=all", "HEAD"),
        "sparse_files": [line for line in git("ls-files", "-v") if line.startswith("S ")],
        "entrypoints": {name: (ROOT / name).is_file() for name in (
            "pyproject.toml", "src/adaos/apps/api/server.py", "src/adaos/apps/checkout_runner.py",
            "tests/test_supervised_checkout_integration.py", "tools/install_patched_y_py.py",
            "tools/write_ci_test_summary.py",
        )},
    }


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
        "ADAOS_API_BASE": f"http://127.0.0.1:{root}",
        "ADAOS_APP_BASE": f"http://127.0.0.1:{root}",
        "GIT_ALLOW_PROTOCOL": "file",
        "ADAOS_TESTING": "1",
        # Transport qualification must never install a service skill into
        # the checkout interpreter shared with the workstation. The fixture
        # exercises Core, Supervisor and realtime carriers, not NLU setup.
        "ADAOS_NLU_RASA": "0",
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
    if process.poll() is not None:
        return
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


@pytest.mark.parametrize("implementation", [
    "python",
    pytest.param("go", marks=pytest.mark.skipif(not os.getenv("ADAOS_E2E_GO_SIDECAR_BINARY"),
                                               reason="requires the exact private Go sidecar build")),
])
def test_real_supervised_checkout_process_continuity(tmp_path, implementation):
    from concurrent.futures import ThreadPoolExecutor
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect
    from adaos.services.realtime_runtime_binding import read_active_binding
    from adaos.services.storage.owner_protocol import StorageOperationRegistry, StorageOwnerUnavailable

    storage_enabled = os.getenv("ADAOS_E2E_STORAGE_OWNER") == "1"
    metrology_enabled = os.getenv("ADAOS_E2E_SQLITE_METROLOGY") == "1"

    source_before = checkout_snapshot()
    assert all(source_before["entrypoints"].values())

    def assert_source_intact():
        assert checkout_snapshot() == source_before, "runtime setup changed its selected Core checkout"

    ports = free_ports(9)
    rtc_port = ports.pop()
    sup, core, nats, control, ws, yws, media, root = ports
    base = tmp_path / "node"
    base.mkdir()
    dotenv = tmp_path / "isolated.env"
    dotenv.write_text(f"ADAOS_REALTIME_IMPLEMENTATION={implementation}\n", encoding="utf-8")
    if metrology_enabled:
        with dotenv.open("a", encoding="utf-8") as handle:
            handle.write("ADAOS_SQLITE_METROLOGY_ENABLED=1\nADAOS_SQLITE_METROLOGY_EXPORT_INTERVAL_S=2\n")
    if storage_enabled:
        with dotenv.open("a", encoding="utf-8") as handle:
            handle.write("ADAOS_STORAGE_OWNER_ENABLED=1\n")
    env = fixture_environment(base, ports, dotenv)
    if implementation == "go":
        # Select the implementation via the persisted shared dotenv, as an
        # OS-recovered Supervisor must do without the installing shell's env.
        binary = str(Path(os.environ["ADAOS_E2E_GO_SIDECAR_BINARY"]).resolve())
        with dotenv.open("a", encoding="utf-8") as handle:
            handle.write(
                f"ADAOS_REALTIME_GO_BINARY={json.dumps(binary)}\n"
                # The companion launcher is real; the authenticated Root
                # route has a separate protocol-level fixture.
                "ADAOS_REALTIME_RTC_OWNER=sidecar\nADAOS_REALTIME_ROOT_ROUTE_V1=0\n"
                f"ADAOS_REALTIME_RTC_CONTROL_PORT={rtc_port}\n"
            )
    _prepare_node(env, core, root)
    if storage_enabled:
        # Actual Core operation observation must consume this durable journal,
        # not merely report that a separate database listener is running.
        from adaos.services.applications.store import ApplicationStore
        ApplicationStore(base / "state").record_development_progress({
            "schema": "adaos.application.development_operation.v1",
            "operation_id": "storage-qualification.1", "application_id": "applications",
            "action": "publish_to_registry", "subnet_ref": "subnet:sn_isolated_checkout",
            "revision": 1, "status": "applying", "stage": "publishing", "intent": {},
            "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T11:00:00Z",
        })
    assert_source_intact()
    url = f"http://127.0.0.1:{sup}/api/supervisor"
    http = requests.Session()
    http.trust_env = False
    http.headers.update({"X-AdaOS-Token": TOKEN})
    retained_processes: list[psutil.Process] = []

    def fixture_owns(pid):
        parents = list(retained_processes)
        if process.poll() is None:
            parents.append(psutil.Process(process.pid))
        for parent in parents:
            try:
                if parent.is_running() and (parent.pid == pid or pid in {
                    child.pid for child in parent.children(recursive=True)
                }):
                    return True
            except psutil.Error:
                continue
        return False

    def status():
        result = http.get(url + "/status", timeout=3)
        result.raise_for_status()
        return result.json()

    def cli(*args):
        assert_source_intact()
        result = subprocess.run(
            [sys.executable, "-B", "-m", "adaos", *args], cwd=ROOT, env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=240,
        )
        assert_source_intact()
        assert result.returncode == 0, (result.stdout + result.stderr)[-6000:]

    def latest_sidecar_record():
        try:
            with (base / "sidecar.jsonl").open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 128 * 1024), os.SEEK_SET)
                rows = handle.read().splitlines()
            for line in reversed(rows):
                try:
                    record = json.loads(line)
                    if isinstance(record, dict):
                        return record
                except ValueError:
                    continue
        except OSError:
            pass
        return {}

    def route_observation(record=None):
        if record is None:
            record = latest_sidecar_record()
        contract = record.get("route_tunnel_contract") or {}
        return {
            "ts": record.get("ts"),
            "pid": record.get("pid"),
            "runtime_binding": record.get("runtime_binding"),
            "runtime_binding_observation": record.get("runtime_binding_observation"),
            "routes": {
                kind: {key: (contract.get(kind) or {}).get(key) for key in (
                    "listener_ready", "handoff_ready", "upstream", "current_owner",
                )} for kind in ("ws", "yws")
            },
        }

    def load_sidecar_observations(load):
        # Independent evidence, not just the readiness asserted by the
        # browser-facing discovery API. A single admitted observation
        # must never disagree with one of its own upstream routes.
        total = 0
        inconsistent = []
        with (base / "sidecar.jsonl").open("rb") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                ts = record.get("ts", 0)
                if not load["started_at"] <= ts <= load["completed_at"]:
                    continue
                view = route_observation(record)
                total += 1
                ws_upstream = view["routes"]["ws"]["upstream"] or {}
                yws_upstream = view["routes"]["yws"]["upstream"] or {}
                if (ws_upstream.get("host"), ws_upstream.get("port")) != (
                    yws_upstream.get("host"), yws_upstream.get("port")
                ):
                    inconsistent.append(view)
        return {"total": total, "inconsistent": inconsistent}

    def sidecar_binding(value):
        proc = (value.get("sidecar") or {}).get("process") or {}
        if not proc.get("listener_running") or not proc.get("managed_alive"):
            return None
        try:
            diagnostic = latest_sidecar_record()
            pid = int(diagnostic["pid"])
            epoch = diagnostic["transport_epoch"]
            if epoch and fixture_owns(pid):
                actual = psutil.Process(pid)
                if implementation == "go":
                    assert Path(actual.exe()).resolve() == Path(binary).resolve(), "Go profile started another executable"
                else:
                    assert "adaos.services.realtime_sidecar" in actual.cmdline(), "Python profile started another worker"
                return (pid, epoch)
        except (OSError, ValueError, IndexError, KeyError, psutil.Error):
            pass
        return None

    def sidecar_pid(value):
        binding = sidecar_binding(value)
        return binding[0] if binding else None

    def storage_identity(value):
        owner = value.get("storage_owner") or {}
        if owner.get("ready") and owner.get("generation") and fixture_owns(owner["pid"]):
            return owner["pid"], owner["generation"]
        return None

    def storage_client(value):
        return StorageOperationRegistry(base / "state", "sn_isolated_checkout",
                                        "hub:isolated-supervised-checkout", token=TOKEN,
                                        instance=value["runtime_instance_id"])

    def check_storage_journal(value):
        if not storage_enabled:
            return
        with_storage = storage_client(value)
        try:
            def read():
                try:
                    return with_storage.history("hub:isolated-supervised-checkout", "storage-qualification.1")
                except StorageOwnerUnavailable:
                    return []
            wait_until(read, lambda rows: bool(rows and rows[0]["status"] == "running"),
                       seconds=20, label="Core journal projected by the selected storage owner")
        finally:
            with_storage.close()

    def ready(value):
        admitted = read_active_binding(base / "state/supervisor/realtime-binding.json")
        return (value.get("runtime_state") == "ready" and value.get("managed_matches_source") is True
                and value.get("runtime_instance_id") and sidecar_pid(value)
                and (not storage_enabled or storage_identity(value))
                and admitted is not None and admitted["runtime_instance_id"] == value["runtime_instance_id"])

    def unavailable_carrier(target):
        port, path = target
        started = time.monotonic()
        with connect(f"ws://127.0.0.1:{port}{path}?token={TOKEN}",
                     proxy=None, open_timeout=5, close_timeout=1) as peer:
            # A physical ingress listener may be open even though the current
            # writer lease has expired. It must not admit a stale Core route.
            with pytest.raises(ConnectionClosed) as closed:
                peer.recv(timeout=15)
            assert closed.value.rcvd is not None
            assert closed.value.rcvd.code == 1013
            assert closed.value.rcvd.reason == "runtime_binding_unavailable;retry_after_ms=3000"
        return {"path": path, "close_code": 1013, "elapsed_ms": round((time.monotonic() - started)*1000)}

    def read_only_command_receipt():
        started = time.monotonic()
        with connect(f"ws://127.0.0.1:{ws}/ws?token={TOKEN}",
                     proxy=None, open_timeout=5, close_timeout=1) as peer:
            command_id = "fixture.after-supervisor-recovery"
            peer.send(json.dumps({"ch": "events", "t": "cmd", "id": command_id,
                                  "kind": "platform.notifications.get", "payload": {"webspace_id": "desktop"}}))
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                message = json.loads(peer.recv(timeout=max(0.1, deadline-time.monotonic())))
                if message.get("ch") == "events" and message.get("t") == "ack" and message.get("id") == command_id:
                    assert message.get("ok") is True, "the recovered carrier must deliver a real Core read receipt"
                    return round((time.monotonic() - started)*1000)
        pytest.fail("No read receipt through the recovered sidecar carrier")

    def initial_yws_sync_receipt():
        import y_py as Y
        from ypy_websocket.yutils import create_sync_step1_message, read_message

        document = Y.YDoc()
        started = time.monotonic()
        with connect(f"ws://127.0.0.1:{yws}/yws/desktop?token={TOKEN}&dev=fixture-supervised-browser",
                     proxy=None, open_timeout=5, close_timeout=1, max_size=64 << 20) as peer:
            peer.send(create_sync_step1_message(Y.encode_state_vector(document)))
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                message = peer.recv(timeout=max(0.1, deadline-time.monotonic()))
                if isinstance(message, bytes) and message[:2] == b"\x00\x01":
                    # A decoded/applied Step2 is actual state sync, not merely
                    # a listener handshake or a cached browser document.
                    Y.apply_update(document, read_message(message[2:]))
                    return round((time.monotonic() - started)*1000)
        pytest.fail("No initial Yjs sync receipt through the recovered sidecar carrier")

    def core_listener_pid():
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr.port == core and conn.pid and fixture_owns(conn.pid):
                return conn.pid
        return None

    def evidence(value):
        binding = sidecar_binding(value)
        admission = None
        if ready(value):
            def resource_observation():
                return json.loads((base / "state/runtime-admission/observation.json").read_text(encoding="utf-8"))
            admission = wait_until(resource_observation,
                lambda item: item.get("runtime_instance_id") == value["runtime_instance_id"]
                    and item.get("supervised") is True,
                seconds=15, label="current Core shared resource admission")
        return {"core_pid": core_listener_pid(), "core_managed_pid": value.get("managed_pid"),
                "runtime_instance_id": value.get("runtime_instance_id"),
                "sidecar_pid": binding[0] if binding else None,
                "sidecar_epoch": binding[1] if binding else None, "source_profile": value.get("source_profile"),
                "runtime_state": value.get("runtime_state"), "managed_matches_source": value.get("managed_matches_source"),
                "resource_admission": admission, "storage_owner": value.get("storage_owner")}

    receipt = {"profile": "supervised_checkout", "sidecar_implementation": implementation,
               "core_revision": source_before["head"][0], "steps": []}
    if implementation == "go":
        with Path(binary).open("rb") as handle:
            receipt["go_binary_sha256"] = hashlib.file_digest(handle, "sha256").hexdigest()
        receipt["go_gitlink"] = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD:src/adaos/integrations/adaosd"],
            text=True, timeout=15,
        ).strip()
    with (tmp_path / "supervisor.log").open("ab") as log:
        def launch_supervisor(*, explicit_start=False):
            return subprocess.Popen(
                [sys.executable, "-B", "-m", "adaos.apps.supervisor", "--host", "127.0.0.1", "--port", str(core),
                 "--checkout", str(ROOT), "--checkout-python", sys.executable,
                 *(["--start-node"] if explicit_start else [])],
                cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=os.name != "nt",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
        process = launch_supervisor()
        try:
            initial = wait_until(status, ready, label="initial checkout readiness")
            assert_source_intact()
            receipt["steps"].append(evidence(initial))
            assert initial["active_slot"] is None
            binding = sidecar_binding(initial)
            sidecar, epoch = binding
            initial_storage = storage_identity(initial)
            check_storage_journal(initial)

            def read_ingress():
                # A cold/restarted Core can answer discovery before its
                # cached sidecar observation is ready. Never mistake this
                # for authorization to open sockets on the Core port.
                with requests.Session() as probe:
                    probe.trust_env = False
                    response = probe.get(f"http://127.0.0.1:{core}/api/ping?realtime_ingress=1", timeout=1.0)
                if not response.ok:
                    return None
                contract = response.json().get("realtime_ingress")
                if not contract:
                    return None
                assert contract["sidecar_epoch"] in (None, epoch)
                for kind, port in (("ws", ws), ("yws", yws)):
                    route = contract["routes"][kind]
                    assert route["owner"] == "sidecar_proxy", route
                    assert (route["state"], route["port"]) in (("waiting", None), ("ready", port)), route
                return contract

            def ingress_ready(contract):
                return bool(contract and all(route["state"] == "ready" for route in contract["routes"].values()))

            receipt["steps"][-1]["ingress"] = wait_until(read_ingress, ingress_ready, label="verified initial ingress")
            load_seconds = float(os.getenv("ADAOS_E2E_P0_LOAD_S") or "0")
            if load_seconds > 0:
                receipt["warm_command_ms"] = read_only_command_receipt()
                receipt["warm_initial_sync_ms"] = initial_yws_sync_receipt()
                if metrology_enabled:
                    from tools.collect_sqlite_metrology import IntervalCollector, read_receipts
                    metrology_directory = base / "state" / "diagnostics" / "sqlite-metrology"
                    measured_core = core_listener_pid()
                    assert measured_core is not None

                    def measured_receipts():
                        values, errors = read_receipts(metrology_directory)
                        assert not errors, errors
                        return values

                    baseline = wait_until(
                        measured_receipts,
                        lambda values: any(value["pid"] == measured_core and value["series"]
                                           for value in values),
                        seconds=15, label="Core SQLite metrology export through shared dotenv",
                    )
                    collector = IntervalCollector(time.time_ns(), expected_pids=[measured_core])
                    collector.ingest(baseline, time.time_ns())
                client = storage_client(initial) if storage_enabled else None
                def storage_call(seq):
                    assert client.snapshot(limit=20)["schema"] == "adaos.operations.snapshot.v1"
                    peer = "fixture-storage-peer"
                    page = {"epoch": "a" * 32, "start": seq - 1, "seq": seq, "rows": [{
                        "node_id": peer, "operation_id": "fixture.operation", "kind": "maintenance",
                        "status": "running", "revision": seq,
                        "started_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T10:01:00Z",
                    }]}
                    assert client.respond(peer, {"seen": {"epoch": "", "seq": 0}, "page": page})["accepted"]["seq"] == seq
                try:
                    receipt["latency_load"] = qualify_local_carriers_under_load(
                        core=core, ws=ws, yws=yws, read_ingress=read_ingress,
                        ingress_ready=ingress_ready, read_sidecar_observation=route_observation,
                        seconds=max(5.0, min(120.0, load_seconds)),
                        storage_call=storage_call if storage_enabled else None,
                    )
                finally:
                    if client is not None:
                        client.close()
                load = receipt["latency_load"]
                if metrology_enabled:
                    end_ns = int(load["completed_at"] * 1e9)
                    final = wait_until(
                        measured_receipts,
                        lambda values: any(value["pid"] == measured_core and value["captured_at_ns"] >= end_ns
                                           for value in values),
                        seconds=15, label="post-load Core SQLite metrology export",
                    )
                    collector.ingest(final, time.time_ns())
                    interval = collector.finish(time.time_ns())
                    (tmp_path / "sqlite-metrology-interval.json").write_text(
                        json.dumps(interval, indent=2), encoding="utf-8")
                    core_measurement = next(item for item in interval["processes"] if item["pid"] == measured_core)
                    assert core_measurement["status"] == "observed"
                    assert core_measurement["totals"]["connections_completed"] > 0
                    assert core_measurement["series_overflow_observations"] == 0
                    assert not interval["coverage"]["missing_expected_pids"]
                    assert any(item["phase"] == "sql_execute" for item in interval["series"])
                    receipt["sqlite_metrology"] = {
                        "core": core_measurement["totals"],
                        "coverage": interval["coverage"],
                        "series_count": len(interval["series"]),
                    }
                load["sidecar_observations"] = load_sidecar_observations(load)
                assert all("error" not in load[kind] for kind in ("commands", "sync", "discovery", "diagnostics")), load
                assert load["discovery"]["states"]["waiting"] == 0, load
                assert load["discovery"]["states"]["unavailable"] == 0, load
                assert load["sidecar_observations"]["total"] > 0, load
                assert not load["sidecar_observations"]["inconsistent"], load
                assert load["diagnostics"]["ui_diagnostics"] > 0 and load["diagnostics"]["members"] > 0, load
                assert load["commands"]["count"] > 0 and load["sync"]["count"] > 0, load
                # This opt-in P0 gate detects multi-second carrier stalls.
                # Preserve raw p95/250ms objective evidence separately; this
                # short isolated run is not the full RC1 latency/soak gate.
                assert load["commands"]["max_ms"] < 2000 and load["sync"]["max_ms"] < 2000, load
                if storage_enabled:
                    assert "error" not in load["storage"] and load["storage"]["count"] > 0, load
                    assert storage_identity(status()) == initial_storage
                assert sidecar_binding(status()) == binding
            # Different control ports cannot create a second owner of this
            # base, even when both invocations select the same checkout.
            duplicate_env = dict(env, ADAOS_SUPERVISOR_PORT=str(free_ports(1)[0]))
            duplicate_env["ADAOS_SUPERVISOR_URL"] = f"http://127.0.0.1:{duplicate_env['ADAOS_SUPERVISOR_PORT']}"
            duplicate = subprocess.run(
                [sys.executable, "-B", "-m", "adaos.apps.supervisor", "--host", "127.0.0.1", "--port", str(core),
                 "--checkout", str(ROOT), "--checkout-python", sys.executable],
                cwd=ROOT, env=duplicate_env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                timeout=35,
            )
            assert duplicate.returncode != 0
            assert_source_intact()
            assert sidecar_binding(status()) == binding
            previous = initial
            previous_core = core_listener_pid()
            for _ in range(2):
                started = time.monotonic()
                observations = {"waiting": 0, "ready": 0, "unavailable": 0}
                with ThreadPoolExecutor(max_workers=1) as pool:
                    restart = pool.submit(cli, "restart")
                    while not restart.done():
                        try:
                            contract = read_ingress()
                        except (requests.RequestException, ValueError):
                            contract = None
                        observations["ready" if ingress_ready(contract) else "waiting" if contract else "unavailable"] += 1
                        time.sleep(0.5)
                    restart.result()
                current = wait_until(status, lambda value: ready(value) and
                                     value["runtime_instance_id"] != previous["runtime_instance_id"],
                                     label="new Core identity")
                assert sidecar_binding(current) == binding
                if storage_enabled:
                    assert storage_identity(current) == initial_storage
                    check_storage_journal(current)
                assert core_listener_pid() not in (None, previous_core)
                ingress_after = wait_until(read_ingress, ingress_ready, label="verified post-restart ingress")
                receipt["steps"].append({**evidence(current), "restart_seconds": time.monotonic() - started,
                                         "ingress_observations": observations, "ingress": ingress_after})
                previous = current
                previous_core = core_listener_pid()

            # A replacement control owner recovers the exact persisted node
            # without replacing the already admitted Core/sidecar processes.
            retained_processes.extend(psutil.Process(process.pid).children(recursive=True))
            supervisor_pid = previous["supervisor_pid"]
            assert fixture_owns(supervisor_pid)
            victim = psutil.Process(supervisor_pid)
            victim.kill()
            victim.wait(timeout=10)
            process.wait(timeout=10)
            # Reproduce the missing-Supervisor incident, not just a fast
            # handover inside the prior eight-second verified binding lease.
            wait_until(lambda: read_active_binding(base / "state/supervisor/realtime-binding.json"),
                       lambda value: value is None, seconds=15, label="unrenewed binding expiry")
            assert core_listener_pid() == previous_core
            assert fixture_owns(sidecar) and psutil.Process(sidecar).is_running()
            if storage_enabled:
                def old_storage_active():
                    try:
                        return psutil.Process(initial_storage[0]).status() != psutil.STATUS_ZOMBIE
                    except psutil.NoSuchProcess:
                        return False
                wait_until(old_storage_active, lambda alive: not alive, seconds=15, label="storage parent-pipe EOF")
            with ThreadPoolExecutor(max_workers=2) as pool:
                denied = list(pool.map(unavailable_carrier, [(ws, "/ws"), (yws, "/yws/default")]))
            assert core_listener_pid() == previous_core
            receipt["binding_expiry"] = {"same_core": True, "same_sidecar": True, "denied": denied}
            process = launch_supervisor()
            inherited = wait_until(status, ready, label="Supervisor crash recovery")
            assert inherited["runtime_instance_id"] == previous["runtime_instance_id"]
            assert sidecar_binding(inherited) == binding
            assert core_listener_pid() == previous_core
            if storage_enabled:
                assert storage_identity(inherited) != initial_storage
                check_storage_journal(inherited)
            receipt["steps"].append({**evidence(inherited), "supervisor_recovered": True,
                                     "recovered_ws_ack_ms": read_only_command_receipt(),
                                     "recovered_yws_sync_ms": initial_yws_sync_receipt()})
            previous = inherited

            # Kill only the actual fixture-owned child listener. The common
            # monitor must heal that transport independently of Core.
            child = psutil.Process(sidecar)
            assert fixture_owns(child.pid)
            child.terminate()
            child.wait(timeout=10)
            recovered = wait_until(status, lambda value: ready(value) and sidecar_pid(value) != sidecar,
                                   seconds=90, label="isolated sidecar self-heal")
            assert recovered["runtime_instance_id"] == previous["runtime_instance_id"]
            assert core_listener_pid() == previous_core
            assert sidecar_binding(recovered)[1] != epoch
            if storage_enabled:
                assert storage_identity(recovered) == storage_identity(inherited)
                check_storage_journal(recovered)
            receipt["steps"].append(evidence(recovered))
            cli("stop")
            stopped = wait_until(status, lambda value: not value.get("desired_running") and not value.get("managed_alive"),
                                 seconds=30, label="full-node stop")
            assert not ((stopped.get("sidecar") or {}).get("process") or {}).get("managed_alive")
            assert stopped["operator_stop"]["state"] == "confirmed"
            if storage_enabled:
                assert not stopped["storage_owner"]["ready"] and not stopped["storage_owner"]["desired_running"]
            receipt["steps"].append(evidence(stopped))
            # OS service/checkout launcher recovery must preserve the
            # operator's acknowledged full-node stop, not resurrect children.
            stopped_pid = stopped["supervisor_pid"]
            assert fixture_owns(stopped_pid)
            victim = psutil.Process(stopped_pid)
            victim.kill()
            victim.wait(timeout=10)
            process.wait(timeout=10)
            process = launch_supervisor()
            held = wait_until(status, lambda value: not value.get("desired_running")
                              and (value.get("operator_stop") or {}).get("state") == "confirmed",
                              label="operator stop after Supervisor recovery")
            assert not held.get("managed_alive") and not core_listener_pid()
            assert not ((held.get("sidecar") or {}).get("process") or {}).get("listener_running")
            if storage_enabled:
                assert not held["storage_owner"]["ready"]
            receipt["steps"].append({**evidence(held), "operator_stop_recovered": True})
            cli("start")
            again = wait_until(status, ready, label="top-level CLI start on retained Supervisor")
            assert again["runtime_instance_id"] != recovered["runtime_instance_id"]
            assert again["operator_stop"] is None
            check_storage_journal(again)
            receipt["steps"].append({**evidence(again), "root_cli_start": True})
            if implementation == "go":
                # The CLI explicitly starting a node also works when its
                # previous stopped Supervisor no longer exists. The OS
                # autostart/recovery invocation never sets this flag.
                cli("stop")
                held_pid = again["supervisor_pid"]
                assert fixture_owns(held_pid)
                victim = psutil.Process(held_pid)
                victim.kill()
                victim.wait(timeout=10)
                process.wait(timeout=10)
                process = launch_supervisor(explicit_start=True)
                restarted = wait_until(status, ready, label="explicit launch after held Supervisor was lost")
                assert restarted["runtime_instance_id"] != again["runtime_instance_id"]
                assert restarted["operator_stop"] is None
                receipt["steps"].append({**evidence(restarted), "explicit_cli_launch": True})
                # Bootstrap may deliberately choose Python for a node whose
                # Go worker was transport-only. Retire the entire old owner,
                # retain the node base, then select the new persisted profile.
                # No automatic binary fallback or authority transfer occurs.
                cli("stop")
                stopped_pid = restarted["supervisor_pid"]
                assert fixture_owns(stopped_pid)
                victim = psutil.Process(stopped_pid)
                victim.kill()
                victim.wait(timeout=10)
                process.wait(timeout=10)
                dotenv.write_text("ADAOS_REALTIME_IMPLEMENTATION=python\n", encoding="utf-8")
                implementation = "python"
                process = launch_supervisor()
                wait_until(status, lambda value: not value.get("desired_running")
                           and (value.get("operator_stop") or {}).get("state") == "confirmed",
                           label="Python profile inherits explicit node stop")
                cli("start")
                switched = wait_until(status, ready, label="cold Go to Python transport replacement")
                assert switched["source_profile"] == restarted["source_profile"]
                assert switched["runtime_instance_id"] != restarted["runtime_instance_id"]
                assert switched["active_slot"] is None
                check_storage_journal(switched)
                receipt["steps"].append({**evidence(switched), "cold_switch_to_python": True})
            cli("stop")
            receipt["ok"] = True
        finally:
            (tmp_path / "supervised-qualification.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
            _stop_test_family(process)
            remaining = list(retained_processes)
            for parent in retained_processes:
                try:
                    if parent.is_running():
                        remaining.extend(parent.children(recursive=True))
                except psutil.Error:
                    pass
            for child in reversed(remaining):
                try:
                    if child.is_running():
                        child.terminate()
                except psutil.Error:
                    pass
            _, alive = psutil.wait_procs(remaining, timeout=5.0)
            for child in alive:
                try:
                    if child.is_running():
                        child.kill()
                except psutil.Error:
                    pass
            if not receipt.get("ok"):
                # Fixture has exclusively synthetic identities and endpoints.
                # Keep a bounded tail available even when a checkout failure
                # prevents pytest from rendering the source lines.
                print((tmp_path / "supervisor.log").read_bytes()[-18000:].decode("utf-8", errors="replace"))
            assert_source_intact()
