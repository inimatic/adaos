from __future__ import annotations

import asyncio
import json
import time

import pytest
from aiohttp import ClientSession, WSMsgType, web
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

from adaos.services.realtime_rtc import PROFILE, RtcWorker


class CoreBridgeFixture:
    def __init__(self):
        self.runner = None
        self.port = 0
        self.sockets = set()
        self.executed = []
        self.revoked = False

    async def start(self):
        async def events(request):
            if request.query.get("desktop_token") != "adaos-desktop-v1.test-session":
                return web.Response(status=401)
            # No credential substitution is permitted by the bridge.
            assert "token" not in request.query
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            self.sockets.add(ws)
            try:
                async for frame in ws:
                    if frame.type != WSMsgType.TEXT:
                        continue
                    message = json.loads(frame.data)
                    if message.get("kind") == "rtc.bridge.hello":
                        await ws.send_json(
                            {
                                "ch": "events",
                                "t": "ack",
                                "id": message["id"],
                                "ok": not self.revoked,
                                **(
                                    {"error": "desktop_access_denied"}
                                    if self.revoked
                                    else {}
                                ),
                            }
                        )
                    elif message.get("t") == "cmd":
                        self.executed.append(message["id"])
                        if message.get("kind") == "test.uncertain":
                            # Simulate an effect whose acknowledgement was
                            # lost during runtime termination.
                            await ws.close(code=1012)
                            continue
                        await ws.send_json(
                            {
                                "ch": "events",
                                "t": "ack",
                                "id": message["id"],
                                "ok": True,
                            }
                        )
            finally:
                self.sockets.discard(ws)
            return ws

        app = web.Application()
        app.router.add_get("/ws", events)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", self.port)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    async def close(self):
        for ws in tuple(self.sockets):
            await ws.close(code=1012)
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None


async def _until(predicate, *, timeout=6.0):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait(), timeout)


@pytest.mark.asyncio
async def test_same_rtc_peer_reattaches_core_without_replaying_uncertain_command():
    core = CoreBridgeFixture()
    await core.start()
    worker = RtcWorker(
        bridge_port=core.port, token="owner-test", control_token="private-test"
    )
    await worker.start()
    browser = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    events = browser.createDataChannel("events")
    legacy = browser.createDataChannel("yjs")
    incoming = []
    events.on("message", lambda value: incoming.append(json.loads(value)))
    try:
        await browser.setLocalDescription(await browser.createOffer())
        answer = await worker.handle_offer(
            {
                "peer_id": "actor:browser-one",
                "generation_id": "generation-one",
                "webspace_id": "desktop",
                "type": "offer",
                "sdp": browser.localDescription.sdp,
                "negotiation_mode": "fresh_peer",
                "credential": {
                    "kind": "desktop",
                    "value": "adaos-desktop-v1.test-session",
                },
                "ice_servers": [],
            }
        )
        assert answer["realtime_profile"] == PROFILE
        assert answer["sync_carrier"] == "yws_only"
        epoch = answer["peer_epoch"]
        await browser.setRemoteDescription(
            RTCSessionDescription(type="answer", sdp=answer["sdp"])
        )

        def status(ready, attach=None):
            return any(
                m.get("ch") == "transport"
                and m.get("events_ready") is ready
                and (attach is None or m.get("attachment_epoch") == attach)
                for m in incoming
            )

        await _until(lambda: events.readyState == "open" and status(True, 1))
        peer = worker.peers["actor:browser-one"]
        assert legacy.readyState == "open"
        assert peer.pc.connectionState == "connected"

        def command(ident, kind="test.command"):
            events.send(
                json.dumps(
                    {
                        "ch": "events",
                        "t": "cmd",
                        "id": ident,
                        "kind": kind,
                        "payload": {},
                    }
                )
            )

        command("first")
        await _until(
            lambda: any(m.get("id") == "first" and m.get("ok") for m in incoming)
        )
        command("uncertain", "test.uncertain")
        await _until(lambda: "uncertain" in core.executed)
        await core.close()
        await _until(lambda: status(False, 1))
        command("not-forwarded")
        await _until(
            lambda: any(
                m.get("id") == "not-forwarded" and m.get("ok") is False
                for m in incoming
            )
        )
        assert not any(m.get("id") == "uncertain" for m in incoming)

        # The ICE, SCTP and datachannel objects do not depend on the upstream
        # HTTP listener. Only the authenticated Core attachment rotates.
        assert worker.peers["actor:browser-one"] is peer
        assert peer.pc.connectionState == "connected"
        assert events.readyState == "open"
        await core.start()
        await _until(lambda: status(True, 2) or status(True, 3))
        command("after-restart")
        await _until(
            lambda: any(
                m.get("id") == "after-restart" and m.get("ok") for m in incoming
            )
        )
        assert worker.epoch == epoch
        assert worker.peers["actor:browser-one"] is peer
        assert core.executed.count("uncertain") == 1
        assert "not-forwarded" not in core.executed
        assert core.executed.count("after-restart") == 1
    finally:
        await browser.close()
        await worker.close()
        await core.close()


@pytest.mark.asyncio
async def test_rtc_worker_control_secret_is_not_browser_owner_token():
    worker = RtcWorker(
        bridge_port=7423, token="owner-test", control_token="private-test"
    )
    await worker.start()
    runner = web.AppRunner(worker.app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with ClientSession(trust_env=False) as client:
            async with client.get(
                f"http://127.0.0.1:{port}/v1/rtc/status",
                headers={"X-AdaOS-Token": "owner-test"},
            ) as response:
                assert response.status == 401
            async with client.get(
                f"http://127.0.0.1:{port}/v1/rtc/status",
                headers={"X-AdaOS-Realtime-Control": "private-test"},
            ) as response:
                assert response.status == 200
                status = await response.json()
                assert status["owner"] == "sidecar"
                assert status["capabilities"] == {
                    "events": True,
                    "sync": False,
                    "media": False,
                }
                assert "private-test" not in json.dumps(status)
    finally:
        await runner.cleanup()
        await worker.close()


def test_rtc_bridge_rejects_candidate_and_wrong_active_instance(monkeypatch, tmp_path):
    from adaos.services.realtime_rtc_control import active_bridge_runtime
    from adaos.services.runtime_paths import current_authority_state_dir

    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setenv("ADAOS_RUNTIME_INSTANCE_ID", "active-instance")
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    path = current_authority_state_dir() / "supervisor" / "realtime-binding.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "schema": "adaos.realtime.active-binding.v1",
        "ready": True,
        "runtime_instance_id": "active-instance",
        "transition_role": "active",
        "shared_state_write_authorized": True,
        "runtime_port": 8777,
        "runtime_host": "127.0.0.1",
        "observed_at": time.time(),
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    assert active_bridge_runtime()
    record["runtime_instance_id"] = "other-instance"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert not active_bridge_runtime()
    record["runtime_instance_id"] = "active-instance"
    record["observed_at"] = time.time() - 20
    path.write_text(json.dumps(record), encoding="utf-8")
    assert not active_bridge_runtime()
    record["observed_at"] = time.time()
    path.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    assert not active_bridge_runtime()
