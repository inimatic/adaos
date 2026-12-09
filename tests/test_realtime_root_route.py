from __future__ import annotations

import asyncio
import base64
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import ClientSession, WSMsgType, web

from adaos.services.realtime_root_route import RootRouteSession, local_route_target


def _open(path="/yws/canary", principal="verified", credential=None):
    headers = {"x-adaos-route-authenticated": "1", "x-adaos-route-principal": principal}
    if credential is not None:
        headers["x-adaos-desktop-credential"] = credential
    return {
        "t": "open",
        "proto": "ws",
        "path": path,
        "headers": headers,
        "query": "?token=root-session&desktop_token=untrusted-query&client_yws_attempt_id=attempt",
    }


def test_independent_route_preserves_authenticated_boundary():
    options = {
        "owner_token": "node-test",
        "ws_port": 7423,
        "yws_port": 7424,
        "ingress_epoch": "sidecar-epoch",
    }
    owner = local_route_target(_open(), **options)
    assert urlsplit(owner).netloc == "127.0.0.1:7424"
    assert parse_qs(urlsplit(owner).query)["token"] == ["node-test"]
    assert "root-session" not in owner and "untrusted-query" not in owner
    guest = local_route_target(_open(credential="adaos-desktop-v1.session"), **options)
    assert parse_qs(urlsplit(guest).query)["desktop_token"] == [
        "adaos-desktop-v1.session"
    ]
    assert "token" not in parse_qs(urlsplit(guest).query)
    with pytest.raises(PermissionError):
        local_route_target(_open(principal="unverified"), **options)
    with pytest.raises(PermissionError):
        local_route_target(_open(credential="invalid"), **options)
    for path in [
        "/api/node/status",
        "/ws/subnet",
        "/yws/..",
        "/yws/%2e%2e",
        "http://example.com/ws",
    ]:
        with pytest.raises(ValueError):
            local_route_target(_open(path=path), **options)


class _RootSocket:
    def __init__(self):
        self.messages = []

    async def send_str(self, data):
        self.messages.append(json.loads(data))


async def _until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), 5)


@pytest.mark.asyncio
@pytest.mark.parametrize(("close_code", "close_reason", "expected_reason"), [
    (1008, "desktop_access_denied", "desktop_access_denied"),
    (1013, "browser_control_busy;retry_after_ms=3000", "browser_control_busy;retry_after_ms=3000"),
    (1013, "yws_guard_reconnect_storm;retry_after_ms=249000", "yws_guard_reconnect_storm;retry_after_ms=249000"),
    (1013, "browser_control_busy;token=fixture", "upstream_closed"),
])
async def test_independent_route_serializes_one_attachment_and_fences_epoch(close_code, close_reason, expected_reason):
    received = []
    opened = 0

    async def yws(request):
        nonlocal opened
        assert request.query.get("token") == "node-test"
        assert request.query.get("rt_ingress_epoch") == "sidecar-epoch"
        opened += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            if message.type == WSMsgType.BINARY:
                received.append(message.data)
                if message.data == b"deny":
                    await ws.close(code=close_code, message=close_reason.encode())
                else:
                    await ws.send_bytes(message.data)
        return ws

    app = web.Application()
    app.router.add_get("/yws/canary", yws)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    root = _RootSocket()
    async with ClientSession(trust_env=False) as http:
        session = RootRouteSession(
            hub_id="sn_test",
            epoch="a" * 32,
            root_ws=root,
            http=http,
            owner_token="node-test",
            local_binding=lambda: {
                "ws_port": port,
                "yws_port": port,
                "ingress_epoch": "sidecar-epoch",
            },
        )
        key = "sn_test--" + "b" * 32

        async def deliver(payload, epoch="a" * 32):
            await session.receive(
                json.dumps({"route_epoch": epoch, "key": key, "payload": payload})
            )

        def replies(kind):
            return [m["payload"] for m in root.messages if m["payload"]["t"] == kind]

        try:
            await deliver(_open(), epoch="c" * 32)
            assert session.routes == {}
            await deliver(_open())
            await _until(lambda: len(replies("open_ack")) == 1)
            await deliver(_open())
            assert len(replies("open_ack")) == 2
            assert opened == 1
            for idx, part in enumerate((b"abc", b"def")):
                await deliver(
                    {
                        "t": "chunk",
                        "id": "same-frame",
                        "kind": "bin",
                        "idx": idx,
                        "total": 2,
                        "data_b64": base64.b64encode(part).decode(),
                    }
                )
            await _until(lambda: received == [b"abcdef"] and len(replies("frame")) == 1)
            await deliver(
                {"t": "frame", "kind": "bin", "data_b64": "ZGVueQ=="}, epoch="d" * 32
            )
            assert received == [b"abcdef"]
            await deliver({"t": "frame", "kind": "bin", "data_b64": "ZGVueQ=="})
            await _until(lambda: bool(replies("close")))
            assert replies("close")[-1]["code"] == close_code
            assert replies("close")[-1]["reason"] == expected_reason
            await deliver(_open())
            assert opened == 1
            assert session.pending_bytes == 0 and session.partial_bytes == 0
        finally:
            await session.close()
            await runner.cleanup()
