"""Opt-in, real Chrome/Go/aiortc continuity qualification on loopback only.

The browser and sidecar use actual protocols. Core business execution and the
Root broker/lease are disposable fixtures, not a released deployment or WAN
qualification. No configured node, Root service, or real credential is used.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid

import pytest
import y_py as Y
from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

from adaos.services.realtime_root_route import (
    RootRouteSession,
    RouteAttachment,
    MAX_CHUNK,
)
from adaos.services.realtime_rtc import RtcWorker
from adaos.services.yjs.sidecar_authority_transfer import (
    TransferControl,
    transfer_yjs_authority,
)
from adaos.services.artifact_pipeline.storage import atomic_write_json

TOKEN = "fixture-node-owner"
REPO = Path(__file__).resolve().parents[1]
GO_BINARY = os.getenv("ADAOS_E2E_GO_SIDECAR_BINARY")
pytestmark = pytest.mark.skipif(
    not GO_BINARY, reason="opt-in: supply an isolated Go sidecar build"
)


def free_ports(count):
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


async def until(function, label, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = function()
            if asyncio.iscoroutine(result):
                result = await result
            if result:
                return result
        except (OSError, ValueError, TimeoutError):
            pass
        await asyncio.sleep(0.05)
    raise AssertionError(f"fixture timeout: {label}")


async def stop_process(proc):
    if proc is not None and proc.returncode is None:
        proc.kill()
        await asyncio.wait_for(proc.wait(), 10)


class IsolatedSidecar:
    def __init__(self, base):
        self.base = base
        self.core, self.nats, self.control, self.ws, self.yws, self.media = free_ports(
            6
        )
        self.diag_path = base / "sidecar.jsonl"
        self.proc = None
        # Never inherit real node/Root addresses, tokens, or role settings.
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("ADAOS_")
        }
        self.env.update(
            {
                "ADAOS_BASE_DIR": str(base),
                "ADAOS_TOKEN": TOKEN,
                "ADAOS_RUNTIME_HOST": "127.0.0.1",
                "ADAOS_RUNTIME_PORT": str(self.core),
                "ADAOS_REALTIME_HOST": "127.0.0.1",
                "ADAOS_REALTIME_PORT": str(self.nats),
                "ADAOS_REALTIME_CONTROL_PORT": str(self.control),
                "ADAOS_REALTIME_ROUTE_PROXY_HOST": "127.0.0.1",
                "ADAOS_REALTIME_ROUTE_WS_PORT": str(self.ws),
                "ADAOS_REALTIME_ROUTE_YWS_PORT": str(self.yws),
                "ADAOS_REALTIME_MEDIA_PROXY_PORT": str(self.media),
                "ADAOS_REALTIME_MEDIA_PROXY_ENABLE": "0",
                "ADAOS_REALTIME_ALLOW_API_FALLBACK": "0",
                "ADAOS_REALTIME_REMOTE_WS_URL": "ws://127.0.0.1:1/nats",
                "ADAOS_SIDECAR_LIFECYCLE_REPORT_ENABLE": "0",
                "ADAOS_REALTIME_DIAG_FILE": str(self.diag_path),
                "ADAOS_REALTIME_DIAG_EVERY_S": "0.1",
                "ADAOS_YJS_SIDECAR_SHADOW_ENABLE": "1",
                "ADAOS_YJS_SIDECAR_SHADOW_PERSIST_ENABLE": "1",
                "ADAOS_YJS_SIDECAR_SHADOW_WEBSPACES": "canary",
                "ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES": "canary",
            }
        )

    def binding(self):
        # The file is fixture-owned and bounded. Read only its latest
        # observation, verifying the actual newly launched process.
        raw = self.diag_path.read_bytes()
        assert len(raw) < 8 << 20
        for line in reversed(raw.splitlines()):
            try:
                values = json.loads(line)
            except ValueError:
                continue
            if self.proc is not None and values.get("pid") == self.proc.pid:
                contract = values["route_tunnel_contract"]
                assert contract["ws"]["listener"]["port"] == self.ws
                assert contract["yws"]["listener"]["port"] == self.yws
                return {
                    "ws_port": self.ws,
                    "yws_port": self.yws,
                    "ingress_epoch": values["transport_epoch"],
                }
        raise OSError("new sidecar epoch not observed")

    async def start(self):
        with (self.base / "sidecar-process.log").open("ab") as log:
            self.proc = await asyncio.create_subprocess_exec(
                str(Path(GO_BINARY).resolve()),
                "realtime-sidecar",
                env=self.env,
                cwd=self.base,
                stdout=log,
                stderr=log,
            )
        return await until(self.binding, "actual sidecar listeners and epoch")

    async def stop(self):
        await stop_process(self.proc)
        self.proc = None


class OfflineFixtureControl(TransferControl):
    """Fixture for Supervisor's *already verified* offline reservation."""

    def __init__(self, base, port):
        self.base = base / "state"
        self.control_base = f"http://127.0.0.1:{port}"
        self.token = TOKEN
        self.guard = None

    def begin(self, room):
        if self.guard is None:
            record = self.status(room)["record"]
            self.guard = {
                "schema": "adaos.yjs.authority.offline-reservation.v1",
                "reservation_id": uuid.uuid4().hex,
                "state": "offline",
                "webspace_id": room,
                "source_owner": record["owner"],
                "source_generation": record["generation"],
                "source_runtime_instance_id": "fixture-retired-core",
            }
            if record["owner"] == "python":
                path = self.base / "ystores" / (room + ".ysnap")
                self.guard["python_checkpoint_sha256"] = (
                    "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
                )
        atomic_write_json(
            self.base / "supervisor" / "yjs-authority-handoff.json", self.guard
        )
        atomic_write_json(
            self.base / "supervisor" / "runtime.json",
            {
                "desired_running": False,
                "managed_alive": False,
                "listener_running": False,
                "runtime_api_ready": False,
                "candidate_managed_alive": False,
                "candidate_listener_running": False,
                "stopping": False,
                "runtime_state": "stopped",
            },
        )
        return {"ok": True, **self.guard}

    def end(self, reservation, resume):
        assert self.guard["reservation_id"] == reservation
        (self.base / "supervisor" / "yjs-authority-handoff.json").unlink()
        self.guard = None
        return {"runtime_resumed": False}


class RootCarrierFixture:
    """Actual sidecar attachment protocol; local synthetic Root transport."""

    def __init__(self, http, sidecar):
        self.http, self.sidecar = http, sidecar
        self.session = None
        self.sockets = {}
        self.partial = {}
        self.acks = []
        self.new_epoch()

    def new_epoch(self):
        self.session = RootRouteSession(
            hub_id="sn_fixture",
            epoch=uuid.uuid4().hex,
            root_ws=self,
            http=self.http,
            owner_token=TOKEN,
            local_binding=self.sidecar.binding,
        )

    async def drop(self):
        session, self.session = self.session, None
        if session is not None:
            await session.close()
        await asyncio.gather(
            *(socket.close(code=1012) for socket in list(self.sockets.values())),
            return_exceptions=True,
        )

    async def send_str(self, raw):
        envelope = json.loads(raw)
        if self.session is None or envelope["route_epoch"] != self.session.epoch:
            return
        key, payload = envelope["key"], envelope["payload"]
        downstream = self.sockets.get(key)
        if downstream is None or downstream.closed:
            return
        kind = payload["t"]
        if kind == "open_ack":
            self.acks.append(
                {
                    "key": key,
                    "epoch": envelope["route_epoch"],
                    "carrier": payload["carrier"],
                }
            )
        elif kind == "close":
            asyncio.create_task(
                downstream.close(
                    code=payload["code"], message=payload["reason"].encode()
                )
            )
        elif kind in {"frame", "chunk"}:
            frame = (
                base64.b64decode(payload["data_b64"])
                if payload["kind"] == "bin"
                else payload["data"]
            )
            if kind == "chunk":
                parts = self.partial.setdefault(key, [])
                assert payload["idx"] == len(parts)
                parts.append(frame)
                if len(parts) < payload["total"]:
                    return
                self.partial.pop(key, None)
                frame = (b"" if isinstance(frame, bytes) else "").join(parts)
            if isinstance(frame, bytes):
                await downstream.send_bytes(frame)
            else:
                await downstream.send_str(frame)

    async def handle(self, request):
        session = self.session
        if session is None:
            return web.Response(status=503)
        target = request.path.removeprefix("/root")
        if target not in {"/ws", "/yws/canary"}:
            return web.Response(status=404)
        downstream = web.WebSocketResponse(max_msg_size=16 << 20)
        await downstream.prepare(request)
        key = "sn_fixture--" + uuid.uuid4().hex
        self.sockets[key] = downstream

        async def deliver(payload):
            await session.receive(
                json.dumps(
                    {"route_epoch": session.epoch, "key": key, "payload": payload}
                )
            )

        try:
            await deliver(
                {
                    "t": "open",
                    "proto": "ws",
                    "path": target,
                    "query": "",
                    "headers": {
                        "x-adaos-route-authenticated": "1",
                        "x-adaos-route-principal": "verified",
                    },
                }
            )
            async for message in downstream:
                if message.type not in {WSMsgType.BINARY, WSMsgType.TEXT}:
                    continue
                frame = message.data
                if len(frame) <= MAX_CHUNK:
                    await deliver(RouteAttachment.frame(frame))
                else:
                    ident = uuid.uuid4().hex
                    total = (len(frame) + MAX_CHUNK - 1) // MAX_CHUNK
                    for index in range(total):
                        chunk = RouteAttachment.frame(
                            frame[index * MAX_CHUNK : (index + 1) * MAX_CHUNK]
                        )
                        chunk.update(t="chunk", id=ident, idx=index, total=total)
                        await deliver(chunk)
        finally:
            self.sockets.pop(key, None)
            self.partial.pop(key, None)
            await deliver({"t": "close"})
        return downstream


def bundle_browser():
    client = REPO / "src" / "adaos" / "integrations" / "adaos-client"
    source = REPO / "e2e" / "stand" / "browser" / "sidecar-continuity-fixture.ts"
    script = """
      const fs=require('node:fs'), path=require('node:path'), client=process.argv[1];
      const result=require(path.join(client,'node_modules','esbuild')).buildSync({
        stdin:{contents:fs.readFileSync(process.argv[2],'utf8'),loader:'ts',resolveDir:client},
        bundle:true,format:'esm',write:false});
      process.stdout.write(result.outputFiles[0].contents);
    """
    return subprocess.check_output(
        ["node", "-e", script, str(client), str(source)], timeout=60
    )


@pytest.mark.asyncio
async def test_companion_group_recovers_primary_and_contains_its_children(tmp_path):
    """Use the actual deployment launcher, not an in-process worker double."""
    import psutil

    base = tmp_path / "launcher-node"
    base.mkdir()
    sidecar = IsolatedSidecar(base)
    rtc_port = free_ports(1)[0]
    sidecar.env.update(
        {
            "ADAOS_REALTIME_RTC_OWNER": "sidecar",
            "ADAOS_REALTIME_RTC_CONTROL_PORT": str(rtc_port),
            "PYTHONPATH": str(REPO / "src"),
        }
    )
    log_path = base / "launcher.log"
    with log_path.open("ab") as log:
        launcher = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "adaos.services.realtime_companion_launcher",
            str(Path(GO_BINARY).resolve()),
            "realtime-sidecar",
            env=sidecar.env,
            cwd=base,
            stdout=log,
            stderr=log,
        )
    state_dir = base / "state" / "realtime"
    children = []
    evidence = None

    def observation():
        if launcher.returncode is not None:
            raise AssertionError(
                f"launcher exited: {log_path.read_text(errors='replace')[-2000:]}"
            )
        record = json.loads((state_dir / "launcher.json").read_text())
        rtc = json.loads((state_dir / "rtc-peer.json").read_text())
        if not record.get("primary_pid") or not record.get("workers", {}).get("rtc"):
            return None
        if record["launch_generation"] != rtc["launch_generation"]:
            return None
        children_pids = {
            p.pid for p in psutil.Process(launcher.pid).children(recursive=True)
        }
        if record["pid"] != launcher.pid and record["pid"] not in children_pids:
            return None
        if not {record["primary_pid"], record["workers"]["rtc"]} <= children_pids:
            return None
        return record, rtc

    try:
        first, rtc = await until(
            observation, "primary and real RTC companion", timeout=20
        )
        primary = psutil.Process(first["primary_pid"])
        children = psutil.Process(launcher.pid).children(recursive=True)
        fault_started = time.monotonic()
        primary.kill()  # this exact disposable child, never a configured node

        def replacement():
            result = observation()
            if result and result[0]["primary_pid"] != first["primary_pid"]:
                return result
            return None

        second, rtc2 = await until(
            replacement, "independent primary replacement", timeout=15
        )
        assert second["workers"]["rtc"] == first["workers"]["rtc"]
        assert rtc2["epoch"] == rtc["epoch"]
        assert second["launch_generation"] == first["launch_generation"]
        evidence = {
            "primary_before": first["primary_pid"],
            "primary_after": second["primary_pid"],
            "rtc_worker_pid": second["workers"]["rtc"],
            "rtc_peer_epoch": rtc2["epoch"],
            "launch_generation": second["launch_generation"],
            "replacement_ms": round((time.monotonic() - fault_started) * 1000),
        }
        children += psutil.Process(launcher.pid).children(recursive=True)
    finally:
        # A Windows venv launcher may be a redirector. Test the actual
        # group owner, not just its process-launch shim.
        try:
            descendants = psutil.Process(launcher.pid).children(recursive=True)
            children += descendants
            owned_pids = {child.pid for child in descendants}
            state = json.loads((state_dir / "launcher.json").read_text())
            if state["pid"] in owned_pids:
                psutil.Process(state["pid"]).kill()
        except (psutil.Error, OSError, ValueError):
            pass
        await stop_process(launcher)

        # Unconditional kill-on-close (Windows) / parent-death signal
        # (Linux) must also work when no launcher finally block executes.
        def exited():
            for child in children:
                try:
                    if child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
                        return False
                except psutil.NoSuchProcess:
                    continue
            return True

        await until(
            exited, "no orphaned sidecar worker after launcher loss", timeout=12
        )
        if evidence is not None and os.getenv("ADAOS_E2E_OUTPUT"):
            atomic_write_json(
                Path(os.environ["ADAOS_E2E_OUTPUT"]) / "launcher-containment.json",
                {**evidence, "no_orphaned_workers": True, "passed": True},
            )


@pytest.mark.asyncio
async def test_real_browser_sidecar_continuity(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright
    from adaos.services.yjs.doc import async_get_ydoc

    base = tmp_path / "isolated-node"
    source = base / "state" / "ystores" / "canary.ysnap"
    source.parent.mkdir(parents=True)
    doc = Y.YDoc()
    with doc.begin_transaction() as txn:
        doc.get_map("data").set(txn, "boot", "authoritative")
        doc.get_map("data").set(txn, "large", "x" * (512 << 10))
    source.write_bytes(Y.encode_state_as_update(doc))
    txn = None
    doc = None
    sidecar = IsolatedSidecar(base)
    receipts = base / "command-receipts.jsonl"
    core = worker = root = runner = browser = None
    checks = []
    timings_ms = {}
    epochs = {}
    pressure_seconds = max(0, min(7200, int(os.getenv("ADAOS_E2E_PRESSURE_SECONDS", "20"))))
    idle_seconds = max(0, min(28800, int(os.getenv("ADAOS_E2E_IDLE_SECONDS", "0"))))
    pressure_evidence = {"requested_seconds": pressure_seconds, "passed": pressure_seconds == 0}
    idle_evidence = {"requested_seconds": idle_seconds, "passed": idle_seconds == 0}
    pressure_proc = None
    started = time.monotonic()
    errors = []
    output = os.getenv("ADAOS_E2E_OUTPUT")

    async with ClientSession(timeout=ClientTimeout(total=5), trust_env=False) as http:

        async def start_core(instance):
            with (base / "core-fixture.log").open("ab") as log:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(REPO / "e2e/stand/fixtures/sidecar-continuity-runtime.py"),
                    "--port",
                    str(sidecar.core),
                    "--receipt",
                    str(receipts),
                    "--instance",
                    instance,
                    env=sidecar.env,
                    cwd=base,
                    stdout=log,
                    stderr=log,
                )

            async def ready():
                async with http.get(
                    f"http://127.0.0.1:{sidecar.core}/health/ready"
                ) as response:
                    return (
                        response.ok
                        and (await response.json()).get("instance") == instance
                    )

            try:
                await until(ready, instance)
            except BaseException:
                await stop_process(proc)
                raise
            return proc

        try:
            initial_binding = await sidecar.start()
            transfer = OfflineFixtureControl(base, sidecar.control)
            result = await asyncio.to_thread(
                transfer_yjs_authority,
                "canary",
                "sidecar",
                apply=True,
                resume_runtime=False,
                control=transfer,
                state_dir=base / "state",
            )
            assert result["ok"], result
            generation = result["generation"]
            monkeypatch.setenv("ADAOS_TOKEN", TOKEN)
            monkeypatch.setenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES", "canary")
            monkeypatch.setenv(
                "ADAOS_YJS_SIDECAR_AUTHORITY_CONTROL_URL",
                f"http://127.0.0.1:{sidecar.control}/v1/yjs-authority/status",
            )
            monkeypatch.setenv("ADAOS_YJS_SIDECAR_AUTHORITY_TIMEOUT_S", "5")
            core = await start_core("core-A")
            worker = RtcWorker(
                bridge_port=sidecar.ws, token=TOKEN, control_token="fixture-private"
            )
            await worker.start()
            root = RootCarrierFixture(http, sidecar)
            bundle = await asyncio.to_thread(bundle_browser)

            async def index(_request):
                return web.Response(
                    text='<!doctype html><script type="module" src="/app.js"></script>',
                    content_type="text/html",
                )

            async def script(_request):
                return web.Response(body=bundle, content_type="text/javascript")

            async def offer(request):
                body = await request.json()
                answer = await worker.handle_offer(
                    {
                        "peer_id": "fixture-browser",
                        "generation_id": f"browser-generation-{body['generation']}",
                        "webspace_id": "canary",
                        "sdp": body["sdp"],
                        "type": "offer",
                        "negotiation_mode": "fresh_peer",
                        "credential": {
                            "kind": "desktop",
                            "value": "adaos-desktop-v1.fixture-owner",
                        },
                        "ice_servers": [],
                    }
                )
                return web.json_response(answer)

            app = web.Application()
            app.router.add_get("/", index)
            app.router.add_get("/app.js", script)
            app.router.add_post("/fixture/offer", offer)
            app.router.add_get("/root/{path:.*}", root.handle)
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    executable_path=os.getenv("ADAOS_E2E_BROWSER_EXECUTABLE") or None,
                    headless=True,
                    args=["--no-sandbox"],
                )
                page = await browser.new_page()
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                await page.goto(f"http://127.0.0.1:{port}")

                async def wait(expression):
                    await page.wait_for_function(expression, timeout=20000)

                async def command(carrier, ident, *, kind="fixture.command", ok=True):
                    await page.evaluate(
                        f"window.command({json.dumps(carrier)},{json.dumps(ident)},{json.dumps(kind)})"
                    )
                    await wait(f"window.ack({json.dumps(ident)},{str(ok).lower()})")

                async def qualify_pressure():
                    nonlocal pressure_proc
                    if not pressure_seconds:
                        return
                    samples = {name: [] for name in ("rtc_ack", "root_ack", "authority_to_browser", "browser_to_authority")}
                    pressure_evidence["samples_ms"] = samples
                    scratch = base / "pressure-scratch.bin"
                    with (base / "pressure-worker.log").open("ab") as log:
                        pressure_proc = await asyncio.create_subprocess_exec(
                            sys.executable, "-B", str(REPO / "e2e/stand/fixtures/realtime-pressure.py"),
                            "--seconds", str(max(20, pressure_seconds) + 12), "--scratch", str(scratch),
                            cwd=base, env=sidecar.env, stdout=log, stderr=log,
                        )
                    await until(lambda: scratch.is_file() and scratch.stat().st_size > 0, "pressure worker")
                    qualification_started = time.monotonic()
                    index = 0
                    while time.monotonic() - qualification_started < pressure_seconds or index < 20:
                        assert pressure_proc.returncode is None, "pressure workload stopped before samples"
                        index += 1
                        tick = time.monotonic()
                        for carrier in ("rtc", "root"):
                            started_at = time.monotonic()
                            await command(carrier, f"pressure-{carrier}-{index}")
                            samples[carrier + "_ack"].append(round((time.monotonic() - started_at) * 1000, 3))
                        started_at = time.monotonic()
                        async with async_get_ydoc("canary", governed=True) as data:
                            with data.begin_transaction() as txn:
                                data.get_map("data").set(txn, "pressure-authority", index)
                            txn = None
                            data = None
                        await wait(f"window.value('pressure-authority')==={index}")
                        samples["authority_to_browser"].append(round((time.monotonic() - started_at) * 1000, 3))
                        started_at = time.monotonic()
                        await page.evaluate(f"window.setValue('pressure-browser',{index})")

                        async def persisted():
                            async with async_get_ydoc("canary", read_only=True) as data:
                                return data.get_map("data").get("pressure-browser") == index

                        await until(persisted, "durable pressure mutation", timeout=8)
                        samples["browser_to_authority"].append(round((time.monotonic() - started_at) * 1000, 3))
                        assert await page.evaluate("window.provider.synced && window.eventsReady()")
                        await asyncio.sleep(max(0.0, .25 - (time.monotonic() - tick)))
                    pressure_evidence["observed_seconds"] = round(time.monotonic() - qualification_started, 3)
                    p95 = {name: sorted(values)[math.ceil(.95 * len(values)) - 1] for name, values in samples.items()}
                    pressure_evidence["p95_ms"] = p95
                    pressure_evidence["sample_count"] = index
                    pressure_evidence["budgets_ms"] = {
                        "rtc_ack": 250, "authority_to_browser": 4000, "browser_to_authority": 4000,
                    }
                    await asyncio.wait_for(pressure_proc.wait(), timeout=40)
                    assert pressure_proc.returncode == 0
                    pressure_evidence["workload"] = json.loads((base / "pressure-worker.log").read_text().splitlines()[-1])
                    pressure_proc = None
                    pressure_evidence["passed"] = all(p95[k] <= v for k, v in pressure_evidence["budgets_ms"].items())
                    assert pressure_evidence["passed"], p95

                await wait("typeof window.startSync === 'function'")
                phase_started = time.monotonic()
                await page.evaluate("window.startSync()")
                await wait(
                    "window.provider.synced && window.value('large')?.length === 524288"
                )
                timings_ms["initial_yws_sync"] = round(
                    (time.monotonic() - phase_started) * 1000
                )
                await page.evaluate(
                    "window.originalYws=window.provider.ws; window.startRoot()"
                )
                await command("root", "root-initial")
                checks.append(
                    "Root carrier baseline: actual Go YWS and full chunked browser snapshot"
                )
                phase_started = time.monotonic()
                await page.evaluate("window.startRtc()")
                await wait("window.eventsReady() && window.dc.readyState==='open'")
                await command("rtc", "rtc-promoted")
                timings_ms["rtc_promotion_to_command_ack"] = round(
                    (time.monotonic() - phase_started) * 1000
                )
                await qualify_pressure()
                await page.evaluate(
                    "window.originalPeer=window.pc; window.root.close()"
                )
                peer = worker.peers["fixture-browser"]
                peer_epoch = worker.epoch
                epochs.update(
                    initial_peer=peer_epoch,
                    initial_ingress=initial_binding["ingress_epoch"],
                    initial_root_route=root.session.epoch,
                )
                checks.append(
                    "make-before-break Root events to actual Chrome/aiortc RTC, same YWS"
                )

                async with async_get_ydoc(
                    "canary", governed=True, load_mark_roots=["data"]
                ) as data:
                    with data.begin_transaction() as txn:
                        data.get_map("data").set(txn, "core-write", "committed")
                    txn = None
                    data = None
                await wait("window.value('core-write')==='committed'")
                await page.evaluate(
                    "window.command('rtc','uncertain','fixture.uncertain')"
                )
                await until(
                    lambda: receipts.exists() and '"uncertain"' in receipts.read_text(),
                    "uncertain effect",
                )
                phase_started = time.monotonic()
                await stop_process(core)
                core = None
                await wait("!window.eventsReady()")
                timings_ms["core_stop_events_detach"] = round(
                    (time.monotonic() - phase_started) * 1000
                )
                await command("rtc", "not-forwarded", ok=False)
                await page.evaluate("window.setValue('offline-edit','retained')")

                async def persisted_offline_edit():
                    async with async_get_ydoc("canary", read_only=True) as data:
                        return data.get_map("data").get("offline-edit") == "retained"

                await until(
                    persisted_offline_edit,
                    "durable mutation while Core process stopped",
                )
                assert await page.evaluate(
                    "window.originalPeer===window.pc && window.originalYws===window.provider.ws && window.dc.readyState==='open' && window.provider.synced && !window.ack('uncertain')"
                )
                phase_started = time.monotonic()
                core = await start_core("core-B")
                ready_started = time.monotonic()
                await wait("window.eventsReady()")
                await command("rtc", "rtc-after-core")
                timings_ms["core_ready_to_rtc_ack"] = round((time.monotonic() - ready_started) * 1000)
                assert timings_ms["core_ready_to_rtc_ack"] <= 5000
                timings_ms["core_restart_to_rtc_ack"] = round(
                    (time.monotonic() - phase_started) * 1000
                )
                assert (
                    worker.peers["fixture-browser"] is peer
                    and worker.epoch == peer_epoch
                )
                assert await page.evaluate("window.originalYws===window.provider.ws")
                checks.append(
                    "Core process replacement: same RTC peer and same Root/Go YWS, durable offline edit, no command replay"
                )

                phase_started = time.monotonic()
                await worker.close()
                await wait("window.dc.readyState==='closed'")
                await page.evaluate("window.startRoot()")
                await command("root", "root-fallback")
                timings_ms["rtc_loss_to_root_ack"] = round(
                    (time.monotonic() - phase_started) * 1000
                )
                assert await page.evaluate("window.originalYws===window.provider.ws")
                worker = RtcWorker(
                    bridge_port=sidecar.ws, token=TOKEN, control_token="fixture-private"
                )
                await worker.start()
                await page.evaluate("window.startRtc()")
                await wait("window.eventsReady()")
                await command("rtc", "rtc-return")
                assert worker.epoch != peer_epoch
                epochs["replacement_peer"] = worker.epoch
                await page.evaluate("window.root.close(); window.returnPeer=window.pc")
                checks.append(
                    "RTC worker loss: Root fallback then newly qualified RTC peer, YWS unaffected"
                )

                old_root = root.session.epoch
                phase_started = time.monotonic()
                await root.drop()
                await wait("!window.provider.synced")
                timings_ms["root_loss_sync_detach"] = round(
                    (time.monotonic() - phase_started) * 1000
                )
                await command("rtc", "rtc-during-root-outage")
                async with async_get_ydoc("canary", governed=True) as data:
                    with data.begin_transaction() as txn:
                        data.get_map("data").set(txn, "during-root-outage", True)
                    txn = None
                    data = None
                phase_started = time.monotonic()
                root.new_epoch()
                assert root.session.epoch != old_root
                epochs["replacement_root_route"] = root.session.epoch
                await wait(
                    "window.provider.synced && window.value('during-root-outage')===true"
                )
                timings_ms["root_return_to_yws_sync"] = round(
                    (time.monotonic() - phase_started) * 1000
                )
                assert timings_ms["root_return_to_yws_sync"] <= 10000
                assert await page.evaluate("window.returnPeer===window.pc")
                checks.append(
                    "Root epoch replacement: independently admitted RTC still executes, YWS bounded reconnect"
                )

                await page.evaluate("window.beforeSidecarYws=window.provider.ws")
                phase_started = time.monotonic()
                await sidecar.stop()
                await wait("!window.provider.synced && !window.eventsReady()")
                timings_ms["sidecar_loss_channel_detach"] = round(
                    (time.monotonic() - phase_started) * 1000
                )
                phase_started = time.monotonic()
                replacement = await sidecar.start()
                usable_started = time.monotonic()
                assert replacement["ingress_epoch"] != initial_binding["ingress_epoch"]
                epochs["replacement_ingress"] = replacement["ingress_epoch"]
                await wait(
                    "window.provider.synced && window.eventsReady() && window.value('offline-edit')==='retained'"
                )
                assert await page.evaluate(
                    "window.returnPeer===window.pc && window.beforeSidecarYws!==window.provider.ws"
                )
                await command("rtc", "rtc-after-sidecar")
                timings_ms["sidecar_usable_to_yws_sync_and_rtc_ack"] = round((time.monotonic() - usable_started) * 1000)
                assert timings_ms["sidecar_usable_to_yws_sync_and_rtc_ack"] <= 10000
                timings_ms["sidecar_restart_to_yws_sync_and_rtc_ack"] = round(
                    (time.monotonic() - phase_started) * 1000
                )
                record = await asyncio.to_thread(transfer.status, "canary")
                assert record["record"]["generation"] == generation
                checks.append(
                    "Go process crash/recovery: new ingress epoch, restored durable room, RTC worker unchanged"
                )
                if idle_seconds:
                    idle_started = time.monotonic()
                    sampled = 0
                    while time.monotonic() - idle_started < idle_seconds:
                        await asyncio.sleep(min(5.0, max(0, idle_seconds - (time.monotonic() - idle_started))))
                        assert await page.evaluate("window.provider.synced && window.eventsReady()")
                        sampled += 1
                    await command("rtc", "idle-soak-proof")
                    idle_evidence.update(passed=True, observed_seconds=round(time.monotonic() - idle_started, 3),
                                         observations=sampled)
                executed = [
                    json.loads(line)["id"] for line in receipts.read_text().splitlines()
                ]
                assert (
                    executed.count("uncertain") == 1 and "not-forwarded" not in executed
                )
                assert all(
                    executed.count(ident) == 1
                    for ident in (
                        "root-initial",
                        "rtc-promoted",
                        "rtc-after-core",
                        "root-fallback",
                        "rtc-return",
                        "rtc-during-root-outage",
                        "rtc-after-sidecar",
                    )
                )
                assert not errors, errors
                await page.evaluate("window.provider.destroy(); window.pc.close()")
                await browser.close()
                browser = None

            await worker.close()
            await root.drop()
            await stop_process(core)
            core = None
            result = await asyncio.to_thread(
                transfer_yjs_authority,
                "canary",
                "python",
                apply=True,
                resume_runtime=False,
                control=transfer,
                state_dir=base / "state",
            )
            assert result["ok"] and result["generation"] == generation + 1, result
            recovered = Y.YDoc()
            Y.apply_update(recovered, source.read_bytes())
            assert recovered.get_map("data").get("offline-edit") == "retained"
            assert recovered.get_map("data").get("during-root-outage") is True
            assert recovered.get_map("data").get("core-write") == "committed"
            checks.append(
                "real Go control/authority rollback: exact prepared snapshot readback, newer generation"
            )
        finally:
            await stop_process(pressure_proc)
            if browser is not None:
                with contextlib.suppress(Exception):
                    await browser.close()
            if root is not None:
                await root.drop()
            if worker is not None:
                await worker.close()
            if runner is not None:
                await runner.cleanup()
            await stop_process(core)
            await sidecar.stop()
            if output:
                path = Path(output)
                path.mkdir(parents=True, exist_ok=True)
                atomic_write_json(
                    path / "loopback-integrated.json",
                    {
                        "profile": "events-rtc+go-authority-yws+root-route-adapter",
                        "scope": "actual Chrome, Go sidecar, aiortc; synthetic Core and Root broker/lease",
                        "elapsed_s": round(time.monotonic() - started, 3),
                        "budgets": {
                            "browser_condition_ms": 20000,
                            "process_start_s": 12,
                        },
                        "timings_ms": timings_ms,
                        "pressure": pressure_evidence,
                        "idle_soak": idle_evidence,
                        "epochs": epochs,
                        "passed_checks": checks,
                        "browser_errors": errors,
                        "all_checks_passed": len(checks) == 7 and not errors and pressure_evidence["passed"] and idle_evidence["passed"],
                    },
                )
