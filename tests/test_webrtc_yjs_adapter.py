from __future__ import annotations

import asyncio
import importlib
import struct
import zlib
import sys
from contextlib import suppress
from types import ModuleType
from types import SimpleNamespace

import pytest


_CHUNK_HEADER = struct.Struct("!BBIII")


class _DummyDataChannel:
    def __init__(self) -> None:
        self.handlers = {}
        self.sent: list[bytes] = []
        self.close_called = 0
        self.bufferedAmount = 0
        self.readyState = "open"

    def on(self, _event):
        def decorator(fn):
            self.handlers[_event] = fn
            return fn

        return decorator

    def send(self, message: bytes) -> None:
        if len(message) > 64 * 1024:
            raise TypeError("Trying to send message larger than max-message-size")
        self.sent.append(bytes(message))

    def close(self) -> None:
        self.close_called += 1
        handler = self.handlers.get("close")
        if handler:
            handler()

    def emit(self, event: str, data=None) -> None:
        handler = self.handlers.get(event)
        if handler:
            if data is None:
                handler()
            else:
                handler(data)


def _load_yjs_adapter(
    monkeypatch,
    *,
    enabled: str = "1",
    drain_timeout_ms: str = "1",
    drain_poll_ms: str = "1",
    block_room_serve: bool = False,
):
    called = {
        "start": 0,
        "acquire": 0,
        "room_serve": 0,
        "server_serve": 0,
        "last_webspace_id": "",
        "last_dev_id": "",
        "last_attempt_id": "",
        "room": None,
    }

    async def _start_y_server() -> None:
        called["start"] += 1

    async def _server_serve(_adapter) -> None:
        called["server_serve"] += 1

    class _FakeRoom:
        def __init__(self) -> None:
            self.clients = []

        async def serve(self, _adapter) -> None:
            called["room_serve"] += 1
            self.clients.append(_adapter)
            if block_room_serve:
                await asyncio.Future()

    async def _acquire_yws_room(webspace_id: str, dev_id: str, *, yws_attempt_id: str | None = None):
        called["acquire"] += 1
        called["last_webspace_id"] = webspace_id
        called["last_dev_id"] = dev_id
        called["last_attempt_id"] = str(yws_attempt_id or "")
        room = _FakeRoom()
        called["room"] = room
        return room

    fake_gateway = SimpleNamespace(
        _acquire_yws_room=_acquire_yws_room,
        start_y_server=_start_y_server,
        y_server=SimpleNamespace(serve=_server_serve),
    )
    fake_yjs = ModuleType("adaos.services.yjs")
    fake_yjs.gateway_ws = fake_gateway
    monkeypatch.setitem(sys.modules, "adaos.services.yjs", fake_yjs)
    monkeypatch.setitem(sys.modules, "adaos.services.yjs.gateway_ws", fake_gateway)
    monkeypatch.delitem(sys.modules, "adaos.services.webrtc.yjs_adapter", raising=False)
    try:
        import adaos.services.webrtc as webrtc_pkg

        monkeypatch.delattr(webrtc_pkg, "yjs_adapter", raising=False)
    except Exception:
        pass
    monkeypatch.setenv("ADAOS_WEBRTC_YJS_CHANNEL_ENABLED", enabled)
    monkeypatch.delenv("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES", raising=False)
    monkeypatch.setenv("ADAOS_WEBRTC_YJS_OUTBOUND_DRAIN_TIMEOUT_MS", drain_timeout_ms)
    monkeypatch.setenv("ADAOS_WEBRTC_YJS_OUTBOUND_DRAIN_POLL_MS", drain_poll_ms)
    # Wire/pressure tests isolate admission. The real policy is covered by
    # test_desktop_access_ingress; no missing-principal bypass exists in Core.
    from adaos.services.desktop_access import DesktopAccessService
    monkeypatch.setattr(DesktopAccessService, "__init__", lambda self, *args, **kwargs: None)
    monkeypatch.setattr(DesktopAccessService, "require", lambda *args, **kwargs: None)
    monkeypatch.setattr(DesktopAccessService, "require_attachment", lambda *args, **kwargs: None)
    return importlib.import_module("adaos.services.webrtc.yjs_adapter"), called


async def _expect_recv_closed(adapter) -> None:
    with pytest.raises(RuntimeError):
        await adapter.recv()


def test_webrtc_admission_overload_closes_as_retryable_transport_not_denied(monkeypatch):
    module, called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    adapter = module.DataChannelYjsAdapter(dc, "desktop")

    async def busy(*args, **kwargs):
        raise module.BrowserControlBusy("browser_control_busy")

    monkeypatch.setattr(module, "run_runtime_browser_control", busy)
    asyncio.run(adapter.serve())
    assert adapter.close_code == 1013
    assert adapter.close_reason == "browser_control_busy;retry_after_ms=3000"
    assert called["acquire"] == 0
    assert dc.close_called == 1


def test_webrtc_rejected_send_reports_no_delivery(monkeypatch):
    module, _ = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    adapter = module.DataChannelYjsAdapter(dc, "desktop")

    async def busy(*_args, **_kwargs):
        raise module.BrowserControlBusy("browser_control_busy")

    monkeypatch.setattr(module, "run_runtime_browser_control", busy)
    assert asyncio.run(adapter.send(b"update")) is False
    assert adapter.close_code == 1013
    assert not dc.sent
    assert asyncio.run(adapter.send(b"later")) is False


def test_webrtc_partial_chunk_admission_failure_is_not_a_successful_broadcast(monkeypatch):
    module, _ = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    adapter = module.DataChannelYjsAdapter(dc, "desktop")
    monkeypatch.setattr(module, "_CHUNK_PAYLOAD_BYTES", 4)
    checks = []

    async def admission():
        checks.append(True)
        if len(checks) == 3:
            await adapter.aclose(1013, module.browser_control_busy_close_reason())
            return False
        return True

    monkeypatch.setattr(adapter, "_admitted", admission)
    assert asyncio.run(adapter.send(b"more-than-one-chunk")) is False
    assert len(checks) == 3
    assert len(dc.sent) == 1
    assert adapter.close_code == 1013


def _chunk_frames(payload: bytes, *, chunk_size: int = 4, chunk_id: int = 123) -> list[bytes]:
    chunks = [payload[index : index + chunk_size] for index in range(0, len(payload), chunk_size)]
    total = len(chunks)
    return [
        _CHUNK_HEADER.pack(0xFF, 1, chunk_id, index, total) + chunk
        for index, chunk in enumerate(chunks)
    ]


def _reassemble_chunk_frames(frames: list[bytes]) -> bytes:
    chunks: list[tuple[int, bytes]] = []
    total = 0
    for frame in frames:
        magic, frame_type, _chunk_id, index, total = _CHUNK_HEADER.unpack_from(frame, 0)
        assert magic == 0xFF
        assert frame_type == 1
        chunks.append((index, frame[_CHUNK_HEADER.size :]))
    assert len(chunks) == total
    return b"".join(chunk for _index, chunk in sorted(chunks))


@pytest.mark.parametrize("protocol", ["", "binary", "adaos-yjs-deflate-v1"])
def test_negotiated_projection_compression_preserves_exact_protocol_bytes(monkeypatch, protocol) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    dc.protocol = protocol
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")
    payload = b"\x00\x02" + b'{"schema":"repeated projection"}' * 40000
    asyncio.run(adapter.send(payload))
    wire = _reassemble_chunk_frames(dc.sent) if dc.sent[0][:2] == b"\xff\x01" else dc.sent[0]
    if protocol == "adaos-yjs-deflate-v1":
        assert wire[:2] == b"\xff\x02"
        assert int.from_bytes(wire[2:6], "big") == len(payload)
        assert zlib.decompress(wire[6:]) == payload
        assert len(wire) < len(payload) / 10
    else:
        assert wire == payload


def test_compression_preserves_small_liveness_responses_and_incompressible_data(monkeypatch) -> None:
    import random
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    dc.protocol = "adaos-yjs-deflate-v1"
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")
    small = b"\x00\x01\x02\x00\x00"
    asyncio.run(adapter.send(small))
    assert dc.sent == [small]
    dc.sent.clear()
    payload = random.Random(42).randbytes(100000)
    asyncio.run(adapter.send(payload))
    assert _reassemble_chunk_frames(dc.sent) == payload


def test_datachannel_yjs_adapter_queues_inbound_messages(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")

    dc.emit("message", b"hello")

    assert asyncio.run(adapter.recv()) == b"hello"


def test_datachannel_yjs_adapter_closes_oversized_inbound_messages(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")

    dc.emit("message", b"x" * (20 * 1024 * 1024))

    assert dc.close_called == 1
    asyncio.run(_expect_recv_closed(adapter))


def test_datachannel_yjs_adapter_closes_oversized_outbound_messages(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")

    asyncio.run(adapter.send(b"x" * (20 * 1024 * 1024)))

    assert dc.close_called == 1
    assert dc.sent == []


def test_datachannel_yjs_adapter_chunks_large_outbound_messages(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")
    payload = b"x" * (600 * 1024)

    asyncio.run(adapter.send(payload))

    assert dc.close_called == 0
    assert len(dc.sent) > 1
    assert max(map(len, dc.sent)) <= 64 * 1024
    assert _reassemble_chunk_frames(dc.sent) == payload


def test_datachannel_yjs_adapter_rejects_broadcast_after_close(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")
    adapter.close()

    asyncio.run(adapter.send(b"x" * (600 * 1024)))

    assert dc.sent == []


def test_protocol_close_ends_datachannel_and_wakes_pending_receiver(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")

    async def exercise():
        pending = asyncio.create_task(adapter.recv())
        await asyncio.sleep(0)
        await adapter.aclose(1013, "yws_guard_projection_generation_mismatch")
        await _expect_recv_closed(adapter)
        with pytest.raises(RuntimeError, match="datachannel closed"):
            await pending
        adapter.close()

    asyncio.run(exercise())
    assert dc.close_called == 1
    assert adapter.close_code == 1013
    assert adapter.close_reason == "yws_guard_projection_generation_mismatch"
    assert adapter.close_initiator == "server"
    assert adapter._closed


def test_datachannel_yjs_adapter_reassembles_inbound_chunked_messages(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")
    payload = b"initial-yjs-update"
    frames = _chunk_frames(payload, chunk_size=5)

    for frame in frames[:-1]:
        dc.emit("message", frame)
        assert adapter._recv_queue.qsize() == 0
    dc.emit("message", frames[-1])

    assert asyncio.run(adapter.recv()) == payload


def test_datachannel_yjs_adapter_closes_high_outbound_buffer(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    dc.bufferedAmount = 9 * 1024 * 1024
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")

    asyncio.run(adapter.send(b"hello"))

    assert dc.close_called == 1
    assert dc.sent == []


def test_datachannel_yjs_adapter_waits_for_outbound_drain(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch, drain_timeout_ms="50", drain_poll_ms="1")
    dc = _DummyDataChannel()
    dc.bufferedAmount = 9 * 1024 * 1024
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")

    async def _send_after_drain() -> None:
        task = asyncio.create_task(adapter.send(b"hello"))
        await asyncio.sleep(0.01)
        dc.bufferedAmount = 0
        await task

    asyncio.run(_send_after_drain())

    assert dc.close_called == 0
    assert dc.sent == [b"hello"]


def test_datachannel_yjs_adapter_rechecks_buffer_after_drain_timeout(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    dc.bufferedAmount = 9 * 1024 * 1024
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")

    async def _timeout_but_buffer_did_drain() -> bool:
        dc.bufferedAmount = 0
        return False

    adapter._wait_for_outbound_drain = _timeout_but_buffer_did_drain  # type: ignore[method-assign]

    asyncio.run(adapter.send(b"hello"))

    assert dc.close_called == 0
    assert dc.sent == [b"hello"]


def test_datachannel_yjs_adapter_coalesces_concurrent_outbound_drains(monkeypatch) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)
    dc = _DummyDataChannel()
    dc.bufferedAmount = 9 * 1024 * 1024
    adapter = yjs_adapter.DataChannelYjsAdapter(dc, "desktop")
    drain_calls = 0

    async def _drain_once() -> bool:
        nonlocal drain_calls
        drain_calls += 1
        await asyncio.sleep(0.01)
        dc.bufferedAmount = 0
        return True

    adapter._wait_for_outbound_drain_once = _drain_once  # type: ignore[method-assign]

    async def _send_many() -> None:
        await asyncio.gather(*(adapter.send(f"msg-{idx}".encode("utf-8")) for idx in range(5)))

    asyncio.run(_send_many())

    assert drain_calls == 1
    assert dc.close_called == 0
    assert dc.sent == [f"msg-{idx}".encode("utf-8") for idx in range(5)]


def test_datachannel_yjs_adapter_respects_disabled_env(monkeypatch) -> None:
    yjs_adapter, called = _load_yjs_adapter(monkeypatch, enabled="0")

    asyncio.run(yjs_adapter.DataChannelYjsAdapter(_DummyDataChannel(), "desktop").serve())

    assert called["start"] == 0
    assert called["acquire"] == 0
    assert called["room_serve"] == 0
    assert called["server_serve"] == 0


def test_datachannel_yjs_adapter_delegates_authority_canary_to_websocket(monkeypatch) -> None:
    yjs_adapter, called = _load_yjs_adapter(monkeypatch, enabled="1")
    monkeypatch.setenv(
        "ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES",
        "go-yjs-canary",
    )
    dc = _DummyDataChannel()

    asyncio.run(
        yjs_adapter.DataChannelYjsAdapter(
            dc,
            "go-yjs-canary",
            device_id="dev-1",
        ).serve()
    )

    assert dc.close_called == 1
    assert called["start"] == 0
    assert called["acquire"] == 0
    assert called["room_serve"] == 0


def test_datachannel_yjs_adapter_serves_acquired_yws_room_when_enabled(monkeypatch) -> None:
    yjs_adapter, called = _load_yjs_adapter(monkeypatch, enabled="1")

    asyncio.run(yjs_adapter.DataChannelYjsAdapter(_DummyDataChannel(), "desktop", device_id="dev-1").serve())

    assert called["start"] == 1
    assert called["acquire"] == 1
    assert called["room_serve"] == 1
    assert called["server_serve"] == 0
    assert called["last_webspace_id"] == "desktop"
    assert called["last_dev_id"] == "dev-1"
    assert called["last_attempt_id"] == "webrtc-yjs:dev-1"
    assert called["room"].clients == []


def test_datachannel_yjs_adapter_uses_page_peer_for_attempt_identity(monkeypatch) -> None:
    yjs_adapter, called = _load_yjs_adapter(monkeypatch, enabled="1")

    adapter = yjs_adapter.DataChannelYjsAdapter(
        _DummyDataChannel(),
        "dev1-dev",
        device_id="shared-device",
        peer_id="page-peer-b",
    )
    asyncio.run(adapter.serve())

    assert called["last_dev_id"] == "shared-device"
    assert called["last_attempt_id"] == "webrtc-yjs:page-peer-b"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"", "empty"),
        (b"\x00\x00", "sync_step1"),
        (b"\x00\x01payload", "sync_step2"),
        (b"\x00\x02payload", "sync_update"),
        (b"\x01payload", "awareness"),
        (b"\x07payload", "message_7"),
    ],
)
def test_datachannel_yjs_adapter_classifies_diagnostic_message_kind(
    monkeypatch,
    payload: bytes,
    expected: str,
) -> None:
    yjs_adapter, _called = _load_yjs_adapter(monkeypatch)

    assert yjs_adapter._message_kind(payload) == expected


def test_datachannel_yjs_adapter_removes_cancelled_binding_from_room(monkeypatch) -> None:
    yjs_adapter, called = _load_yjs_adapter(monkeypatch, enabled="1", block_room_serve=True)

    async def _cancel_binding() -> None:
        adapter = yjs_adapter.DataChannelYjsAdapter(_DummyDataChannel(), "dev1-dev", device_id="dev-1")
        task = asyncio.create_task(adapter.serve())
        while called["room"] is None or called["room_serve"] == 0:
            await asyncio.sleep(0)
        assert called["room"].clients == [adapter]
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        assert called["room"].clients == []

    asyncio.run(_cancel_binding())


def test_datachannel_yjs_adapter_does_not_deliver_after_close_during_admission(monkeypatch) -> None:
    module, _called = _load_yjs_adapter(monkeypatch)

    async def run():
        adapter = module.DataChannelYjsAdapter(_DummyDataChannel(), "desktop")
        entered, release = asyncio.Event(), asyncio.Event()

        async def admitted():
            entered.set()
            await release.wait()
            return True

        monkeypatch.setattr(adapter, "_admitted", admitted)
        adapter._enqueue(b"\x00\x02queued")
        receiving = asyncio.create_task(adapter.recv())
        await entered.wait()
        adapter.close()
        release.set()
        with pytest.raises(RuntimeError, match="datachannel closed"):
            await receiving

    asyncio.run(run())
