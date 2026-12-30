from __future__ import annotations

import asyncio
import gc
import importlib
import json
import sys
import threading
import time
import types
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from adaos.services.webio_snapshot_demand import clear_snapshot_demand_for_tests

try:
    import y_py  # noqa: F401
except ImportError:
    sys.modules["y_py"] = types.SimpleNamespace(
        YDoc=object,
        apply_update=lambda *args, **kwargs: None,
        encode_state_as_update=lambda *args, **kwargs: b"",
        encode_state_vector=lambda *args, **kwargs: b"",
    )

existing_ypy_websocket = sys.modules.get("ypy_websocket")
if existing_ypy_websocket is None or not hasattr(existing_ypy_websocket, "__path__"):
    ystore_mod = types.ModuleType("ypy_websocket.ystore")
    ystore_mod.BaseYStore = object
    ystore_mod.YDocNotFound = RuntimeError

    class _StubStarted:
        async def wait(self) -> None:
            return None

        def is_set(self) -> bool:
            return False

    class _StubWebsocketServer:
        def __init__(self, *args, **kwargs) -> None:
            self.rooms = {}
            self.rooms_ready = SimpleNamespace()
            self.log = SimpleNamespace()
            self.started = _StubStarted()

        async def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

        async def start_room(self, room) -> None:  # noqa: ARG002
            return None

        async def get_room(self, name) -> object:
            room = self.rooms.get(name)
            if room is None:
                room = _StubYRoom()
                self.rooms[name] = room
            return room

        async def serve(self, adapter) -> None:  # noqa: ARG002
            return None

    class _StubMap(dict):
        pass

    class _StubYDoc:
        def get_map(self, name: str) -> _StubMap:  # noqa: ARG002
            return _StubMap()

    class _StubYRoom:
        def __init__(self, *, ready=None, ystore=None, log=None) -> None:
            self.ready = ready
            self.ystore = ystore
            self.log = log
            self.ydoc = _StubYDoc()

        async def stop(self) -> None:
            return None

    ypy_websocket_mod = types.ModuleType("ypy_websocket")
    ypy_websocket_mod.__path__ = []  # type: ignore[attr-defined]
    ypy_websocket_mod.ystore = ystore_mod

    websocket_mod = types.ModuleType("ypy_websocket.websocket")
    websocket_mod.Websocket = object

    websocket_server_mod = types.ModuleType("ypy_websocket.websocket_server")
    websocket_server_mod.WebsocketServer = _StubWebsocketServer

    yroom_mod = types.ModuleType("ypy_websocket.yroom")
    yroom_mod.YRoom = _StubYRoom

    yutils_mod = types.ModuleType("ypy_websocket.yutils")
    yutils_mod.create_update_message = lambda update: b"update:" + bytes(update or b"")

    sys.modules["ypy_websocket"] = ypy_websocket_mod
    sys.modules["ypy_websocket.ystore"] = ystore_mod
    sys.modules["ypy_websocket.websocket"] = websocket_mod
    sys.modules["ypy_websocket.websocket_server"] = websocket_server_mod
    sys.modules["ypy_websocket.yroom"] = yroom_mod
    sys.modules["ypy_websocket.yutils"] = yutils_mod

from adaos.services.workspaces import ensure_workspace, set_workspace_current_scenario_overlay, set_workspace_manifest
from adaos.services.yjs import gateway_ws as gateway_module
from adaos.services.yjs.update_origin import mark_backend_room_update, reset_backend_room_update_markers


@pytest.fixture(autouse=True)
def finalize_native_fixture_cycles_on_owner_thread():
    # DiagnosticYRoom fixtures may own YDoc observer cycles. Finalize dead
    # fixture cycles on the test's owner thread before a subsequent test
    # allocates in an executor. Do not suppress native finalizer errors.
    yield
    gc.collect()


@pytest.fixture(autouse=True)
def admitted_transport_fixture(monkeypatch):
    # These tests isolate protocol/queue/runtime behavior. Actual identity,
    # cross-desktop denial and revocation are exercised by desktop_access_ingress.
    from adaos.apps.api import desktop_access
    from adaos.services import desktop_access as policy
    from adaos.domain.personalization_access import SubjectRef
    def authenticate(connection):
        if not hasattr(connection, 'scope'):
            connection.scope = {}
        return policy.DesktopPrincipal(SubjectRef('user', 'owner'))
    monkeypatch.setattr(desktop_access, 'connection_principal', authenticate)
    monkeypatch.setattr(policy.DesktopAccessService, 'require', lambda *args, **kwargs: None)
    monkeypatch.setattr(policy.DesktopAccessService, 'require_attachment', lambda *args, **kwargs: None)
    monkeypatch.setattr(policy, 'desktop_event_allowed', lambda *args, **kwargs: True)


class _FakeYStore:
    def __init__(self) -> None:
        self.stop_calls = 0
        self.apply_updates_calls = 0

    async def stop(self) -> None:
        self.stop_calls += 1

    async def apply_updates(self, ydoc) -> None:  # noqa: ARG002
        self.apply_updates_calls += 1


class _FakeWriteYStore:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.compaction_requests: list[dict[str, object]] = []

    async def write(self, update: bytes) -> None:
        self.writes.append(update)

    async def request_runtime_compaction(self, **kwargs) -> bool:
        self.compaction_requests.append(dict(kwargs))
        return True


class _FakeBus:
    def __init__(self) -> None:
        self.subscriptions: list[tuple[str, object]] = []

    def subscribe(self, prefix: str, handler: object) -> None:
        self.subscriptions.append((prefix, handler))


class _FakeEventWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def send_text(self, payload: str) -> None:
        self.messages.append(json.loads(payload))


def _clear_yws_guard_state() -> None:
    gateway_module._YWS_OPEN_HISTORY.clear()
    gateway_module._YWS_CLIENT_OPEN_HISTORY.clear()
    gateway_module._YWS_ATTEMPT_HISTORY.clear()
    gateway_module._YWS_CLIENT_ATTEMPT_HISTORY.clear()
    gateway_module._YWS_CLIENT_SHORT_SESSION_HISTORY.clear()
    gateway_module._YWS_GUARD_QUARANTINE_UNTIL.clear()
    gateway_module._YWS_GUARD_RECOVERY_IN_FLIGHT_UNTIL.clear()
    gateway_module._YWS_GUARD_INCIDENTS.clear()


def _fake_log() -> SimpleNamespace:
    return SimpleNamespace(
        debug=lambda *args, **kwargs: None,
        warning=lambda *args, **kwargs: None,
        error=lambda *args, **kwargs: None,
    )


def test_extract_inbound_y_sync_payload_distinguishes_valid_and_malformed_frames(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "read_sync_message", lambda payload: b"decoded:" + payload)

    sync_type, payload = gateway_module._extract_inbound_y_sync_payload(b"\x00\x00vector")
    assert sync_type == int(gateway_module.YSyncMessageType.SYNC_STEP1)
    assert payload == b"decoded:vector"

    monkeypatch.setattr(
        gateway_module,
        "read_sync_message",
        lambda _payload: (_ for _ in ()).throw(ValueError("malformed")),
    )
    sync_type, payload = gateway_module._extract_inbound_y_sync_payload(b"\x00\x02broken")
    assert sync_type == int(gateway_module.YSyncMessageType.SYNC_UPDATE)
    assert payload is None

    sync_type, payload = gateway_module._extract_inbound_y_sync_payload(b"\x00")
    assert sync_type == -1
    assert payload is None


def test_native_y_sync_preflight_accepts_valid_update() -> None:
    current_doc = y_py.YDoc()
    update_doc = y_py.YDoc()
    current = y_py.encode_state_as_update(current_doc)
    update = y_py.encode_state_as_update(update_doc)

    accepted, reason = gateway_module._preflight_inbound_y_sync_payload(
        current,
        update,
        sync_type=int(gateway_module.YSyncMessageType.SYNC_UPDATE),
    )

    assert accepted is True
    assert reason == "ok"


def test_native_y_sync_preflight_accepts_valid_state_vector() -> None:
    current_doc = y_py.YDoc()
    client_doc = y_py.YDoc()
    current = y_py.encode_state_as_update(current_doc)
    state_vector = y_py.encode_state_vector(client_doc)

    accepted, reason = gateway_module._preflight_inbound_y_sync_payload(
        current,
        state_vector,
        sync_type=int(gateway_module.YSyncMessageType.SYNC_STEP1),
    )

    assert accepted is True
    assert reason == "ok"


def test_native_y_sync_preflight_fails_closed_on_subprocess_abort(monkeypatch) -> None:
    monkeypatch.setattr(
        gateway_module.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=134, stderr=b"native panic"),
    )

    accepted, reason = gateway_module._preflight_inbound_y_sync_payload(
        b"current",
        b"update",
        sync_type=int(gateway_module.YSyncMessageType.SYNC_STEP1),
    )

    assert accepted is False
    assert "returncode=134" in reason


def test_room_serve_blocks_malformed_state_update_before_native_apply(monkeypatch) -> None:
    processed: list[bytes] = []

    class _Websocket:
        path = "/yws/desktop-dev"

        def __init__(self) -> None:
            self._messages = iter([b"\x00\x01broken"])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._messages)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        async def send(self, _message: bytes) -> None:
            return None

    async def _sync(_ydoc, _websocket, _log) -> None:
        return None

    async def _process(message, _ydoc, _websocket, _log) -> None:
        processed.append(message)

    monkeypatch.setattr(gateway_module, "sync", _sync)
    monkeypatch.setattr(gateway_module, "process_sync_message", _process)
    monkeypatch.setattr(
        gateway_module,
        "read_sync_message",
        lambda _payload: (_ for _ in ()).throw(ValueError("malformed")),
    )
    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_INITIAL_REPLAY", False)

    room = gateway_module.DiagnosticYRoom(log=_fake_log())
    room.clients = []
    asyncio.run(room.serve(_Websocket()))

    assert processed == []
    assert room._diag_native_preflight_block_total == 1
    assert room._diag_native_preflight_last_reason == "malformed_sync_frame"


def test_room_releases_client_when_initial_handshake_is_cancelled(monkeypatch) -> None:
    async def _exercise():
        room = gateway_module.DiagnosticYRoom(log=_fake_log())
        room.clients = []
        client = SimpleNamespace(path="/desktop")
        started = asyncio.Event()

        async def _sync(_ydoc, _client, _log):
            assert client in room.clients
            started.set()
            await asyncio.Future()

        monkeypatch.setattr(gateway_module, "_YROOM_SERVER_AUTHORITATIVE_INITIAL_SYNC", False)
        monkeypatch.setattr(gateway_module, "sync", _sync)
        task = asyncio.create_task(room.serve(client))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert room.clients == []

    asyncio.run(_exercise())


def test_room_serve_processes_state_vector_without_mutating_preflight(monkeypatch) -> None:
    processed: list[bytes] = []
    preflight_types: list[int] = []

    class _Websocket:
        path = "/yws/desktop-dev"

        def __init__(self) -> None:
            self._messages = iter([b"\x00\x00vector"])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._messages)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        async def send(self, _message: bytes) -> None:
            return None

    async def _sync(_ydoc, _websocket, _log) -> None:
        return None

    async def _process(message, _ydoc, _websocket, _log) -> None:
        processed.append(message)

    def _preflight(_current, _payload, *, sync_type):
        preflight_types.append(sync_type)
        return False, "native_panic"

    monkeypatch.setattr(gateway_module, "sync", _sync)
    monkeypatch.setattr(gateway_module, "process_sync_message", _process)
    monkeypatch.setattr(gateway_module, "read_sync_message", lambda _payload: b"vector")
    monkeypatch.setattr(gateway_module, "_YROOM_SERVER_AUTHORITATIVE_FULL_STEP2", False)
    monkeypatch.setattr(gateway_module, "_preflight_inbound_y_sync_payload", _preflight)
    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_INITIAL_REPLAY", False)

    room = gateway_module.DiagnosticYRoom(log=_fake_log())
    room.clients = []
    room.ydoc = y_py.YDoc()
    asyncio.run(room.serve(_Websocket()))

    assert preflight_types == []
    assert processed == [b"\x00vector"]
    assert room._diag_native_preflight_block_total == 0


def test_tracked_client_send_prunes_failed_transport_without_failing_room() -> None:
    class _FailedClient:
        def __init__(self) -> None:
            self.closed = False

        async def send(self, _message: bytes) -> None:
            raise RuntimeError("transport_closed")

        def close(self) -> None:
            self.closed = True

    failed = _FailedClient()
    healthy = object()
    room = gateway_module.DiagnosticYRoom(log=_fake_log())
    room.clients = [failed, healthy]

    asyncio.run(room._tracked_client_send(failed, b"update", 6))

    assert failed.closed is True
    assert room.clients == [healthy]
    assert room._diag_pending_send_tasks == 0


def test_room_serve_keeps_initial_browser_sync_server_authoritative(monkeypatch) -> None:
    processed: list[bytes] = []
    sent: list[bytes] = []

    class _Websocket:
        path = "/yws/desktop-dev"

        def __init__(self) -> None:
            self._messages = iter([b"\x00\x01empty-update"])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._messages)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        async def send(self, message: bytes) -> None:
            sent.append(message)

    async def _sync(_ydoc, _websocket, _log) -> None:
        return None

    async def _process(message, _ydoc, _websocket, _log) -> None:
        processed.append(message)

    monkeypatch.setattr(gateway_module, "sync", _sync)
    monkeypatch.setattr(gateway_module, "process_sync_message", _process)
    monkeypatch.setattr(gateway_module, "read_sync_message", lambda _payload: b"\x00\x00")
    monkeypatch.setattr(
        gateway_module,
        "_preflight_inbound_y_sync_payload",
        lambda *_args, **_kwargs: (True, "ok"),
    )
    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_INITIAL_REPLAY", False)
    monkeypatch.setattr(gateway_module, "_YROOM_SERVER_AUTHORITATIVE_INITIAL_SYNC", True)

    room = gateway_module.DiagnosticYRoom(log=_fake_log())
    room.clients = []
    room.ydoc = y_py.YDoc()
    asyncio.run(room.serve(_Websocket()))

    assert processed == []
    assert room._diag_authoritative_initial_skip_total == 1
    assert room._diag_authoritative_initial_skip_bytes == 2
    assert room._diag_authoritative_initial_last_sync_type == "SYNC_STEP2"
    assert len(sent) == 1
    assert sent[0][:2] == bytes(
        [
            int(gateway_module.YMessageType.SYNC),
            int(gateway_module.YSyncMessageType.SYNC_STEP2),
        ]
    )
    assert room._diag_effective_initial_replay_total == 1
    assert room._diag_effective_initial_replay_last_reason == "authoritative_initial_step2"


def test_room_serve_answers_step1_and_applies_updates_after_authoritative_initial_sync(monkeypatch) -> None:
    processed: list[bytes] = []

    class _Websocket:
        path = "/yws/desktop-dev"

        def __init__(self) -> None:
            self._messages = iter(
                [
                    b"\x00\x00client-vector",
                    b"\x00\x01initial-client-state",
                    b"\x00\x02subsequent-update",
                ]
            )

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._messages)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        async def send(self, _message: bytes) -> None:
            return None

    async def _sync(_ydoc, _websocket, _log) -> None:
        return None

    async def _process(message, _ydoc, _websocket, _log) -> None:
        processed.append(message)

    monkeypatch.setattr(gateway_module, "sync", _sync)
    monkeypatch.setattr(gateway_module, "process_sync_message", _process)
    monkeypatch.setattr(gateway_module, "read_sync_message", lambda payload: payload)
    monkeypatch.setattr(gateway_module, "_YROOM_SERVER_AUTHORITATIVE_FULL_STEP2", False)
    monkeypatch.setattr(
        gateway_module,
        "_preflight_inbound_y_sync_payload",
        lambda *_args, **_kwargs: (True, "ok"),
    )
    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_INITIAL_REPLAY", False)
    monkeypatch.setattr(gateway_module, "_YROOM_SERVER_AUTHORITATIVE_INITIAL_SYNC", True)

    room = gateway_module.DiagnosticYRoom(log=_fake_log())
    room.clients = []
    room.ydoc = y_py.YDoc()
    asyncio.run(room.serve(_Websocket()))

    assert processed == [b"\x00client-vector", b"\x02subsequent-update"]
    assert room._diag_authoritative_initial_skip_total == 1
    assert room._diag_authoritative_initial_last_sync_type == "SYNC_STEP2"


def test_room_serve_uses_protocol_step1_without_redundant_effective_replay(
    monkeypatch,
) -> None:
    processed: list[bytes] = []
    replay_calls: list[str] = []

    class _Websocket:
        path = "/yws/dev1-dev"

        def __init__(self) -> None:
            self._messages = iter(
                [
                    b"\x00\x00client-vector",
                    b"\x00\x01initial-client-state",
                ]
            )

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._messages)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        async def send(self, _message: bytes) -> None:
            return None

    async def _sync(_ydoc, _websocket, _log) -> None:
        return None

    async def _process(message, _ydoc, _websocket, _log) -> None:
        processed.append(message)

    async def _replay(self, websocket) -> bool:
        replay_calls.append(websocket.path)
        return True

    monkeypatch.setattr(gateway_module, "sync", _sync)
    monkeypatch.setattr(gateway_module, "process_sync_message", _process)
    monkeypatch.setattr(gateway_module, "read_sync_message", lambda payload: payload)
    monkeypatch.setattr(gateway_module, "_YROOM_SERVER_AUTHORITATIVE_FULL_STEP2", False)
    monkeypatch.setattr(
        gateway_module,
        "_preflight_inbound_y_sync_payload",
        lambda *_args, **_kwargs: (True, "ok"),
    )
    monkeypatch.setattr(gateway_module, "_YROOM_SERVER_AUTHORITATIVE_INITIAL_SYNC", True)
    monkeypatch.setattr(
        gateway_module.DiagnosticYRoom,
        "_send_initial_effective_state_replay",
        _replay,
    )

    room = gateway_module.DiagnosticYRoom(log=_fake_log())
    room.clients = []
    room.ydoc = y_py.YDoc()
    asyncio.run(room.serve(_Websocket()))

    assert processed == [b"\x00client-vector"]
    assert replay_calls == []
    assert room._diag_effective_initial_replay_dedupe_total == 1
    assert room._diag_authoritative_initial_skip_total == 1


def test_room_serve_answers_step1_with_full_authoritative_state(monkeypatch) -> None:
    processed: list[bytes] = []
    sent: list[bytes] = []
    native_sync_calls: list[str] = []

    class _Websocket:
        path = "/yws/desktop"

        def __init__(self) -> None:
            self._messages = iter([b"\x00\x00stale-vector"])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._messages)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        async def send(self, message: bytes) -> None:
            sent.append(message)

    async def _sync(_ydoc, _websocket, _log) -> None:
        native_sync_calls.append(_websocket.path)

    async def _process(message, _ydoc, _websocket, _log) -> None:
        processed.append(message)

    monkeypatch.setattr(gateway_module, "sync", _sync)
    monkeypatch.setattr(gateway_module, "process_sync_message", _process)
    monkeypatch.setattr(gateway_module, "read_sync_message", lambda payload: payload)
    monkeypatch.setattr(gateway_module, "_YROOM_SERVER_AUTHORITATIVE_FULL_STEP2", True)

    room = gateway_module.DiagnosticYRoom(log=_fake_log())
    room.clients = []
    room.ydoc = y_py.YDoc()
    asyncio.run(room.serve(_Websocket()))

    assert processed == []
    assert native_sync_calls == []
    assert len(sent) == 1
    assert sent[0][:2] == bytes(
        [
            int(gateway_module.YMessageType.SYNC),
            int(gateway_module.YSyncMessageType.SYNC_STEP2),
        ]
    )


def test_room_serve_accepts_first_update_after_one_way_authoritative_handshake(monkeypatch) -> None:
    processed: list[bytes] = []
    sent: list[bytes] = []

    class _Websocket:
        path = "/yws/desktop"

        def __init__(self) -> None:
            self._messages = iter(
                [
                    b"\x00\x00client-vector",
                    b"\x00\x02user-update",
                ]
            )

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._messages)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        async def send(self, message: bytes) -> None:
            sent.append(message)

    async def _sync(_ydoc, _websocket, _log) -> None:
        raise AssertionError("native server STEP1 must be suppressed")

    async def _process(message, _ydoc, _websocket, _log) -> None:
        processed.append(message)

    monkeypatch.setattr(gateway_module, "sync", _sync)
    monkeypatch.setattr(gateway_module, "process_sync_message", _process)
    monkeypatch.setattr(gateway_module, "read_sync_message", lambda payload: payload)
    monkeypatch.setattr(gateway_module, "_YROOM_SERVER_AUTHORITATIVE_INITIAL_SYNC", True)
    monkeypatch.setattr(gateway_module, "_YROOM_SERVER_AUTHORITATIVE_FULL_STEP2", True)

    room = gateway_module.DiagnosticYRoom(log=_fake_log())
    room.clients = []
    room.ydoc = y_py.YDoc()
    asyncio.run(room.serve(_Websocket()))

    assert len(sent) == 1
    assert processed == [b"\x02user-update"]
    assert room._diag_authoritative_initial_skip_total == 0


def test_repair_room_effective_branches_runs_directly_on_owner_thread(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    async def _repair(webspace_id, _ystore, _room, *, reason):
        calls.append((webspace_id, reason))
        return b"repair"

    monkeypatch.setattr(gateway_module, "_repair_room_effective_branches", _repair)
    monkeypatch.setattr(gateway_module.threading, "get_ident", lambda: 100)
    room = SimpleNamespace(_thread_id=100, _loop=None)

    update, mode = asyncio.run(
        gateway_module._repair_room_effective_branches_on_owner_loop(
            "desktop-dev",
            None,
            room,
            reason="unit",
        )
    )

    assert update == b"repair"
    assert mode == "direct_owner_context"
    assert calls == [("desktop-dev", "unit")]


def test_repair_room_effective_branches_skips_wrong_thread_without_owner_loop(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    async def _repair(webspace_id, _ystore, _room, *, reason):
        calls.append((webspace_id, reason))
        return b"repair"

    monkeypatch.setattr(gateway_module, "_repair_room_effective_branches", _repair)
    monkeypatch.setattr(gateway_module.threading, "get_ident", lambda: 200)
    room = SimpleNamespace(_thread_id=100, _loop=None)

    update, mode = asyncio.run(
        gateway_module._repair_room_effective_branches_on_owner_loop(
            "desktop-dev",
            None,
            room,
            reason="unit",
        )
    )

    assert update == b""
    assert mode == "skipped_no_owner_loop"
    assert calls == []


def test_authoritative_selector_drift_is_repaired_before_update_broadcast(monkeypatch) -> None:
    room = gateway_module.DiagnosticYRoom(log=_fake_log())
    room._webspace_id = "selector-guard"
    room.ydoc = y_py.YDoc()
    with room.ydoc.begin_transaction() as txn:
        room.ydoc.get_map("ui").set(txn, "current_scenario", "builder")
    gateway_module._AUTHORITATIVE_SCENARIO_LEASES.clear()
    gateway_module.note_authoritative_current_scenario(
        "selector-guard",
        "test04_recipes",
        reason="unit_switch",
    )
    calls: list[tuple[int, str]] = []

    async def _repair(*, update_bytes: int, reason: str) -> bytes:
        calls.append((update_bytes, reason))
        return b"selector-repair"

    monkeypatch.setattr(room, "_repair_effective_branches_after_client_update", _repair)

    repair = asyncio.run(room._repair_authoritative_selector_after_update(update_bytes=123))

    assert repair == b"selector-repair"
    assert calls == [(123, "authoritative_selector_drift")]

    with room.ydoc.begin_transaction() as txn:
        room.ydoc.get_map("ui").set(txn, "current_scenario", "test04_recipes")
    assert asyncio.run(room._repair_authoritative_selector_after_update(update_bytes=10)) is None
    gateway_module._AUTHORITATIVE_SCENARIO_LEASES.clear()


def test_pending_effective_repair_replay_flushes_to_yws_adapter(monkeypatch) -> None:
    room = gateway_module.DiagnosticYRoom(log=_fake_log())
    room._webspace_id = "desktop"
    sent: list[bytes] = []

    class _Adapter:
        async def send(self, message: bytes) -> None:
            sent.append(message)

    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_REPAIR_REPLAY_FLUSH_SEC", 0.01)
    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_REPAIR_REPLAY_INTERVAL_SEC", 0.005)

    room._queue_effective_repair_replay(b"repair-update", reason="initial_client_update_reconcile")

    asyncio.run(
        gateway_module._flush_pending_effective_repair_replays(
            room,
            _Adapter(),
            webspace_id="desktop",
            attempt_id="yws-test",
            client_attempt_id="cyws-test",
        )
    )

    entries = room._effective_repair_replay_entries()
    assert len(sent) == 1
    assert b"repair-update" in sent[0]
    assert entries[0]["sent_total"] == 1


def test_gateway_coerces_legacy_default_webspace_to_runtime_default() -> None:
    assert gateway_module._coerce_gateway_webspace_id("") == "desktop"
    assert gateway_module._coerce_gateway_webspace_id("default") == "desktop"
    assert gateway_module._coerce_gateway_webspace_id("lab") == "lab"


def test_gateway_initial_effective_repair_is_opt_in_by_default() -> None:
    assert gateway_module._YROOM_EFFECTIVE_GUARD_REPAIR_INITIAL_UPDATES == 0


def test_gateway_default_required_branches_do_not_require_scenarios_branch() -> None:
    assert "data.scenarios" not in gateway_module._YROOM_EFFECTIVE_DEFAULT_REQUIRED_BRANCHES


def test_gateway_default_required_branches_match_effective_materialization_contract() -> None:
    required = set(gateway_module._YROOM_EFFECTIVE_DEFAULT_REQUIRED_BRANCHES)
    assert {
        "ui.application",
        "data.catalog",
        "data.installed",
        "data.desktop",
        "data.webio",
        "data.routing",
        "registry.merged",
    }.issubset(required)
    assert "data.webspaces" not in required
    assert "data.builder" not in required
    assert "data.dialog" not in required


def test_room_bootstrap_rebuild_status_finalizer_is_lightweight() -> None:
    class _Doc:
        def get_map(self, name: str) -> dict[str, object]:
            if name == "ui":
                return {
                    "application": {
                        "desktop": {"pageSchema": {"widgets": []}},
                        "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                    }
                }
            if name == "data":
                return {
                    "catalog": {"apps": [], "widgets": []},
                    "installed": {"apps": [], "widgets": []},
                    "desktop": {},
                    "webio": {},
                    "routing": {},
                    "webspaces": {},
                    "pending_actions": {},
                    "nodes": {},
                    "builder": {},
                    "dialog": {},
                    "scenarios": {},
                }
            if name == "registry":
                return {"merged": {}}
            return {}

    seed_result: dict[str, object] = {}
    asyncio.run(
        gateway_module._finalize_room_bootstrap_rebuild_status(
            "desktop",
            seed_result=seed_result,
            room=SimpleNamespace(ydoc=_Doc()),
        )
    )

    assert seed_result["room_bootstrap_rebuild_status"] == "ready"
    assert seed_result["room_bootstrap_rebuild_error"] is None


def test_gateway_effective_guard_requires_installed_arrays(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_GUARD_SNAPSHOT_DETAILS", True)

    class _Doc:
        def __init__(self, state: dict[str, dict[str, object]]) -> None:
            self._state = state

        def get_map(self, name: str) -> dict[str, object]:
            return self._state.setdefault(name, {})

    ready_doc = _Doc(
        {
            "ui": {
                "application": {
                    "desktop": {"pageSchema": {"widgets": []}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                }
            },
            "data": {
                "catalog": {"apps": [], "widgets": []},
                "installed": {"apps": [], "widgets": []},
                "desktop": {},
                "webio": {},
                "routing": {},
            },
            "registry": {"merged": {}},
        }
    )
    partial_installed_doc = _Doc(
        {
            "ui": {
                "application": {
                    "desktop": {"pageSchema": {"widgets": []}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                }
            },
            "data": {
                "catalog": {"apps": [], "widgets": []},
                "installed": {},
                "desktop": {},
                "webio": {},
                "routing": {},
            },
            "registry": {"merged": {}},
        }
    )

    assert gateway_module._room_effective_branches_ready(ready_doc) is True
    assert gateway_module._room_effective_top_level_ready(ready_doc) is True
    assert gateway_module._room_effective_branches_ready(partial_installed_doc) is False
    assert gateway_module._room_effective_top_level_ready(partial_installed_doc) is False
    snapshot = gateway_module._room_effective_branch_snapshot(partial_installed_doc)
    assert snapshot["ready"] is False
    assert snapshot["has_installed_apps"] is False
    assert snapshot["has_installed_widgets"] is False


def test_gateway_effective_guard_accepts_y_map_effective_branches(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_GUARD_SNAPSHOT_DETAILS", True)

    doc = y_py.YDoc()
    with doc.begin_transaction() as txn:
        ui = doc.get_map("ui")
        data = doc.get_map("data")
        registry = doc.get_map("registry")
        runtime = doc.get_map("runtime")

        application = y_py.YMap({})
        desktop = y_py.YMap({})
        page_schema = y_py.YMap({})
        page_schema.set(txn, "widgets", [])
        desktop.set(txn, "pageSchema", page_schema)
        modals = y_py.YMap({})
        modals.set(txn, "apps_catalog", {})
        modals.set(txn, "widgets_catalog", {})
        application.set(txn, "desktop", desktop)
        application.set(txn, "modals", modals)
        ui.set(txn, "application", application)
        ui.set(txn, "current_scenario", "todo")

        catalog = y_py.YMap({})
        catalog.set(txn, "apps", [])
        catalog.set(txn, "widgets", [])
        data.set(txn, "catalog", catalog)
        installed = y_py.YMap({})
        installed.set(txn, "apps", [])
        installed.set(txn, "widgets", [])
        data.set(txn, "installed", installed)
        data.set(txn, "desktop", y_py.YMap({}))
        data.set(txn, "webio", y_py.YMap({}))
        data.set(txn, "routing", y_py.YMap({}))
        registry.set(txn, "merged", y_py.YMap({}))

        materialization = y_py.YMap({})
        materialization.set(txn, "scenario_id", "todo")
        materialization.set(
            txn,
            "required_branches",
            ["ui.application", "data.catalog", "data.installed", "data.desktop", "data.webio", "data.routing"],
        )
        environment = y_py.YMap({})
        environment.set(txn, "materialization", materialization)
        runtime.set(txn, "environment", environment)

    assert gateway_module._room_effective_branches_ready(doc) is True
    assert gateway_module._room_effective_top_level_ready(doc) is True
    snapshot = gateway_module._room_effective_branch_snapshot(doc)
    assert snapshot["ready"] is True
    assert snapshot["has_application"] is True
    assert snapshot["has_application_page_schema"] is True
    assert snapshot["has_catalog_apps"] is True
    assert snapshot["has_installed_widgets"] is True
    assert snapshot["current_scenario"] == "todo"
    assert snapshot["materialized_scenario"] == "todo"


def test_gateway_effective_guard_hot_path_uses_point_reads(monkeypatch) -> None:
    class _NoEnumerationMap(dict[str, object]):
        def keys(self):  # type: ignore[override]
            raise AssertionError("hot-path readiness must not enumerate Yjs maps")

    class _Doc:
        def __init__(self) -> None:
            self._state = {
                "ui": _NoEnumerationMap(
                    {
                        "application": _NoEnumerationMap(
                            {
                                "desktop": _NoEnumerationMap(
                                    {"pageSchema": _NoEnumerationMap({"widgets": []})}
                                ),
                                "modals": _NoEnumerationMap(
                                    {"apps_catalog": {}, "widgets_catalog": {}}
                                ),
                            }
                        )
                    }
                ),
                "data": _NoEnumerationMap(
                    {
                        "catalog": {"apps": [], "widgets": []},
                        "installed": {"apps": [], "widgets": []},
                        "desktop": {},
                        "webio": {},
                        "routing": {},
                    }
                ),
                "registry": _NoEnumerationMap({"merged": {}}),
                "runtime": {
                    "environment": {
                        "materialization": {
                            "required_branches": [
                                "ui.application",
                                "data.catalog",
                                "data.installed",
                                "data.desktop",
                                "data.webio",
                                "data.routing",
                            ]
                        }
                    }
                },
            }

        def get_map(self, name: str) -> dict[str, object]:
            return self._state.setdefault(name, {})

    doc = _Doc()
    monkeypatch.setattr(
        gateway_module,
        "_room_branch_keys",
        lambda value: (_ for _ in ()).throw(
            AssertionError("hot-path readiness must not enumerate branches")
        ),
    )

    assert gateway_module._room_effective_application_ready(
        doc.get_map("ui").get("application")
    ) is True
    assert gateway_module._room_effective_top_level_ready(doc) is True


def test_gateway_effective_guard_rejects_materialization_scenario_mismatch(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_GUARD_SNAPSHOT_DETAILS", True)

    class _Doc:
        def __init__(self, state: dict[str, dict[str, object]]) -> None:
            self._state = state

        def get_map(self, name: str) -> dict[str, object]:
            return self._state.setdefault(name, {})

    doc = _Doc(
        {
            "ui": {
                "current_scenario": "web_desktop",
                "application": {
                    "desktop": {"pageSchema": {"widgets": []}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                },
            },
            "data": {
                "catalog": {"apps": [], "widgets": []},
                "installed": {"apps": [], "widgets": []},
                "desktop": {},
                "webio": {},
                "routing": {},
            },
            "registry": {"merged": {}},
            "runtime": {
                "environment": {
                    "materialization": {
                        "scenario_id": "prompt_engineer_scenario",
                        "required_branches": [
                            "ui.application",
                            "data.catalog",
                            "data.installed",
                            "data.desktop",
                        ],
                    }
                }
            },
        }
    )

    assert gateway_module._room_effective_branches_ready(doc) is False
    assert gateway_module._room_effective_top_level_ready(doc) is False
    snapshot = gateway_module._room_effective_branch_snapshot(doc)
    assert snapshot["ready"] is False
    assert snapshot["current_scenario"] == "web_desktop"
    assert snapshot["materialized_scenario"] == "prompt_engineer_scenario"
    assert snapshot["materialization_mismatch"] is True

    doc.get_map("runtime")["environment"]["materialization"]["scenario_id"] = "web_desktop"
    assert gateway_module._room_effective_branches_ready(doc) is True
    assert gateway_module._room_effective_top_level_ready(doc) is True


def test_gateway_effective_guard_rejects_missing_materialization_marker(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_GUARD_SNAPSHOT_DETAILS", True)

    class _Doc:
        def __init__(self, state: dict[str, dict[str, object]]) -> None:
            self._state = state

        def get_map(self, name: str) -> dict[str, object]:
            return self._state.setdefault(name, {})

    doc = _Doc(
        {
            "ui": {
                "current_scenario": "prompt_engineer_scenario",
                "application": {
                    "desktop": {"pageSchema": {"id": "todo_list_5b9319fa", "widgets": []}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                },
            },
            "data": {
                "catalog": {"apps": [], "widgets": []},
                "installed": {"apps": [], "widgets": []},
                "desktop": {},
                "webio": {},
                "routing": {},
            },
            "registry": {"merged": {}},
            "runtime": {"environment": {}},
        }
    )

    assert gateway_module._room_effective_branches_ready(doc) is False
    assert gateway_module._room_effective_top_level_ready(doc) is False
    snapshot = gateway_module._room_effective_branch_snapshot(doc)
    assert snapshot["ready"] is False
    assert snapshot["current_scenario"] == "prompt_engineer_scenario"
    assert snapshot["materialized_scenario"] is None
    assert snapshot["materialization_mismatch"] is True


def test_gateway_effective_guard_uses_declarative_runtime_required_branches(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_YROOM_EFFECTIVE_GUARD_SNAPSHOT_DETAILS", True)

    class _Doc:
        def __init__(self, state: dict[str, dict[str, object]]) -> None:
            self._state = state

        def get_map(self, name: str) -> dict[str, object]:
            return self._state.setdefault(name, {})

    partial_doc = _Doc(
        {
            "ui": {
                "application": {
                    "desktop": {"pageSchema": {"widgets": []}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                }
            },
            "data": {
                "catalog": {"apps": [], "widgets": []},
                "installed": {"apps": [], "widgets": []},
                "desktop": {},
            },
            "registry": {"merged": {}},
            "runtime": {
                "environment": {
                    "materialization": {
                        "required_branches": [
                            "ui.application",
                            "data.catalog",
                            "data.installed",
                            "data.desktop",
                            "data.pending_actions",
                            "data.webio",
                        ]
                    }
                }
            },
        }
    )
    ready_doc = _Doc(
        {
            "ui": {
                "application": {
                    "desktop": {"pageSchema": {"widgets": []}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                }
            },
            "data": {
                "catalog": {"apps": [], "widgets": []},
                "installed": {"apps": [], "widgets": []},
                "desktop": {},
                "pending_actions": {},
                "webio": {},
            },
            "registry": {"merged": {}},
            "runtime": {
                "environment": {
                    "materialization": {
                        "required_branches": [
                            "ui.application",
                            "data.catalog",
                            "data.installed",
                            "data.desktop",
                            "data.pending_actions",
                            "data.webio",
                        ]
                    }
                }
            },
        }
    )

    assert gateway_module._room_effective_top_level_ready(partial_doc) is False
    snapshot = gateway_module._room_effective_branch_snapshot(partial_doc)
    assert snapshot["ready"] is False
    assert snapshot["missing_required_branches"] == ["data.pending_actions", "data.webio"]
    assert gateway_module._room_effective_top_level_ready(ready_doc) is True


def test_room_bootstrap_updates_are_not_observed_before_room_is_ready() -> None:
    room = gateway_module.DiagnosticYRoom(ready=False)
    with room.ydoc.begin_transaction() as txn:
        room.ydoc.get_map("ui").set(txn, "current_scenario", "web_desktop")

    assert room._update_send_stream.statistics().current_buffer_used == 0

    room.ready = True
    with room.ydoc.begin_transaction() as txn:
        room.ydoc.get_map("ui").set(txn, "current_scenario", "builder")

    assert room._update_send_stream.statistics().current_buffer_used > 0


def test_browser_auth_response_marks_denial_as_terminal_login() -> None:
    payload = gateway_module._browser_auth_response_payload(
        dev_id="dev_tv",
        webspace_id="default",
        allowed=False,
        reason="revoked",
    )

    assert payload["allowed"] is False
    assert payload["reason"] == "revoked"
    assert payload["connection_state"] == "revoked"
    assert payload["next"] == "login"
    assert payload["terminal"] is True
    assert payload["webspace_id"] == "desktop"


def test_browser_session_authorize_reports_revoked_device(monkeypatch) -> None:
    touched: list[dict[str, object]] = []
    owner_thread = threading.get_ident()
    access_threads: list[int] = []

    from adaos.services import access_links

    def authorize_link(kind, entry_id):  # noqa: ANN001, ANN202, ARG001
        access_threads.append(threading.get_ident())
        return False, "revoked"

    def touch_browser_session(device_id, **kwargs):  # noqa: ANN001, ANN202
        access_threads.append(threading.get_ident())
        touched.append({"device_id": device_id, **kwargs})
        return {}

    monkeypatch.setattr(
        access_links,
        "authorize_link",
        authorize_link,
    )
    monkeypatch.setattr(
        access_links,
        "touch_browser_session",
        touch_browser_session,
    )

    payload = asyncio.run(
        gateway_module.browser_session_authorize(
            dev="dev_tv",
            ws="default",
            browser_family="Chrome",
            os_name="Android",
            form_factor="TV",
            user_agent="ua",
            media_route_status_level="warning",
            media_route_status_reason="device_changed",
            media_route_recent_device_change="true",
        )
    )

    assert payload["allowed"] is False
    assert payload["reason"] == "revoked"
    assert payload["next"] == "login"
    assert access_threads
    assert all(thread_id != owner_thread for thread_id in access_threads)
    assert touched == [
        {
            "device_id": "dev_tv",
            "webspace_id": "desktop",
            "connection_state": "revoked",
            "online": False,
            "browser_family": "Chrome",
            "os_name": "Android",
            "form_factor": "TV",
            "user_agent": "ua",
            "media_route_status_level": "warning",
            "media_route_status_reason": "device_changed",
            "media_route_recent_device_change": "true",
        }
    ]


def test_browser_session_authorize_rejects_client_below_min_version(monkeypatch) -> None:
    touched: list[dict[str, object]] = []

    from adaos.services import access_links

    monkeypatch.setenv("ADAOS_BROWSER_MIN_CLIENT_BUILD_VERSION", "0.0.62")
    monkeypatch.setattr(
        access_links,
        "authorize_link",
        lambda kind, entry_id: (_ for _ in ()).throw(AssertionError("policy lookup should not run")),
    )
    monkeypatch.setattr(
        access_links,
        "touch_browser_session",
        lambda device_id, **kwargs: touched.append({"device_id": device_id, **kwargs}) or {},
    )

    payload = asyncio.run(
        gateway_module.browser_session_authorize(
            dev="dev_old",
            ws="desktop",
            client_build_id="old-build",
            client_build_version="0.0.61+old-build",
        )
    )

    assert payload["allowed"] is False
    assert payload["reason"] == "client_version_unsupported"
    assert touched == [
        {
            "device_id": "dev_old",
            "webspace_id": "desktop",
            "connection_state": "client_version_unsupported",
            "online": False,
            "client_build_id": "old-build",
            "client_build_version": "0.0.61+old-build",
        }
    ]


def test_yws_denied_browser_accepts_before_policy_close(monkeypatch) -> None:
    touched: list[dict[str, object]] = []

    class FakeWebSocket:
        query_params = {
            "dev": "dev_tv",
            "browser_family": "Chrome",
            "os_name": "Android",
            "form_factor": "TV",
        }

        def __init__(self) -> None:
            self.accepted = False
            self.closed: dict[str, object] | None = None

        async def accept(self) -> None:
            self.accepted = True

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed = {"code": code, "reason": reason}

    from adaos.services import access_links

    monkeypatch.setattr(
        access_links,
        "authorize_link",
        lambda kind, entry_id: (False, "revoked"),
    )
    monkeypatch.setattr(
        access_links,
        "touch_browser_session",
        lambda device_id, **kwargs: touched.append({"device_id": device_id, **kwargs}) or {},
    )

    websocket = FakeWebSocket()
    asyncio.run(gateway_module._yws_impl(websocket, room="default"))

    assert websocket.accepted is True
    assert websocket.closed == {"code": 1008, "reason": "device_revoked"}
    assert touched == [
        {
            "device_id": "dev_tv",
            "webspace_id": "desktop",
            "connection_state": "revoked",
            "online": False,
            "browser_family": "Chrome",
            "os_name": "Android",
            "form_factor": "TV",
        }
    ]


def test_yws_denies_env_revoked_browser_before_guard(monkeypatch) -> None:
    touched: list[dict[str, object]] = []

    class FakeWebSocket:
        query_params = {
            "dev": "dev_storm",
            "browser_session_id": "bs-1",
            "client_build_version": "0.0.62+current",
        }

        def __init__(self) -> None:
            self.accepted = False
            self.closed: dict[str, object] | None = None

        async def accept(self) -> None:
            self.accepted = True

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed = {"code": code, "reason": reason}

    from adaos.services import access_links

    monkeypatch.setenv("ADAOS_BROWSER_REVOKED_DEVICE_IDS", "dev_storm")
    monkeypatch.setattr(
        access_links,
        "authorize_link",
        lambda kind, entry_id: (_ for _ in ()).throw(AssertionError("policy lookup should not run")),
    )
    monkeypatch.setattr(
        access_links,
        "touch_browser_session",
        lambda device_id, **kwargs: touched.append({"device_id": device_id, **kwargs}) or {},
    )
    monkeypatch.setattr(
        gateway_module,
        "_record_yws_guard_attempt",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("guard should not run")),
    )

    websocket = FakeWebSocket()
    asyncio.run(gateway_module._yws_impl(websocket, room="desktop"))

    assert websocket.accepted is True
    assert websocket.closed == {"code": 1008, "reason": "device_revoked"}
    assert touched == [
        {
            "device_id": "dev_storm",
            "webspace_id": "desktop",
            "connection_state": "revoked",
            "online": False,
            "client_build_version": "0.0.62+current",
        }
    ]


def test_yws_rejects_old_client_with_reload_compatible_reason(monkeypatch) -> None:
    touched: list[dict[str, object]] = []

    class FakeWebSocket:
        query_params = {
            "dev": "dev_old_client",
            "browser_session_id": "bs-old",
            "client_build_id": "old-build",
            "client_build_version": "0.0.61+old-build",
        }

        def __init__(self) -> None:
            self.accepted = False
            self.closed: dict[str, object] | None = None

        async def accept(self) -> None:
            self.accepted = True

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed = {"code": code, "reason": reason}

    from adaos.services import access_links

    monkeypatch.setenv("ADAOS_BROWSER_MIN_CLIENT_BUILD_VERSION", "0.0.62")
    monkeypatch.setattr(
        access_links,
        "authorize_link",
        lambda kind, entry_id: (_ for _ in ()).throw(AssertionError("policy lookup should not run")),
    )
    monkeypatch.setattr(
        access_links,
        "touch_browser_session",
        lambda device_id, **kwargs: touched.append({"device_id": device_id, **kwargs}) or {},
    )
    monkeypatch.setattr(
        gateway_module,
        "_record_yws_guard_attempt",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("guard should not run")),
    )

    websocket = FakeWebSocket()
    asyncio.run(gateway_module._yws_impl(websocket, room="desktop"))

    assert websocket.accepted is True
    assert websocket.closed == {
        "code": 1013,
        "reason": "inbound_yws_update_payload_blocked:client_version_unsupported",
    }
    assert touched == [
        {
            "device_id": "dev_old_client",
            "webspace_id": "desktop",
            "connection_state": "client_version_unsupported",
            "online": False,
            "client_build_id": "old-build",
            "client_build_version": "0.0.61+old-build",
        }
    ]


def test_yws_direct_disabled_rejects_before_room_acquire(monkeypatch) -> None:
    _clear_yws_guard_state()
    touched: list[dict[str, object]] = []

    class FakeWebSocket:
        query_params = {
            "dev": "dev_browser",
            "browser_session_id": "bs-1",
            "client_build_version": "0.0.99+current",
        }

        def __init__(self) -> None:
            self.accepted = False
            self.closed: dict[str, object] | None = None

        async def accept(self) -> None:
            self.accepted = True

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed = {"code": code, "reason": reason}

    from adaos.services import access_links

    monkeypatch.setattr(access_links, "authorize_link", lambda kind, entry_id: (True, "ok"))
    monkeypatch.setattr(
        access_links,
        "touch_browser_session",
        lambda device_id, **kwargs: touched.append({"device_id": device_id, **kwargs}) or {},
    )
    monkeypatch.setattr(gateway_module, "_yws_direct_transport_enabled", lambda: False)
    monkeypatch.setattr(gateway_module, "_yws_disabled_reject_hold_sec", lambda: 0.0)
    monkeypatch.setattr(
        gateway_module,
        "_record_yws_guard_attempt",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("guard should not run")),
    )

    async def _room_must_not_start(*args, **kwargs):
        raise AssertionError("disabled direct yws should avoid YRoom startup")

    monkeypatch.setattr(gateway_module, "_acquire_yws_room", _room_must_not_start)

    websocket = FakeWebSocket()
    asyncio.run(gateway_module._yws_impl(websocket, room="desktop"))

    assert websocket.accepted is True
    assert websocket.closed == {"code": 1013, "reason": "yws_guard_direct_yws_disabled"}
    assert touched == [
        {
            "device_id": "dev_browser",
            "webspace_id": "desktop",
            "connection_state": "yws_disabled",
            "online": True,
            "client_build_version": "0.0.99+current",
        }
    ]


def test_diagnostic_room_skips_duplicate_backend_persisted_update(monkeypatch) -> None:
    reset_backend_room_update_markers()
    monkeypatch.setattr(gateway_module, "_room_effective_branches_ready", lambda _ydoc: True)
    ystore = _FakeWriteYStore()
    room = gateway_module.DiagnosticYRoom(ystore=ystore, log=_fake_log())
    room._webspace_id = "desktop"

    mark_backend_room_update("desktop", b"backend-update", source="async_get_ydoc", owner="skill:infrastate_skill")

    asyncio.run(room._tracked_ystore_write(b"backend-update"))
    asyncio.run(room._tracked_ystore_write(b"backend-update"))

    assert ystore.writes == [b"backend-update"]
    assert room._diag_backend_persist_skip_total == 1
    assert room._diag_backend_persist_skip_bytes == len(b"backend-update")


def test_diagnostic_room_persists_unmarked_browser_update(monkeypatch) -> None:
    reset_backend_room_update_markers()
    monkeypatch.setattr(gateway_module, "_room_effective_branches_ready", lambda _ydoc: True)
    ystore = _FakeWriteYStore()
    room = gateway_module.DiagnosticYRoom(ystore=ystore, log=_fake_log())
    room._webspace_id = "desktop"

    asyncio.run(room._tracked_ystore_write(b"browser-update"))

    assert ystore.writes == [b"browser-update"]
    assert ystore.compaction_requests == []


def test_diagnostic_room_requests_compaction_after_large_gateway_persist(monkeypatch) -> None:
    reset_backend_room_update_markers()
    monkeypatch.setattr(gateway_module, "_room_effective_branches_ready", lambda _ydoc: True)
    ystore = _FakeWriteYStore()
    room = gateway_module.DiagnosticYRoom(ystore=ystore, log=_fake_log())
    room._webspace_id = "desktop"

    monkeypatch.setattr(gateway_module, "_GATEWAY_LIVE_PERSIST_AUTOCOMPACT_BYTES", 4)
    monkeypatch.setattr(gateway_module, "_GATEWAY_LIVE_PERSIST_AUTOCOMPACT_DELAY_SEC", 0.0)
    monkeypatch.setattr(gateway_module, "_GATEWAY_LIVE_PERSIST_AUTOCOMPACT_QUIET_SEC", 0.0)
    monkeypatch.setattr(gateway_module, "_GATEWAY_LIVE_PERSIST_AUTOCOMPACT_COOLDOWN_SEC", 0.0)

    async def _exercise() -> None:
        await room._tracked_ystore_write(b"large-gateway-update")
        await asyncio.sleep(0)

    asyncio.run(_exercise())

    assert ystore.writes == [b"large-gateway-update"]
    assert ystore.compaction_requests == [
        {
            "reason": "gateway_live_room_persist",
            "min_quiet_sec": 0.0,
        }
    ]


def test_diagnostic_room_throttles_large_gateway_persist_compaction(monkeypatch) -> None:
    reset_backend_room_update_markers()
    monkeypatch.setattr(gateway_module, "_room_effective_branches_ready", lambda _ydoc: True)
    ystore = _FakeWriteYStore()
    room = gateway_module.DiagnosticYRoom(ystore=ystore, log=_fake_log())
    room._webspace_id = "desktop-throttle"

    monkeypatch.setattr(gateway_module, "_GATEWAY_LIVE_PERSIST_AUTOCOMPACT_BYTES", 4)
    monkeypatch.setattr(gateway_module, "_GATEWAY_LIVE_PERSIST_AUTOCOMPACT_DELAY_SEC", 0.0)
    monkeypatch.setattr(gateway_module, "_GATEWAY_LIVE_PERSIST_AUTOCOMPACT_QUIET_SEC", 0.0)
    monkeypatch.setattr(gateway_module, "_GATEWAY_LIVE_PERSIST_AUTOCOMPACT_COOLDOWN_SEC", 60.0)
    with gateway_module._GATEWAY_LIVE_PERSIST_COMPACTION_LOCK:
        gateway_module._GATEWAY_LIVE_PERSIST_COMPACTION_NEXT_AT.clear()

    async def _exercise() -> None:
        await room._tracked_ystore_write(b"first-large-gateway-update")
        await room._tracked_ystore_write(b"second-large-gateway-update")
        await asyncio.sleep(0)

    asyncio.run(_exercise())

    assert ystore.writes == [b"first-large-gateway-update", b"second-large-gateway-update"]
    assert ystore.compaction_requests == [
        {
            "reason": "gateway_live_room_persist",
            "min_quiet_sec": 0.0,
        }
    ]


def test_request_webio_stream_snapshots_extracts_node_qualified_receiver() -> None:
    clear_snapshot_demand_for_tests()
    published: list[object] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    gateway_module.get_agent_ctx = lambda: SimpleNamespace(bus=_Bus())

    gateway_module._request_webio_stream_snapshots(
        {"webio.stream.default.nodes.member-01.telemetry.feed"},
        transport="ws",
    )

    assert len(published) == 1
    event = published[0]
    assert getattr(event, "payload", {}).get("webspace_id") == "desktop"
    assert getattr(event, "payload", {}).get("receiver") == "telemetry.feed"
    assert getattr(event, "payload", {}).get("node_id") == "member-01"
    assert getattr(event, "payload", {}).get("target_node_id") == "member-01"
    assert getattr(event, "payload", {}).get("_meta", {}).get("target_node_id") == "member-01"


def test_request_webio_stream_snapshots_extracts_global_node_receiver() -> None:
    clear_snapshot_demand_for_tests()
    published: list[object] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    gateway_module.get_agent_ctx = lambda: SimpleNamespace(bus=_Bus())

    gateway_module._request_webio_stream_snapshots(
        {"webio.stream.nodes.member-01.telemetry.feed"},
        transport="ws",
    )

    assert len(published) == 1
    event = published[0]
    assert getattr(event, "payload", {}).get("webspace_id") == "desktop"
    assert getattr(event, "payload", {}).get("receiver") == "telemetry.feed"
    assert getattr(event, "payload", {}).get("node_id") == "member-01"
    assert getattr(event, "payload", {}).get("target_node_id") == "member-01"
    assert getattr(event, "payload", {}).get("_meta", {}).get("target_node_id") == "member-01"


def test_normalize_ws_event_topics_replaces_node_slideshow_stream_with_hub_alias() -> None:
    topics = gateway_module._normalize_ws_event_topics(
        [
            "webio.stream.desktop.nodes.member-01.slideshow_skill.index",
            "webio.stream.nodes.member-02.slideshow_skill.folders",
            "webio.stream.desktop.nodes.member-03.weather.current",
            "webio.stream.desktop.slideshow_skill.preview",
            "core.update.status",
        ]
    )

    assert "webio.stream.desktop.nodes.member-01.slideshow_skill.index" not in topics
    assert "webio.stream.desktop.slideshow_skill.index" in topics
    assert "webio.stream.nodes.member-02.slideshow_skill.folders" not in topics
    assert "webio.stream.desktop.slideshow_skill.folders" in topics
    assert "webio.stream.desktop.nodes.member-03.weather.current" in topics
    assert "webio.stream.desktop.weather.current" not in topics
    assert "webio.stream.desktop.slideshow_skill.preview" in topics
    assert "core.update.status" in topics

    aliases = gateway_module._webio_stream_node_aliases(
        ["webio.stream.desktop.nodes.member-01.slideshow_skill.index"]
    )
    assert aliases == [
        {
            "source": "webio.stream.desktop.slideshow_skill.index",
            "target": "webio.stream.desktop.nodes.member-01.slideshow_skill.index",
            "node_id": "member-01",
        }
    ]


def test_webio_yjs_projection_subscription_tracks_active_demand() -> None:
    from adaos.sdk.data.projections import clear_projection_demand, has_projection_demand

    published: list[object] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    clear_projection_demand()
    gateway_module.get_agent_ctx = lambda: SimpleNamespace(bus=_Bus())

    gateway_module._publish_webio_yjs_projection_subscription_change(
        {"webio.yjs.default.browsers.devices"},
        action="subscribed",
        transport="ws",
        connection_id="client-1",
    )

    assert has_projection_demand("browsers.devices", webspace_id="desktop") is True
    assert len(published) == 1
    event = published[0]
    assert getattr(event, "type", "") == "webio.yjs.subscription.changed"
    assert getattr(event, "payload", {}).get("webspace_id") == "desktop"
    assert getattr(event, "payload", {}).get("slot") == "browsers.devices"

    gateway_module._publish_webio_yjs_projection_subscription_change(
        {"webio.yjs.default.browsers.devices"},
        action="unsubscribed",
        transport="ws",
        connection_id="client-1",
    )

    assert has_projection_demand("browsers.devices", webspace_id="desktop") is False
    clear_projection_demand()


def test_webio_yjs_projection_subscription_dedupes_repeated_control_events() -> None:
    from adaos.sdk.data.projections import clear_projection_demand, has_projection_demand

    published: list[object] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    clear_projection_demand()
    gateway_module._WEBIO_CONTROL_DEDUPE_RECENT.clear()
    gateway_module.get_agent_ctx = lambda: SimpleNamespace(bus=_Bus())

    for _ in range(2):
        gateway_module._publish_webio_yjs_projection_subscription_change(
            {"webio.yjs.default.browsers.devices"},
            action="subscribed",
            transport="ws",
            connection_id="client-1",
        )

    assert has_projection_demand("browsers.devices", webspace_id="desktop") is True
    assert len(published) == 1
    assert getattr(published[0], "type", "") == "webio.yjs.subscription.changed"
    clear_projection_demand()
    gateway_module._WEBIO_CONTROL_DEDUPE_RECENT.clear()


def test_request_webio_yjs_projection_snapshots_extracts_node_qualified_slot() -> None:
    clear_snapshot_demand_for_tests()
    published: list[object] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    gateway_module.get_agent_ctx = lambda: SimpleNamespace(bus=_Bus())

    gateway_module._request_webio_yjs_projection_snapshots(
        {"webio.yjs.default.nodes.member-01.infrastate.summary"},
        transport="ws",
        connection_id="client-1",
    )

    assert len(published) == 1
    event = published[0]
    assert getattr(event, "type", "") == "webio.yjs.snapshot.requested"
    assert getattr(event, "payload", {}).get("webspace_id") == "desktop"
    assert getattr(event, "payload", {}).get("slot") == "infrastate.summary"
    assert getattr(event, "payload", {}).get("node_id") == "member-01"
    assert getattr(event, "payload", {}).get("_meta", {}).get("target_node_id") == "member-01"
    assert getattr(event, "payload", {}).get("connection_id") == "client-1"
    assert (
        getattr(event, "payload", {}).get("subscription_id")
        == "ws:client-1:webio.yjs.default.nodes.member-01.infrastate.summary"
    )


def test_request_webio_yjs_projection_snapshots_dedupes_repeated_control_events() -> None:
    clear_snapshot_demand_for_tests()
    published: list[object] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    gateway_module._WEBIO_CONTROL_DEDUPE_RECENT.clear()
    gateway_module.get_agent_ctx = lambda: SimpleNamespace(bus=_Bus())

    for _ in range(2):
        gateway_module._request_webio_yjs_projection_snapshots(
            {"webio.yjs.default.nodes.member-01.infrastate.summary"},
            transport="ws",
        )

    assert len(published) == 1
    assert getattr(published[0], "type", "") == "webio.yjs.snapshot.requested"
    gateway_module._WEBIO_CONTROL_DEDUPE_RECENT.clear()
    clear_snapshot_demand_for_tests()


def test_diagnostic_room_skips_empty_y_update() -> None:
    reset_backend_room_update_markers()
    ystore = _FakeWriteYStore()
    room = gateway_module.DiagnosticYRoom(ystore=ystore, log=_fake_log())
    room._webspace_id = "desktop"

    asyncio.run(room._tracked_ystore_write(b"\x00\x00"))

    assert ystore.writes == []
    assert room._diag_empty_update_skip_total == 1
    assert room._diag_empty_update_skip_bytes == 2


def _pair_preview(source: str) -> str:
    from adaos.services.workspaces.relations import WebspaceRelationshipRegistry, BUILDER_PROJECT_PREVIEW

    ensure_workspace(source)
    relation, _ = WebspaceRelationshipRegistry().ensure(source, purpose=BUILDER_PROJECT_PREVIEW)
    return relation.target_webspace_id


def test_stream_control_event_carries_only_core_verified_preview_identity() -> None:
    from adaos.services.workspaces.relations import (
        BUILDER_PROJECT_PREVIEW,
        WebspaceRelationshipRegistry,
    )

    source = "preview-stream-authority-owner"
    ensure_workspace(source)
    relation, _ = WebspaceRelationshipRegistry().ensure(
        source,
        purpose=BUILDER_PROJECT_PREVIEW,
        scenario_id="media_center",
        legacy_target_webspace_id="preview-stream-authority-child",
    )
    target = relation.target_webspace_id
    assert target == f"{source}-dev"
    gateway_module.note_authoritative_current_scenario(
        target, "media_center", reason="test"
    )

    verified = gateway_module._verified_builder_preview_control_payload(
        "webio.stream.snapshot.requested",
        {
            "webspace_id": target,
            "receiver": "media_center.library_state",
            "scenario_id": "browser-spoofed-scenario",
        },
    )

    assert verified["scenario_id"] == "media_center"
    authority = verified["_meta"]["verified_builder_preview"]
    assert authority == {
        "schema": "adaos.builder.preview_event_authority.v1",
        "webspace_id": target,
        "scenario_id": "media_center",
        "relation_id": relation.relation_id,
        "relation_generation": relation.generation,
        "source_webspace_id": source,
    }

    ordinary = gateway_module._verified_builder_preview_control_payload(
        "webio.stream.snapshot.requested",
        {"webspace_id": "ordinary-stable-space", "receiver": "sample"},
    )
    assert "verified_builder_preview" not in ordinary.get("_meta", {})


def test_ensure_webspace_ready_uses_manifest_defaults(monkeypatch) -> None:
    webspace_id = _pair_preview("gateway-home")
    ensure_workspace(webspace_id)
    set_workspace_manifest(
        webspace_id,
        display_name="DEV: Gateway Home",
        kind="dev",
        source_mode="dev",
        home_scenario="prompt_engineer_scenario",
    )

    captured: list[dict[str, object]] = []
    fake_store = _FakeYStore()

    async def _fake_seed(
        ystore,
        *,
        webspace_id: str,
        default_scenario_id: str,
        space: str,
        ydoc=None,
        prefer_default_scenario: bool = False,
    ) -> None:  # noqa: ANN001
        captured.append(
            {
                "ystore": ystore,
                "webspace_id": webspace_id,
                "default_scenario_id": default_scenario_id,
                "space": space,
                "ydoc": ydoc,
                "prefer_default_scenario": prefer_default_scenario,
            }
        )

    monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", lambda _webspace_id: fake_store)
    monkeypatch.setattr(gateway_module, "ensure_webspace_seeded_from_scenario", _fake_seed)

    asyncio.run(gateway_module.ensure_webspace_ready(webspace_id))

    assert captured == [
        {
            "ystore": fake_store,
            "webspace_id": webspace_id,
            "default_scenario_id": "prompt_engineer_scenario",
            "space": "dev",
            "ydoc": None,
            "prefer_default_scenario": True,
        }
    ]
    assert fake_store.stop_calls == 1


def test_ensure_webspace_ready_canonicalizes_legacy_default(monkeypatch) -> None:
    captured_store_ids: list[str] = []
    captured_seed: list[dict[str, object]] = []
    fake_store = _FakeYStore()

    async def _fake_seed(
        ystore,
        *,
        webspace_id: str,
        default_scenario_id: str,
        space: str,
        ydoc=None,
        prefer_default_scenario: bool = False,
    ) -> None:  # noqa: ANN001
        captured_seed.append(
            {
                "ystore": ystore,
                "webspace_id": webspace_id,
                "default_scenario_id": default_scenario_id,
                "space": space,
                "ydoc": ydoc,
                "prefer_default_scenario": prefer_default_scenario,
            }
        )

    def _fake_get_store(webspace_id: str) -> _FakeYStore:
        captured_store_ids.append(webspace_id)
        return fake_store

    monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", _fake_get_store)
    monkeypatch.setattr(gateway_module, "ensure_webspace_seeded_from_scenario", _fake_seed)

    asyncio.run(gateway_module.ensure_webspace_ready("default"))

    assert captured_store_ids == ["desktop"]
    assert captured_seed[0]["webspace_id"] == "desktop"
    assert captured_seed[0]["default_scenario_id"] == "web_desktop"
    assert fake_store.stop_calls == 1


def test_ensure_webspace_ready_explicit_scenario_overrides_manifest_home(monkeypatch) -> None:
    webspace_id = "gateway-explicit"
    ensure_workspace(webspace_id)
    set_workspace_manifest(
        webspace_id,
        display_name="Explicit Space",
        kind="workspace",
        source_mode="workspace",
        home_scenario="prompt_engineer_scenario",
    )

    captured: list[dict[str, object]] = []
    fake_store = _FakeYStore()

    async def _fake_seed(
        ystore,
        *,
        webspace_id: str,
        default_scenario_id: str,
        space: str,
        ydoc=None,
        prefer_default_scenario: bool = False,
    ) -> None:  # noqa: ANN001
        captured.append(
            {
                "ystore": ystore,
                "webspace_id": webspace_id,
                "default_scenario_id": default_scenario_id,
                "space": space,
                "ydoc": ydoc,
                "prefer_default_scenario": prefer_default_scenario,
            }
        )

    monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", lambda _webspace_id: fake_store)
    monkeypatch.setattr(gateway_module, "ensure_webspace_seeded_from_scenario", _fake_seed)

    asyncio.run(gateway_module.ensure_webspace_ready(webspace_id, scenario_id="custom_scenario"))

    assert captured == [
        {
            "ystore": fake_store,
            "webspace_id": webspace_id,
            "default_scenario_id": "custom_scenario",
            "space": "workspace",
            "ydoc": None,
            "prefer_default_scenario": True,
        }
    ]


@pytest.mark.parametrize("validation_deferrals", [0, 1, 2])
def test_get_room_uses_manifest_defaults_for_room_seed(monkeypatch, validation_deferrals) -> None:
    from adaos.services.yjs.store import YStoreSnapshotValidationDeferred

    webspace_id = _pair_preview("gateway-room")
    ensure_workspace(webspace_id)
    set_workspace_manifest(
        webspace_id,
        display_name="DEV: Room Space",
        kind="dev",
        source_mode="dev",
        home_scenario="prompt_engineer_scenario",
    )

    captured: list[dict[str, object]] = []
    fake_store = _FakeYStore()
    materialized_rooms = []

    async def _fake_seed(
        ystore,
        *,
        webspace_id: str,
        default_scenario_id: str,
        space: str,
        ydoc=None,
        prefer_default_scenario: bool = False,
    ) -> dict[str, object]:  # noqa: ANN001
        captured.append(
            {
                "ystore": ystore,
                "webspace_id": webspace_id,
                "default_scenario_id": default_scenario_id,
                "space": space,
                "ydoc": ydoc,
                "prefer_default_scenario": prefer_default_scenario,
            }
        )
        if len(captured) <= validation_deferrals:
            raise YStoreSnapshotValidationDeferred("ystore_snapshot_validation_deferred:timeout")
        return {
            "used_provided_ydoc": bool(ydoc is not None),
            "mode": "scenario_projection",
            "persisted_via": "diff",
            "apply_updates_ms": 1.25,
            "total_ms": 2.5,
        }

    class _Scheduler:
        async def ensure_every(self, **kwargs) -> None:  # noqa: ARG002
            return None

    async def _fake_effective(_webspace_id, _ystore, room, **kwargs):
        materialized_rooms.append(room)

    monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", lambda _webspace_id: fake_store)
    monkeypatch.setattr(gateway_module, "ensure_webspace_seeded_from_scenario", _fake_seed)
    monkeypatch.setattr(gateway_module, "_ensure_room_effective_materialized", _fake_effective)
    monkeypatch.setattr(gateway_module, "get_scheduler", lambda: _Scheduler())
    monkeypatch.setattr(gateway_module, "attach_room_observers", lambda _webspace_id, _ydoc: None)

    server = gateway_module.WorkspaceWebsocketServer(auto_clean_rooms=False)
    monkeypatch.setattr(server, "start_room", lambda _room: asyncio.sleep(0))
    gateway_module._YROOM_LIFECYCLE.clear()
    context_token = gateway_module._CURRENT_YWS_ATTEMPT_ID.set("yws-room-seed")
    try:
        if validation_deferrals == 2:
            with pytest.raises(YStoreSnapshotValidationDeferred):
                asyncio.run(server.get_room(webspace_id))
            assert len(captured) == 2
            assert webspace_id not in server.rooms
            assert not materialized_rooms
            captured.clear()
            return
        room = asyncio.run(server.get_room(webspace_id))
    finally:
        gateway_module._CURRENT_YWS_ATTEMPT_ID.reset(context_token)

    assert room is server.rooms[webspace_id]
    assert materialized_rooms == [room]
    assert fake_store.apply_updates_calls == 0
    assert captured == [
        {
            "ystore": fake_store,
            "webspace_id": webspace_id,
            "default_scenario_id": "prompt_engineer_scenario",
            "space": "dev",
            "ydoc": room.ydoc,
            "prefer_default_scenario": True,
        }
    ] * (validation_deferrals + 1)
    room_info = gateway_module.gateway_transport_snapshot()["rooms"][webspace_id]
    assert room_info["bootstrap_total"] == 1
    assert room_info["bootstrap_success_total"] == 1
    assert room_info["last_bootstrap_yws_attempt_id"] == "yws-room-seed"
    assert room_info["last_bootstrap_state"] == "ready"
    assert room_info["last_bootstrap_step"] == "finalize_rebuild_status"
    assert {
        "schedule_backup",
        "seed_from_scenario",
        "effective_materialized",
        "finalize_rebuild_status",
    }.issubset(room_info["last_bootstrap_step_timings_ms"])
    assert ("seed_after_snapshot_validation_deferred" in room_info["last_bootstrap_step_timings_ms"]) is bool(validation_deferrals)
    captured.clear()
    materialized_rooms.clear()
    asyncio.run(gateway_module._release_room_refs(webspace_id, room))
    server.rooms.pop(webspace_id, None)
    gateway_module._YROOM_LIFECYCLE.clear()


def test_get_room_replaces_native_doc_after_corrupt_replay(monkeypatch) -> None:
    webspace_id = "gateway-room-corrupt-replay"
    ensure_workspace(webspace_id)
    fake_store = _FakeYStore()
    seeded_docs: list[object] = []
    materialized_docs: list[object] = []

    async def _fake_seed(_ystore, **kwargs):  # noqa: ANN001
        seeded_docs.append(kwargs["ydoc"])
        if len(seeded_docs) == 1:
            return {
                "mode": "corrupt_replay_requires_fresh_doc",
                "fresh_ydoc_required": True,
            }
        return {
            "mode": "scenario_projection",
            "scenario_id": kwargs["default_scenario_id"],
        }

    async def _fake_effective(_webspace_id, _ystore, room, **kwargs):
        # This test owns document replacement, not semantic materialization.
        # The seed stub intentionally supplies no real scenario/update log.
        materialized_docs.append(room.ydoc)
        room._diag_effective_branch_snapshot = {"ready": True}

    class _Scheduler:
        async def ensure_every(self, **kwargs) -> None:  # noqa: ARG002
            return None

    monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", lambda _webspace_id: fake_store)
    monkeypatch.setattr(gateway_module, "ensure_webspace_seeded_from_scenario", _fake_seed)
    monkeypatch.setattr(gateway_module, "_ensure_room_effective_materialized", _fake_effective)
    monkeypatch.setattr(gateway_module, "get_scheduler", lambda: _Scheduler())
    monkeypatch.setattr(gateway_module, "attach_room_observers", lambda _webspace_id, _ydoc: None)

    server = gateway_module.WorkspaceWebsocketServer(auto_clean_rooms=False)
    monkeypatch.setattr(server, "start_room", lambda _room: asyncio.sleep(0))
    gateway_module._YROOM_LIFECYCLE.clear()
    room = asyncio.run(server.get_room(webspace_id))

    try:
        assert len(seeded_docs) == 2
        assert seeded_docs[0] is not seeded_docs[1]
        assert room.ydoc is seeded_docs[1]
        assert materialized_docs == [seeded_docs[1]]
    finally:
        asyncio.run(gateway_module._release_room_refs(webspace_id, room))
        server.rooms.pop(webspace_id, None)
        seeded_docs.clear()
        materialized_docs.clear()
        gateway_module._YROOM_LIFECYCLE.clear()
        # Native y-py values belong to the creating thread, including their
        # finalization. Do not let a later background worker collect them.
        room = server = None
        gc.collect()


def test_get_room_does_not_cancel_slow_durable_materialization(monkeypatch) -> None:
    webspace_id = "gateway-room-slow-durable-materialization"
    ensure_workspace(webspace_id)
    fake_store = _FakeYStore()
    completed: list[str] = []

    async def _fake_seed(_ystore, **kwargs):  # noqa: ANN001
        await asyncio.sleep(0.02)
        completed.append("seed")
        return {
            "mode": "scenario_projection",
            "scenario_id": kwargs["default_scenario_id"],
        }

    async def _fake_effective(_webspace_id, _ystore, room, **_kwargs):
        await asyncio.sleep(0.02)
        completed.append("effective")
        room._diag_effective_branch_snapshot = {"ready": True}

    class _Scheduler:
        async def ensure_every(self, **kwargs) -> None:  # noqa: ARG002
            return None

    monkeypatch.setattr(gateway_module, "_YWS_ROOM_BOOTSTRAP_STEP_TIMEOUT_S", 0.005)
    monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", lambda _webspace_id: fake_store)
    monkeypatch.setattr(gateway_module, "ensure_webspace_seeded_from_scenario", _fake_seed)
    monkeypatch.setattr(gateway_module, "_ensure_room_effective_materialized", _fake_effective)
    monkeypatch.setattr(gateway_module, "get_scheduler", lambda: _Scheduler())
    monkeypatch.setattr(gateway_module, "attach_room_observers", lambda _webspace_id, _ydoc: None)

    server = gateway_module.WorkspaceWebsocketServer(auto_clean_rooms=False)
    monkeypatch.setattr(server, "start_room", lambda _room: asyncio.sleep(0))
    gateway_module._YROOM_LIFECYCLE.clear()
    room = asyncio.run(server.get_room(webspace_id))

    assert completed == ["seed", "effective"]
    assert room is server.rooms[webspace_id]
    room_info = gateway_module.gateway_transport_snapshot()["rooms"][webspace_id]
    assert room_info["bootstrap_success_total"] == 1
    assert room_info["last_bootstrap_state"] == "ready"

    asyncio.run(gateway_module._release_room_refs(webspace_id, room))
    server.rooms.pop(webspace_id, None)
    gateway_module._YROOM_LIFECYCLE.clear()
    room = server = None
    gc.collect()


@pytest.mark.parametrize("snapshot_validation", ["ready", "deferred", "superseded"])
def test_get_room_bootstraps_from_materialized_payload_without_semantic_rebuild(monkeypatch, snapshot_validation) -> None:
    from adaos.services.yjs import projection_convergence as convergence
    from adaos.services.yjs.store import YStoreSnapshotValidationDeferred

    webspace_id = _pair_preview(f"gateway-room-materialized-{snapshot_validation}")
    navigation_id = "nav:materialized-bootstrap"
    ensure_workspace(webspace_id)
    set_workspace_manifest(
        webspace_id,
        display_name="Materialized DEV Space",
        kind="dev",
        source_mode="dev",
        home_scenario="web_desktop",
    )
    fake_store = _FakeYStore()
    seed_calls: list[dict[str, object]] = []
    apply_calls: list[dict[str, object]] = []
    ready_calls: list[dict[str, object]] = []

    async def _fake_seed(ystore, **kwargs):  # noqa: ANN001
        seed_calls.append({"ystore": ystore, **kwargs})
        if snapshot_validation != "ready" and len(seed_calls) == 1:
            if snapshot_validation == "superseded":
                assert convergence.claim_navigation(webspace_id, "nav:replacement",
                    target=convergence.NavigationTarget("other"))
            raise YStoreSnapshotValidationDeferred("ystore_snapshot_validation_deferred:timeout")
        return {"scenario_id": kwargs["default_scenario_id"], "mode": "loaded_for_materialized_payload"}

    async def _fake_apply(webspace_id_arg, ystore, room, payload, **kwargs):  # noqa: ANN001
        apply_calls.append(
            {
                "webspace_id": webspace_id_arg,
                "ystore": ystore,
                "room": room,
                "payload": payload,
                **kwargs,
            }
        )
        return b"materialized-diff", {"ok": True, "ready": True, "snapshot": {"ready": True}}

    async def _unexpected_effective_materialize(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("materialized room bootstrap must not run the semantic materializer")

    async def _fake_finalize_ready(webspace_id_arg, ystore, room, **kwargs):  # noqa: ANN001
        room._diag_effective_branch_snapshot = {"ready": True}
        ready_calls.append(
            {
                "webspace_id": webspace_id_arg,
                "ystore": ystore,
                "room": room,
                **kwargs,
            }
        )
        return {"ready": True, "persisted": True, "update_bytes": 12}

    class _Scheduler:
        async def ensure_every(self, **kwargs) -> None:  # noqa: ARG002
            return None

    monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", lambda _webspace_id: fake_store)
    monkeypatch.setattr(gateway_module, "ensure_webspace_seeded_from_scenario", _fake_seed)
    monkeypatch.setattr(gateway_module, "_apply_room_materialized_payload", _fake_apply)
    monkeypatch.setattr(gateway_module, "_ensure_room_effective_materialized", _unexpected_effective_materialize)
    monkeypatch.setattr(gateway_module, "_finalize_materialized_room_bootstrap", _fake_finalize_ready)
    monkeypatch.setattr(gateway_module, "get_scheduler", lambda: _Scheduler())
    monkeypatch.setattr(gateway_module, "attach_room_observers", lambda _webspace_id, _ydoc: None)

    payload = {"scenario_id": "todo_list", "navigation_id": navigation_id, "ui": {"current_scenario": "todo_list"}}
    assert convergence.claim_navigation(webspace_id, navigation_id, target=convergence.NavigationTarget("todo_list"))
    request = {
        "webspace_id": webspace_id,
        "payload": payload,
        "reason": "test.materialized_bootstrap",
        "persist_repair": True,
        "force_full_state_update": False,
        "materialization_identity": {"key_hash": "test-key"},
    }
    server = gateway_module.WorkspaceWebsocketServer(auto_clean_rooms=False)
    monkeypatch.setattr(server, "start_room", lambda _room: asyncio.sleep(0))
    token = gateway_module._ROOM_BOOTSTRAP_MATERIALIZATION.set(request)
    try:
        if snapshot_validation == "superseded":
            with pytest.raises(convergence.NavigationSuperseded):
                asyncio.run(server.get_room(webspace_id))
            assert len(seed_calls) == 1
            assert not apply_calls and not ready_calls
            assert webspace_id not in server.rooms
            assert convergence.navigation_is_current(webspace_id, "nav:replacement")
            seed_calls.clear()
            return
        room = asyncio.run(server.get_room(webspace_id))
    finally:
        gateway_module._ROOM_BOOTSTRAP_MATERIALIZATION.reset(token)

    assert len(seed_calls) == (2 if snapshot_validation == "deferred" else 1)
    assert all("emit_event" not in call and call["seed_if_missing"] is False for call in seed_calls)
    assert len(apply_calls) == len(ready_calls) == 1
    assert apply_calls[0]["payload"] is payload
    assert apply_calls[0]["reason"] == "test.materialized_bootstrap"
    assert ready_calls[0]["scenario_id"] == "todo_list"
    assert ready_calls[0]["space"] == "dev"
    assert room._bootstrap_materialization_handoff["request"] is request
    assert room._bootstrap_materialization_handoff["update"] == b"materialized-diff"

    asyncio.run(gateway_module._release_room_refs(webspace_id, room))
    server.rooms.pop(webspace_id, None)
    gateway_module._YROOM_LIFECYCLE.clear()


def test_finalize_materialized_room_bootstrap_persists_ready_marker() -> None:
    class _Store:
        def __init__(self) -> None:
            self.updates: list[bytes] = []
            self.snapshots: list[dict[str, object]] = []

        async def write_update(self, update: bytes, **_kwargs) -> bool:
            self.updates.append(bytes(update))
            return True

        async def replace_snapshot_update(self, snapshot: bytes, **kwargs) -> dict[str, object]:
            self.snapshots.append({"snapshot": bytes(snapshot), **kwargs})
            return {"ok": True}

    store = _Store()
    room = SimpleNamespace(ydoc=y_py.YDoc())

    result = asyncio.run(
        gateway_module._finalize_materialized_room_bootstrap(
            "materialized-ready-dev",
            store,
            room,
            scenario_id="todo_list",
            space="dev",
        )
    )

    marker = dict(room.ydoc.get_map("runtime").get("bootstrap") or {})
    assert result["ready"] is True
    assert result["persisted"] is True
    assert result["update_bytes"] > 0
    assert result["snapshot_bytes"] >= result["update_bytes"]
    assert result["persistence_mode"] == "snapshot_replace"
    assert store.updates == []
    assert len(store.snapshots) == 1
    assert store.snapshots[0]["backup_kind"] == "room_bootstrap.materialized_ready"
    assert store.snapshots[0]["persist_snapshot"] is True
    assert store.snapshots[0]["notify"] is False
    restored = y_py.YDoc()
    y_py.apply_update(restored, store.snapshots[0]["snapshot"])
    restored_marker = dict(restored.get_map("runtime").get("bootstrap") or {})
    assert marker["scenario_id"] == "todo_list"
    assert marker["state"] == "ready"
    assert marker["stage"] == "room_bootstrap_ready"
    assert marker["mode"] == "materialized_payload"
    assert restored_marker == marker


@pytest.mark.parametrize(
    "selector_state",
    [
        "manifest", "deferred", "newer_pending", "owner_override", "denied",
        "home_changed_before_projection_published", "settled_during_read", "registry_preflight_rejected",
    ],
)
def test_get_room_uses_workspace_current_overlay_before_home(monkeypatch, selector_state) -> None:
    from adaos.services.agent_context import get_ctx
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.workspaces.index import apply_navigation_selector_receipt
    from adaos.services.yjs import projection_convergence as convergence

    webspace_id = f"gateway-room-current-overlay-{selector_state}"
    ensure_workspace(webspace_id)
    state = get_ctx().paths.state_dir()
    ApplicationRegistryProjection(state).navigation.rebuild(ApplicationStore(state))
    set_workspace_manifest(
        webspace_id,
        display_name="Room Space",
        kind="workspace",
        source_mode="workspace",
        home_scenario="web_desktop",
    )
    set_workspace_current_scenario_overlay(webspace_id, "prompt_engineer_scenario")
    if selector_state == "registry_preflight_rejected":
        request = "nav:startup:registry-preparing"
        assert convergence.claim_navigation(webspace_id, request, target=convergence.NavigationTarget("applications"))
        assert convergence.reject_navigation_before_materialization(webspace_id, request, registry_unavailable=True)
    elif selector_state != "manifest":
        request = "nav:committed-before-room-open"
        target = convergence.NavigationTarget(
            "applications", home_navigation=selector_state == "home_changed_before_projection_published",
            set_home=selector_state == "home_changed_before_projection_published",
        )
        assert convergence.claim_navigation(webspace_id, request, target=target)
        receipt = convergence.confirm_navigation_selection(webspace_id, request, "applications")
        if selector_state in {"deferred", "newer_pending", "owner_override", "denied"}:
            assert convergence.mark_navigation_selector_persistence(receipt, "deferred", reason="sqlite_locked")
        if selector_state == "newer_pending":
            assert convergence.claim_navigation(webspace_id, "nav:newer-pending",
                                                target=convergence.NavigationTarget("web_desktop"))
        elif selector_state == "owner_override":
            set_workspace_current_scenario_overlay(webspace_id, "prompt_engineer_scenario")
            assert convergence.navigation_selector_persistence(webspace_id) is None
        elif selector_state == "denied":
            assert convergence.mark_navigation_selector_persistence(receipt, "failed", reason="desktop_access_denied")
        elif selector_state == "home_changed_before_projection_published":
            assert apply_navigation_selector_receipt(receipt)["state"] == "ready"
            gateway_module.note_authoritative_current_scenario(webspace_id, "applications", reason="test_navigation")
            set_workspace_manifest(webspace_id, home_scenario="prompt_engineer_scenario")
        elif selector_state == "settled_during_read":
            observe = gateway_module._workspace_bootstrap_snapshot

            async def observe_then_commit(workspace_key):
                manifest = await observe(workspace_key)
                assert apply_navigation_selector_receipt(receipt)["state"] == "ready"
                return manifest

            monkeypatch.setattr(gateway_module, "_workspace_bootstrap_snapshot", observe_then_commit)

    captured: list[dict[str, object]] = []
    fake_store = _FakeYStore()

    async def _write_update(_update, **_kwargs):
        return True

    monkeypatch.setattr(fake_store, "write_update", _write_update, raising=False)

    async def _fake_seed(
        ystore,
        *,
        webspace_id: str,
        default_scenario_id: str,
        space: str,
        ydoc=None,
        prefer_default_scenario: bool = False,
    ) -> dict[str, object]:  # noqa: ANN001
        captured.append(
            {
                "ystore": ystore,
                "webspace_id": webspace_id,
                "default_scenario_id": default_scenario_id,
                "space": space,
                "ydoc": ydoc,
                "prefer_default_scenario": prefer_default_scenario,
            }
        )
        return {
            "scenario_id": default_scenario_id,
            "current_scenario_overridden": prefer_default_scenario,
            "used_provided_ydoc": bool(ydoc is not None),
            "mode": "scenario_projection",
            "persisted_via": "diff",
            "apply_updates_ms": 1.25,
            "total_ms": 2.5,
        }

    class _Scheduler:
        async def ensure_every(self, **kwargs) -> None:  # noqa: ARG002
            return None

    monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", lambda _webspace_id: fake_store)
    monkeypatch.setattr(gateway_module, "ensure_webspace_seeded_from_scenario", _fake_seed)
    monkeypatch.setattr(gateway_module, "get_scheduler", lambda: _Scheduler())
    monkeypatch.setattr(gateway_module, "attach_room_observers", lambda _webspace_id, _ydoc: None)

    server = gateway_module.WorkspaceWebsocketServer(auto_clean_rooms=False)
    monkeypatch.setattr(server, "start_room", lambda _room: asyncio.sleep(0))
    gateway_module._YROOM_LIFECYCLE.clear()
    try:
        if selector_state == "home_changed_before_projection_published":
            # The Workspace read already sees the new Home. The original
            # confirmed selector still has an unfinished projection append.
            with pytest.raises(gateway_module.BrowserControlBusy, match="workspace_selection_navigation_pending"):
                asyncio.run(server.get_room(webspace_id))
            assert captured[0]["default_scenario_id"] == "prompt_engineer_scenario"
            assert convergence.navigation_is_current(webspace_id, request)
            assert webspace_id not in server.rooms
            return
        room = asyncio.run(server.get_room(webspace_id))
    finally:
        gateway_module.y_server.rooms.pop(webspace_id, None)

    assert room is server.rooms[webspace_id]
    expected = "applications" if selector_state in {"deferred", "newer_pending", "settled_during_read"} else "prompt_engineer_scenario"
    assert captured[0]["default_scenario_id"] == expected
    assert captured[0]["space"] == "workspace"
    assert captured[0]["prefer_default_scenario"] is True
    assert gateway_module._room_current_scenario(room.ydoc) == expected
    if selector_state == "registry_preflight_rejected":
        assert not convergence.navigation_is_current(webspace_id, request)
    captured.clear()
    asyncio.run(gateway_module._release_room_refs(webspace_id, room))
    server.rooms.pop(webspace_id, None)
    gateway_module._YROOM_LIFECYCLE.clear()


@pytest.mark.parametrize("case", [
    "home_edit", "previous_home_checkpoint", "newer_home", "newer_navigation", "placement_changed",
    "restart_old_checkpoint", "restart_empty_checkpoint", "restart_staged_checkpoint", "restart_newer_navigation",
    "restart_unprepared_registry", "restart_waits_for_registry", "restart_waits_for_missing_edition",
    "restart_native_checkpoint", "failed_before_projection", "previous_navigation_finalizing",
    "restart_native_bound_current", "restart_native_bound_stale", "restart_native_bound_new_release",
    "restart_native_bound_newer_open", "restart_native_bound_newer_home", "restart_native_bound_writer_busy",
])
def test_passive_room_qualifies_the_workspace_application_origin(monkeypatch, case) -> None:
    from collections import OrderedDict

    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.domain.invocation import InvocationAdmissionError
    from adaos.services.scenario import webspace_runtime as runtime
    from adaos.services.workspaces.index import apply_navigation_selector_receipt
    from adaos.services.yjs import projection_convergence as convergence

    webspace = f"passive-room-home-edit-{case.replace('_', '-')}"
    old_scenario, new_scenario = "applications", "prompt_engineer_scenario"
    old_request = "nav:previous-home"
    restarted = case.startswith("restart_")
    bound_checkpoint = case.startswith("restart_native_bound_")
    current_checkpoint = case in {"restart_native_bound_current", "restart_native_bound_writer_busy"}
    checkpoint_race = case in {"restart_native_bound_newer_open", "restart_native_bound_newer_home"}
    native_checkpoint = case == "restart_native_checkpoint" or bound_checkpoint
    wait_for_registry = case in {"restart_waits_for_registry", "restart_waits_for_missing_edition"}
    missing_edition = case == "restart_waits_for_missing_edition"
    if bound_checkpoint:
        old_scenario = new_scenario
    previous_failed = case == "failed_before_projection"
    previous_finalizing = case == "previous_navigation_finalizing"
    identity = runtime.canonical_materialization_identity(
        webspace_id=webspace, scenario_id=new_scenario, application_id="current-home-app",
        application_release_digest="sha256:" + "a" * 64, runtime_authority_digest="sha256:" + "b" * 64,
    )
    ensure_workspace(webspace)
    if native_checkpoint:
        from adaos.services.agent_context import get_ctx
        from adaos.services.application_registry_projection import ApplicationRegistryProjection
        from adaos.services.applications.store import ApplicationStore
        from test_application_registry_navigation import application, installation, release, selection

        state = get_ctx().paths.state_dir()
        applications = ApplicationStore(state)
        app = application("current-home-app", new_scenario)
        package = release(app, new_scenario)
        applications.save_application(app, expected_revision=0)
        applications.put_release(package)
        applications.save_installation(installation(package), expected_revision=0)
        placed = applications.save_runtime_selection(selection(package, room=webspace, trial=False), expected_revision=0)
        ApplicationRegistryProjection(state).navigation.rebuild(applications)
        identity = runtime._scenario_switch_materialization_identity(
            webspace_id=webspace, scenario_id=new_scenario, source_mode="workspace", require_addressed=True,
        )
        assert identity["application_release_digest"] == package.release_digest
        assert identity["runtime_authority_digest"]
    assert convergence.claim_navigation(webspace, old_request, target=convergence.NavigationTarget(
        old_scenario, home_navigation=True, set_home=True,
    ))
    old_receipt = convergence.confirm_navigation_selection(webspace, old_request, old_scenario)
    assert apply_navigation_selector_receipt(old_receipt)["state"] == "ready"
    old_projection = {
        "scenario_id": old_scenario, "navigation_id": old_request,
        "generation": "previous", "payload_hash": "previous", "complete": True,
        "identity": runtime.canonical_materialization_identity(webspace_id=webspace, scenario_id=old_scenario),
    }
    if bound_checkpoint:
        old_projection["identity"] = identity
        old_projection["required_branches"] = [
            "ui.application", "data.catalog", "data.installed", "data.desktop",
            "data.webio", "data.routing", "registry.merged",
        ]
    if case in {"restart_native_bound_stale", "restart_native_bound_new_release"}:
        from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

        channel = ApplicationRuntimeChannel(state, app.application_id)
        before = channel.read_snapshot()
        selected_release = package
        if case == "restart_native_bound_stale":
            assert channel.detach_placement(placed, expected_channel=before.review_payload()) == "detached"
            channel.select(placed, expected_revision=0, join_existing=True, expected_edition_revision=before.edition_revision)
        else:
            selected_release = release(app, new_scenario, version="2.0.0")
            applications.put_release(selected_release)
            applications.save_installation(installation(selected_release, revision=2), expected_revision=1)
            channel.select(selection(selected_release, room=webspace, revision=2, trial=False),
                           expected_revision=1, expected_channel=before.review_payload())
        identity = runtime._scenario_switch_materialization_identity(
            webspace_id=webspace, scenario_id=new_scenario, source_mode="workspace", require_addressed=True,
        )
        assert identity["application_release_digest"] == selected_release.release_digest
        assert identity["runtime_authority_digest"] != old_projection["identity"]["runtime_authority_digest"]
    if previous_failed:
        assert convergence.fail_navigation_commit(webspace, old_request)
    else:
        convergence.publish(webspace, old_projection, launch_surfaces=[])
    selected = set_workspace_manifest(webspace, home_scenario=new_scenario)
    assert not selected.current_scenario_overlay
    if restarted:
        request = "nav:confirmed-before-restart"
        expectation = ApplicationReleaseExpectation(identity["application_id"], identity["application_release_digest"])
        assert convergence.claim_navigation(webspace, request, target=convergence.NavigationTarget(
            new_scenario, release_expectation=expectation,
        ))
        convergence.bind_navigation_runtime_authority(webspace, request, new_scenario, identity["runtime_authority_digest"])
        receipt = convergence.confirm_navigation_selection(webspace, request, new_scenario, identity=identity)
        assert apply_navigation_selector_receipt(receipt)["state"] == "ready"
        for member in ("_navigations", "_navigation_requests", "_selector_commits", "_projections"):
            monkeypatch.setattr(convergence, member, OrderedDict())
    else:
        status = "failed" if previous_failed else "running" if previous_finalizing else "ready"
        runtime._set_webspace_rebuild_status(
            webspace, status=status, pending=previous_finalizing, request_id=old_request,
            action="scenario_switch_rebuild", scenario_id=old_scenario,
            materialization={"ready": not previous_failed},
        )
        gateway_module.note_authoritative_current_scenario(webspace, old_scenario, reason="test_navigation")
    old_materialization = runtime.describe_webspace_rebuild_state(webspace).get("materialization")

    actual_resolution = []

    async def resolve(self, workspace_id, *, scenario_id, materialization_identity=None, **_kwargs):
        assert workspace_id == webspace and scenario_id == new_scenario
        actual_resolution.append(materialization_identity)
        metadata = {"materialization": {"scenario_id": new_scenario}}
        if materialization_identity is not None:
            metadata["materialization"]["identity"] = materialization_identity
            metadata["application"] = {"id": identity["application_id"],
                                       "release_digest": identity["application_release_digest"]}
        self._last_materialized_payload = {
            "webspace_id": webspace, "scenario_id": new_scenario, "source_mode": "workspace",
            "application": {"desktop": {"pageSchema": {"id": new_scenario}}},
            "catalog": {"apps": [], "widgets": []}, "installed": {"apps": [], "widgets": []},
            "desktop": {}, "webio": {}, "routing": {}, "registry": {"widgets": {}, "modals": {}},
            "skill_decls": [], "launch_surfaces": [], "scenario_ydoc_defaults": {}, "metadata": metadata,
        }

    async def seed(_store, *, ydoc, default_scenario_id, space, **_kwargs):
        assert default_scenario_id == new_scenario
        checkpoint = old_projection
        if case == "previous_home_checkpoint":
            checkpoint = dict(old_projection, scenario_id=new_scenario, navigation_id="nav:historical-home", identity=identity)
        elif case == "restart_staged_checkpoint":
            checkpoint = dict(
                old_projection, scenario_id=new_scenario, navigation_id=None, identity=identity,
                required_branches=["ui.application", "data.catalog", "data.installed", "data.desktop",
                                   "data.webio", "data.routing", "registry.merged"],
            )
        with ydoc.begin_transaction() as txn:
            ydoc.get_map("ui").set(txn, "current_scenario", new_scenario)
            if not wait_for_registry and case not in {"restart_empty_checkpoint", "restart_unprepared_registry"}:
                ydoc.get_map("runtime").set(txn, "materialization", checkpoint)
            if case == "restart_staged_checkpoint":
                # The appended document already contains the new branches.
                # Its private authority publication was lost with the process.
                ydoc.get_map("ui").set(txn, "application", {
                    "desktop": {"pageSchema": {"id": new_scenario}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                })
                for key, value in {
                    "catalog": {"apps": [], "widgets": []}, "installed": {"apps": [], "widgets": []},
                    "desktop": {}, "webio": {}, "routing": {},
                }.items():
                    ydoc.get_map("data").set(txn, key, value)
                ydoc.get_map("registry").set(txn, "merged", {"widgets": {}, "modals": {}})
        return {"scenario_id": new_scenario, "space": space, "mode": "scenario_projection",
                "current_scenario_overridden": True}

    async def write_update(_update, **_kwargs):
        if case == "newer_home":
            set_workspace_manifest(webspace, home_scenario="web_desktop")
        elif case in {"newer_navigation", "restart_newer_navigation"}:
            assert convergence.claim_navigation(webspace, "nav:newer-intent", target=convergence.NavigationTarget("web_desktop"))
        return True

    fake_store = _FakeYStore()
    monkeypatch.setattr(fake_store, "write_update", write_update, raising=False)
    if not native_checkpoint:
        monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", lambda _: fake_store)
        monkeypatch.setattr(gateway_module, "ensure_webspace_seeded_from_scenario", seed)
    monkeypatch.setattr(gateway_module, "get_scheduler", lambda: SimpleNamespace(ensure_every=lambda **_: asyncio.sleep(0)))
    monkeypatch.setattr(gateway_module, "attach_room_observers", lambda *_: None)
    monkeypatch.setattr(runtime.WebspaceScenarioRuntime, "resolve_materialized_payload_async", resolve)
    def verify_release(workspace_id, scenario_id, expectation, authority_digest, *, open_destination, **_options):
        assert (workspace_id, scenario_id) == (webspace, new_scenario)
        assert expectation.matches(identity["application_id"], identity["application_release_digest"])
        assert authority_digest == identity["runtime_authority_digest"]
        assert not open_destination
        return case != "placement_changed"

    if not native_checkpoint:
        monkeypatch.setattr(runtime, "_scenario_switch_materialization_identity",
                            lambda **_: None if case == "restart_unprepared_registry" else identity)
        monkeypatch.setattr(runtime, "_verify_expected_scenario_release", verify_release)
    if checkpoint_race:
        verify_native_release = runtime._verify_expected_scenario_release

        def verify_before_later_selection(*args, **kwargs):
            assert verify_native_release(*args, **kwargs)
            if case == "restart_native_bound_newer_open":
                assert convergence.claim_navigation(webspace, "nav:newer-intent",
                                                    target=convergence.NavigationTarget("web_desktop"))
            else:
                set_workspace_manifest(webspace, home_scenario="web_desktop", ui_overlay_json={})
            return True

        monkeypatch.setattr(runtime, "_verify_expected_scenario_release", verify_before_later_selection)
    server = gateway_module.WorkspaceWebsocketServer(auto_clean_rooms=False)
    monkeypatch.setattr(server, "start_room", lambda _: asyncio.sleep(0))

    async def open_room():
        if wait_for_registry:
            loop = asyncio.get_running_loop()
            observed_unprepared = asyncio.Event()
            release_preparation = asyncio.Event()
            navigation_preparation = asyncio.create_task(release_preparation.wait())
            observations = []

            def read_identity(**_kwargs):
                observations.append(navigation_preparation.done())
                loop.call_soon_threadsafe(observed_unprepared.set)
                return identity if observations[-1] and not missing_edition else None

            monkeypatch.setattr(runtime, "_scenario_switch_materialization_identity", read_identity)
            attachment = asyncio.create_task(server.get_room(webspace, navigation_preparation=navigation_preparation))
            try:
                await asyncio.wait_for(observed_unprepared.wait(), timeout=5.0)
                assert observations == [False]
                assert webspace not in server.rooms and not attachment.done()
                assert not actual_resolution
            finally:
                release_preparation.set()
                await navigation_preparation
            if missing_edition:
                with pytest.raises(gateway_module.BrowserControlBusy, match="workspace_selection_projection_pending"):
                    await attachment
                assert observations == [False, True]
                assert webspace not in server.rooms
                assert convergence.snapshot(webspace).get("generation") is None
                return
            room = await attachment
            assert observations == [False, True]
        if native_checkpoint:
            from adaos.services.yjs.store import evict_ystore_for_webspace, get_ystore_for_webspace, ystore_write_metadata

            prior = y_py.YDoc()
            with prior.begin_transaction() as txn:
                prior.get_map("ui").set(txn, "current_scenario", old_scenario)
                prior.get_map("ui").set(txn, "scenarios", {
                    new_scenario: {"application": {"desktop": {"pageSchema": {"id": new_scenario}}}},
                })
                prior.get_map("data").set(txn, "scenarios", {new_scenario: {"catalog": {"apps": [], "widgets": []}}})
                if bound_checkpoint:
                    prior.get_map("runtime").set(txn, "materialization", y_py.YMap({
                        **old_projection,
                        "identity": y_py.YMap(old_projection["identity"]),
                        "required_branches": y_py.YArray(old_projection["required_branches"]),
                    }))
                    prior.get_map("ui").set(txn, "application", {
                        "desktop": {"pageSchema": {"id": old_scenario}},
                        "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                    })
                    data = prior.get_map("data")
                    for branch in ("catalog", "installed", "desktop", "webio", "routing"):
                        data.set(txn, branch, {})
                    prior.get_map("registry").set(txn, "merged", {})
                    prior.get_map("runtime").set(txn, "bootstrap", {
                        "ready": True, "scenario_id": old_scenario, "stage": "room_bootstrap_ready",
                    })
                else:
                    prior.get_map("runtime").set(txn, "materialization", old_projection)
            store = get_ystore_for_webspace(webspace)
            async with ystore_write_metadata(root_names=["ui", "runtime"], source="test.previous_home",
                                             owner="core:yjs_gateway", channel="core.yjs.gateway.bootstrap", governed=True):
                saved = await store.replace_snapshot_update(y_py.encode_state_as_update(prior),
                                                            state_vector=y_py.encode_state_vector(prior),
                                                            persist_snapshot=True, notify=False)
            assert saved["ok"]
            await evict_ystore_for_webspace(webspace, store=store, persist_snapshot=False, compact_runtime=False)
        if checkpoint_race or case in {
            "newer_home", "newer_navigation", "placement_changed", "restart_newer_navigation", "restart_unprepared_registry",
        }:
            with pytest.raises(gateway_module.BrowserControlBusy, match="workspace_selection_projection_pending"):
                await server.get_room(webspace)
            assert webspace not in server.rooms
            assert convergence.snapshot(webspace).get("generation") == (None if restarted else old_projection["generation"])
            if case in {"newer_navigation", "restart_newer_navigation", "restart_native_bound_newer_open"}:
                assert convergence.navigation_is_current(webspace, "nav:newer-intent")
            elif case == "restart_native_bound_newer_home":
                from adaos.services.workspaces.index import observe_workspace_manifest

                current = observe_workspace_manifest(webspace)
                assert current.effective_home_scenario == "web_desktop"
                assert current.current_scenario_overlay is None
            elif not restarted:
                assert convergence.navigation_is_current(webspace, old_request)
            return
        if case == "restart_native_bound_writer_busy":
            import sqlite3

            with sqlite3.connect(state / "adaos.db", isolation_level=None) as external_writer:
                external_writer.execute("BEGIN IMMEDIATE")
                try:
                    room = await server.get_room(webspace)
                finally:
                    external_writer.rollback()
        elif not wait_for_registry:
            room = await server.get_room(webspace)
        try:
            assert gateway_module._room_current_scenario(room.ydoc) == new_scenario
            projected = convergence.snapshot(webspace)
            if current_checkpoint:
                assert projected["generation"] == old_projection["generation"]
                assert projected["navigation_id"] == old_request
                assert room._restored_scenario_for_origin == new_scenario
                return
            assert projected["identity"]["runtime_authority_digest"] == identity["runtime_authority_digest"]
            launch = runtime.observe_invocation_materialization(webspace, projected["generation"], new_scenario)
            assert launch.application_id == identity["application_id"]
            assert launch.application_release_digest == identity["application_release_digest"]
            assert not projected["navigation_id"]
            assert convergence.navigation_request_projected(webspace, old_request) == (not restarted and not previous_failed)
            assert not convergence.navigation_is_current(webspace, old_request)
            if previous_failed or previous_finalizing:
                # Re-observing identical document bytes retains the private
                # handoff, while a later invalidation still fences invocation.
                convergence.publish(webspace, projected)
                assert runtime.observe_invocation_materialization(webspace, projected["generation"], new_scenario) == launch
                runtime._set_webspace_rebuild_status(webspace, status="invalidated", pending=True)
                with pytest.raises(InvocationAdmissionError, match="materialization_rebuilding"):
                    runtime.observe_invocation_materialization(webspace, projected["generation"], new_scenario)
        finally:
            await gateway_module._release_room_refs(webspace, room)
            server.rooms.pop(webspace, None)
            gateway_module._YROOM_LIFECYCLE.pop(webspace, None)
        if native_checkpoint:
            await evict_ystore_for_webspace(webspace, persist_snapshot=False, compact_runtime=False)
            store = get_ystore_for_webspace(webspace)
            persisted = y_py.YDoc()
            try:
                await store.apply_updates(persisted)
                contract = persisted.get_map("runtime").get("materialization")
                assert gateway_module._room_branch_get(contract, "scenario_id") == new_scenario
                persisted_identity = gateway_module._room_branch_get(contract, "identity")
                assert gateway_module._room_branch_get(persisted_identity, "runtime_authority_digest") == identity["runtime_authority_digest"]
            finally:
                await evict_ystore_for_webspace(webspace, store=store, persist_snapshot=False, compact_runtime=False)

    asyncio.run(open_room())
    assert actual_resolution == (
        [] if current_checkpoint or checkpoint_race or missing_edition or case == "restart_unprepared_registry" else [identity]
    )
    assert runtime.describe_webspace_rebuild_state(webspace).get("materialization") == old_materialization


def test_prewarm_live_webspace_room_hands_native_room_to_gateway_owner_loop(
    monkeypatch,
) -> None:
    owner_loop = asyncio.new_event_loop()
    owner_ready = threading.Event()
    owner_thread_id: list[int] = []
    opened_on_thread: list[int] = []

    class _FakeRoom:
        _adaos_open_ready = True

    class _FakeServer:
        def __init__(self) -> None:
            self.rooms: dict[str, object] = {}

        async def get_room(self, name: str) -> object:
            opened_on_thread.append(threading.get_ident())
            room = self.rooms.setdefault(name, _FakeRoom())
            return room

    def _run_owner() -> None:
        asyncio.set_event_loop(owner_loop)
        owner_thread_id.append(threading.get_ident())
        owner_ready.set()
        owner_loop.run_forever()

    owner_thread = threading.Thread(target=_run_owner, daemon=True)
    owner_thread.start()
    assert owner_ready.wait(timeout=2.0)
    fake_server = _FakeServer()
    monkeypatch.setattr(gateway_module, "y_server", fake_server)
    monkeypatch.setattr(gateway_module, "_y_server_started", True)
    monkeypatch.setattr(gateway_module, "_GATEWAY_SNAPSHOT_OWNER_LOOP", owner_loop)
    monkeypatch.setattr(
        gateway_module,
        "_GATEWAY_SNAPSHOT_OWNER_THREAD_ID",
        owner_thread_id[0],
    )
    try:
        result = asyncio.run(
            gateway_module.prewarm_live_webspace_room(
                "desktop-dev",
                timeout_s=2.0,
            )
        )
    finally:
        owner_loop.call_soon_threadsafe(owner_loop.stop)
        owner_thread.join(timeout=2.0)
        owner_loop.close()

    assert result["ok"] is True
    assert result["ready"] is True
    assert result["webspace_id"] == "desktop-dev"
    assert result["already_present"] is False
    assert result["owner_handoff_mode"] == "threadsafe_owner_loop"
    assert opened_on_thread == owner_thread_id


def test_prewarm_live_webspace_room_is_offline_tooling_safe(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_y_server_started", False)

    result = asyncio.run(
        gateway_module.prewarm_live_webspace_room("desktop-dev")
    )

    assert result == {
        "ok": True,
        "ready": True,
        "webspace_id": "desktop-dev",
        "owner_handoff_mode": "gateway_not_started",
        "already_present": False,
        "duration_ms": 0,
        "skipped": "y_server_not_started",
    }


def test_reset_live_webspace_room_releases_refs_and_requests_compaction(monkeypatch) -> None:
    class _FakeRoom:
        def __init__(self) -> None:
            self.ydoc = object()
            self.ystore = _FakeYStore()
            self._loop = object()
            self._thread_id = threading.get_ident()
            self.ready = object()
            self.log = object()
            self.stop_calls = 0

        async def stop(self) -> None:
            self.stop_calls += 1

    async def _fake_close(_webspace_id: str, *, code: int = 1012, reason: str = "webspace_reload") -> int:  # noqa: ARG001
        return 0

    async def _fake_close_webrtc(_webspace_id: str, *, reason: str = "webspace_reload") -> int:  # noqa: ARG001
        return 2

    async def _fake_route_reset(*, reason: str = "route_reset", notify_browser: bool = True) -> dict[str, object]:  # noqa: ARG001
        return {"ok": True, "closed_tunnels": 1, "notify_browser": notify_browser, "reason": reason}

    room = _FakeRoom()
    backup_jobs_deleted: list[str] = []

    async def _fake_delete(name: str) -> None:
        backup_jobs_deleted.append(name)

    async def _fake_evict_ystore_for_webspace(
        webspace_id: str,
        *,
        store=None,
        persist_snapshot: bool = True,
        compact_runtime: bool = True,
        backup_kind: str = "evict",
        delete_snapshot: bool = False,
    ) -> dict[str, object]:
        assert webspace_id == "gateway-room-reset"
        assert store is room.ystore
        assert persist_snapshot is True
        assert compact_runtime is True
        assert delete_snapshot is False
        return {
            "ok": True,
            "webspace_id": webspace_id,
            "ystore_found": True,
            "persisted": True,
            "backup_skipped": False,
            "released_update_entries": 3,
            "released_update_bytes": 128,
        }

    gateway_module.y_server.rooms["gateway-room-reset"] = room
    gateway_module._room_locks["gateway-room-reset"] = asyncio.Lock()

    monkeypatch.setattr(gateway_module, "close_webspace_yws_connections", _fake_close)
    monkeypatch.setattr(gateway_module, "close_webspace_webrtc_peers", _fake_close_webrtc)
    monkeypatch.setattr(gateway_module, "reset_hub_route_runtime", _fake_route_reset)
    monkeypatch.setattr(gateway_module, "evict_ystore_for_webspace", _fake_evict_ystore_for_webspace)
    monkeypatch.setattr(gateway_module, "get_scheduler", lambda: SimpleNamespace(delete=_fake_delete))
    result = asyncio.run(gateway_module.reset_live_webspace_room("gateway-room-reset", prewarm_after_reset=False))

    assert gateway_module.y_server.rooms.get("gateway-room-reset") is None
    assert gateway_module._room_locks.get("gateway-room-reset") is None
    assert room.stop_calls == 1
    assert room.ystore is None
    assert room.ydoc is None
    assert result["room_dropped"] is True
    assert result["room_stopped"] is True
    assert result["ystore_stopped"] is True
    assert result["ystore_evicted"] is True
    assert result["ystore_snapshot_persisted"] is True
    assert result["scheduler_job_deleted"] is True
    assert result["closed_webrtc_peers"] == 2
    assert result["route_reset"]["skipped"] == "route_reset_disabled"
    assert result["runtime_compaction_requested"] is True
    assert result["room_refs_released"] is True
    assert result["owner_handoff_mode"] == "direct_owner_thread"
    assert result["prewarm_after_reset"] is False
    assert backup_jobs_deleted == ["ystores.backup.gateway-room-reset"]


def test_reset_live_webspace_room_releases_ydoc_on_owner_thread(monkeypatch) -> None:
    webspace_id = "gateway-room-owner-thread"
    owner_loop = asyncio.new_event_loop()
    owner_ready = threading.Event()
    ydoc_released = threading.Event()
    owner_state: dict[str, object] = {}

    class _OwnedYDoc:
        def __del__(self) -> None:
            owner_state["released_thread_id"] = threading.get_ident()
            ydoc_released.set()

    class _Room:
        def __init__(self) -> None:
            self.ydoc = _OwnedYDoc()
            self.ystore = None
            self.clients = []
            self._loop = owner_loop
            self._thread_id = threading.get_ident()

        def stop(self) -> None:
            return None

    def _run_owner_loop() -> None:
        asyncio.set_event_loop(owner_loop)
        room = _Room()
        owner_state["thread_id"] = threading.get_ident()
        gateway_module.y_server.rooms[webspace_id] = room
        owner_ready.set()
        owner_loop.run_forever()
        owner_loop.close()

    async def _zero(*args, **kwargs) -> int:  # noqa: ANN002, ANN003, ARG001
        return 0

    async def _delete(_name: str) -> None:
        return None

    monkeypatch.setattr(gateway_module, "close_webspace_yws_connections", _zero)
    monkeypatch.setattr(gateway_module, "close_webspace_webrtc_peers", _zero)
    monkeypatch.setattr(gateway_module, "get_scheduler", lambda: SimpleNamespace(delete=_delete))

    owner_thread = threading.Thread(target=_run_owner_loop, daemon=True)
    owner_thread.start()
    assert owner_ready.wait(timeout=2.0)
    try:
        result = asyncio.run(
            gateway_module.reset_live_webspace_room(
                webspace_id,
                reset_route_runtime=False,
                prewarm_after_reset=False,
            )
        )
        assert ydoc_released.wait(timeout=2.0)
        assert result["room_refs_released"] is True
        assert result["owner_handoff_mode"] == "threadsafe_owner_loop"
        assert owner_state["released_thread_id"] == owner_state["thread_id"]
    finally:
        gateway_module.y_server.rooms.pop(webspace_id, None)
        owner_loop.call_soon_threadsafe(owner_loop.stop)
        owner_thread.join(timeout=2.0)


def test_yws_tracking_cancels_pending_idle_room_reset(monkeypatch) -> None:
    gateway_module.y_server.rooms["idle-room"] = object()
    gateway_module._IDLE_ROOM_RESET_TASKS.clear()
    gateway_module._ACTIVE_EVENTS_WS_WEBSPACES.clear()

    reset_calls: list[tuple[str, str]] = []

    async def _fake_reset(webspace_id: str, *, close_reason: str = "webspace_reload") -> dict[str, object]:
        reset_calls.append((webspace_id, close_reason))
        return {"ok": True}

    monkeypatch.setattr(gateway_module, "_IDLE_ROOM_EVICT_SEC", 0.05)
    monkeypatch.setattr(gateway_module, "reset_live_webspace_room", _fake_reset)
    monkeypatch.setattr(gateway_module, "_active_webrtc_peer_total_for_webspace", lambda _webspace_id: 0)

    async def _exercise() -> None:
        websocket = SimpleNamespace(query_params={"dev": "dev-1"})
        gateway_module._track_yws_connection("idle-room", websocket, device_id="dev-1")
        gateway_module._untrack_yws_connection("idle-room", websocket)
        gateway_module._track_yws_connection("idle-room", websocket, device_id="dev-1")
        await asyncio.sleep(0.08)

    asyncio.run(_exercise())

    assert reset_calls == []
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._ACTIVE_EVENTS_WS_WEBSPACES.clear()
    gateway_module._IDLE_ROOM_RESET_TASKS.clear()
    gateway_module.y_server.rooms.clear()


def test_live_webspace_room_ready_requires_completed_open_and_optional_transport(monkeypatch) -> None:
    webspace_id = "room-readiness-probe"
    gateway_module.y_server.rooms.pop(webspace_id, None)
    monkeypatch.setattr(gateway_module, "_y_server_started", False)
    assert gateway_module.live_webspace_room_ready(webspace_id, require_transport=True) is True

    monkeypatch.setattr(gateway_module, "_y_server_started", True)
    assert gateway_module.live_webspace_room_ready(webspace_id) is False
    room = SimpleNamespace(_adaos_open_ready=False)
    gateway_module.y_server.rooms[webspace_id] = room
    try:
        assert gateway_module.live_webspace_room_ready(webspace_id) is False
        room._adaos_open_ready = True
        monkeypatch.setattr(
            gateway_module,
            "_webspace_has_live_transports",
            lambda target: target == webspace_id,
        )
        assert gateway_module.live_webspace_room_ready(webspace_id) is True
        assert gateway_module.live_webspace_room_ready(webspace_id, require_transport=True) is True
    finally:
        gateway_module.y_server.rooms.pop(webspace_id, None)


def test_idle_room_reset_preserves_room_for_active_events_ws(monkeypatch) -> None:
    webspace_id = "idle-room-events-ws"
    websocket = object()
    gateway_module.y_server.rooms[webspace_id] = object()
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._ACTIVE_EVENTS_WS_WEBSPACES.clear()
    gateway_module._IDLE_ROOM_RESET_TASKS.clear()
    reset_calls: list[str] = []

    async def _fake_reset(target: str, **_kwargs) -> dict[str, object]:
        reset_calls.append(target)
        return {"ok": True}

    monkeypatch.setattr(gateway_module, "_IDLE_ROOM_EVICT_SEC", 0.02)
    monkeypatch.setattr(gateway_module, "reset_live_webspace_room", _fake_reset)
    monkeypatch.setattr(gateway_module, "_active_webrtc_peer_total_for_webspace", lambda _webspace_id: 0)

    async def _exercise() -> None:
        gateway_module._track_events_ws_connection(webspace_id, websocket)
        assert gateway_module._schedule_idle_room_reset(webspace_id) is True
        await asyncio.sleep(0.06)

    asyncio.run(_exercise())

    assert reset_calls == []
    assert gateway_module._active_events_ws_connection_total_for_webspace(webspace_id) == 1
    gateway_module._ACTIVE_EVENTS_WS_WEBSPACES.clear()
    gateway_module._IDLE_ROOM_RESET_TASKS.clear()
    gateway_module.y_server.rooms.clear()


def test_idle_room_reset_evicts_without_prewarm_or_route_reset(monkeypatch) -> None:
    gateway_module.y_server.rooms["idle-room-evict"] = object()
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._ACTIVE_EVENTS_WS_WEBSPACES.clear()
    gateway_module._IDLE_ROOM_RESET_TASKS.clear()

    reset_calls: list[dict[str, object]] = []

    async def _fake_reset(
        webspace_id: str,
        *,
        close_reason: str = "webspace_reload",
        reset_route_runtime: bool = True,
        prewarm_after_reset: bool | None = None,
    ) -> dict[str, object]:
        reset_calls.append(
            {
                "webspace_id": webspace_id,
                "close_reason": close_reason,
                "reset_route_runtime": reset_route_runtime,
                "prewarm_after_reset": prewarm_after_reset,
            }
        )
        return {"ok": True}

    monkeypatch.setattr(gateway_module, "_IDLE_ROOM_EVICT_SEC", 0.02)
    monkeypatch.setattr(gateway_module, "reset_live_webspace_room", _fake_reset)
    monkeypatch.setattr(gateway_module, "_active_webrtc_peer_total_for_webspace", lambda _webspace_id: 0)

    async def _exercise() -> None:
        assert gateway_module._schedule_idle_room_reset("idle-room-evict") is True
        await asyncio.sleep(0.06)

    asyncio.run(_exercise())

    assert reset_calls == [
        {
            "webspace_id": "idle-room-evict",
            "close_reason": "idle_room_eviction",
            "reset_route_runtime": False,
            "prewarm_after_reset": False,
        }
    ]
    gateway_module._IDLE_ROOM_RESET_TASKS.clear()
    gateway_module.y_server.rooms.clear()


def test_stop_y_server_does_not_prewarm_rooms_or_reset_route(monkeypatch) -> None:
    key = "gateway-shutdown-no-prewarm"
    gateway_module.y_server.rooms[key] = object()
    reset_calls: list[dict[str, object]] = []

    async def _fake_reset(
        webspace_id: str,
        *,
        close_reason: str = "webspace_reload",
        reset_route_runtime: bool = True,
        prewarm_after_reset: bool | None = None,
    ) -> dict[str, object]:
        reset_calls.append(
            {
                "webspace_id": webspace_id,
                "close_reason": close_reason,
                "reset_route_runtime": reset_route_runtime,
                "prewarm_after_reset": prewarm_after_reset,
            }
        )
        gateway_module.y_server.rooms.pop(webspace_id, None)
        return {"ok": True}

    monkeypatch.setattr(gateway_module, "reset_live_webspace_room", _fake_reset)
    monkeypatch.setattr(gateway_module, "_y_server_started", True)
    monkeypatch.setattr(gateway_module, "_y_server_task", None)

    asyncio.run(gateway_module.stop_y_server())

    assert reset_calls == [
        {
            "webspace_id": key,
            "close_reason": "y_server_shutdown",
            "reset_route_runtime": False,
            "prewarm_after_reset": False,
        }
    ]


def test_gateway_transport_snapshot_reports_room_diagnostics(monkeypatch) -> None:
    class _FakeStatsStream:
        def __init__(self, *, buffer_used: int, waiting_send: int, waiting_receive: int) -> None:
            self._buffer_used = buffer_used
            self._waiting_send = waiting_send
            self._waiting_receive = waiting_receive

        def statistics(self):
            return SimpleNamespace(
                current_buffer_used=self._buffer_used,
                max_buffer_size=65536,
                open_send_streams=1,
                open_receive_streams=1,
                tasks_waiting_send=self._waiting_send,
                tasks_waiting_receive=self._waiting_receive,
            )

    class _Started:
        def is_set(self) -> bool:
            return True

    class _FakeRoom:
        def __init__(self) -> None:
            self.ydoc = object()
            self.ystore = object()
            self.clients = [object(), object()]
            self._ready = True
            self._started = _Started()
            self._task_group = object()
            self._update_send_stream = _FakeStatsStream(buffer_used=5, waiting_send=2, waiting_receive=1)
            self._update_receive_stream = _FakeStatsStream(buffer_used=5, waiting_send=2, waiting_receive=1)

        def _diag_snapshot(self):
            return {
                "effective_initial_replay_total": 1,
                "effective_initial_replay_bytes": 512,
                "effective_initial_replay_skip_total": 2,
                "effective_initial_replay_dedupe_total": 3,
                "effective_initial_replay_last_reason": "malformed_preflight",
            }

    key = "gateway-room-debug"
    room = _FakeRoom()
    monkeypatch.setitem(gateway_module.y_server.rooms, key, room)
    monkeypatch.setattr(gateway_module, "_YROOM_LIFECYCLE", {})
    gateway_module._mark_room_created(key, room)
    gateway_module._mark_room_open(
        key,
        room,
        created=True,
        open_total_ms=12.5,
        seed_result={
            "used_provided_ydoc": True,
            "mode": "scenario_projection",
            "persisted_via": "diff",
            "apply_updates_ms": 3.0,
            "total_ms": 6.0,
            "room_resolver_timings_ms": {"worker": 1.5, "total": 2.0},
            "room_payload_apply_timings_ms": {"branch_apply": 2.5, "total": 3.0},
        },
    )
    bootstrap_attempt_id = gateway_module._mark_room_bootstrap_started(key, yws_attempt_id="yws-test-1")
    gateway_module._mark_room_bootstrap_step(key, bootstrap_attempt_id, "seed_from_scenario")
    gateway_module._mark_room_bootstrap_step_finished(
        key,
        bootstrap_attempt_id,
        "seed_from_scenario",
        duration_ms=4.25,
    )
    gateway_module._mark_room_bootstrap_finished(key, bootstrap_attempt_id, state="ready")
    gateway_module._mark_room_reset(
        key,
        close_reason="manual_test",
        room=room,
        room_dropped=False,
        closed_connections=1,
        closed_webrtc_peers=2,
    )

    snapshot = gateway_module.gateway_transport_snapshot()
    room_info = snapshot["rooms"][key]
    transport = snapshot["transports"]["yws"]

    assert room_info["active"] is True
    assert room_info["generation"] == 1
    assert room_info["client_total"] == 2
    assert room_info["cold_open_total"] == 1
    assert room_info["single_pass_bootstrap_total"] == 1
    assert room_info["bootstrap_total"] == 1
    assert room_info["bootstrap_success_total"] == 1
    assert room_info["last_bootstrap_attempt_id"] == bootstrap_attempt_id
    assert room_info["last_bootstrap_yws_attempt_id"] == "yws-test-1"
    assert room_info["last_bootstrap_state"] == "ready"
    assert room_info["last_bootstrap_step"] == "seed_from_scenario"
    assert room_info["last_bootstrap_step_timings_ms"] == {"seed_from_scenario": 4.25}
    assert room_info["bootstrap_stuck"] is False
    assert room_info["last_open_mode"] == "cold_open"
    assert room_info["last_open_bootstrap_mode"] == "scenario_projection"
    assert room_info["last_open_resolver_timings_ms"] == {"worker": 1.5, "total": 2.0}
    assert room_info["last_open_payload_apply_timings_ms"] == {"branch_apply": 2.5, "total": 3.0}
    assert room_info["update_send_stream"]["current_buffer_used"] == 5
    assert room_info["update_send_stream"]["tasks_waiting_send"] == 2
    assert room_info["diagnostic"]["effective_initial_replay_total"] == 1
    assert room_info["diagnostic"]["effective_initial_replay_bytes"] == 512
    assert room_info["diagnostic"]["effective_initial_replay_skip_total"] == 2
    assert room_info["diagnostic"]["effective_initial_replay_dedupe_total"] == 3
    assert room_info["diagnostic"]["effective_initial_replay_last_reason"] == "malformed_preflight"
    assert room_info["last_reset_reason"] == "manual_test"
    assert room_info["last_reset_closed_webrtc_peers"] == 2
    assert transport["active_room_total"] >= 1
    assert transport["room_generation_max"] >= 1
    assert transport["room_cold_open_total"] >= 1
    assert transport["room_single_pass_bootstrap_total"] >= 1
    assert transport["room_bootstrap_total"] >= 1
    assert transport["room_bootstrap_success_total"] >= 1
    assert transport["update_stream_buffer_used_total"] >= 5


def test_gateway_transport_snapshot_does_not_retain_live_ydoc_on_worker(capfd) -> None:
    entered_snapshot = threading.Event()
    release_snapshot = threading.Event()

    class _BlockingStore:
        def runtime_snapshot(self, *, now_ts: float) -> dict[str, int]:  # noqa: ARG002
            entered_snapshot.set()
            assert release_snapshot.wait(timeout=5.0)
            return {}

    class _Room:
        def __init__(self, ydoc) -> None:
            self.ydoc = ydoc
            self.ystore = _BlockingStore()
            self.clients = []

        def _diag_snapshot(self) -> dict[str, object]:
            return {}

    key = "gateway-worker-snapshot-thread-affinity"
    ydoc = y_py.YDoc()
    room = _Room(ydoc)
    gateway_module.y_server.rooms[key] = room
    gateway_module._mark_room_created(key, room)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            snapshot_future = pool.submit(gateway_module.gateway_transport_snapshot)
            assert entered_snapshot.wait(timeout=5.0)

            # Room teardown owns this mutation and final YDoc reference release
            # on the event-loop thread. The worker must only retain plain data.
            room.ydoc = None
            del ydoc
            gc.collect()
            release_snapshot.set()
            snapshot = snapshot_future.result(timeout=5.0)

        gc.collect()
        room_snapshot = snapshot["rooms"][key]
        assert room_snapshot["ydoc_object_id"] is not None
        assert "dropped on another thread" not in capfd.readouterr().err
    finally:
        release_snapshot.set()
        room.ydoc = None
        gateway_module.y_server.rooms.pop(key, None)
        gateway_module._YROOM_LIFECYCLE.pop(key, None)
        gc.collect()


def test_gateway_transport_snapshot_hands_room_introspection_to_owner_thread(monkeypatch) -> None:
    inspected_on: list[int] = []

    class _Room:
        def __init__(self) -> None:
            self.ydoc = y_py.YDoc()
            self.ystore = None
            self.clients = []

        def _diag_snapshot(self) -> dict[str, object]:
            inspected_on.append(threading.get_ident())
            return {}

    key = "gateway-owner-thread-snapshot"
    room = _Room()
    gateway_module.y_server.rooms[key] = room
    gateway_module._mark_room_created(key, room)
    monkeypatch.setattr(gateway_module, "_GATEWAY_SNAPSHOT_OWNER_THREAD_ID", None)
    monkeypatch.setattr(gateway_module, "_GATEWAY_SNAPSHOT_OWNER_LOOP", None)

    async def _exercise() -> tuple[int, dict[str, object]]:
        owner_thread_id = threading.get_ident()
        gateway_module._GATEWAY_SNAPSHOT_OWNER_THREAD_ID = owner_thread_id
        gateway_module._GATEWAY_SNAPSHOT_OWNER_LOOP = asyncio.get_running_loop()
        snapshot = await asyncio.to_thread(gateway_module.gateway_transport_snapshot)
        return owner_thread_id, snapshot

    try:
        owner_thread_id, snapshot = asyncio.run(_exercise())
        assert inspected_on == [owner_thread_id]
        assert snapshot["rooms"][key]["ydoc_object_id"] is not None
    finally:
        room.ydoc = None
        gateway_module.y_server.rooms.pop(key, None)
        gateway_module._YROOM_LIFECYCLE.pop(key, None)
        gc.collect()


def test_gateway_transport_snapshot_sanitizes_owner_failure_before_worker_handoff(monkeypatch) -> None:
    owner_thread_ids: list[int] = []
    monkeypatch.setattr(
        gateway_module,
        "_GATEWAY_SNAPSHOT_CACHE",
        {
            "transports": {"yws": {"ready": True}},
            "rooms": {},
            "updated_at": 100.0,
        },
    )

    def _fail_snapshot(*, now_ts=None):  # noqa: ARG001
        owner_thread_ids.append(threading.get_ident())
        raise RuntimeError("synthetic owner snapshot failure")

    monkeypatch.setattr(gateway_module, "_build_gateway_transport_snapshot", _fail_snapshot)

    async def _exercise() -> tuple[int, dict[str, object]]:
        owner_thread_id = threading.get_ident()
        gateway_module._GATEWAY_SNAPSHOT_OWNER_THREAD_ID = owner_thread_id
        gateway_module._GATEWAY_SNAPSHOT_OWNER_LOOP = asyncio.get_running_loop()
        snapshot = await asyncio.to_thread(
            gateway_module.gateway_transport_snapshot,
            now_ts=105.0,
        )
        return owner_thread_id, snapshot

    owner_thread_id, snapshot = asyncio.run(_exercise())

    assert owner_thread_ids == [owner_thread_id]
    assert snapshot["snapshot_mode"] == "cached"
    assert snapshot["snapshot_age_s"] == 5.0
    assert "_owner_snapshot_error" not in snapshot


def test_gateway_transport_snapshot_prefers_cached_data_off_owner(monkeypatch) -> None:
    class _OwnerLoop:
        @staticmethod
        def is_running() -> bool:
            return True

        @staticmethod
        def is_closed() -> bool:
            return False

    owner_loop = _OwnerLoop()
    scheduled: list[tuple[object, float | None]] = []
    monkeypatch.setattr(
        gateway_module,
        "_GATEWAY_SNAPSHOT_OWNER_THREAD_ID",
        threading.get_ident() + 1,
    )
    monkeypatch.setattr(gateway_module, "_GATEWAY_SNAPSHOT_OWNER_LOOP", owner_loop)
    monkeypatch.setattr(
        gateway_module,
        "_GATEWAY_SNAPSHOT_CACHE",
        {
            "transports": {"command": {"ready": True}},
            "rooms": {"desktop": {"ready": True}},
            "updated_at": 100.0,
        },
    )
    monkeypatch.setattr(
        gateway_module,
        "_schedule_gateway_transport_snapshot_refresh",
        lambda loop, *, now_ts: scheduled.append((loop, now_ts)),
    )

    snapshot = gateway_module.gateway_transport_snapshot(
        now_ts=105.0,
        prefer_cached_off_owner=True,
    )

    assert scheduled == [(owner_loop, 105.0)]
    assert snapshot["snapshot_mode"] == "cached"
    assert snapshot["snapshot_age_s"] == 5.0
    assert snapshot["rooms"]["desktop"]["ready"] is True


def test_cached_gateway_snapshot_observes_current_transport_edges(monkeypatch) -> None:
    owner_loop = SimpleNamespace(is_running=lambda: True, is_closed=lambda: False)
    cached = {
        "transports": {"yws": {"active_connections": 0, "last_open_at": 0.0, "room_open_total": 1}},
        "rooms": {"desktop": {"ready": True}},
        "updated_at": 100.0,
    }
    monkeypatch.setattr(gateway_module, "_GATEWAY_SNAPSHOT_OWNER_THREAD_ID", threading.get_ident() + 1)
    monkeypatch.setattr(gateway_module, "_GATEWAY_SNAPSHOT_OWNER_LOOP", owner_loop)
    monkeypatch.setattr(gateway_module, "_GATEWAY_SNAPSHOT_CACHE", cached)
    monkeypatch.setattr(gateway_module, "_schedule_gateway_transport_snapshot_refresh", lambda *_a, **_kw: None)
    monkeypatch.setattr(gateway_module, "_TRANSPORT_STATE", {})
    monkeypatch.setattr(gateway_module, "time", SimpleNamespace(time=lambda: 104.0))
    gateway_module._transport_mark_open("yws")

    connected = gateway_module.gateway_transport_snapshot(now_ts=104.5, prefer_cached_off_owner=True)
    assert connected["transports"]["yws"]["active_connections"] == 1
    assert connected["transports"]["yws"]["last_open_ago_s"] == 0.5
    assert connected["transports"]["yws"]["room_open_total"] == 1
    assert connected["rooms"] == cached["rooms"] and connected["snapshot_age_s"] == 4.5
    assert cached["transports"]["yws"]["active_connections"] == 0

    gateway_module._transport_mark_close("yws")
    disconnected = gateway_module.gateway_transport_snapshot(now_ts=105.0, prefer_cached_off_owner=True)
    assert disconnected["transports"]["yws"]["active_connections"] == 0
    assert disconnected["transports"]["yws"]["last_close_ago_s"] == 1.0
    assert connected["transports"]["yws"]["active_connections"] == 1


@pytest.mark.parametrize("qualified", [False, True])
def test_restored_room_clears_its_marker_after_owner_qualification(monkeypatch, qualified) -> None:
    from contextlib import contextmanager
    from adaos.services import runtime_identity
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs import projection_convergence

    basis = {"generation": "previous", "navigation_fence": "nav:previous"}
    room = SimpleNamespace(_diag_room_id=lambda: "desktop", _restored_scenario_for_origin="application")

    @contextmanager
    def restore(webspace, scenario):
        assert (webspace, scenario) == ("desktop", "application")
        yield basis

    async def rebuild(webspace, **kwargs):
        assert webspace == "desktop"
        assert kwargs["refresh_basis"] is basis and kwargs["source_of_truth"] == "restored_room"
        return {"ok": qualified, "request_id": "refresh:exact"}

    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(projection_convergence, "restore_projection_origin", restore)
    monkeypatch.setattr(projection_convergence, "retained_projection_contract",
                        lambda *_: {"complete": True, "generation": "restored"} if qualified else None)
    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", rebuild)
    asyncio.run(gateway_module.DiagnosticYRoom._recover_restored_launch_origin(room, "application"))

    assert room._restored_scenario_for_origin == (None if qualified else "application")


def test_apply_materialized_payload_reports_gateway_phase_timings(monkeypatch) -> None:
    key = "gateway-phase-timings"
    update = b"phase-update"
    gateway_module.y_server.rooms[key] = SimpleNamespace(ystore=None, clients=[])
    gateway_module._LIVE_ROOM_REFRESH_PENDING.clear()
    gateway_module._LIVE_ROOM_REFRESH_RECENT.clear()

    async def _fake_apply(webspace_id, _ystore, _room, _payload, **_kwargs):
        marker = gateway_module._register_live_refresh_update(
            webspace_id,
            update,
            reason="test.materialized_payload",
            phase_timings_ms={"branch_apply": 2.5},
        )
        gateway_module._record_live_refresh_observer_broadcast_for_key(
            gateway_module._live_refresh_update_key(webspace_id, update),
            update=b"observer-delta",
            client_count=1,
            exact_update_match=False,
        )
        gateway_module._record_live_refresh_client_send(
            gateway_module._live_refresh_update_key(webspace_id, update),
            elapsed_ms=0.5,
        )
        return update, "direct_owner_context", {
            "ok": True,
            "ready": True,
            "snapshot": {"ready": True},
            "phase_timings_ms": {"branch_apply": 2.5, "owner_handoff": 0.0},
            "broadcast_diagnostics": marker,
        }

    monkeypatch.setattr(gateway_module, "_apply_room_materialized_payload_on_owner_loop", _fake_apply)
    monkeypatch.setattr(gateway_module, "_LIVE_ROOM_REFRESH_CLIENT_SYNC_WAIT_MS", 5.0)

    result = asyncio.run(
        gateway_module.apply_materialized_payload_to_live_room(
            key,
            reason="test_refresh",
            materialized_payload={"ui": {"application": {}}},
        )
    )

    assert result["ok"] is True
    assert result["materialized_payload_applied"] is True
    assert result["phase_timings_ms"]["room_lookup"] >= 0.0
    assert result["phase_timings_ms"]["materialized_owner_apply"] >= 0.0
    assert result["phase_timings_ms"]["client_sync_wait"] >= 0.0
    assert "observer_broadcast" in result["phase_timings_ms"]
    assert "client_sync" in result["phase_timings_ms"]
    assert result["broadcast_diagnostics"]["client_sync_done"] is True
    assert result["broadcast_diagnostics"]["observer_exact_update_match"] is False
    assert result["broadcast_diagnostics"]["observer_update_bytes"] == len(b"observer-delta")

    gateway_module.y_server.rooms.pop(key, None)
    gateway_module._YROOM_LIFECYCLE.clear()


def test_materialized_payload_without_transport_commits_in_worker_without_room(monkeypatch) -> None:
    key = "gateway-detached-materialized"
    gateway_module.y_server.rooms.pop(key, None)
    gateway_module._room_locks.pop(key, None)
    worker_threads: list[int] = []
    get_room_calls: list[str] = []

    def _fake_detached(webspace_id, payload, **_kwargs):
        assert webspace_id == key
        assert payload["scenario_id"] == "media_center"
        worker_threads.append(threading.get_ident())
        return b"detached-update", {
            "ok": True,
            "ready": True,
            "committed_scenario": "media_center",
            "worker_thread_id": threading.get_ident(),
            "apply_summary": {"changed_branches": 1},
        }

    async def _unexpected_get_room(name: str):
        get_room_calls.append(name)
        raise AssertionError("detached refresh must not create a YRoom")

    monkeypatch.setattr(gateway_module, "_webspace_has_live_transports", lambda _key: False)
    monkeypatch.setattr(gateway_module, "_apply_materialized_payload_detached_sync", _fake_detached)
    monkeypatch.setattr(gateway_module.y_server, "get_room", _unexpected_get_room)

    async def _exercise() -> tuple[int, dict[str, object]]:
        owner_thread = threading.get_ident()
        result = await gateway_module.apply_materialized_payload_to_live_room(
            key,
            {"scenario_id": "media_center", "ui": {"current_scenario": "media_center"}},
            reason="scenario_switch_rebuild",
        )
        return owner_thread, result

    try:
        owner_thread, result = asyncio.run(_exercise())
        assert result["ok"] is True
        assert result["mode"] == "detached_no_live_transport"
        assert result["room_present"] is False
        assert result["room_created"] is False
        assert result["materialized_payload_applied"] is True
        assert result["materialized_payload_update_bytes"] == len(b"detached-update")
        assert result["thread_handoff"] == "detached_worker"
        assert worker_threads and worker_threads[0] != owner_thread
        assert get_room_calls == []
    finally:
        gateway_module._room_locks.pop(key, None)
        gateway_module._AUTHORITATIVE_SCENARIO_LEASES.pop(key, None)


@pytest.mark.parametrize("outcome", ["accepted", "superseded", "cancelled", "write_failed", "bound_accepted", "bound_stale"])
def test_exact_detached_navigation_stages_without_writing_or_publishing(monkeypatch, outcome):
    from contextlib import contextmanager
    import y_py as Y
    from adaos.services.scenario import webspace_runtime as runtime
    from adaos.services.workspaces import index as workspace_index
    from adaos.services.yjs import doc as document_service, projection_convergence as convergence
    from adaos.domain.application import ApplicationReleaseExpectation

    key = f"gateway-exact-detached-{outcome}"
    target = "applications"
    request = f"nav:detached-{outcome}"
    convergence.publish(key, {
        "generation": "prior", "scenario_id": "web_desktop", "payload_hash": "prior-hash",
        "complete": True, "navigation_id": "nav:prior",
    })
    workspace_index.ensure_workspace(key)
    workspace_index.set_workspace_manifest(key, home_scenario="web_desktop")
    workspace_index.set_workspace_current_scenario_overlay(key, "web_desktop")
    expectation = ApplicationReleaseExpectation("applications", "sha256:" + "a" * 64) if outcome.startswith("bound_") else None
    assert convergence.claim_navigation(key, request, target=convergence.NavigationTarget(target, release_expectation=expectation))
    runtime._set_webspace_rebuild_status(
        key, status="running", pending=True, request_id=request, scenario_id=target,
        materialization=runtime._pending_materialization_snapshot(key, scenario_id=target, snapshot_source="fixture"),
    )
    gateway_module.y_server.rooms.pop(key, None)
    gateway_module._room_locks.pop(key, None)
    gateway_module.note_authoritative_current_scenario(key, "web_desktop", reason="prior")
    monkeypatch.setattr(gateway_module, "_webspace_has_live_transports", lambda _: False)
    resolved = runtime.WebspaceResolverOutputs(
        webspace_id=key, scenario_id=target, source_mode="workspace",
        application={
            "desktop": {"pageSchema": {"id": target, "widgets": []}},
            "modals": {"apps_catalog": {}, "widgets_catalog": {}},
        },
        catalog={"apps": [], "widgets": []}, registry={"modals": [], "widgets": []},
        installed={"apps": [], "widgets": []}, desktop={}, webio={}, routing={}, skill_decls=[],
    )
    payload = runtime._resolved_outputs_to_materialized_payload(resolved) | {"navigation_id": request}
    identity = None
    if expectation:
        identity = runtime.canonical_materialization_identity(webspace_id=key, scenario_id=target,
            application_id=expectation.application_id, application_release_digest=expectation.release_digest)
        payload["metadata"] = {"materialization": {"identity": identity},
            "application": {"id": expectation.application_id, "release_digest": expectation.release_digest}}
        monkeypatch.setattr(runtime, "_verify_expected_scenario_release", lambda *_: outcome != "bound_stale")
    observed = Y.YDoc()
    with observed.begin_transaction() as txn:
        observed.get_map("ui").set(txn, "current_scenario", "web_desktop")
        observed.get_map("business").set(txn, "counter", 1)
    baseline = bytes(Y.encode_state_as_update(observed))
    staged, release, exited = threading.Event(), threading.Event(), threading.Event()
    writes, compactions = [], []

    @contextmanager
    def private_doc(webspace_id, **kwargs):
        assert webspace_id == key
        assert kwargs.get("read_only") is True  # no context-exit flush
        doc = Y.YDoc()
        Y.apply_update(doc, baseline)
        try:
            yield doc
            assert doc.get_map("ui").get("current_scenario") == target
            staged.set()
            assert release.wait(5)
        finally:
            doc = None
            exited.set()

    class Store:
        async def write_update(self, update, **kwargs):
            assert kwargs["expected_navigation_id"] == request
            assert kwargs["update_kind"] == "diff"
            assert convergence.snapshot(key)["generation"] == "prior"
            assert gateway_module._authoritative_current_scenario(key) == "web_desktop"
            assert workspace_index.get_workspace(key).current_scenario_overlay == "web_desktop"
            writes.append(bytes(update))
            return outcome != "write_failed"

        async def request_runtime_compaction(self, **kwargs):
            compactions.append(kwargs["reason"])
            return True

    monkeypatch.setattr(document_service, "get_ydoc", private_doc)
    monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", lambda _: Store())

    async def exercise():
        task = asyncio.create_task(gateway_module.apply_materialized_payload_to_live_room(
            key, payload, reason="scenario_switch_rebuild", materialization_identity=identity,
        ))
        try:
            assert await asyncio.to_thread(staged.wait, 5)
            assert convergence.snapshot(key)["generation"] == "prior"
            assert gateway_module._authoritative_current_scenario(key) == "web_desktop"
            # A business update arrives after the private replay. A causal
            # append must retain it rather than replace the store snapshot.
            with observed.begin_transaction() as txn:
                observed.get_map("business").set(txn, "counter", 2)
            if outcome == "superseded":
                assert convergence.claim_navigation(key, "nav:newer")
            elif outcome == "cancelled":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert convergence.fail_navigation_commit(key, request)
            release.set()
            if outcome == "cancelled":
                assert await asyncio.to_thread(exited.wait, 5)
                return None
            return await task
        finally:
            release.set()

    try:
        result = asyncio.run(exercise())
        assert exited.is_set()
        if outcome in {"accepted", "bound_accepted"}:
            assert result["ok"] is True
            receipt = result["materialized_payload"]
            assert receipt["update_log_committed"] is True
            assert receipt["snapshot_persisted"] is False
            assert receipt["durable_snapshot_scheduled"] is True
            assert receipt["overlay_persistence"]["state"] == "ready"
            assert workspace_index.get_workspace(key).current_scenario_overlay == target
            assert "_publication" not in receipt
            assert len(writes) == 1
            Y.apply_update(observed, writes[0])
            assert observed.get_map("ui").get("current_scenario") == target
            assert observed.get_map("business").get("counter") == 2.0
            assert convergence.current_navigation_projection(key)["scenario_id"] == target
            assert compactions == ["scenario_switch_materialization"]
        else:
            if outcome != "cancelled":
                assert result["ok"] is False
                assert result["materialized_payload"]["update_log_committed"] is False
                if outcome == "bound_stale":
                    assert result["error"] == "application_release_changed"
            assert len(writes) == (1 if outcome == "write_failed" else 0)
            assert convergence.snapshot(key)["generation"] == "prior"
            assert workspace_index.get_workspace(key).current_scenario_overlay == "web_desktop"
            assert gateway_module._authoritative_current_scenario(key) == "web_desktop"
            assert compactions == []
    finally:
        gateway_module._room_locks.pop(key, None)
        gateway_module._AUTHORITATIVE_SCENARIO_LEASES.pop(key, None)
        observed = None
        gc.collect()


def test_detached_materialized_payload_replaces_persisted_snapshot(monkeypatch) -> None:
    key = "gateway-detached-snapshot"
    gateway_module.y_server.rooms.pop(key, None)
    gateway_module._room_locks.pop(key, None)
    replacements: list[dict[str, object]] = []

    class _FakeStore:
        async def replace_snapshot_update(self, snapshot: bytes, **kwargs):
            replacements.append({"snapshot": bytes(snapshot), **kwargs})
            return {"ok": True, "snapshot_bytes": len(snapshot)}

    def _fake_detached(_webspace_id, _payload, **_kwargs):
        return b"detached-diff", {
            "ok": True,
            "ready": True,
            "committed_scenario": "web_desktop",
            "worker_thread_id": threading.get_ident(),
            "_snapshot_update": b"complete-snapshot",
            "_state_vector": b"state-vector",
        }

    monkeypatch.setattr(gateway_module, "_webspace_has_live_transports", lambda _key: False)
    monkeypatch.setattr(gateway_module, "_apply_materialized_payload_detached_sync", _fake_detached)
    monkeypatch.setattr(gateway_module, "get_ystore_for_webspace", lambda _key: _FakeStore())

    try:
        result = asyncio.run(
            gateway_module.apply_materialized_payload_to_live_room(
                key,
                {"scenario_id": "web_desktop", "ui": {"current_scenario": "web_desktop"}},
                reason="startup_materialization_hydration",
            )
        )

        assert result["ok"] is True
        assert result["materialized_payload"]["snapshot_persisted"] is True
        assert "_snapshot_update" not in result["materialized_payload"]
        assert "_state_vector" not in result["materialized_payload"]
        assert replacements == [
            {
                "snapshot": b"complete-snapshot",
                "state_vector": b"state-vector",
                "backup_kind": "startup_materialization_hydration.detached_materialized_snapshot",
                "persist_snapshot": True,
                "notify": False,
            }
        ]
    finally:
        gateway_module._room_locks.pop(key, None)
        gateway_module._AUTHORITATIVE_SCENARIO_LEASES.pop(key, None)


def test_reconcile_without_transport_defers_without_room_creation(monkeypatch) -> None:
    key = "gateway-detached-reconcile"
    gateway_module.y_server.rooms.pop(key, None)
    gateway_module._room_locks.pop(key, None)
    get_room_calls: list[str] = []

    async def _unexpected_get_room(name: str):
        get_room_calls.append(name)
        raise AssertionError("reconcile without transport must not create a YRoom")

    monkeypatch.setattr(gateway_module, "_webspace_has_live_transports", lambda _key: False)
    monkeypatch.setattr(gateway_module.y_server, "get_room", _unexpected_get_room)

    try:
        result = asyncio.run(
            gateway_module.reconcile_live_webspace_effective_branches(
                key,
                reason="skill_runtime_migration_sync",
            )
        )
        assert result["ok"] is True
        assert result["mode"] == "detached_no_live_transport"
        assert result["skipped"] == "no_live_transport"
        assert result["room_present"] is False
        assert result["room_created"] is False
        assert result["semantic_repair"] is False
        assert get_room_calls == []
    finally:
        gateway_module._room_locks.pop(key, None)


def test_apply_materialized_payload_does_not_wait_for_client_sync_without_clients(monkeypatch) -> None:
    key = "gateway-no-client-sync-wait"
    update = b"no-client-update"
    gateway_module.y_server.rooms[key] = SimpleNamespace(ystore=None, clients=[])
    gateway_module._LIVE_ROOM_REFRESH_PENDING.clear()
    gateway_module._LIVE_ROOM_REFRESH_RECENT.clear()

    async def _fake_apply(webspace_id, _ystore, _room, _payload, **_kwargs):
        marker = gateway_module._register_live_refresh_update(
            webspace_id,
            update,
            reason="test.materialized_payload",
            phase_timings_ms={"branch_apply": 1.0},
        )
        return update, "direct_owner_context", {
            "ok": True,
            "ready": True,
            "snapshot": {"ready": True},
            "phase_timings_ms": {"branch_apply": 1.0},
            "broadcast_diagnostics": marker,
        }

    monkeypatch.setattr(gateway_module, "_apply_room_materialized_payload_on_owner_loop", _fake_apply)
    monkeypatch.setattr(gateway_module, "_LIVE_ROOM_REFRESH_CLIENT_SYNC_WAIT_MS", 1000.0)

    started = time.perf_counter()
    result = asyncio.run(
        gateway_module.apply_materialized_payload_to_live_room(
            key,
            reason="test_refresh",
            materialized_payload={"ui": {"application": {}}},
        )
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    assert result["ok"] is True
    assert elapsed_ms < 200.0
    assert result["phase_timings_ms"]["client_sync_wait"] < 50.0
    assert result["broadcast_diagnostics"]["client_sync_done"] is True
    assert result["broadcast_diagnostics"]["client_sync_reason"] == "no_clients"
    assert result["broadcast_diagnostics"]["timed_out"] is False

    gateway_module.y_server.rooms.pop(key, None)
    gateway_module._LIVE_ROOM_REFRESH_PENDING.clear()
    gateway_module._LIVE_ROOM_REFRESH_RECENT.clear()


def test_scenario_switch_persists_before_observers_and_schedules_durable_snapshot(monkeypatch) -> None:
    key = "gateway-scenario-switch-durable"
    update = b"scenario-switch-update"
    apply_kwargs: dict[str, object] = {}
    compact_calls: list[tuple[str, float]] = []

    class _Store:
        async def request_runtime_compaction(self, *, reason: str, min_quiet_sec: float) -> bool:
            compact_calls.append((reason, min_quiet_sec))
            return True

    gateway_module.y_server.rooms[key] = SimpleNamespace(
        ystore=_Store(),
        clients=[],
    )
    gateway_module._LIVE_ROOM_REFRESH_PENDING.clear()
    gateway_module._LIVE_ROOM_REFRESH_RECENT.clear()

    async def _fake_apply(webspace_id, _ystore, _room, _payload, **kwargs):
        apply_kwargs.update(kwargs)
        marker = gateway_module._register_live_refresh_update(
            webspace_id,
            update,
            reason="semantic_rebuild:scenario_switch_rebuild",
            phase_timings_ms={"branch_apply": 1.0},
        )
        return update, "direct_owner_context", {
            "ok": True,
            "ready": True,
            "snapshot": {"ready": True},
            "phase_timings_ms": {"branch_apply": 1.0},
            "broadcast_diagnostics": marker,
        }

    monkeypatch.setattr(
        gateway_module,
        "_apply_room_materialized_payload_on_owner_loop",
        _fake_apply,
    )

    result = asyncio.run(
        gateway_module.apply_materialized_payload_to_live_room(
            key,
            reason="semantic_rebuild:scenario_switch_rebuild",
            materialized_payload={"ui": {"application": {}}},
        )
    )

    assert result["ok"] is True
    assert apply_kwargs["persist_before_observers"] is True
    assert compact_calls == [("scenario_switch_materialization", 0.0)]
    assert result["materialized_payload"]["durable_snapshot_scheduled"] is True
    assert result["phase_timings_ms"]["durable_snapshot_schedule"] >= 0.0

    gateway_module.y_server.rooms.pop(key, None)
    gateway_module._LIVE_ROOM_REFRESH_PENDING.clear()
    gateway_module._LIVE_ROOM_REFRESH_RECENT.clear()


def test_live_room_refresh_waits_for_client_delivery_by_default() -> None:
    assert gateway_module._LIVE_ROOM_REFRESH_CLIENT_SYNC_WAIT_MS > 0.0


@pytest.mark.parametrize("confirmed", [True, False])
def test_release_bound_owner_commit_does_not_wait_for_passive_broadcast_diagnostic(monkeypatch, confirmed):
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.yjs import projection_convergence

    key = "gateway-bound-owner-sync-fixture"
    navigation_id = "nav:bound-owner-sync"
    scenario = "first"
    release = "sha256:" + "a" * 64
    identity = {"webspace_id": key, "scenario_id": scenario, "application_id": scenario,
                "application_release_digest": release}
    monkeypatch.setitem(gateway_module.y_server.rooms, key, SimpleNamespace(ystore=None, clients=[object()]))
    monkeypatch.setattr(projection_convergence, "navigation_target", lambda room, request:
        projection_convergence.NavigationTarget(scenario, release_expectation=ApplicationReleaseExpectation(scenario, release))
        if (room, request) == (key, navigation_id) else None)
    monkeypatch.setattr(projection_convergence, "current_navigation_projection", lambda _:
        {"ready": True, "reason": "projected_navigation", "request_id": navigation_id, "scenario_id": scenario})
    gateway_module._LIVE_ROOM_REFRESH_PENDING.clear()
    gateway_module._LIVE_ROOM_REFRESH_RECENT.clear()
    update = b"bound-owner-update"
    calls = []

    async def apply(webspace_id, _ystore, _room, _payload, **_kwargs):
        marker = gateway_module._register_live_refresh_update(
            webspace_id, update, reason="test.bound_owner", phase_timings_ms={},
        )
        return update, "direct_owner_context", {
            "ok": True, "ready": True, "broadcast_diagnostics": marker,
            "overlay_persistence": {"request_id": navigation_id, "scenario_id": scenario,
                                    "state": "ready" if confirmed else "awaiting_write"},
        }

    async def wait(marker, *, timeout_ms):
        calls.append(timeout_ms)
        return gateway_module._live_refresh_snapshot_by_key(marker)

    monkeypatch.setattr(gateway_module, "_apply_room_materialized_payload_on_owner_loop", apply)
    monkeypatch.setattr(gateway_module, "_wait_live_refresh_client_sync", wait)
    monkeypatch.setattr(gateway_module, "_LIVE_ROOM_REFRESH_CLIENT_SYNC_WAIT_MS", 250.0)
    try:
        result = asyncio.run(gateway_module.apply_materialized_payload_to_live_room(
            key, materialized_payload={"scenario_id": scenario, "navigation_id": navigation_id},
            reason="semantic_rebuild:scenario_switch_rebuild", materialization_identity=identity,
        ))
        assert result["ok"] is True
        assert calls == ([] if confirmed else [250.0])
        if confirmed:
            observed = result["broadcast_diagnostics"]
            assert observed["client_sync_reason"] == "bound_owner_committed_client_confirms"
            assert observed["client_sync_done"] is False and observed["timed_out"] is False
    finally:
        gateway_module._LIVE_ROOM_REFRESH_PENDING.clear()
        gateway_module._LIVE_ROOM_REFRESH_RECENT.clear()


@pytest.mark.parametrize("explicit", [True, False])
def test_explicit_switch_failure_cannot_fall_back_to_semantic_repair(monkeypatch, explicit):
    key = "gateway-explicit-switch-failure"
    repairs = []
    monkeypatch.setitem(gateway_module.y_server.rooms, key, SimpleNamespace(ystore=None, clients=[]))

    async def _failed_apply(*_args, **_kwargs):
        return b"", "direct_owner_context", {"ok": False, "ready": False}

    async def _repair(*args, **_kwargs):
        repairs.append(args[0])
        return b"unrelated-repair", "direct_owner_context"

    monkeypatch.setattr(gateway_module, "_apply_room_materialized_payload_on_owner_loop", _failed_apply)
    monkeypatch.setattr(gateway_module, "_repair_room_effective_branches_on_owner_loop", _repair)
    result = asyncio.run(gateway_module.apply_materialized_payload_to_live_room(
        key, materialized_payload={"scenario_id": "target"},
        reason="semantic_rebuild:scenario_switch_rebuild" if explicit else "compatibility_refresh",
    ))
    assert result["materialized_payload_applied"] is False
    assert result["fallback_repair"] is (not explicit)
    assert result["semantic_repair"] is (not explicit)
    assert result["ok"] is (not explicit)
    if explicit:
        assert repairs == []
        assert result["error"] == "scenario_materialization_commit_failed"
        assert result["repair_bytes"] == 0
    else:
        assert repairs == [key]


def test_apply_materialized_payload_client_sync_wait_can_be_disabled(monkeypatch) -> None:
    key = "gateway-client-sync-wait-disabled"
    update = b"wait-disabled-update"
    gateway_module.y_server.rooms[key] = SimpleNamespace(ystore=None, clients=[object()])
    gateway_module._LIVE_ROOM_REFRESH_PENDING.clear()
    gateway_module._LIVE_ROOM_REFRESH_RECENT.clear()

    async def _fake_apply(webspace_id, _ystore, _room, _payload, **_kwargs):
        marker = gateway_module._register_live_refresh_update(
            webspace_id,
            update,
            reason="test.materialized_payload",
            phase_timings_ms={"branch_apply": 1.0},
        )
        return update, "direct_owner_context", {
            "ok": True,
            "ready": True,
            "snapshot": {"ready": True},
            "phase_timings_ms": {"branch_apply": 1.0},
            "broadcast_diagnostics": marker,
        }

    monkeypatch.setattr(gateway_module, "_apply_room_materialized_payload_on_owner_loop", _fake_apply)
    monkeypatch.setattr(gateway_module, "_LIVE_ROOM_REFRESH_CLIENT_SYNC_WAIT_MS", 0.0)

    result = asyncio.run(
        gateway_module.apply_materialized_payload_to_live_room(
            key,
            reason="test_refresh",
            materialized_payload={"ui": {"application": {}}},
        )
    )

    assert result["ok"] is True
    assert result["phase_timings_ms"]["client_sync_wait"] < 50.0
    assert result["broadcast_diagnostics"]["client_sync_done"] is False
    assert result["broadcast_diagnostics"]["client_count"] == 1
    assert result["broadcast_diagnostics"]["client_sync_reason"] == "wait_disabled"
    assert result["broadcast_diagnostics"]["timed_out"] is False

    gateway_module.y_server.rooms.pop(key, None)
    gateway_module._LIVE_ROOM_REFRESH_PENDING.clear()
    gateway_module._LIVE_ROOM_REFRESH_RECENT.clear()


def test_materialized_payload_room_history_omits_heavy_and_request_local_fields() -> None:
    payload = {
        "schema": "adaos.webspace.materialized_payload.v1",
        "webspace_id": "desktop-dev",
        "scenario_id": "prompt_engineer_scenario",
        "application": {"desktop": {"pageSchema": {"id": "prompt"}}},
        "catalog": {"apps": [], "widgets": []},
        "registry": {"modals": [], "widgets": []},
        "installed": {"apps": [], "widgets": []},
        "desktop": {"installed": {"apps": [], "widgets": []}},
        "webio": {"receivers": {}},
        "routing": {"routes": {}},
        "skill_decls": [{"skill": "heavy", "apps": [{"id": "app"} for _ in range(50)]}],
        "skill_decls_fingerprint": "skills-fp",
        "branch_fingerprints": {"data.webio": "webio-fp"},
        "_shared_projection_context": {"navigation_id": "nav:one-shot"},
    }

    compact = gateway_module._compact_materialized_payload_for_room_history(payload)

    assert "skill_decls" not in compact
    assert "_shared_projection_context" not in compact
    assert compact["skill_decls_fingerprint"] == "skills-fp"
    assert compact["webio"] == {"receivers": {}}
    assert compact["branch_fingerprints"] == {"data.webio": "webio-fp"}


def test_materialized_payload_apply_ready_snapshot_trusts_successful_summary() -> None:
    payload = {
        "scenario_id": "prompt_engineer_scenario",
        "metadata": {
            "materialization": {
                "required_branches": ["ui.application", "data.catalog"],
            },
        },
    }

    snapshot = gateway_module._materialized_payload_apply_ready_snapshot(
        payload,
        {"failed_branches": 0, "changed_branches": 2},
    )

    assert snapshot is not None
    assert snapshot["ready"] is True
    assert snapshot["mode"] == "materialized_payload_apply_summary"
    assert snapshot["current_scenario"] == "prompt_engineer_scenario"
    assert snapshot["materialized_scenario"] == "prompt_engineer_scenario"
    assert snapshot["required_branches"] == ["ui.application", "data.catalog"]
    assert gateway_module._materialized_payload_apply_ready_snapshot(
        payload,
        {"failed_branches": 1, "failed_paths": ["data.desktop"]},
    ) is None
    assert gateway_module._materialized_payload_apply_ready_snapshot(
        payload,
        {"failed_branches": 0, "trusted_fingerprint_unchanged_branches": 1},
    ) is None
    assert gateway_module._materialized_payload_apply_ready_snapshot(
        payload,
        {"failed_branches": 0, "stale_fingerprint_branches": 1},
    ) is None


def test_materialized_payload_establishes_selector_authority_before_room_mutation(monkeypatch) -> None:
    from adaos.services.scenario import webspace_runtime as webspace_runtime_module

    key = "materialized-selector-authority"
    gateway_module._AUTHORITATIVE_SCENARIO_LEASES.clear()
    reset_backend_room_update_markers()
    ydoc = y_py.YDoc()
    room = SimpleNamespace(ydoc=ydoc, clients=[])
    observed_authority: list[str | None] = []

    class _FakeStore:
        def __init__(self) -> None:
            self.writes: list[dict[str, object]] = []

        async def write_update(self, update: bytes, **kwargs) -> bool:
            self.writes.append({"update": bytes(update), **kwargs})
            return True

    store = _FakeStore()

    def _fake_apply(
        self,
        target_ydoc,
        webspace_id,
        _payload,
        **_kwargs,
    ) -> None:
        observed_authority.append(gateway_module._authoritative_current_scenario(webspace_id))
        with target_ydoc.begin_transaction() as txn:
            target_ydoc.get_map("ui").set(txn, "current_scenario", "test04_recipes")
        self._last_apply_summary = {"failed_branches": 0, "changed_branches": 0}
        self._last_rebuild_timings_ms = {"total": 1.0}

    monkeypatch.setattr(
        webspace_runtime_module.WebspaceScenarioRuntime,
        "apply_materialized_payload_to_doc",
        _fake_apply,
    )

    update, result = asyncio.run(
        gateway_module._apply_room_materialized_payload(
            key,
            store,
            room,
            {
                "scenario_id": "test04_recipes",
                "metadata": {
                    "materialization": {
                        "required_branches": [],
                    },
                },
            },
            reason="semantic_rebuild:scenario_switch_rebuild",
            persist_before_observers=True,
        )
    )

    assert update
    assert result["ready"] is True
    assert result["bootstrap_update_persisted"] is True
    assert store.writes == [{"update": update, "update_kind": "diff", "notify": False}]
    marker = gateway_module.consume_backend_room_update(key, update)
    assert marker is not None
    assert marker["already_persisted"] is True
    assert observed_authority == ["test04_recipes"]
    assert gateway_module._authoritative_current_scenario(key) == "test04_recipes"
    gateway_module._AUTHORITATIVE_SCENARIO_LEASES.clear()
    reset_backend_room_update_markers()


@pytest.mark.parametrize("outcome", ["accepted", "store_failed", "superseded", "bound_accepted", "bound_wrong_payload", "bound_stale", "bound_cutover_after_append"])
def test_exact_room_switch_publishes_only_after_owner_append(monkeypatch, outcome):
    import y_py as Y
    from adaos.services.scenario import webspace_runtime as runtime
    from adaos.services.workspaces import index as workspace_index
    from adaos.services.yjs import projection_convergence as convergence
    from adaos.domain.application import ApplicationReleaseExpectation

    key = f"gateway-exact-publication-{outcome}"
    target = "applications"
    request = f"nav:exact-{outcome}"
    old_contract = {
        "generation": "previous", "scenario_id": "web_desktop", "complete": True,
        "payload_hash": "previous-hash", "navigation_id": "nav:previous",
    }
    convergence.publish(key, old_contract)
    workspace_index.ensure_workspace(key)
    workspace_index.set_workspace_manifest(key, home_scenario="web_desktop")
    workspace_index.set_workspace_current_scenario_overlay(key, "web_desktop")
    expectation = ApplicationReleaseExpectation("applications", "sha256:" + "a" * 64) if outcome.startswith("bound_") else None
    assert convergence.claim_navigation(key, request, target=convergence.NavigationTarget(target, set_home=True,
        release_expectation=expectation))
    runtime._set_webspace_rebuild_status(
        key, status="running", pending=True, request_id=request,
        scenario_id=target, materialization=runtime._pending_materialization_snapshot(
            key, scenario_id=target, snapshot_source="fixture:running"),
    )
    resolved = runtime.WebspaceResolverOutputs(
        webspace_id=key, scenario_id=target, source_mode="workspace",
        application={
            "desktop": {"pageSchema": {"id": target, "widgets": []}},
            "modals": {"apps_catalog": {}, "widgets_catalog": {}},
        },
        catalog={"apps": [], "widgets": []}, registry={"modals": [], "widgets": []},
        installed={"apps": [], "widgets": []}, desktop={}, webio={}, routing={}, skill_decls=[],
    )
    payload = runtime._resolved_outputs_to_materialized_payload(resolved)
    payload["navigation_id"] = request
    doc = Y.YDoc()
    calls = []
    identity = None
    if expectation:
        identity = runtime.canonical_materialization_identity(webspace_id=key, scenario_id=target,
            application_id=expectation.application_id, application_release_digest=expectation.release_digest)
        actual_release = "sha256:" + "b" * 64 if outcome == "bound_wrong_payload" else expectation.release_digest
        payload["metadata"] = {"materialization": {"identity": identity},
            "application": {"id": expectation.application_id, "release_digest": actual_release}}
        monkeypatch.setattr(runtime, "_verify_expected_scenario_release", lambda *_:
            outcome != "bound_stale" and not (outcome == "bound_cutover_after_append" and calls))

    class Store:
        async def write_update(self, update, **kwargs):
            calls.append((update, kwargs))
            assert kwargs.get("expected_navigation_id") == request
            assert doc.get_map("ui").get("current_scenario") == target
            assert convergence.snapshot(key)["generation"] == "previous"
            assert convergence.current_navigation_projection(key)["ready"] is False
            assert runtime.describe_webspace_rebuild_state(key)["materialization"]["ready"] is False
            assert workspace_index.get_workspace(key).current_scenario_overlay == "web_desktop"
            if outcome == "superseded":
                assert convergence.claim_navigation(key, "nav:new")
                runtime._set_webspace_rebuild_status(
                    key, request_id="nav:new", status="scheduled", pending=True,
                    scenario_id="another", materialization=runtime._pending_materialization_snapshot(
                        key, scenario_id="another", snapshot_source="fixture:new"),
                )
            return outcome != "store_failed"

    room = SimpleNamespace(ydoc=doc, clients=[])
    try:
        _, result = asyncio.run(gateway_module._apply_room_materialized_payload(
            key, Store(), room, payload, reason="scenario_switch_rebuild", materialization_identity=identity,
        ))
        assert len(calls) == (0 if outcome in {"bound_wrong_payload", "bound_stale"} else 1)
        if outcome in {"accepted", "bound_accepted"}:
            assert result["ready"] is True
            assert convergence.snapshot(key)["navigation_id"] == request
            assert convergence.current_navigation_projection(key)["scenario_id"] == target
            assert runtime.describe_webspace_rebuild_state(key)["materialization"]["ready"] is True
            assert result["overlay_persistence"]["state"] == "ready"
            row = workspace_index.get_workspace(key)
            assert row.current_scenario_overlay == target and row.home_scenario == target
        else:
            assert result["ready"] is False
            if outcome.startswith("bound_"):
                assert result["error"] == "application_release_changed"
                if outcome in {"bound_wrong_payload", "bound_stale"}:
                    assert doc.get_map("ui").get("current_scenario") != target
            assert convergence.snapshot(key)["generation"] == "previous"
            row = workspace_index.get_workspace(key)
            assert row.current_scenario_overlay == "web_desktop" and row.home_scenario == "web_desktop"
            assert convergence.current_navigation_projection(key)["ready"] is False
            status = runtime.describe_webspace_rebuild_state(key)
            assert status["materialization"]["ready"] is False
            if outcome == "superseded":
                assert status["request_id"] == "nav:new"
                assert status["scenario_id"] == "another"
    finally:
        gateway_module._AUTHORITATIVE_SCENARIO_LEASES.pop(key, None)
        reset_backend_room_update_markers()
        # Native documents must be finalized on the test's owner thread, not
        # by a later unrelated executor's garbage collection.
        room = doc = None
        gc.collect()


def test_materialized_payload_force_full_state_replaces_ystore_snapshot(monkeypatch) -> None:
    import y_py as Y

    from adaos.services.scenario import webspace_runtime as webspace_runtime_module

    reset_backend_room_update_markers()
    ydoc = Y.YDoc()
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("runtime").set(txn, "old_snapshot_only", "x" * 512)
    class _FakeClient:
        def __init__(self) -> None:
            self.messages: list[bytes] = []

        async def send(self, message: bytes) -> None:
            self.messages.append(bytes(message))

    client = _FakeClient()
    room = SimpleNamespace(ydoc=ydoc, clients=[client])

    class _FakeStore:
        def __init__(self) -> None:
            self.replace_calls: list[dict[str, object]] = []

        async def replace_snapshot_update(self, snapshot: bytes, **kwargs) -> dict[str, object]:
            self.replace_calls.append({"snapshot": snapshot, **kwargs})
            return {"ok": True, "snapshot_bytes": len(snapshot)}

    store = _FakeStore()

    def _fake_apply(
        self,
        target_ydoc,
        _webspace_id,
        _payload,
        *,
        materialization_identity=None,  # noqa: ARG001
    ) -> None:
        with target_ydoc.begin_transaction() as txn:
            target_ydoc.get_map("ui").set(
                txn,
                "application",
                {
                    "desktop": {"pageSchema": {"id": "desktop"}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                },
            )
            target_ydoc.get_map("data").set(txn, "catalog", {"apps": [], "widgets": []})
            target_ydoc.get_map("data").set(txn, "desktop", {"installed": {"apps": [], "widgets": []}})
            target_ydoc.get_map("data").set(txn, "installed", {"apps": [], "widgets": []})
        self._last_apply_summary = {"failed_branches": 0, "changed_branches": 4}
        self._last_rebuild_timings_ms = {"total": 1.0}

    monkeypatch.setattr(
        webspace_runtime_module.WebspaceScenarioRuntime,
        "apply_materialized_payload_to_doc",
        _fake_apply,
    )

    update, result = asyncio.run(
        gateway_module._apply_room_materialized_payload(
            "force-full-snapshot",
            store,
            room,
            {
                "schema": "adaos.webspace.materialized_payload.v1",
                "scenario_id": "web_desktop",
                "metadata": {
                    "materialization": {
                        "required_branches": ["ui.application", "data.catalog", "data.installed"],
                    }
                },
            },
            reason="unit",
            force_full_state_update=True,
        )
    )

    assert update
    assert result["ready"] is True
    assert result["force_full_state_update"] is True
    assert result["full_state_snapshot_persisted"] is True
    assert store.replace_calls
    assert result["broadcast_update_bytes"] == len(update)
    assert result["direct_client_broadcast_count"] == 1
    assert result["direct_client_broadcast_failed"] == 0
    assert client.messages == [
        gateway_module.create_update_message(store.replace_calls[-1]["snapshot"])
    ]
    assert result["direct_client_broadcast_bytes"] == len(store.replace_calls[-1]["snapshot"])
    assert result["full_state_update_bytes"] == len(store.replace_calls[-1]["snapshot"])
    assert store.replace_calls[-1]["snapshot"] != update
    assert len(store.replace_calls[-1]["snapshot"]) > len(update)
    assert store.replace_calls[-1]["persist_snapshot"] is True
    marker = gateway_module.consume_backend_room_update("force-full-snapshot", update)
    assert marker is not None
    assert marker["already_persisted"] is True
    reset_backend_room_update_markers()


@pytest.mark.parametrize(("space", "owner_scenario", "seed_scenario", "expected"), [
    ("dev", "old_prompt_scenario", "todo_list_5b9319fa", "todo_list_5b9319fa"),
    ("workspace", "old_prompt_scenario", "todo_list_5b9319fa", "old_prompt_scenario"),
    ("workspace", "web_desktop", "web_desktop", "web_desktop"),
    ("dev", "web_desktop", "web_desktop", "web_desktop"),
])
def test_room_bootstrap_selects_current_owner_after_seed(monkeypatch, space, owner_scenario, seed_scenario, expected) -> None:
    import y_py as Y

    from adaos.services.scenario import webspace_runtime as webspace_runtime_module
    from adaos.services.yjs import projection_convergence as convergence

    webspace_id = f"bootstrap-lease-{space}-{owner_scenario}"
    gateway_module._AUTHORITATIVE_SCENARIO_LEASES.clear()
    gateway_module.note_authoritative_current_scenario(
        webspace_id,
        owner_scenario,
        reason="test_owner_commit",
    )
    if space == "workspace":
        request = "nav:committed-during-seed"
        assert convergence.claim_navigation(webspace_id, request,
                                            target=convergence.NavigationTarget(owner_scenario))
        receipt = convergence.confirm_navigation_selection(webspace_id, request, owner_scenario)
        assert convergence.mark_navigation_selector_persistence(receipt, "deferred", reason="sqlite_locked")

    ydoc = Y.YDoc()
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", owner_scenario)
        ydoc.get_map("ui").set(
            txn,
            "application",
            {
                "desktop": {"pageSchema": {"id": "desktop"}},
                "modals": {"apps_catalog": {}, "widgets_catalog": {}},
            },
        )
        ydoc.get_map("data").set(txn, "catalog", {"apps": [], "widgets": []})
        ydoc.get_map("data").set(txn, "installed", {"apps": [], "widgets": []})
        ydoc.get_map("data").set(txn, "desktop", {"installed": {"apps": [], "widgets": []}})
        ydoc.get_map("data").set(txn, "webio", {})
        ydoc.get_map("data").set(txn, "routing", {})
        ydoc.get_map("registry").set(txn, "merged", {"widgets": {}, "modals": {}})
        ydoc.get_map("runtime").set(
            txn,
            "environment",
            {"materialization": {"scenario_id": "old_prompt_scenario"}},
        )

    class _FakeStore:
        def __init__(self) -> None:
            self.writes: list[bytes] = []

        async def write_update(self, update: bytes, **_kwargs) -> bool:
            self.writes.append(bytes(update))
            return True

    seen_current: list[str] = []
    expected_isolation = space != "workspace" or expected != "web_desktop"

    async def _fake_resolve(
        self,
        _webspace_id,
        *,
        scenario_id=None,
        operational_ydoc=None,
        isolate_process=None,
        **_kwargs,
    ) -> None:
        assert operational_ydoc is ydoc
        assert isolate_process is expected_isolation
        current = str(scenario_id or "")
        seen_current.append(current)
        self._last_materialized_payload = {
            "scenario_id": current,
            "source_mode": space,
            "application": {
                "desktop": {"pageSchema": {"id": current}},
                "modals": {"apps_catalog": {}, "widgets_catalog": {}},
            },
            "catalog": {"apps": [], "widgets": []},
            "installed": {"apps": [], "widgets": []},
            "desktop": {},
            "webio": {},
            "routing": {},
            "registry": {"widgets": {}, "modals": {}},
            "skill_decls": [],
        }
        self._last_rebuild_timings_ms = {"total": 1.0}
        self._last_worker_diagnostics = {"elapsed_ms": 4.0, "init_ms": 2.0} if isolate_process else None

    monkeypatch.setattr(
        webspace_runtime_module.WebspaceScenarioRuntime,
        "resolve_materialized_payload_async",
        _fake_resolve,
    )

    room = SimpleNamespace(ydoc=ydoc)
    store = _FakeStore()
    seed = {"scenario_id": seed_scenario, "current_scenario_overridden": True,
            "mode": "projected_seed_reuse", "space": space}

    result = asyncio.run(
        gateway_module._ensure_room_effective_materialized(
            webspace_id,
            store,
            room,
            seed_result=seed,
        )
    )

    assert result is True
    assert seen_current == [expected]
    assert gateway_module._authoritative_current_scenario(webspace_id) == expected
    assert room._diag_effective_branch_snapshot["ready"] is True
    assert store.writes
    assert seed["room_resolver_timings_ms"]["resolve_wall"] >= 0
    assert seed["room_payload_apply_timings_ms"]["bootstrap_finalize_wall"] >= 0
    assert seed["room_resolver_timings_ms"].get("worker_init") == (2.0 if expected_isolation else None)
    gateway_module._AUTHORITATIVE_SCENARIO_LEASES.clear()


def test_room_bootstrap_reuses_matching_persisted_effective_state(monkeypatch) -> None:
    import y_py as Y

    from adaos.services.scenario import webspace_runtime as webspace_runtime_module

    gateway_module._AUTHORITATIVE_SCENARIO_LEASES.clear()
    ydoc = Y.YDoc()
    required_branches = [
        "ui.application",
        "data.catalog",
        "data.installed",
        "data.desktop",
        "data.webio",
        "data.routing",
        "registry.merged",
    ]
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", "web_desktop")
        ydoc.get_map("ui").set(
            txn,
            "application",
            {
                "desktop": {"pageSchema": {"id": "desktop"}},
                "modals": {"apps_catalog": {}, "widgets_catalog": {}},
            },
        )
        ydoc.get_map("data").set(txn, "catalog", {"apps": [], "widgets": []})
        ydoc.get_map("data").set(txn, "installed", {"apps": [], "widgets": []})
        ydoc.get_map("data").set(txn, "desktop", {})
        ydoc.get_map("data").set(txn, "webio", {})
        ydoc.get_map("data").set(txn, "routing", {})
        ydoc.get_map("registry").set(txn, "merged", {})
        ydoc.get_map("runtime").set(
            txn,
            "environment",
            {
                "materialization": {
                    "scenario_id": "web_desktop",
                    "generation": "persisted-generation",
                    "payload_hash": "persisted-hash",
                    "complete": True,
                    "required_branches": required_branches,
                }
            },
        )

    class _FakeStore:
        def __init__(self) -> None:
            self.writes: list[bytes] = []

        async def write_update(self, update: bytes, **_kwargs) -> bool:
            self.writes.append(bytes(update))
            return True

    async def _unexpected_resolve(*_args, **_kwargs) -> None:
        raise AssertionError("matching persisted state must not be resolved again")

    monkeypatch.setattr(
        webspace_runtime_module.WebspaceScenarioRuntime,
        "resolve_materialized_payload_async",
        _unexpected_resolve,
    )

    seed_result = {"scenario_id": "web_desktop", "space": "workspace"}
    room = SimpleNamespace(ydoc=ydoc)
    store = _FakeStore()
    result = asyncio.run(
        gateway_module._ensure_room_effective_materialized(
            "bootstrap-persisted-ready",
            store,
            room,
            seed_result=seed_result,
        )
    )

    assert result is False
    assert seed_result["mode"] == "persisted_effective_state"
    assert seed_result["room_effective_reused"] is True
    assert seed_result["room_effective_materialized"] is False
    assert gateway_module._room_effective_branches_ready(ydoc) is True


@pytest.mark.parametrize("applied_version", ["0.1.24", "0.1.25", "0.1.18"])
def test_room_bootstrap_uses_the_selected_alpha_version(monkeypatch, applied_version) -> None:
    import y_py as Y

    from adaos.services.builder.workbench import BuilderWorkbenchService
    from adaos.services.scenario import webspace_runtime as runtime

    webspace = f"selected-alpha-{applied_version}-dev"
    scenario = "drive_view"
    application = {"id": "drive", "version": "0.1.24", "stage": "alpha"}
    preview = {"stage": "automation", "application": application}
    selected = {"scenario_id": scenario, "revision": "task.old", **preview}
    monkeypatch.setattr(BuilderWorkbenchService, "from_context", lambda: SimpleNamespace(
        existing_preview_target=lambda _: selected,
    ))
    identity = runtime.canonical_materialization_identity(
        webspace_id=webspace, scenario_id=scenario, revision=selected["revision"], preview=preview,
    )
    older_revision_is_applied = applied_version != "0.1.25"
    persisted_identity = {
        **identity, "revision": selected["revision"] if older_revision_is_applied else "task.new",
        "preview": {**preview, "application": {**application, "version": applied_version}},
    }
    page = {"id": scenario, "widgets": [], "_adaos": {"version": "0.1.18"}}
    doc = Y.YDoc()
    with doc.begin_transaction() as txn:
        doc.get_map("ui").set(txn, "current_scenario", scenario)
        doc.get_map("ui").set(txn, "application", {"desktop": {"pageSchema": page}})
        doc.get_map("runtime").set(txn, "materialization", {
            "scenario_id": scenario, "complete": True, "generation": "cached", "payload_hash": "cached-hash",
            "identity": persisted_identity,
        })

    resolved = []

    async def resolve(self, *_args, **_kwargs):
        resolved.append(True)
        output = runtime.WebspaceResolverOutputs(
            webspace_id=webspace, scenario_id=scenario, source_mode="dev",
            application={"desktop": {"pageSchema": page},
                         "modals": {"apps_catalog": {}, "widgets_catalog": {}}},
            catalog={"apps": [], "widgets": []}, registry={"modals": [], "widgets": []},
            installed={"apps": [], "widgets": []}, desktop={}, webio={}, routing={}, skill_decls=[],
        )
        self._last_materialized_payload = runtime._resolved_outputs_to_materialized_payload(output) | {
            "metadata": {"materialization": {"identity": identity}, "application": application},
        }

    async def write_update(*_args, **_kwargs):
        return True

    monkeypatch.setattr(runtime.WebspaceScenarioRuntime, "resolve_materialized_payload_async", resolve)
    seed = {"scenario_id": scenario, "space": "dev", "mode": "persisted_effective_state",
            "persisted_effective_state_ready": True}
    changed = asyncio.run(gateway_module._ensure_room_effective_materialized(
        webspace, SimpleNamespace(write_update=write_update), SimpleNamespace(ydoc=doc), seed_result=seed,
    ))
    assert changed is (applied_version != "0.1.24")
    assert bool(resolved) is changed
    runtime_map = doc.get_map("runtime")
    materialization = runtime_map.get("materialization") or runtime_map.get("environment")["materialization"]
    assert gateway_module._preview_selection_matches(materialization["identity"], selected)


def test_detached_materialization_commit_persists_cold_room_ready_marker() -> None:
    import y_py as Y

    from adaos.services.yjs.bootstrap import _persisted_effective_state_ready

    ydoc = Y.YDoc()
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", "web_desktop")
        ydoc.get_map("ui").set(txn, "application", {"desktop": {}})
        ydoc.get_map("data").set(txn, "catalog", {"apps": [], "widgets": []})
        ydoc.get_map("runtime").set(
            txn,
            "environment",
            {
                "materialization": {
                    "scenario_id": "web_desktop",
                    "required_branches": ["ui.application", "data.catalog"],
                }
            },
        )

    scenario_id, changed = gateway_module._write_detached_materialization_ready_marker(
        ydoc,
        webspace_id="desktop",
        payload={"scenario_id": "web_desktop", "source_mode": "workspace"},
        snapshot={"ready": True, "current_scenario": "web_desktop"},
        reason="candidate_promotion:startup_materialization_hydration",
    )

    bootstrap = ydoc.get_map("runtime").get("bootstrap")
    assert scenario_id == "web_desktop"
    assert changed is True
    assert bootstrap["ready"] is True
    assert bootstrap["stage"] == "detached_materialization_commit"
    assert bootstrap["reason"] == "candidate_promotion:startup_materialization_hydration"
    assert _persisted_effective_state_ready(ydoc, scenario_id="web_desktop") is True


def test_room_bootstrap_accepts_bootstrap_validated_persisted_state(monkeypatch) -> None:
    import y_py as Y

    ydoc = Y.YDoc()
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", "builder")
        ydoc.get_map("runtime").set(
            txn,
            "environment",
            {
                "materialization": {
                    "scenario_id": "builder",
                    "generation": "persisted-generation",
                    "payload_hash": "persisted-hash",
                    "complete": True,
                    "required_branches": ["ui.application", "data.catalog"],
                }
            },
        )

    def _unexpected_full_check(_ydoc) -> bool:  # noqa: ANN001
        raise AssertionError("bootstrap-validated state must not decode effective branches again")

    monkeypatch.setattr(gateway_module, "_room_effective_branches_ready", _unexpected_full_check)
    seed_result = {
        "scenario_id": "builder",
        "space": "workspace",
        "mode": "persisted_effective_state",
        "persisted_effective_state_ready": True,
    }
    room = SimpleNamespace(ydoc=ydoc)

    result = asyncio.run(
        gateway_module._ensure_room_effective_materialized(
            "bootstrap-trusted-persisted",
            SimpleNamespace(),
            room,
            seed_result=seed_result,
        )
    )

    assert result is False
    assert seed_result["room_effective_validation"] == "trusted_persisted_marker"
    assert room._diag_effective_branch_snapshot["ready"] is True


def test_room_bootstrap_rebuilds_ready_effective_branches_after_seed_override(monkeypatch) -> None:
    import y_py as Y

    from adaos.services.scenario import webspace_runtime as webspace_runtime_module

    gateway_module._AUTHORITATIVE_SCENARIO_LEASES.clear()
    ydoc = Y.YDoc()
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", "web_desktop")
        ydoc.get_map("ui").set(
            txn,
            "application",
            {
                "desktop": {"pageSchema": {"id": "prompt_ide"}},
                "modals": {"apps_catalog": {}, "widgets_catalog": {}},
            },
        )
        ydoc.get_map("data").set(txn, "catalog", {"apps": [], "widgets": []})
        ydoc.get_map("data").set(txn, "installed", {"apps": [], "widgets": []})
        ydoc.get_map("data").set(txn, "desktop", {"installed": {"apps": [], "widgets": []}})
        ydoc.get_map("data").set(txn, "webio", {})
        ydoc.get_map("data").set(txn, "routing", {})
        ydoc.get_map("registry").set(txn, "merged", {"widgets": {}, "modals": {}})

    class _FakeStore:
        def __init__(self) -> None:
            self.writes: list[bytes] = []

        async def write_update(self, update: bytes, **_kwargs) -> bool:
            self.writes.append(bytes(update))
            return True

    seen_current: list[str] = []

    async def _fake_resolve(self, _webspace_id, *, scenario_id=None, **_kwargs) -> None:
        current = str(scenario_id or "")
        seen_current.append(current)
        self._last_materialized_payload = {
            "scenario_id": current,
            "source_mode": "workspace",
            "application": {
                "desktop": {"pageSchema": {"id": current}},
                "modals": {"apps_catalog": {}, "widgets_catalog": {}},
            },
            "catalog": {"apps": [], "widgets": []},
            "installed": {"apps": [], "widgets": []},
            "desktop": {},
            "webio": {},
            "routing": {},
            "registry": {"widgets": {}, "modals": {}},
            "skill_decls": [],
        }
        self._last_rebuild_timings_ms = {"total": 1.0}

    monkeypatch.setattr(
        webspace_runtime_module.WebspaceScenarioRuntime,
        "resolve_materialized_payload_async",
        _fake_resolve,
    )

    room = SimpleNamespace(ydoc=ydoc)
    store = _FakeStore()

    result = asyncio.run(
        gateway_module._ensure_room_effective_materialized(
            "bootstrap-seed-override-ready",
            store,
            room,
            seed_result={
                "scenario_id": "web_desktop",
                "current_scenario_overridden": True,
                "mode": "projected_seed_reuse",
                "space": "workspace",
            },
        )
    )

    assert result is True
    assert seen_current == ["web_desktop"]
    assert gateway_module.effective_branch(ydoc, "ui", "application")["desktop"]["pageSchema"]["id"] == "web_desktop"
    assert store.writes


def test_room_bootstrap_reuses_matching_rebuild_payload_before_resolving(monkeypatch) -> None:
    import y_py as Y

    from adaos.services.scenario import webspace_runtime as webspace_runtime_module

    ydoc = Y.YDoc()
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", "old")
        ydoc.get_map("ui").set(txn, "application", {"desktop": {"pageSchema": {"id": "old"}}})
        ydoc.get_map("data").set(txn, "catalog", {"apps": [], "widgets": []})
        ydoc.get_map("data").set(txn, "installed", {"apps": [], "widgets": []})
        ydoc.get_map("data").set(txn, "desktop", {})
        ydoc.get_map("data").set(txn, "webio", {})
        ydoc.get_map("data").set(txn, "routing", {})
        ydoc.get_map("registry").set(txn, "merged", {})

    payload = {
        "scenario_id": "management",
        "source_mode": "workspace",
        "application": {
            "desktop": {"pageSchema": {"id": "management"}},
            "modals": {"apps_catalog": {}, "widgets_catalog": {}},
        },
        "catalog": {"apps": [], "widgets": []},
        "installed": {"apps": [], "widgets": []},
        "desktop": {},
        "webio": {},
        "routing": {},
        "registry": {"widgets": {}, "modals": {}},
        "skill_decls": [],
    }
    monkeypatch.setattr(
        webspace_runtime_module,
        "get_webspace_rebuild_materialized_payload",
        lambda _webspace_id: payload,
    )

    async def _unexpected_resolve(*_args, **_kwargs) -> None:
        raise AssertionError("matching rebuild payload must bypass catalog resolution")

    monkeypatch.setattr(
        webspace_runtime_module.WebspaceScenarioRuntime,
        "resolve_materialized_payload_async",
        _unexpected_resolve,
    )

    class _FakeStore:
        def __init__(self) -> None:
            self.writes: list[bytes] = []

        async def write_update(self, update: bytes, **_kwargs) -> bool:
            self.writes.append(bytes(update))
            return True

    seed_result = {
        "scenario_id": "management",
        "current_scenario_overridden": True,
        "mode": "projected_seed_reuse",
        "space": "workspace",
    }
    result = asyncio.run(
        gateway_module._ensure_room_effective_materialized(
            "bootstrap-rebuild-cache",
            _FakeStore(),
            SimpleNamespace(ydoc=ydoc),
            seed_result=seed_result,
        )
    )

    assert result is True
    assert seed_result["mode"] == "rebuild_cached_payload"
    assert seed_result["room_resolver_timings_ms"]["cache_hit"] is True
    assert gateway_module.effective_branch(ydoc, "ui", "application")["desktop"]["pageSchema"]["id"] == "management"


@pytest.mark.parametrize("change", [None, "navigation", "release"])
@pytest.mark.parametrize("reopen_view", [False, True])
def test_cold_room_rebuild_preserves_the_retained_application_authority(monkeypatch, change, reopen_view) -> None:
    import y_py as Y

    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.scenario import webspace_runtime as runtime
    from adaos.services.yjs import projection_convergence as convergence

    webspace = f"cold-retained-app-{change}-{reopen_view}"
    scenario = "management"
    original, reopen = "nav:cold-source", "nav:cold-reopen"
    identity = runtime.canonical_materialization_identity(
        webspace_id=webspace, scenario_id=scenario, application_id="management",
        application_release_digest="sha256:" + "a" * 64, runtime_authority_digest="sha256:" + "b" * 64,
    )
    expected_release = ApplicationReleaseExpectation("management", identity["application_release_digest"])
    assert convergence.claim_navigation(
        webspace, original, target=convergence.NavigationTarget(scenario, release_expectation=expected_release),
    )
    convergence.publish(webspace, {"identity": identity, "scenario_id": scenario, "complete": True,
                                   "generation": "previous", "payload_hash": "previous-hash", "navigation_id": original},
                        launch_surfaces=[])
    retained = convergence.retained_projection_contract(webspace, scenario)
    assert retained is not None
    if reopen_view:
        assert convergence.claim_navigation(webspace, reopen, target=convergence.NavigationTarget(scenario))
        assert convergence.complete_retained_navigation(webspace, reopen, scenario, expected_projection=retained) is True
    current_fence = reopen if reopen_view else original
    monkeypatch.setattr(runtime, "get_webspace_rebuild_materialized_payload", lambda _: {"scenario_id": scenario, "navigation_id": original})

    def observe(**claims):
        assert claims == {"webspace_id": webspace, "scenario_id": scenario, "source_mode": "workspace", "require_addressed": True}
        if change == "release":
            return {**identity, "application_release_digest": "sha256:" + "c" * 64}
        return identity

    monkeypatch.setattr(runtime, "_scenario_switch_materialization_identity", observe)
    seen = []

    async def resolve(self, _webspace, *, materialization_identity=None, **_kwargs):
        seen.append(materialization_identity)
        supplied_identity = materialization_identity or {}
        if change == "navigation":
            assert convergence.claim_navigation(webspace, "nav:newer", target=convergence.NavigationTarget("applications"))
        resolved = runtime.WebspaceResolverOutputs(
            webspace_id=webspace, scenario_id=scenario, source_mode="workspace",
            application={"desktop": {"pageSchema": {"id": scenario, "widgets": []}},
                         "modals": {"apps_catalog": {}, "widgets_catalog": {}}},
            catalog={"apps": [], "widgets": []}, registry={"modals": [], "widgets": []},
            installed={"apps": [], "widgets": []}, desktop={}, webio={}, routing={}, skill_decls=[],
        )
        self._last_materialized_payload = runtime._resolved_outputs_to_materialized_payload(resolved) | {
            "metadata": {"materialization": {"identity": supplied_identity},
                         "application": {"id": "management", "release_digest": identity["application_release_digest"]}},
        }

    monkeypatch.setattr(runtime.WebspaceScenarioRuntime, "resolve_materialized_payload_async", resolve)
    writes = []

    async def write_update(update, **_kwargs):
        writes.append(bytes(update))
        return True

    store = SimpleNamespace(write_update=write_update)
    room = SimpleNamespace(ydoc=Y.YDoc())
    seed = {"mode": "projected_seed_reuse", "scenario_id": scenario, "space": "workspace"}
    ready = asyncio.run(gateway_module._ensure_room_effective_materialized(webspace, store, room, seed_result=seed))
    assert seen == ([] if change == "release" else [identity])
    if change:
        assert ready is False and not writes
        assert convergence.snapshot(webspace)["generation"] == "previous"
        assert convergence.current_navigation_fence(webspace) == ("nav:newer" if change == "navigation" else current_fence)
        return
    assert ready is True and writes
    assert convergence.snapshot(webspace)["identity"]["application_release_digest"] == identity["application_release_digest"]
    assert convergence.current_navigation_fence(webspace) == current_fence


def test_room_bootstrap_stuck_incident_is_sticky_until_ready() -> None:
    key = "gateway-room-stuck"
    gateway_module._YROOM_LIFECYCLE.clear()

    attempt_id = gateway_module._mark_room_bootstrap_started(key, yws_attempt_id="yws-stuck-1")
    incident = gateway_module._mark_room_bootstrap_stuck(
        key,
        attempt_id,
        step="seed_from_scenario",
        reason="seed_from_scenario_timeout_after_20.000s",
    )
    gateway_module._mark_room_bootstrap_finished(
        key,
        attempt_id,
        state="timeout",
        error="TimeoutError",
    )

    assert incident["bootstrap_stuck"] is True
    snapshot = gateway_module.gateway_transport_snapshot()["rooms"][key]
    assert snapshot["bootstrap_stuck"] is True
    assert snapshot["stuck_step"] == "seed_from_scenario"
    assert snapshot["stuck_attempt_id"] == attempt_id
    assert snapshot["recommended_action"] == "reset_runtime_room"
    assert snapshot["stuck_age_s"] is not None

    ready_attempt = gateway_module._mark_room_bootstrap_started(key, yws_attempt_id="yws-ready-1")
    gateway_module._mark_room_bootstrap_finished(key, ready_attempt, state="ready")
    recovered = gateway_module.gateway_transport_snapshot()["rooms"][key]
    assert recovered["bootstrap_stuck"] is False
    assert recovered["stuck_step"] is None
    assert recovered["recommended_action"] is None

    gateway_module._YROOM_LIFECYCLE.clear()


def test_process_events_command_runs_go_home_before_ack(monkeypatch) -> None:
    from adaos.services.scenario import webspace_runtime as webspace_runtime_module

    published: list[tuple[str, dict[str, object] | None]] = []
    responses: list[dict[str, object]] = []
    captured: list[tuple[str, bool, str | None, str | None]] = []
    navigation_id = f"nav:browser:{'a' * 32}:3"

    monkeypatch.setattr(gateway_module, "_make_publish_bus", lambda *args, **kwargs: (lambda topic, extra=None: published.append((topic, extra))))

    async def _fake_go_home(webspace_id: str, *, wait_for_rebuild: bool,
                            request_id: str | None, request_source: str | None) -> dict[str, object]:
        captured.append((webspace_id, wait_for_rebuild, request_id, request_source))
        return {
            "ok": True,
            "accepted": True,
            "action": "go_home",
            "webspace_id": webspace_id,
            "scenario_id": "web_desktop",
        }

    monkeypatch.setattr(webspace_runtime_module, "go_home_webspace", _fake_go_home)

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="desktop.webspace.go_home",
            cmd_id="cmd-1",
            payload={"webspace_id": "default", "wait_for_rebuild": True, "navigation_id": navigation_id},
            device_id="dev-1",
            webspace_id="default",
            send_response=_send_response,
        )
    )

    assert captured == [("desktop", True, navigation_id, "ws.desktop.webspace.go_home")]
    assert published == []
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"]["scenario_id"] == "web_desktop"


def test_process_events_command_attests_webio_control_before_publish_and_dedupe(monkeypatch) -> None:
    published: list[tuple[str, dict[str, object] | None]] = []
    responses: list[dict[str, object]] = []
    verified: list[tuple[str, dict[str, object]]] = []

    monkeypatch.setattr(
        gateway_module,
        "_make_publish_bus",
        lambda *args, **kwargs: (
            lambda topic, extra=None: published.append((topic, extra))
        ),
    )

    def _verify(kind: str, payload: dict[str, object]) -> dict[str, object]:
        verified.append((kind, dict(payload)))
        result = dict(payload)
        result["_meta"] = {"verified_builder_preview": {"profile_id": "demo-fixture"}}
        return result

    monkeypatch.setattr(
        gateway_module,
        "_verified_builder_preview_control_payload",
        _verify,
    )
    gateway_module._WEBIO_CONTROL_DEDUPE_RECENT.clear()

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="webio.stream.snapshot.requested",
            cmd_id="cmd-preview-snapshot",
            payload={
                "webspace_id": "desktop-dev",
                "receiver": "media_center_skill.home",
            },
            device_id="dev-1",
            webspace_id="desktop-dev",
            send_response=_send_response,
        )
    )

    assert verified == [
        (
            "webio.stream.snapshot.requested",
            {
                "webspace_id": "desktop-dev",
                "receiver": "media_center_skill.home",
            },
        )
    ]
    assert published == [
        (
            "webio.stream.snapshot.requested",
            {
                "webspace_id": "desktop-dev",
                "receiver": "media_center_skill.home",
                "_meta": {
                    "verified_builder_preview": {"profile_id": "demo-fixture"}
                },
            },
        )
    ]
    assert responses[-1]["ok"] is True
    gateway_module._WEBIO_CONTROL_DEDUPE_RECENT.clear()


def test_process_events_command_transcribes_desktop_audio_and_binds_output_owner(monkeypatch) -> None:
    from adaos.apps.api import stt_api as stt_module

    published: list[tuple[str, dict[str, object] | None]] = []
    responses: list[dict[str, object]] = []
    monkeypatch.setattr(
        gateway_module,
        "_make_publish_bus",
        lambda *args, **kwargs: (lambda topic, extra=None: published.append((topic, extra))),
    )
    monkeypatch.setattr(
        stt_module,
        "transcribe_audio_payload",
        lambda payload: {"ok": True, "text": "проверь статус", "provider": "vosk"},
    )

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="dialog.user_audio",
            cmd_id="cmd-audio-1",
            payload={
                "audio_b64": "wav-data",
                "webspace_id": "desktop",
                "_meta": {"client_message_id": "voice-1", "voice_output_owner": {"kind": "browser", "endpoint_id": "spoofed"}},
            },
            device_id="desktop-endpoint-1",
            webspace_id="desktop",
            send_response=_send_response,
            client_label="AdaOS Desktop",
        )
    )

    assert published[0][0] == "dialog.user_message"
    event = published[0][1]
    assert event is not None
    assert event["text"] == "проверь статус"
    assert "audio_b64" not in event
    assert event["_meta"]["voice_output_owner"] == {
        "kind": "desktop",
        "endpoint_id": "desktop-endpoint-1",
        "label": "AdaOS Desktop",
    }
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"]["text"] == "проверь статус"


def test_transcribe_only_does_not_publish_a_conversation_turn(monkeypatch) -> None:
    from adaos.apps.api import stt_api

    published, responses = [], []
    monkeypatch.setattr(gateway_module, "_make_publish_bus", lambda *args, **kwargs: lambda *args: published.append(args))
    monkeypatch.setattr(stt_api, "transcribe_audio_payload", lambda payload: {"ok": True, "text": "ordinary room conversation"})

    async def send(msg):
        responses.append(msg)

    asyncio.run(gateway_module.process_events_command(
        kind="voice.transcribe", cmd_id="recognition-only", payload={"audio_b64": "fixture"},
        device_id="native-endpoint", webspace_id="desktop", send_response=send,
    ))
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"]["text"] == "ordinary room conversation"
    assert published == []


def test_activation_claim_binds_the_endpoint_instead_of_collapsing_all_clients_to_the_hub(monkeypatch):
    from adaos.services import voice_runtime

    received, responses = [], []
    monkeypatch.setattr(gateway_module, "get_agent_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node", subnet_id="sn_room")))
    monkeypatch.setattr(voice_runtime, "claim_voice_activation", lambda candidate, **kw: received.append(candidate) or {"admitted": True})

    async def send(msg):
        responses.append(msg)

    asyncio.run(gateway_module.process_events_command(
        kind="voice.activation.claim", cmd_id="claim", payload={"device_id": "spoofed", "room_id": "spoofed", "text": "question"},
        device_id="native-endpoint", webspace_id="desktop", send_response=send,
    ))
    assert received[0]["device_id"] == "native-endpoint"
    assert received[0]["room_id"] == "sn_room"
    assert responses[-1]["data"]["admitted"] is True


def test_process_events_command_returns_platform_notifications(monkeypatch) -> None:
    from adaos.services import platform_notifications as notification_module

    responses: list[dict[str, object]] = []
    monkeypatch.setattr(
        notification_module,
        "platform_notifications_snapshot",
        lambda *, webspace_id: {"webspace_id": webspace_id, "items": [{"id": "n-1", "message": "Ready"}]},
    )

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="platform.notifications.get",
            cmd_id="cmd-notifications-1",
            payload={"webspace_id": "another-webspace"},
            device_id="desktop-endpoint-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert responses[-1]["ok"] is True
    assert responses[-1]["data"]["items"][0]["id"] == "n-1"
    assert responses[-1]["data"]["webspace_id"] == "another-webspace"


def test_process_events_command_publishes_generic_skill_event(monkeypatch) -> None:
    published: list[object] = []
    responses: list[dict[str, object]] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    monkeypatch.setattr(gateway_module, "get_agent_ctx", lambda: SimpleNamespace(bus=_Bus()))

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="skill.event.publish",
            cmd_id="cmd-skill-event-1",
            payload={
                "event_type": "custom.location.requested",
                "payload": {"city": "Berlin", "request_id": "req-1"},
                "node_id": "member-01",
                "webspace_id": "desktop",
                "_meta": {"trace_id": "trace-1"},
            },
            device_id="dev-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert len(published) == 1
    event = published[0]
    assert getattr(event, "type", "") == "custom.location.requested"
    payload = getattr(event, "payload", {})
    assert payload["city"] == "Berlin"
    assert payload["request_id"] == "req-1"
    assert payload["node_id"] == "member-01"
    assert payload["target_node_id"] == "member-01"
    assert payload["webspace_id"] == "desktop"
    assert payload["_meta"]["trace_id"] == "trace-1"
    assert payload["_meta"]["target_node_id"] == "member-01"
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"] == {"event_type": "custom.location.requested"}


@pytest.mark.parametrize(
    ("metadata_source", "metadata"),
    [
        ("command", {"invocation_ref": {"schema": "adaos.invocation.ref.v1"}}),
        ("command", {"event": {"invocation_ref": {"schema": "adaos.invocation.ref.v1"}}}),
        ("event", {"invocation_ref": {"schema": "adaos.invocation.ref.v1"}}),
        ("event", {"event": {"invocation_ref": {"schema": "adaos.invocation.ref.v1"}}}),
    ],
)
def test_process_events_command_rejects_unverified_invocation_reference(
    monkeypatch, metadata_source, metadata
) -> None:
    published: list[object] = []
    responses: list[dict[str, object]] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    monkeypatch.setattr(gateway_module, "get_agent_ctx", lambda: SimpleNamespace(bus=_Bus()))

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    payload: dict[str, object] = {
        "event_type": "custom.location.requested",
        "payload": {"city": "Berlin"},
        "webspace_id": "desktop",
    }
    if metadata_source == "command":
        payload["_meta"] = metadata
    else:
        payload["payload"] = {"city": "Berlin", "_meta": metadata}

    asyncio.run(
        gateway_module.process_events_command(
            kind="skill.event.publish",
            cmd_id="cmd-skill-event-untrusted-ref",
            payload=payload,
            device_id="dev-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert published == []
    assert responses[-1]["ok"] is False
    assert responses[-1]["error"] == "invocation_ref_is_core_owned"


def test_process_events_command_routes_subscribed_skill_update_through_coordinator(monkeypatch) -> None:
    from adaos.services import agent_context as agent_context_module
    from adaos.services import artifact_subscription_update as update_service_module

    responses: list[dict[str, object]] = []
    updates: list[dict[str, object]] = []
    ctx = SimpleNamespace()

    class _Coordinator:
        def __init__(self, value) -> None:
            assert value is ctx

        def is_subscribed(self, project_id: str) -> bool:
            return project_id == "recipe_skill"

        def select_route(self, project_id: str):
            return SimpleNamespace(package_required=project_id == "recipe_skill")

        async def update(self, kind: str, project_id: str, **kwargs):
            updates.append({"kind": kind, "project_id": project_id, **kwargs})
            return {"ok": True, "mode": "package_activation", "updated": True}

    monkeypatch.setattr(agent_context_module, "get_ctx", lambda: ctx)
    monkeypatch.setattr(update_service_module, "ArtifactSubscriptionUpdateCoordinator", _Coordinator)

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="skills.update",
            cmd_id="cmd-skill-update-1",
            payload={
                "name": "recipe_skill",
                "webspace_id": "desktop",
                "expected_plan_digest": "sha256:" + "a" * 64,
                "idempotency_key": "operator-attempt-1",
            },
            device_id="dev-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert updates[0]["kind"] == "skill"
    assert updates[0]["expected_plan_digest"] == "sha256:" + "a" * 64
    assert updates[0]["idempotency_key"] == "operator-attempt-1"
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"]["mode"] == "package_activation"


def test_process_events_command_accepts_demo_metrics_host_action(monkeypatch) -> None:
    published: list[object] = []
    responses: list[dict[str, object]] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    monkeypatch.setattr(gateway_module, "get_agent_ctx", lambda: SimpleNamespace(bus=_Bus()))

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="demo_metrics.host_action",
            cmd_id="cmd-demo-host-1",
            payload={"action_id": "demo", "metric_id": "cpu", "webspace_id": "desktop"},
            device_id="dev-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert len(published) == 1
    event = published[0]
    assert getattr(event, "type", "") == "demo_metrics.host_action"
    payload = getattr(event, "payload", {})
    assert payload["action_id"] == "demo"
    assert payload["metric_id"] == "cpu"
    assert payload["webspace_id"] == "desktop"
    assert responses[-1]["ok"] is True


def test_process_events_command_records_reload_command_trace(monkeypatch) -> None:
    published: list[tuple[str, dict[str, object] | None]] = []
    responses: list[dict[str, object]] = []

    monkeypatch.setattr(gateway_module, "_make_publish_bus", lambda *args, **kwargs: (lambda topic, extra=None: published.append((topic, extra))))
    _clear_yws_guard_state()
    gateway_module._COMMAND_TRACE_HISTORY.clear()
    gateway_module._COMMAND_TRACE_STATS.update(
        {
            "reload_total": 0,
            "reload_duplicate_total": 0,
            "reset_total": 0,
            "reset_duplicate_total": 0,
        }
    )
    gateway_module._COMMAND_TRACE_SEQ = 0

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="desktop.webspace.reload",
            cmd_id="cmd-reload-1",
            payload={"webspace_id": "default", "scenario_id": "web_desktop"},
            device_id="dev-1",
            webspace_id="default",
            send_response=_send_response,
            client_label="events_ws:127.0.0.1:12345",
        )
    )

    snapshot = gateway_module.gateway_transport_snapshot()
    commands = snapshot["commands"]

    assert len(published) == 1
    topic, payload = published[0]
    assert topic == "desktop.webspace.reload"
    assert payload is not None
    assert payload["webspace_id"] == "default"
    assert payload["scenario_id"] == "web_desktop"
    meta = dict(payload["_meta"])  # type: ignore[index]
    guard_reset = meta.pop("yws_guard_reset")
    assert guard_reset == {
        "ok": True,
        "webspace_id": "default",
        "reason": "desktop.webspace.reload",
        "cleared_total": 0,
        "client_open_history_cleared": 0,
        "client_attempt_history_cleared": 0,
        "client_short_session_history_cleared": 0,
        "quarantine_cleared": 0,
        "recovery_in_flight_cleared": 0,
        "incident_cleared": 0,
        "log_cleared": 0,
        "notify_cleared": 0,
    }
    assert meta == {
        "cmd_id": "cmd-reload-1",
        "gateway_client": "events_ws:127.0.0.1:12345",
        "gateway_command_seq": 1,
        "gateway_command_fingerprint": commands["last_reload"]["fingerprint"],
    }
    assert responses[-1]["ok"] is True
    assert commands["reload_total"] == 1
    assert commands["reload_recent_60s"] == 1
    assert commands["last_reload"]["cmd_id"] == "cmd-reload-1"
    assert commands["last_reload"]["client"] == "events_ws:127.0.0.1:12345"
    gateway_module._COMMAND_TRACE_HISTORY.clear()
    gateway_module._COMMAND_TRACE_STATS.update(
        {
            "reload_total": 0,
            "reload_duplicate_total": 0,
            "reset_total": 0,
            "reset_duplicate_total": 0,
        }
    )


@pytest.mark.parametrize("bound", [False, True])
def test_process_events_command_traces_scenario_source_and_forwards_navigation_id(monkeypatch, bound) -> None:
    from adaos.services.scenario import webspace_runtime as webspace_runtime_module

    responses: list[dict[str, object]] = []
    calls: list[tuple[str, str, dict[str, object]]] = []

    async def _fake_switch(
        webspace_id: str,
        scenario_id: str,
        **kwargs: object,
    ) -> dict[str, object]:
        calls.append((webspace_id, scenario_id, kwargs))
        return {
            "ok": True,
            "accepted": True,
            "webspace_id": webspace_id,
            "scenario_id": scenario_id,
        }

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    gateway_module._COMMAND_TRACE_HISTORY.clear()
    gateway_module._COMMAND_TRACE_SEQ = 0
    monkeypatch.setattr(webspace_runtime_module, "switch_webspace_scenario", _fake_switch)
    release_fields = {"expected_application_id": "site_studio", "expected_release_digest": "sha256:" + "a" * 64,
                      "expected_runtime_authority_digest": "sha256:" + "b" * 64} if bound else {}

    asyncio.run(
        gateway_module.process_events_command(
            kind="desktop.scenario.set",
            cmd_id="cmd-startup-site",
            payload={
                "webspace_id": "desktop-site-beta",
                "scenario_id": "site_studio_beta",
                "navigation_id": "nav:startup:page-1",
                "request_source": "client.startup_navigation",
                "wait_for_rebuild": True,
                **release_fields,
            },
            device_id="browser-1",
            webspace_id="desktop",
            send_response=_send_response,
            client_label="events_ws:127.0.0.1:12345",
        )
    )

    assert calls == [
        (
            "desktop-site-beta",
            "site_studio_beta",
            {
                "set_home": None,
                "wait_for_rebuild": True,
                "request_source": "client.startup_navigation",
                "request_client": "events_ws:127.0.0.1:12345",
                "request_id": "nav:startup:page-1",
                **release_fields,
            },
        )
    ]
    recent = gateway_module.gateway_transport_snapshot()["commands"]["recent"]
    assert recent[0]["kind"] == "desktop.scenario.set"
    assert recent[0]["webspace_id"] == "desktop-site-beta"
    assert recent[0]["scenario_id"] == "site_studio_beta"
    assert responses[-1]["ok"] is True
    gateway_module._COMMAND_TRACE_HISTORY.clear()


def test_yws_guard_manual_reset_clears_only_target_webspace(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 10)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 10.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MAX_COOLDOWN_S", 40.0)
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]
    gateway_module._ACTIVE_YWS_CONNECTIONS["lab"] = [object()]

    for _idx in range(6):
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot")
        gateway_module._record_yws_guard_attempt("lab", "dev-hot")

    reason_desktop, _diag_desktop = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")
    reason_lab, _diag_lab = gateway_module._yws_guard_reject_reason("lab", "dev-hot")
    assert reason_desktop == "client_reconnect_storm"
    assert reason_lab == "client_reconnect_storm"

    reset = gateway_module.clear_yws_guard_state_for_webspace("desktop", reason="test_reload")

    assert reset["ok"] is True
    assert reset["webspace_id"] == "desktop"
    assert reset["client_attempt_history_cleared"] == 1
    assert reset["quarantine_cleared"] == 1
    assert reset["incident_cleared"] == 1
    assert gateway_module._YWS_GUARD_DIAG["last_manual_reset_webspace_id"] == "desktop"
    assert gateway_module._YWS_GUARD_DIAG["last_manual_reset_reason"] == "test_reload"

    reason_after_desktop, diag_after_desktop = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")
    reason_after_lab, _diag_after_lab = gateway_module._yws_guard_reject_reason("lab", "dev-hot")

    assert reason_after_desktop == ""
    assert diag_after_desktop["client_open_15s"] == 0
    assert reason_after_lab == "client_reconnect_backoff"
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    _clear_yws_guard_state()


def test_process_events_command_preserves_target_node_for_voice_chat(monkeypatch) -> None:
    published: list[object] = []
    responses: list[dict[str, object]] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    monkeypatch.setattr(gateway_module, "get_agent_ctx", lambda: SimpleNamespace(bus=_Bus()))

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="voice.chat.user",
            cmd_id="cmd-voice-1",
            payload={"text": "hello", "node_id": "member-01", "webspace_id": "desktop"},
            device_id="dev-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert len(published) == 1
    event = published[0]
    assert getattr(event, "type", "") == "voice.chat.user"
    payload = getattr(event, "payload", {})
    assert payload["text"] == "hello"
    assert payload["target_node_id"] == "member-01"
    assert payload["_meta"]["target_node_id"] == "member-01"
    assert responses[-1]["ok"] is True
    gateway_module._COMMAND_TRACE_SEQ = 0


def test_process_events_command_publishes_neutral_dialog_user_message(monkeypatch) -> None:
    published: list[object] = []
    responses: list[dict[str, object]] = []

    class _Bus:
        def publish(self, event: object) -> None:
            published.append(event)

    monkeypatch.setattr(gateway_module, "get_agent_ctx", lambda: SimpleNamespace(bus=_Bus()))

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="dialog.user_message",
            cmd_id="cmd-dialog-1",
            payload={"text": "hello", "node_id": "member-01", "webspace_id": "desktop"},
            device_id="dev-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert len(published) == 1
    event = published[0]
    assert getattr(event, "type", "") == "dialog.user_message"
    payload = getattr(event, "payload", {})
    assert payload["text"] == "hello"
    assert payload["target_node_id"] == "member-01"
    assert payload["_meta"]["target_node_id"] == "member-01"
    assert payload["_meta"]["dialog_event_kind"] == "dialog.user_message"
    assert payload["_meta"]["canonical_event_kind"] == "dialog.user_message"
    assert payload["_meta"]["input_event_kind"] == "dialog.user_message"
    assert responses[-1]["ok"] is True
    gateway_module._COMMAND_TRACE_SEQ = 0


def test_process_events_command_rejects_browser_pending_action_publish(monkeypatch) -> None:
    responses: list[dict[str, object]] = []

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="pending_actions.publish.request",
            cmd_id="cmd-pending-publish-1",
            payload={
                "webspace_id": "desktop",
                "action_id": "pa.test",
                "kind": "test.pending",
                "title": "Pending test",
                "_meta": {"cmd_id": "ignored"},
            },
            device_id="dev-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert responses[-1]["ok"] is False
    assert responses[-1]["error"] == "pending_action_publish_internal_only"


def test_process_events_command_rejects_browser_pending_action_expiry() -> None:
    responses: list[dict[str, object]] = []

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="pending_actions.expire.request",
            cmd_id="cmd-pending-expire-1",
            payload={"webspace_id": "desktop"},
            device_id="dev-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert responses[-1]["ok"] is False
    assert responses[-1]["error"] == "pending_action_expiry_internal_only"


def test_process_events_command_responds_pending_action_directly(monkeypatch) -> None:
    responses: list[dict[str, object]] = []
    calls: list[tuple[str, str, dict[str, object]]] = []
    ctx = SimpleNamespace(name="ctx")

    import adaos.services.pending_actions as pending_actions_module

    async def _respond_pending_action_async(action_id, response_action_id, **kwargs):
        calls.append((action_id, response_action_id, dict(kwargs)))
        return {"response": {"response_action_id": response_action_id}, "terminal": True}

    monkeypatch.setattr(gateway_module, "get_agent_ctx", lambda: ctx)
    monkeypatch.setattr(pending_actions_module, "respond_pending_action_async", _respond_pending_action_async)

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="pending_actions.respond.request",
            cmd_id="cmd-pending-respond-1",
            payload={
                "webspace_id": "desktop",
                "action_id": "pa.test",
                "response_action_id": "refuse",
                "responder": {"type": "system", "system_id": "forged"},
                "response_payload": {"source": "pending_actions"},
                "_meta": {"cmd_id": "ignored"},
            },
            device_id="dev-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert calls == [
        (
            "pa.test",
            "refuse",
            {
                "ctx": ctx,
                "webspace_id": "desktop",
                "responder": {
                    "type": "transport",
                    "transport": "browser",
                    "device_id": "dev-1",
                    "instance_id": "browser:dev-1",
                    "webspace_id": "desktop",
                    "verified": True,
                    "actor": "transport:browser:dev-1",
                },
                "response_payload": {"source": "pending_actions"},
            },
        )
    ]
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"] == {"response": {"response_action_id": "refuse"}, "terminal": True}


def test_process_events_command_submits_conversation_interaction_token(monkeypatch) -> None:
    responses: list[dict[str, object]] = []
    published: list[tuple[str, dict[str, object] | None]] = []
    calls: list[dict[str, object]] = []

    from adaos.services import conversation_interactions

    monkeypatch.setattr(
        gateway_module,
        "_make_publish_bus",
        lambda *args, **kwargs: (lambda topic, extra=None: published.append((topic, extra))),
    )

    def _submit_action_token(token, **kwargs):
        calls.append({"token": token, **kwargs})
        return {"interaction": {"interaction_id": "interaction.web"}, "response": {"status": "answered"}, "duplicate": False}

    monkeypatch.setattr(conversation_interactions, "submit_action_token", _submit_action_token)

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="conversation.interaction.respond.request",
            cmd_id="cmd-interaction-1",
            payload={
                "webspace_id": "dev1-dev",
                "action_token": "ia:0:abc",
                "idempotency_key": "web:m1:ia:0:abc",
                "source_message_id": "m1",
                "_meta": {"route_id": "voice_chat", "user_id": "forged-owner"},
            },
            device_id="dev-1",
            webspace_id="dev1-dev",
            send_response=_send_response,
        )
    )

    assert calls[0]["token"] == "ia:0:abc"
    assert calls[0]["actor_id"] == "transport:browser:dev-1"
    assert calls[0]["idempotency_key"] == "web:m1:ia:0:abc"
    assert calls[0]["metadata"]["webspace_id"] == "dev1-dev"
    assert calls[0]["metadata"]["source_message_id"] == "m1"
    assert calls[0]["metadata"]["verified_transport_actor_id"] == "transport:browser:dev-1"
    assert "user_id" not in calls[0]["metadata"]
    assert published[0][0] == "conversation.interaction.responded"
    assert responses[-1]["ok"] is True


def test_process_events_command_lists_acl_checked_canonical_pending_actions(monkeypatch) -> None:
    responses: list[dict[str, object]] = []
    page_calls: list[dict[str, object]] = []

    from adaos.services import pending_action_projection

    def _project_page(**kwargs):
        page_calls.append(dict(kwargs))
        return {
            "schema": "adaos.pending_action.projection_page.v1",
            "items": [{
                "schema": "adaos.pending_action.projection.v1",
                "projection_id": "pending-action:interaction.web",
            }],
            "next_cursor": "cursor.next",
            "skipped": [],
        }

    monkeypatch.setattr(pending_action_projection, "project_pending_action_page_from_store", _project_page)

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="conversation.interaction.list.request",
            cmd_id="cmd-interaction-list-1",
            payload={"limit": 1000, "cursor": "cursor.current", "view": "active"},
            device_id="dev-1",
            webspace_id="desktop",
            send_response=_send_response,
        )
    )

    assert page_calls[0]["limit"] == 100
    assert page_calls[0]["cursor"] == "cursor.current"
    assert page_calls[0]["view"] == "active"
    assert page_calls[0]["principal"] == {
        "kind": "transport",
        "id": "browser:dev-1",
        "actor_id": "transport:browser:dev-1",
    }
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"]["items"][0]["projection_id"] == "pending-action:interaction.web"
    assert responses[-1]["data"]["next_cursor"] == "cursor.next"


def test_process_events_command_requires_scenario_id_for_set_home(monkeypatch) -> None:
    published: list[tuple[str, dict[str, object] | None]] = []
    responses: list[dict[str, object]] = []

    monkeypatch.setattr(gateway_module, "_make_publish_bus", lambda *args, **kwargs: (lambda topic, extra=None: published.append((topic, extra))))

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="desktop.webspace.set_home",
            cmd_id="cmd-2",
            payload={"webspace_id": "default"},
            device_id="dev-1",
            webspace_id="default",
            send_response=_send_response,
        )
    )

    assert published == []
    assert responses[-1]["ok"] is False
    assert responses[-1]["error"] == "scenario_id required"


def test_process_events_command_ensure_dev_returns_webspace_id(monkeypatch) -> None:
    from adaos.services.scenario import webspace_runtime as webspace_runtime_module

    responses: list[dict[str, object]] = []
    ensured: list[tuple[str, str]] = []

    async def _fake_ensure_dev(
        scenario_id: str,
        *,
        requested_id: str | None = None,
        title: str | None = None,
    ) -> dict[str, object]:
        assert requested_id is None
        assert title == "Prompt IDE"
        return {
            "ok": True,
            "accepted": True,
            "created": True,
            "webspace_id": "dev-prompt-engineer-scenario",
            "scenario_id": scenario_id,
            "home_scenario": scenario_id,
            "kind": "dev",
            "source_mode": "dev",
        }

    async def _fake_ready(webspace_id: str, scenario_id: str | None = None) -> None:
        ensured.append((webspace_id, str(scenario_id or "")))

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    monkeypatch.setattr(webspace_runtime_module, "ensure_dev_webspace_for_scenario", _fake_ensure_dev)
    monkeypatch.setattr(gateway_module, "ensure_webspace_ready", _fake_ready)

    asyncio.run(
        gateway_module.process_events_command(
            kind="desktop.webspace.ensure_dev",
            cmd_id="cmd-3",
            payload={"scenario_id": "prompt_engineer_scenario", "title": "Prompt IDE"},
            device_id="dev-1",
            webspace_id="default",
            send_response=_send_response,
        )
    )

    assert ensured == [("dev-prompt-engineer-scenario", "prompt_engineer_scenario")]
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"] == {
        "ok": True,
        "accepted": True,
        "created": True,
        "webspace_id": "dev-prompt-engineer-scenario",
        "scenario_id": "prompt_engineer_scenario",
        "home_scenario": "prompt_engineer_scenario",
        "kind": "dev",
        "source_mode": "dev",
    }


@pytest.mark.parametrize("staged", [False, True])
def test_process_events_command_switches_scenario_before_using_webspace(monkeypatch, staged) -> None:
    from adaos.services.scenario import webspace_runtime as webspace_runtime_module

    responses: list[dict[str, object]] = []
    calls: list[tuple[str, object]] = []

    async def _fake_switch(
        webspace_id: str,
        scenario_id: str,
        **kwargs: object,
    ) -> dict[str, object]:
        calls.append(("switch", (webspace_id, scenario_id, kwargs)))
        return {"ok": True, "accepted": True, "webspace_id": webspace_id, "scenario_id": scenario_id}

    async def _fake_presence(webspace_id: str, device_id: str) -> None:
        calls.append(("presence", (webspace_id, device_id)))

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    monkeypatch.setattr(webspace_runtime_module, "switch_webspace_scenario", _fake_switch)
    monkeypatch.setattr(gateway_module, "_update_device_presence", _fake_presence)
    monkeypatch.setattr(gateway_module, "_make_publish_bus", lambda *args, **kwargs: (lambda *_args, **_kwargs: None))

    selected = asyncio.run(
        gateway_module.process_events_command(
            kind="desktop.webspace.use",
            cmd_id="cmd-navigation",
            payload={"webspace_id": "dev1-dev", "scenario_id": "test04_recipes",
                     **({"attachment_phase": "prepare"} if staged else {})},
            device_id="browser-1",
            webspace_id="desktop",
            send_response=_send_response,
            client_label="navigation-e2e",
        )
    )

    assert selected == (None if staged else "dev1-dev")
    assert calls[0][0] == "switch"
    assert calls[0][1][0:2] == ("dev1-dev", "test04_recipes")
    assert calls[0][1][2]["wait_for_rebuild"] is not staged
    if staged:
        assert len(calls) == 1
        assert responses[-1]["data"]["attachment_phase"] == "prepared"
    else:
        assert calls[1] == ("presence", ("dev1-dev", "browser-1"))
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"]["scenario_id"] == "test04_recipes"


def test_cold_desktop_prepares_without_moving_control_scope(monkeypatch) -> None:
    rooms = {}
    presence = []
    responses = []
    monkeypatch.setattr(gateway_module.y_server, "rooms", rooms)
    async def unexpected_seed(*args, **kwargs):
        raise AssertionError("a staged desktop is seeded by its Yjs room")

    monkeypatch.setattr(gateway_module, "ensure_webspace_ready", unexpected_seed)

    async def update_presence(webspace_id, device_id):
        presence.append((webspace_id, device_id))

    async def respond(response):
        responses.append(response)

    monkeypatch.setattr(gateway_module, "_update_device_presence", update_presence)

    async def use(phase):
        return await gateway_module.process_events_command(
            kind="desktop.webspace.use", cmd_id=phase,
            payload={"webspace_id": "target", "attachment_phase": phase},
            device_id="browser-1", webspace_id="desktop", send_response=respond,
        )

    async def exercise():
        assert await use("prepare") is None
        assert responses[-1]["data"]["attachment_phase"] == "prepared"
        assert await use("commit") is None
        assert responses[-1]["error"] == "desktop_attachment_not_ready"
        assert presence == []
        rooms["target"] = SimpleNamespace(ready=True)
        assert await use("commit") == "target"
        assert presence == [("target", "browser-1")]

    asyncio.run(exercise())


def test_process_events_command_publishes_device_registered(monkeypatch) -> None:
    published: list[tuple[str, dict[str, object] | None]] = []
    responses: list[dict[str, object]] = []
    lifecycle: list[str] = []

    monkeypatch.setattr(gateway_module, "_make_publish_bus", lambda *args, **kwargs: (lambda topic, extra=None: published.append((topic, extra))))

    async def _fake_start_y_server() -> None:
        lifecycle.append("start_y_server")
        return None

    async def _fake_update_device_presence(webspace_id: str, device_id: str) -> bool:
        assert webspace_id == "ops"
        assert device_id == "dev-2"
        return True

    async def _send_response(msg: dict[str, object]) -> None:
        lifecycle.append("ack")
        responses.append(msg)

    monkeypatch.setattr(gateway_module, "start_y_server", _fake_start_y_server)
    monkeypatch.setattr(gateway_module, "_update_device_presence", _fake_update_device_presence)

    asyncio.run(
        gateway_module.process_events_command(
            kind="device.register",
            cmd_id="cmd-4",
            payload={"device_id": "dev-2", "webspace_id": "ops"},
            device_id="dev-2",
            webspace_id="default",
            send_response=_send_response,
        )
    )

    assert published == [
        (
            "device.registered",
            {"device_id": "dev-2", "webspace_id": "ops", "kind": "browser"},
        )
    ]
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"] == {"webspace_id": "ops"}
    assert lifecycle == ["ack", "start_y_server"]


def test_device_register_websocket_path_does_not_serialize_post_projection(monkeypatch) -> None:
    responses: list[dict[str, object]] = []
    published: list[tuple[str, dict[str, object] | None]] = []

    async def _exercise() -> None:
        release_post = asyncio.Event()
        post_started = asyncio.Event()

        async def _fake_start_y_server() -> None:
            post_started.set()
            await release_post.wait()

        async def _fake_update_device_presence(_webspace_id: str, _device_id: str) -> bool:
            return True

        async def _send_response(msg: dict[str, object]) -> None:
            responses.append(msg)

        monkeypatch.setattr(gateway_module, "start_y_server", _fake_start_y_server)
        monkeypatch.setattr(gateway_module, "_update_device_presence", _fake_update_device_presence)
        monkeypatch.setattr(
            gateway_module,
            "_make_publish_bus",
            lambda *args, **kwargs: (
                lambda topic, extra=None: published.append((topic, extra))
            ),
        )

        selected = await asyncio.wait_for(
            gateway_module.process_events_command(
                kind="device.register",
                cmd_id="cmd-deferred",
                payload={"device_id": "dev-deferred", "webspace_id": "ops"},
                device_id="dev-deferred",
                webspace_id="default",
                send_response=_send_response,
                defer_device_register_post=True,
            ),
            timeout=0.2,
        )
        assert selected == "ops"
        assert responses[-1]["ok"] is True
        await asyncio.wait_for(post_started.wait(), timeout=0.2)
        assert published == []
        # A retry still gets its own ACK but must not start the same expensive
        # presence/catalog post-projection a second time.
        assert await gateway_module.process_events_command(
            kind="device.register", cmd_id="cmd-deferred-retry",
            payload={"device_id": "dev-deferred", "webspace_id": "ops"},
            device_id="dev-deferred", webspace_id="default",
            send_response=_send_response, defer_device_register_post=True,
        ) == "ops"
        assert responses[-1]["ok"] is True
        assert len(gateway_module._DEVICE_REGISTER_POST_TASKS) == 1
        release_post.set()
        await asyncio.gather(*tuple(gateway_module._DEVICE_REGISTER_POST_TASKS))

    asyncio.run(_exercise())
    assert published == [
        (
            "device.registered",
            {"device_id": "dev-deferred", "webspace_id": "ops", "kind": "browser"},
        )
    ]


def test_device_register_rejects_missing_client_version_when_min_version_set(monkeypatch) -> None:
    responses: list[dict[str, object]] = []
    touched: list[dict[str, object]] = []

    from adaos.services import access_links

    monkeypatch.setenv("ADAOS_BROWSER_MIN_CLIENT_BUILD_VERSION", "0.0.62")
    monkeypatch.setattr(
        access_links,
        "touch_browser_session",
        lambda device_id, **kwargs: touched.append({"device_id": device_id, **kwargs}) or {},
    )
    monkeypatch.setattr(
        gateway_module,
        "start_y_server",
        lambda: (_ for _ in ()).throw(AssertionError("device.register should not start Y server")),
    )

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    asyncio.run(
        gateway_module.process_events_command(
            kind="device.register",
            cmd_id="cmd-version",
            payload={"device_id": "dev-old", "webspace_id": "ops"},
            device_id="dev-old",
            webspace_id="default",
            send_response=_send_response,
        )
    )

    assert responses[-1]["ok"] is False
    assert responses[-1]["error"] == "client_version_unsupported"
    assert responses[-1]["data"] == {
        "webspace_id": "ops",
        "reason": "client_version_unsupported",
    }
    assert touched == [
        {
            "device_id": "dev-old",
            "webspace_id": "ops",
            "connection_state": "client_version_unsupported",
            "online": False,
        }
    ]


def test_device_register_skips_yjs_post_steps_when_yws_guard_is_active(monkeypatch) -> None:
    published: list[tuple[str, dict[str, object] | None]] = []
    responses: list[dict[str, object]] = []
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._YWS_OPEN_HISTORY.clear()
    gateway_module._YWS_CLIENT_OPEN_HISTORY.clear()
    gateway_module._YWS_GUARD_QUARANTINE_UNTIL.clear()
    gateway_module._YWS_GUARD_INCIDENTS.clear()
    gateway_module._ACTIVE_YWS_CONNECTIONS["ops"] = [object()]
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_WEBSPACE", 1)
    monkeypatch.setattr(gateway_module, "_make_publish_bus", lambda *args, **kwargs: (lambda topic, extra=None: published.append((topic, extra))))

    server_start_calls: list[str] = []

    async def _fake_start_y_server() -> None:
        server_start_calls.append("start")

    async def _fake_update_device_presence(_webspace_id: str, _device_id: str) -> None:
        raise AssertionError("device.register guard should avoid YDoc writes")

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    monkeypatch.setattr(gateway_module, "start_y_server", _fake_start_y_server)
    monkeypatch.setattr(gateway_module, "_update_device_presence", _fake_update_device_presence)

    asyncio.run(
        gateway_module.process_events_command(
            kind="device.register",
            cmd_id="cmd-guard",
            payload={"device_id": "dev-guard", "webspace_id": "ops"},
            device_id="dev-guard",
            webspace_id="default",
            send_response=_send_response,
        )
    )

    assert published == [
        (
            "device.registered",
            {
                "device_id": "dev-guard",
                "webspace_id": "ops",
                "kind": "browser",
                "yjs_post_skipped": True,
                "yjs_guard_reason": "active_limit",
            },
        )
    ]
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"] == {"webspace_id": "ops"}
    assert server_start_calls == ["start"]
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._YWS_GUARD_QUARANTINE_UNTIL.clear()


def test_device_register_skips_yjs_post_steps_when_direct_yws_disabled(monkeypatch) -> None:
    published: list[tuple[str, dict[str, object] | None]] = []
    responses: list[dict[str, object]] = []
    monkeypatch.setattr(gateway_module, "_yws_direct_transport_enabled", lambda: False)
    monkeypatch.setattr(gateway_module, "_make_publish_bus", lambda *args, **kwargs: (lambda topic, extra=None: published.append((topic, extra))))

    async def _fake_start_y_server() -> None:
        raise AssertionError("device.register should not start Y server when direct yws is disabled")

    async def _fake_update_device_presence(_webspace_id: str, _device_id: str) -> None:
        raise AssertionError("device.register should not write YDoc when direct yws is disabled")

    async def _send_response(msg: dict[str, object]) -> None:
        responses.append(msg)

    monkeypatch.setattr(gateway_module, "start_y_server", _fake_start_y_server)
    monkeypatch.setattr(gateway_module, "_update_device_presence", _fake_update_device_presence)

    asyncio.run(
        gateway_module.process_events_command(
            kind="device.register",
            cmd_id="cmd-direct-disabled",
            payload={"device_id": "dev-direct-disabled", "webspace_id": "ops"},
            device_id="dev-direct-disabled",
            webspace_id="default",
            send_response=_send_response,
        )
    )

    assert published == [
        (
            "device.registered",
            {
                "device_id": "dev-direct-disabled",
                "webspace_id": "ops",
                "kind": "browser",
                "yjs_post_skipped": True,
                "yjs_guard_reason": "direct_yws_disabled",
            },
        )
    ]
    assert responses[-1]["ok"] is True
    assert responses[-1]["data"] == {"webspace_id": "ops"}


def test_update_device_presence_skips_room_when_direct_yws_disabled(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_yws_direct_transport_enabled", lambda: False)

    async def _room_must_not_start(*args, **kwargs):
        raise AssertionError("device presence should not acquire YRoom when direct yws is disabled")

    monkeypatch.setattr(gateway_module.y_server, "get_room", _room_must_not_start)

    assert asyncio.run(gateway_module._update_device_presence("desktop", "dev-disabled")) is False


def test_update_device_presence_defers_until_transport_owns_existing_room(monkeypatch) -> None:
    key = "desktop-presence-deferred"
    gateway_module.y_server.rooms.pop(key, None)
    monkeypatch.setattr(gateway_module, "_yws_direct_transport_enabled", lambda: True)

    async def _room_must_not_start(*args, **kwargs):
        raise AssertionError("device presence must not create a YRoom before YWS admission")

    monkeypatch.setattr(gateway_module.y_server, "get_room", _room_must_not_start)

    assert asyncio.run(gateway_module._update_device_presence(key, "dev-deferred")) is False
    assert key not in gateway_module.y_server.rooms


def test_accept_websocket_returns_false_when_handshake_already_closed() -> None:
    class _FakeWebSocket:
        async def accept(self) -> None:
            raise RuntimeError(
                "Expected ASGI message 'websocket.send' or 'websocket.close', but got 'websocket.accept'."
            )

    accepted = asyncio.run(gateway_module._accept_websocket(_FakeWebSocket(), channel="events"))

    assert accepted is False


def test_events_ws_treats_receive_before_accept_runtimeerror_as_disconnect() -> None:
    class _FakeClosedWebSocket:
        query_params: dict[str, str] = {}
        headers: dict[str, str] = {}
        scope = {"client": ("127.0.0.1", 9347)}
        accepted = False

        async def accept(self) -> None:
            self.accepted = True

        async def receive_text(self) -> str:
            raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')

    websocket = _FakeClosedWebSocket()

    asyncio.run(gateway_module.events_ws(websocket))  # type: ignore[arg-type]

    assert websocket.accepted is True


def test_events_ws_uses_rtc_payload_identity_before_device_register(monkeypatch) -> None:
    captured: dict[str, object] = {}

    configuration = {"schema": "inimatic.webrtc.ice.v1", "expires_at": 0, "source": "bootstrap", "iceServers": [{"urls": ["stun:example.com:3478"]}]}

    async def _browser_configuration(peer_id, generation_id):
        captured["configuration"] = {"peer_id": peer_id, "generation_id": generation_id}
        return configuration

    monkeypatch.setitem(sys.modules, "adaos.services.webrtc.ice", SimpleNamespace(browser_configuration=_browser_configuration))

    async def _handle_rtc_offer(**kwargs):
        captured["offer"] = kwargs
        return {"type": "answer", "sdp": "answer-sdp"}

    async def _handle_remote_ice(device_id: str, candidate: object, generation_id=None, peer_id=None, **kwargs) -> None:
        captured["ice"] = {
            "device_id": device_id,
            "candidate": candidate,
            "generation_id": generation_id,
            "peer_id": peer_id,
        }

    monkeypatch.setitem(
        sys.modules,
        "adaos.services.webrtc.peer",
        SimpleNamespace(handle_rtc_offer=_handle_rtc_offer, handle_remote_ice=_handle_remote_ice),
    )

    class _FakeEventsWebSocket:
        query_params: dict[str, str] = {}
        headers: dict[str, str] = {}
        scope = {"client": ("127.0.0.1", 9348)}
        accepted = False

        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []
            self._messages = [
                json.dumps({"ch": "events", "t": "cmd", "id": "rtc-configuration-1", "kind": "rtc.configuration",
                            "payload": {"device_id": "dev-signal", "peer_id": "peer-tab-1", "generation_id": "rtc-generation-1"}}),
                json.dumps(
                    {
                        "ch": "events",
                        "t": "cmd",
                        "id": "rtc-offer-1",
                        "kind": "rtc.offer",
                        "payload": {
                            "type": "offer",
                            "sdp": "offer-sdp",
                            "device_id": "dev-signal",
                            "peer_id": "peer-tab-1",
                            "webspace_id": "ops",
                            "generation_id": "rtc-generation-1",
                            "negotiation_mode": "fresh_peer",
                            "browser_session_id": "bs-tab-1",
                            "client_build_id": "build-1",
                            "client_build_version": "0.0.267",
                        },
                    }
                ),
                json.dumps(
                    {
                        "ch": "events",
                        "t": "cmd",
                        "id": "rtc-ice-1",
                        "kind": "rtc.ice",
                        "payload": {
                            "device_id": "dev-signal",
                            "peer_id": "peer-tab-1",
                            "webspace_id": "ops",
                            "generation_id": "rtc-generation-1",
                            "candidate": {"candidate": "candidate:1", "sdpMid": "0", "sdpMLineIndex": 0},
                        },
                    }
                ),
            ]

        async def accept(self) -> None:
            self.accepted = True

        async def receive_text(self) -> str:
            if self._messages:
                await asyncio.sleep(.05)
                return self._messages.pop(0)
            await asyncio.sleep(.05)
            raise gateway_module.WebSocketDisconnect()

        async def send_text(self, payload: str) -> None:
            self.sent.append(json.loads(payload))

    websocket = _FakeEventsWebSocket()

    asyncio.run(gateway_module.events_ws(websocket))  # type: ignore[arg-type]

    assert websocket.accepted is True
    assert captured["configuration"] == {"peer_id": captured["offer"]["peer_id"], "generation_id": "rtc-generation-1"}
    assert captured["offer"]["device_id"] == "dev-signal"  # type: ignore[index]
    assert captured["offer"]["peer_id"].endswith(":peer-tab-1")  # type: ignore[index]
    assert captured["offer"]["webspace_id"] == "ops"  # type: ignore[index]
    assert captured["offer"]["generation_id"] == "rtc-generation-1"  # type: ignore[index]
    assert captured["offer"]["negotiation_mode"] == "fresh_peer"  # type: ignore[index]
    assert captured["offer"]["browser_session_id"] == "bs-tab-1"  # type: ignore[index]
    assert captured["offer"]["client_build_id"] == "build-1"  # type: ignore[index]
    assert captured["offer"]["client_build_version"] == "0.0.267"  # type: ignore[index]
    assert captured["ice"] == {
        "device_id": "dev-signal",
        "candidate": {"candidate": "candidate:1", "sdpMid": "0", "sdpMLineIndex": 0},
        "generation_id": "rtc-generation-1",
        "peer_id": captured["offer"]["peer_id"],
    }
    assert websocket.sent[0] == {"ch": "events", "t": "ack", "id": "rtc-configuration-1", "ok": True, "data": configuration}
    assert websocket.sent[1] == {
        "ch": "events",
        "t": "ack",
        "id": "rtc-offer-1",
        "ok": True,
        "data": {"type": "answer", "sdp": "answer-sdp"},
    }
    assert websocket.sent[2] == {"ch": "events", "t": "ack", "id": "rtc-ice-1", "ok": True}


def test_active_browser_session_snapshot_tracks_yws_clients() -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._ACTIVE_EVENTS_WS_BROWSER_SESSIONS.clear()

    ws = SimpleNamespace(query_params={"dev": "dev-2"})
    gateway_module._track_yws_connection("ops", ws, device_id="dev-2")

    snapshot = gateway_module.active_browser_session_snapshot(now_ts=123.0)

    assert snapshot["peer_total"] == 1
    assert snapshot["peers"] == [
        {
            "device_id": "dev-2",
            "webspace_id": "ops",
            "connection_state": "connected",
            "yjs_channel_state": "open",
            "session_count": 1,
            "source": "yws_gateway",
        }
    ]

    gateway_module._untrack_yws_connection("ops", ws)
    assert gateway_module.active_browser_session_snapshot(now_ts=123.0)["peers"] == []


def test_active_browser_session_snapshot_keeps_control_endpoint_without_yws() -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._ACTIVE_EVENTS_WS_WEBSPACES.clear()
    gateway_module._ACTIVE_EVENTS_WS_BROWSER_SESSIONS.clear()

    ws = SimpleNamespace()
    gateway_module._track_events_ws_connection("desktop", ws)
    gateway_module._track_events_ws_browser_session(
        "desktop",
        ws,
        {
            "device_id": "dev-local",
            "browser_page_id": "page-lo-1",
            "browser_session_id": "session-lo-1",
            "browser_zone": "lo",
            "browser_origin": "http://127.0.0.1:8100",
            "endpoint_display_name": "Local browser",
        },
    )

    snapshot = gateway_module.active_browser_session_snapshot(now_ts=123.0)

    assert snapshot["peer_total"] == 1
    assert snapshot["peers"][0] == {
        "device_id": "dev-local",
        "webspace_id": "desktop",
        "connection_state": "connected",
        "events_channel_state": "open",
        "session_count": 1,
        "source": "events_gateway",
        "browser_zone": "lo",
        "browser_origin": "http://127.0.0.1:8100",
        "endpoint_display_name": "Local browser",
        "browser_page_id": "page-lo-1",
        "client_limit_id": "page-lo-1",
        "browser_session_id": "session-lo-1",
    }

    gateway_module._untrack_events_ws_connection(ws)
    assert gateway_module.active_browser_session_snapshot(now_ts=123.0)["peers"] == []


def test_close_browser_yws_connections_by_device_or_session() -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()

    class _FakeWebSocket:
        def __init__(self, dev_id: str, browser_session_id: str) -> None:
            self.query_params = {"dev": dev_id, "browser_session_id": browser_session_id}
            self.closed: list[tuple[int, str]] = []

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed.append((code, str(reason or "")))

    device_ws = _FakeWebSocket("dev-revoked", "tab-a")
    session_ws = _FakeWebSocket("dev-other", "session-revoked")
    active_ws = _FakeWebSocket("dev-active", "session-active")
    gateway_module._track_yws_connection("ops", device_ws, device_id="dev-revoked")
    gateway_module._track_yws_connection("ops", session_ws, device_id="dev-other")
    gateway_module._track_yws_connection("ops", active_ws, device_id="dev-active")

    closed_by_device = asyncio.run(gateway_module.close_browser_yws_connections("dev-revoked"))
    closed_by_session = asyncio.run(gateway_module.close_browser_yws_connections("session-revoked"))

    assert closed_by_device == 1
    assert closed_by_session == 1
    assert device_ws.closed == [(1008, "browser_access_revoked")]
    assert session_ws.closed == [(1008, "browser_access_revoked")]
    assert active_ws.closed == []
    assert gateway_module.active_browser_session_snapshot(now_ts=123.0)["peers"] == [
        {
            "device_id": "dev-active",
            "webspace_id": "ops",
            "connection_state": "connected",
            "yjs_channel_state": "open",
            "session_count": 1,
            "source": "yws_gateway",
            "client_limit_id": "session-active",
            "browser_session_id": "session-active",
        }
    ]

    gateway_module._untrack_yws_connection("ops", active_ws)


def test_active_browser_session_snapshot_preserves_page_zone_and_origin() -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()

    ws = SimpleNamespace(
        query_params={
            "dev": "dev-local",
            "browser_page_id": "page-lo-1",
            "browser_session_id": "session-lo-1",
            "browser_zone": "lo",
            "browser_origin": "http://127.0.0.1:8100",
            "endpoint_display_name": "Local browser",
        }
    )
    gateway_module._track_yws_connection("desktop", ws, device_id="dev-local")

    peer = gateway_module.active_browser_session_snapshot(now_ts=123.0)["peers"][0]

    assert peer["device_id"] == "dev-local"
    assert peer["client_limit_id"] == "page-lo-1"
    assert peer["browser_page_id"] == "page-lo-1"
    assert peer["browser_session_id"] == "session-lo-1"
    assert peer["browser_zone"] == "lo"
    assert peer["browser_origin"] == "http://127.0.0.1:8100"
    assert peer["endpoint_display_name"] == "Local browser"

    gateway_module._untrack_yws_connection("desktop", ws)


def test_active_browser_session_snapshot_infers_lo_for_legacy_loopback_origin() -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()

    ws = SimpleNamespace(
        query_params={
            "dev": "dev-local-legacy",
            "browser_session_id": "yws",
            "browser_origin": "http://127.0.0.1:8100",
        }
    )
    gateway_module._track_yws_connection("desktop", ws, device_id="dev-local-legacy")

    peer = gateway_module.active_browser_session_snapshot(now_ts=123.0)["peers"][0]

    assert peer["browser_origin"] == "http://127.0.0.1:8100"
    assert peer["browser_zone"] == "lo"

    gateway_module._untrack_yws_connection("desktop", ws)


def test_active_browser_session_snapshot_drops_synthetic_yws_when_page_exists() -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._ACTIVE_EVENTS_WS_WEBSPACES.clear()
    gateway_module._ACTIVE_EVENTS_WS_BROWSER_SESSIONS.clear()

    legacy = SimpleNamespace(
        query_params={
            "dev": "dev-local",
            "browser_session_id": "yws",
        }
    )
    control = SimpleNamespace()
    gateway_module._track_yws_connection("desktop", legacy, device_id="dev-local")
    gateway_module._track_events_ws_connection("desktop", control)
    gateway_module._track_events_ws_browser_session(
        "desktop",
        control,
        {
            "device_id": "dev-local",
            "browser_page_id": "page-lo-1",
            "browser_zone": "lo",
            "browser_origin": "http://127.0.0.1:8100",
        },
    )

    peers = gateway_module.active_browser_session_snapshot(now_ts=123.0)["peers"]

    assert len(peers) == 1
    assert peers[0]["browser_page_id"] == "page-lo-1"
    assert peers[0]["browser_zone"] == "lo"

    gateway_module._untrack_yws_connection("desktop", legacy)
    gateway_module._untrack_events_ws_connection(control)


def test_yjs_balancer_snapshot_reports_limits_usage_and_guard(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()


def test_yjs_balancer_reports_events_ws_room_retention(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._ACTIVE_EVENTS_WS_WEBSPACES.clear()
    gateway_module._ACTIVE_EVENTS_WS_WEBSPACES[1] = "ops"
    monkeypatch.setattr(gateway_module, "_active_webrtc_peer_total_for_webspace", lambda _webspace_id: 0)
    monkeypatch.setattr(
        gateway_module,
        "_y_server_runtime_snapshot",
        lambda: {
            "ready": True,
            "room_total": 1,
            "room_effective_branches": {"ops": {"client_total": 0}},
        },
    )

    snapshot = gateway_module.yjs_balancer_snapshot(webspace_id="ops")

    assert snapshot["usage"]["active_connections"] == 0
    assert snapshot["usage"]["active_events_ws_connections"] == 1
    assert snapshot["usage"]["active_webrtc_peers"] == 0
    assert snapshot["observed"]["room_retention"] == {
        "room_present": True,
        "retained_by": ["events_ws"],
        "idle_eviction_eligible": False,
        "idle_eviction_delay_s": float(gateway_module._IDLE_ROOM_EVICT_SEC),
    }
    gateway_module._ACTIVE_EVENTS_WS_WEBSPACES.clear()


def test_yjs_balancer_reports_attempt_ids_for_their_exact_browser_session(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    monkeypatch.setattr(gateway_module, "_y_server_runtime_snapshot", lambda: {"ready": True, "room_total": 1})

    tab_a = SimpleNamespace(query_params={"dev": "dev-shared", "browser_session_id": "tab-a"})
    tab_b = SimpleNamespace(query_params={"dev": "dev-shared", "browser_session_id": "tab-b"})
    gateway_module._set_websocket_yws_attempt_id(tab_a, "attempt-a")
    gateway_module._set_websocket_yws_attempt_id(tab_b, "attempt-b")
    gateway_module._track_yws_connection("ops", tab_a, device_id="dev-shared")
    gateway_module._track_yws_connection("ops", tab_b, device_id="dev-shared")

    rows = gateway_module.yjs_balancer_snapshot(webspace_id="ops")["usage"]["active_client_sessions"]

    assert {
        row["client_limit_id"]: row["attempt_ids"]
        for row in rows
    } == {
        "tab-a": ["attempt-a"],
        "tab-b": ["attempt-b"],
    }

    gateway_module._untrack_yws_connection("ops", tab_a)
    gateway_module._untrack_yws_connection("ops", tab_b)
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_WEBSPACE", 4)
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_CLIENT", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 8)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 5)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 3)
    monkeypatch.setattr(gateway_module, "_y_server_runtime_snapshot", lambda: {"ready": True, "room_total": 1})

    ws = SimpleNamespace(query_params={"dev": "dev-2", "browser_session_id": "tab-a"})
    gateway_module._track_yws_connection("ops", ws, device_id="dev-2")
    gateway_module._record_yws_guard_attempt("ops", "dev-2", browser_session_id="tab-a")
    gateway_module._record_yws_guard_attempt("ops", "dev-2", browser_session_id="tab-a")

    snapshot = gateway_module.yjs_balancer_snapshot(webspace_id="ops")

    assert snapshot["schema"] == "adaos.yjs_balancer.v1"
    assert snapshot["state"] == "nominal"
    assert snapshot["reason"] == "within_limits"
    assert snapshot["usage"]["active_connections"] == 1
    assert snapshot["usage"]["active_connection_limit"] == 4
    assert snapshot["usage"]["active_clients"] == 1
    assert snapshot["limits"]["max_active_per_webspace"] == 4
    assert snapshot["limits"]["max_active_per_client"] == 2
    assert snapshot["guard"]["recent_attempts_10s"] == 2
    assert snapshot["guard"]["distinct_clients_10s"] == 1
    assert snapshot["guard"]["webspace_storm_threshold_reached"] is False
    assert snapshot["observed"]["hot_clients"][0]["device_id"] == "dev-2"
    assert snapshot["observed"]["hot_clients"][0]["client_limit_id"] == "tab-a"

    gateway_module._untrack_yws_connection("ops", ws)
    _clear_yws_guard_state()


def test_yjs_balancer_snapshot_marks_webspace_reconnect_storm(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_WEBSPACE", 6)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 10)
    monkeypatch.setattr(gateway_module, "_y_server_runtime_snapshot", lambda: {"ready": True, "room_total": 1})

    gateway_module._record_yws_guard_attempt("desktop", "dev-a")
    gateway_module._record_yws_guard_attempt("desktop", "dev-b")

    snapshot = gateway_module.yjs_balancer_snapshot(webspace_id="desktop")

    assert snapshot["state"] == "critical"
    assert snapshot["reason"] == "webspace_reconnect_storm_threshold"
    assert snapshot["guard"]["recent_attempts_10s"] == 2
    assert snapshot["guard"]["distinct_clients_10s"] == 2
    assert snapshot["guard"]["webspace_storm_threshold_reached"] is True

    _clear_yws_guard_state()


def test_yws_close_preserves_online_state_when_device_has_replacement_session() -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()

    old_ws = SimpleNamespace(query_params={"dev": "dev-2"})
    new_ws = SimpleNamespace(query_params={"dev": "dev-2"})
    gateway_module._track_yws_connection("ops", old_ws, device_id="dev-2")
    gateway_module._track_yws_connection("desktop", new_ws, device_id="dev-2")

    gateway_module._untrack_yws_connection("ops", old_ws)

    assert gateway_module._active_yws_connection_total_for_device("dev-2") == 1
    assert gateway_module._should_mark_yws_browser_session_offline("dev-2") is False

    gateway_module._untrack_yws_connection("desktop", new_ws)
    assert gateway_module._should_mark_yws_browser_session_offline("dev-2") is True


def test_yws_guard_replaces_existing_client_sessions(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_CLIENT", 1)

    class _FakeWebSocket:
        query_params = {"dev": "dev-2"}

        def __init__(self) -> None:
            self.closed: list[tuple[int, str]] = []

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed.append((code, str(reason or "")))

    old_ws = _FakeWebSocket()
    gateway_module._track_yws_connection("ops", old_ws, device_id="dev-2")

    closed = asyncio.run(gateway_module._close_existing_yws_client_connections("ops", "dev-2"))

    assert closed == 1
    assert old_ws.closed == [(1012, "replaced_by_new_yws_session")]
    assert gateway_module._YWS_GUARD_DIAG["replaced_total"] == 1
    gateway_module._untrack_yws_connection("ops", old_ws)


def test_yws_guard_limits_browser_session_not_whole_device(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_CLIENT", 1)

    class _FakeWebSocket:
        def __init__(self, browser_session_id: str) -> None:
            self.query_params = {"dev": "dev-2", "browser_session_id": browser_session_id}
            self.closed: list[tuple[int, str]] = []

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed.append((code, str(reason or "")))

    tab_a = _FakeWebSocket("tab-a")
    gateway_module._track_yws_connection("ops", tab_a, device_id="dev-2")

    closed = asyncio.run(
        gateway_module._close_existing_yws_client_connections(
            "ops",
            "dev-2",
            browser_session_id="tab-b",
        )
    )

    assert closed == 0
    assert tab_a.closed == []
    assert gateway_module._active_yws_connection_total_for_client(
        "ops",
        "dev-2",
        browser_session_id="tab-b",
    ) == 0
    assert gateway_module._active_yws_connection_total_for_client(
        "ops",
        "dev-2",
        browser_session_id="tab-a",
    ) == 1

    closed = asyncio.run(
        gateway_module._close_existing_yws_client_connections(
            "ops",
            "dev-2",
            browser_session_id="tab-a",
        )
    )

    assert closed == 1
    assert tab_a.closed == [(1012, "replaced_by_new_yws_session")]
    gateway_module._untrack_yws_connection("ops", tab_a)


def test_yws_guard_limits_duplicated_tabs_by_live_page_id(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_CLIENT", 1)

    class _FakeWebSocket:
        def __init__(self, browser_page_id: str) -> None:
            self.query_params = {
                "dev": "dev-2",
                "browser_session_id": "bs-shared-duplicated-tab",
                "browser_page_id": browser_page_id,
            }
            self.closed: list[tuple[int, str]] = []

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed.append((code, str(reason or "")))

    page_a = _FakeWebSocket("page-a")
    gateway_module._track_yws_connection("ops", page_a, device_id="dev-2")

    closed = asyncio.run(
        gateway_module._close_existing_yws_client_connections(
            "ops",
            "dev-2",
            browser_page_id="page-b",
            browser_session_id="bs-shared-duplicated-tab",
        )
    )

    assert closed == 0
    assert page_a.closed == []
    assert gateway_module._active_yws_connection_total_for_client(
        "ops",
        "dev-2",
        browser_page_id="page-a",
        browser_session_id="bs-shared-duplicated-tab",
    ) == 1
    assert gateway_module._active_yws_connection_total_for_client(
        "ops",
        "dev-2",
        browser_page_id="page-b",
        browser_session_id="bs-shared-duplicated-tab",
    ) == 0

    gateway_module._untrack_yws_connection("ops", page_a)


def test_yws_guard_default_replaces_scoped_client_sessions(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._YWS_GUARD_DIAG.clear()
    assert gateway_module._YWS_REPLACE_SCOPED_CLIENT_CONNECTIONS is True
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_CLIENT", 2)

    class _FakeWebSocket:
        query_params = {"dev": "dev-2", "browser_session_id": "tab-a"}

        def __init__(self, name: str) -> None:
            self.name = name
            self.closed: list[tuple[int, str]] = []

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed.append((code, str(reason or "")))

    first = _FakeWebSocket("first")
    gateway_module._track_yws_connection("ops", first, device_id="dev-2")

    closed = asyncio.run(
        gateway_module._close_existing_yws_client_connections(
            "ops",
            "dev-2",
            browser_session_id="tab-a",
        )
    )

    assert closed == 1
    assert first.closed == [(1012, "replaced_by_new_yws_session")]
    assert gateway_module._active_yws_connection_total_for_client(
        "ops",
        "dev-2",
        browser_session_id="tab-a",
    ) == 0
    assert gateway_module._YWS_GUARD_DIAG["scoped_replaced_total"] == 1
    gateway_module._untrack_yws_connection("ops", first)


def test_yws_guard_replaces_scoped_client_sessions(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_CLIENT", 2)
    monkeypatch.setattr(gateway_module, "_YWS_REPLACE_SCOPED_CLIENT_CONNECTIONS", True)

    class _FakeWebSocket:
        query_params = {"dev": "dev-2", "browser_session_id": "tab-a"}

        def __init__(self, name: str) -> None:
            self.name = name
            self.closed: list[tuple[int, str]] = []

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed.append((code, str(reason or "")))

    first = _FakeWebSocket("first")
    second = _FakeWebSocket("second")
    gateway_module._track_yws_connection("ops", first, device_id="dev-2")
    gateway_module._track_yws_connection("ops", second, device_id="dev-2")

    closed = asyncio.run(
        gateway_module._close_existing_yws_client_connections(
            "ops",
            "dev-2",
            browser_session_id="tab-a",
        )
    )

    assert closed == 2
    assert first.closed == [(1012, "replaced_by_new_yws_session")]
    assert second.closed == [(1012, "replaced_by_new_yws_session")]
    assert gateway_module._active_yws_connection_total_for_client(
        "ops",
        "dev-2",
        browser_session_id="tab-a",
    ) == 0
    assert gateway_module._YWS_GUARD_DIAG["scoped_replaced_total"] == 2
    gateway_module._untrack_yws_connection("ops", first)
    gateway_module._untrack_yws_connection("ops", second)


def test_yws_guard_can_keep_overflow_only_policy_for_scoped_clients(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_CLIENT", 2)
    monkeypatch.setattr(gateway_module, "_YWS_REPLACE_SCOPED_CLIENT_CONNECTIONS", False)

    class _FakeWebSocket:
        query_params = {"dev": "dev-2", "browser_session_id": "tab-a"}

        def __init__(self, name: str) -> None:
            self.name = name
            self.closed: list[tuple[int, str]] = []

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed.append((code, str(reason or "")))

    first = _FakeWebSocket("first")
    second = _FakeWebSocket("second")
    gateway_module._track_yws_connection("ops", first, device_id="dev-2")
    gateway_module._track_yws_connection("ops", second, device_id="dev-2")

    closed = asyncio.run(
        gateway_module._close_existing_yws_client_connections(
            "ops",
            "dev-2",
            browser_session_id="tab-a",
        )
    )

    assert closed == 1
    assert first.closed == [(1012, "replaced_by_new_yws_session")]
    assert second.closed == []
    gateway_module._untrack_yws_connection("ops", first)
    gateway_module._untrack_yws_connection("ops", second)


def test_yws_impl_aborts_when_room_ready_times_out(monkeypatch) -> None:
    gateway_module._TRANSPORT_STATE["yws"].update(
        {
            "active_connections": 0,
            "open_total": 0,
            "close_total": 0,
            "last_open_at": 0.0,
            "last_close_at": 0.0,
        }
    )
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._YROOM_LIFECYCLE.clear()
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_TIMEOUT_S", 0.01)
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_MAX_S", 0.01)
    events: list[tuple[str, dict[str, object] | None]] = []

    class _FakeWebSocket:
        query_params = {"dev": "dev-timeout"}
        close_calls: list[tuple[int, str]]

        def __init__(self) -> None:
            self.close_calls = []

        async def accept(self) -> None:
            return None

        async def close(self, *, code: int, reason: str) -> None:
            self.close_calls.append((code, reason))

    async def _fake_start_y_server() -> None:
        return None

    async def _fake_get_room(_name: str) -> object:
        await asyncio.sleep(0.05)
        raise AssertionError("timed wait should cancel before room creation completes")

    monkeypatch.setattr(gateway_module, "start_y_server", _fake_start_y_server)
    monkeypatch.setattr(gateway_module, "_publish_runtime_event", lambda topic, payload=None, source="yjs.gateway": events.append((topic, payload)))
    monkeypatch.setattr(gateway_module.y_server, "get_room", _fake_get_room)

    websocket = _FakeWebSocket()
    asyncio.run(gateway_module._yws_impl(websocket, "desktop"))

    assert websocket.close_calls == [(1013, "room_ready_timeout")]
    assert events == []
    assert gateway_module._TRANSPORT_STATE["yws"]["active_connections"] == 0
    assert gateway_module._ACTIVE_YWS_CONNECTIONS == {}
    assert gateway_module._ACTIVE_YWS_CLIENTS == {}
    attempts = gateway_module._yws_storm_snapshot(time.time())["attempts"]
    assert attempts["last_room_timeout_attempt_id"]
    assert attempts["last_close_attempt_id"] == attempts["last_room_timeout_attempt_id"]
    assert attempts["last_close_reason"] == "room_ready_timeout"
    room_info = gateway_module.gateway_transport_snapshot()["rooms"]["desktop"]
    assert room_info["room_wait_timeout_total"] == 1
    assert room_info["last_wait_timeout_dev_id"] == "dev-timeout"
    assert room_info["last_wait_timeout_yws_attempt_id"] == attempts["last_room_timeout_attempt_id"]


def test_yws_impl_recovers_server_before_rejecting_room_when_active_limit_is_hit(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    gateway_module._YWS_OPEN_HISTORY.clear()
    gateway_module._YWS_CLIENT_OPEN_HISTORY.clear()
    gateway_module._YWS_GUARD_QUARANTINE_UNTIL.clear()
    gateway_module._YWS_GUARD_INCIDENTS.clear()
    gateway_module._YWS_GUARD_DIAG.update(
        {
            "reject_total": 0,
            "last_reject_at": 0.0,
            "last_reject_reason": "",
            "last_reject_webspace_id": "",
            "last_reject_dev_id": "",
        }
    )
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_WEBSPACE", 1)
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]
    events: list[tuple[str, dict[str, object] | None]] = []
    touched: list[dict[str, object]] = []

    class _FakeWebSocket:
        query_params = {"dev": "dev-over-limit", "client_yws_attempt_id": "cyws-over-limit"}

        def __init__(self) -> None:
            self.accepted = False
            self.closed: tuple[int, str] | None = None

        async def accept(self) -> None:
            self.accepted = True

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed = (code, str(reason or ""))

    server_start_calls: list[str] = []

    async def _start_y_server() -> None:
        server_start_calls.append("start")

    from adaos.services import access_links

    monkeypatch.setattr(access_links, "authorize_link", lambda kind, entry_id: (True, "ok"))
    monkeypatch.setattr(
        access_links,
        "touch_browser_session",
        lambda device_id, **kwargs: touched.append({"device_id": device_id, **kwargs}) or {},
    )
    monkeypatch.setattr(gateway_module, "start_y_server", _start_y_server)
    monkeypatch.setattr(gateway_module, "_publish_runtime_event", lambda topic, payload=None, source="yjs.gateway": events.append((topic, payload)))
    close_existing_calls: list[tuple[object, ...]] = []

    async def _close_existing_must_not_run(*args: object, **kwargs: object) -> int:
        close_existing_calls.append(args)
        raise AssertionError("guard should reject before replacing active YWS clients")

    monkeypatch.setattr(gateway_module, "_close_existing_yws_client_connections", _close_existing_must_not_run)

    websocket = _FakeWebSocket()
    asyncio.run(gateway_module._yws_impl(websocket, "desktop"))

    assert websocket.accepted is True
    assert websocket.closed == (1013, "yws_guard_active_limit")
    assert server_start_calls == ["start"]
    assert close_existing_calls == []
    assert touched[0]["connection_state"] == "yws_guard_active_limit"
    assert events[0][0] == "browser.session.changed"
    assert events[0][1]["yjs_channel_state"] == "rejected"
    assert events[0][1]["yjs_attempt_id"]
    assert events[0][1]["client_yws_attempt_id"] == "cyws-over-limit"
    assert events[0][1]["reason"] == "active_limit"
    assert gateway_module._YWS_GUARD_DIAG["last_reject_reason"] == "active_limit"
    attempts = gateway_module._yws_storm_snapshot(time.time())["attempts"]
    assert attempts["last_guard_reject_attempt_id"] == events[0][1]["yjs_attempt_id"]
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._YWS_GUARD_QUARANTINE_UNTIL.clear()


def test_yws_guard_allows_single_hot_reconnecting_client_replacement(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 10.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MAX_COOLDOWN_S", 40.0)
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]

    for _idx in range(3):
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot")

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")
    assert reason == ""
    assert diag["client_open_15s"] == 3
    assert diag["client_reconnect_storm"] is True
    assert diag["webspace_distinct_clients_10s"] == 1
    assert diag["dependency_recovery_allowed"] is True
    assert diag["dependency_recovery_reason"] == "single_client_reconnect_storm_replacement"
    assert not gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    assert gateway_module._YWS_GUARD_DIAG["last_client_reconnect_storm_dev_id"] == "dev-hot"
    _clear_yws_guard_state()


def test_yws_guard_rejects_sustained_single_client_reconnect_loop(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 10)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 10.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MAX_COOLDOWN_S", 40.0)
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]

    for _idx in range(6):
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot")

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")
    assert reason == "client_reconnect_storm"
    assert diag["client_open_15s"] == 6
    assert diag["client_reconnect_storm"] is True
    assert diag["webspace_distinct_clients_10s"] == 1
    assert diag["dependency_recovery_allowed"] is False
    assert diag["single_client_reconnect_escalate_at"] == 6
    assert diag["quarantine_ttl_s"] == 10.0
    assert gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    assert gateway_module._YWS_GUARD_DIAG["last_reject_reason"] == "client_reconnect_storm"

    reason_again, diag_again = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")
    assert reason_again == "client_reconnect_backoff"
    assert diag_again["quarantine_ttl_s"] is not None
    _clear_yws_guard_state()


def test_yws_guard_admits_single_recovery_when_no_active_yws_and_route_ready(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECOVERY_IN_PROGRESS_S", 10.0)
    monkeypatch.setattr(
        gateway_module,
        "_yws_guard_route_dependency_snapshot",
        lambda *, now_ts=None: {
            "ready": True,
            "reason": "route_signal_ready",
            "route_status": "ready",
        },
    )

    for _idx in range(6):
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot", browser_session_id="tab-a")

    reason, diag = gateway_module._yws_guard_reject_reason(
        "desktop",
        "dev-hot",
        browser_session_id="tab-a",
    )

    assert reason == ""
    assert diag["active_total"] == 0
    assert diag["client_reconnect_storm"] is True
    assert diag["dependency_recovery_allowed"] is True
    assert diag["dependency_recovery_reason"] == "client_reconnect_storm_no_active_yws"
    assert diag["recovery_admission_reserved"] is True
    assert diag["recovery_in_progress_ttl_s"] == 10.0
    assert not gateway_module._YWS_GUARD_QUARANTINE_UNTIL

    reason_again, diag_again = gateway_module._yws_guard_reject_reason(
        "desktop",
        "dev-hot",
        browser_session_id="tab-a",
    )
    assert reason_again == "client_recovery_in_progress"
    assert diag_again["quarantine_ttl_s"] is not None
    assert diag_again["quarantine_ttl_s"] <= 10.0
    assert not gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    _clear_yws_guard_state()


def test_yws_guard_reports_recovery_in_progress_for_active_scoped_client(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECOVERY_IN_PROGRESS_S", 10.0)
    client_key = gateway_module._yws_client_limit_key("dev-hot", browser_session_id="tab-a")
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]
    gateway_module._ACTIVE_YWS_CLIENTS["desktop"] = {client_key: 1}

    for _idx in range(6):
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot", browser_session_id="tab-a")

    reason, diag = gateway_module._yws_guard_reject_reason(
        "desktop",
        "dev-hot",
        browser_session_id="tab-a",
    )

    assert reason == "client_recovery_in_progress"
    assert diag["active_total"] == 1
    assert diag["active_client_total"] == 1
    assert diag["client_reconnect_storm"] is True
    assert diag["quarantine_ttl_s"] == 10.0
    assert not gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    _clear_yws_guard_state()


def test_yws_guard_rejects_multi_client_reconnect_storm(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 10.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MAX_COOLDOWN_S", 40.0)
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]

    for _idx in range(3):
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot")
    gateway_module._record_yws_guard_attempt("desktop", "dev-other")

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")
    assert reason == "webspace_reconnect_storm"
    assert diag["client_open_15s"] == 3
    assert diag["client_reconnect_storm"] is True
    assert diag["webspace_reconnect_storm"] is True
    assert diag["webspace_distinct_clients_10s"] == 2
    assert diag["quarantine_ttl_s"] == 10.0
    assert gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    assert gateway_module._YWS_GUARD_DIAG["last_reject_reason"] == "webspace_reconnect_storm"

    reason_again, _diag_again = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")
    assert reason_again == "client_reconnect_backoff"
    storm = gateway_module._yws_storm_snapshot(time.time())
    assert storm["client_reconnect_storm_detected"] is True
    assert storm["guard"]["quarantined_total"] == 2
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    _clear_yws_guard_state()


def test_yws_guard_admits_planned_update_reconnect_burst_when_route_is_ready(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(
        gateway_module,
        "_yws_guard_planned_transition_snapshot",
        lambda **_kwargs: {
            "active": False,
            "recently_completed": True,
            "suppress_reconnect_guard": True,
            "reason": "planned_transition_completion_grace",
            "marker": "target-1|succeeded|validate|100",
        },
    )
    monkeypatch.setattr(
        gateway_module,
        "_yws_guard_route_dependency_snapshot",
        lambda **_kwargs: {"ready": True, "reason": "route_signal_ready"},
    )

    # Simulate pressure left by three tabs reconnecting together at cutover.
    for dev_id in ("dev-a", "dev-b", "dev-c"):
        key = gateway_module._yws_guard_client_history_key("desktop", dev_id)
        gateway_module._YWS_CLIENT_ATTEMPT_HISTORY[key] = deque([time.time(), time.time()])
    webspace_key = gateway_module._yws_guard_quarantine_key("desktop")
    gateway_module._YWS_GUARD_QUARANTINE_UNTIL[webspace_key] = time.time() + 600.0
    gateway_module._YWS_GUARD_INCIDENTS[webspace_key] = {"count": 1.0, "last_at": time.time()}

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-c")

    assert reason == ""
    assert diag["planned_transition_recovery_allowed"] is True
    assert diag["planned_transition_cleared_total"] >= 2
    assert diag["route_dependency"]["ready"] is True
    assert not gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    assert not gateway_module._YWS_CLIENT_ATTEMPT_HISTORY
    assert gateway_module._YWS_GUARD_DIAG["planned_transition_recovery_total"] == 1
    _clear_yws_guard_state()


def test_yws_guard_planned_update_does_not_bypass_active_session_limit(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_WEBSPACE", 2)
    monkeypatch.setattr(
        gateway_module,
        "_yws_guard_planned_transition_snapshot",
        lambda **_kwargs: {
            "active": True,
            "recently_completed": False,
            "suppress_reconnect_guard": True,
            "reason": "planned_transition_active",
            "marker": "target-1|restarting|launch",
        },
    )
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object(), object()]

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-c")

    assert reason == "active_limit"
    assert diag["planned_transition_recovery_allowed"] is True
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    _clear_yws_guard_state()


def test_yws_guard_does_not_count_planned_transition_attempts(monkeypatch) -> None:
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(
        gateway_module,
        "_yws_guard_planned_transition_snapshot",
        lambda **_kwargs: {
            "suppress_reconnect_guard": True,
            "marker": "target-1|succeeded|validate|100",
        },
    )

    gateway_module._record_yws_guard_attempt("desktop", "dev-a")

    assert not gateway_module._YWS_CLIENT_ATTEMPT_HISTORY
    assert gateway_module._YWS_GUARD_DIAG["planned_transition_attempt_ignored_total"] == 1


def test_yws_guard_reject_hold_follows_guard_quarantine_ttl(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_REJECT_HOLD_MAX_SEC", 30.0)

    assert (
        gateway_module._yws_guard_reject_hold_seconds(
            "client_reconnect_backoff",
            {"quarantine_ttl_s": 12.0},
        )
        == 12.0
    )
    assert (
        gateway_module._yws_guard_reject_hold_seconds(
            "webspace_reconnect_storm",
            {"quarantine_ttl_s": 300.0},
        )
        == 30.0
    )
    assert gateway_module._yws_guard_reject_hold_seconds("active_limit", {"quarantine_ttl_s": 300.0}) == 0.0
    assert gateway_module._yws_guard_reject_hold_seconds("client_reconnect_backoff", {}) == 0.0

    monkeypatch.setattr(gateway_module, "_YWS_GUARD_REJECT_HOLD_MAX_SEC", 0.0)
    assert (
        gateway_module._yws_guard_reject_hold_seconds(
            "client_reconnect_backoff",
            {"quarantine_ttl_s": 12.0},
        )
        == 0.0
    )


def test_yws_guard_allows_single_client_short_session_recovery(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_SHORT_SESSION_LIMIT", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_SHORT_SESSION_WINDOW_S", 60.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MIN_STABLE_SESSION_S", 20.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 30.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MAX_COOLDOWN_S", 30.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 4)
    monkeypatch.setattr(
        gateway_module,
        "_yws_guard_route_dependency_snapshot",
        lambda *, now_ts=None: {"ready": False, "reason": "route_signal_not_ready"},
    )
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]

    for _idx in range(3):
        gateway_module._record_yws_short_session("desktop", "dev-hot", lifetime_s=6.0)
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot")

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")

    assert reason == ""
    assert diag["client_short_sessions"] == 3
    assert diag["client_short_session_storm"] is True
    assert diag["dependency_recovery_allowed"] is True
    assert diag["dependency_recovery_reason"] == "single_client_short_session_replacement"
    assert diag["quarantine_ttl_s"] is None
    assert not gateway_module._YWS_GUARD_QUARANTINE_UNTIL

    reason_again, _diag_again = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")
    assert reason_again == ""
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    _clear_yws_guard_state()


def test_yws_guard_rejects_sustained_single_client_short_session_loop(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 100)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_SHORT_SESSION_LIMIT", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_SHORT_SESSION_WINDOW_S", 60.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MIN_STABLE_SESSION_S", 20.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 30.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MAX_COOLDOWN_S", 30.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 100)
    monkeypatch.setattr(
        gateway_module,
        "_yws_guard_route_dependency_snapshot",
        lambda *, now_ts=None: {"ready": False, "reason": "route_signal_not_ready"},
    )
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]

    for _idx in range(6):
        gateway_module._record_yws_short_session("desktop", "dev-hot", lifetime_s=6.0)

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")

    assert reason == "client_short_session_storm"
    assert diag["client_short_sessions"] == 6
    assert diag["client_short_session_storm"] is True
    assert diag["dependency_recovery_allowed"] is False
    assert diag["single_client_short_session_escalate_at"] == 6
    assert diag["quarantine_ttl_s"] == 30.0
    assert gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    assert gateway_module._YWS_GUARD_DIAG["last_reject_reason"] == "client_short_session_storm"
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    _clear_yws_guard_state()


def test_yws_guard_rejects_multi_client_short_sessions_under_webspace_storm(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_SHORT_SESSION_LIMIT", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_SHORT_SESSION_WINDOW_S", 60.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MIN_STABLE_SESSION_S", 20.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 30.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MAX_COOLDOWN_S", 30.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 4)
    monkeypatch.setattr(
        gateway_module,
        "_yws_guard_route_dependency_snapshot",
        lambda *, now_ts=None: {"ready": False, "reason": "route_signal_not_ready"},
    )
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]

    for _idx in range(3):
        gateway_module._record_yws_short_session("desktop", "dev-hot", lifetime_s=6.0)
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot")
    gateway_module._record_yws_guard_attempt("desktop", "dev-other")

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")

    assert reason == "webspace_reconnect_storm"
    assert diag["client_short_sessions"] == 3
    assert diag["client_short_session_storm"] is True
    assert diag["webspace_distinct_clients_10s"] == 2
    assert diag["quarantine_ttl_s"] == 30.0
    assert gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    _clear_yws_guard_state()


def test_yws_guard_allows_short_session_rescue_without_active_yws(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_SHORT_SESSION_LIMIT", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_SHORT_SESSION_WINDOW_S", 60.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MIN_STABLE_SESSION_S", 20.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 30.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MAX_COOLDOWN_S", 30.0)
    monkeypatch.setattr(
        gateway_module,
        "_yws_guard_route_dependency_snapshot",
        lambda *, now_ts=None: {"ready": False, "reason": "route_signal_not_ready"},
    )

    for _idx in range(3):
        gateway_module._record_yws_short_session("desktop", "dev-hot", lifetime_s=6.0)
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot")

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")

    assert reason == ""
    assert diag["client_short_sessions"] == 3
    assert diag["client_short_session_storm"] is True
    assert diag["dependency_recovery_allowed"] is True
    assert diag["dependency_recovery_reason"] == "client_short_session_storm_no_active_yws"
    assert not gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    _clear_yws_guard_state()


def test_yws_guard_allows_short_session_recovery_when_route_dependency_ready(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_SHORT_SESSION_LIMIT", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_SHORT_SESSION_WINDOW_S", 60.0)
    monkeypatch.setattr(
        gateway_module,
        "_yws_guard_route_dependency_snapshot",
        lambda *, now_ts=None: {
            "ready": True,
            "reason": "fresh_lightweight_route_probe",
            "route_status": "ready",
        },
    )

    for _idx in range(3):
        gateway_module._record_yws_short_session("desktop", "dev-hot", lifetime_s=6.0)
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot")

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")

    assert reason == ""
    assert diag["client_short_sessions"] == 3
    assert diag["client_short_session_storm"] is True
    assert diag["dependency_recovery_allowed"] is True
    assert diag["dependency_recovery_reason"] == "client_short_session_storm"
    assert diag["route_dependency"]["reason"] == "fresh_lightweight_route_probe"
    assert gateway_module._YWS_GUARD_DIAG["dependency_recovery_allowed_total"] == 1
    assert not gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    _clear_yws_guard_state()


def test_yws_guard_route_dependency_ignores_sync_backpressure_frame_degradation(monkeypatch) -> None:
    reliability = importlib.import_module("adaos.services.reliability")
    monkeypatch.setattr(
        reliability,
        "runtime_signal_snapshot",
        lambda: {
            "route": {
                "status": "ready",
                "summary": "hub route relay subscription installed",
                "details": {},
            }
        },
    )
    monkeypatch.setattr(
        reliability,
        "hub_root_protocol_snapshot",
        lambda *, now_ts=None: {
            "assessment": {"state": "nominal"},
            "route_runtime": {
                "active_tunnels": 2,
                "pending_tunnels": 0,
                "pending_events": 0,
                "pending_chunks": 0,
                "guardrail_active": False,
                "flows": {
                    "control": {"state": "active", "reason": "route_control_session_active"},
                    "frame": {
                        "state": "degraded",
                        "reason": "recent_error:sync_backpressure_late_drop",
                        "last_event": "sync_backpressure_late_drop",
                        "last_error": "route_sync_backpressure",
                    },
                },
            },
        },
    )

    dependency = gateway_module._yws_guard_route_dependency_snapshot(now_ts=time.time())

    assert dependency["ready"] is True
    assert dependency["reason"] == "route_signal_ready"
    assert dependency["frame_degraded_by_sync_shedding"] is True
    assert dependency["pressure"] == []


def test_yws_guard_scopes_reconnect_history_by_browser_session(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 10)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 10.0)

    gateway_module._record_yws_guard_attempt("desktop", "dev-hot", browser_session_id="tab-a")
    gateway_module._record_yws_guard_attempt("desktop", "dev-hot", browser_session_id="tab-a")
    gateway_module._record_yws_guard_attempt("desktop", "dev-hot", browser_session_id="tab-b")

    reason, diag = gateway_module._yws_guard_reject_reason(
        "desktop",
        "dev-hot",
        browser_session_id="tab-a",
    )

    assert reason == ""
    assert diag["client_open_15s"] == 2
    assert not gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    _clear_yws_guard_state()


def test_yws_guard_rejects_client_backoff_even_without_active_yws() -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    client_key = gateway_module._yws_guard_quarantine_key("desktop", "dev-hot")
    gateway_module._YWS_GUARD_QUARANTINE_UNTIL[client_key] = time.time() + 300.0

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")

    assert reason == "client_reconnect_backoff"
    assert diag["client_quarantine_cleared"] is False
    assert client_key in gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    _clear_yws_guard_state()


def test_yws_guard_scoped_replacement_keeps_client_backoff_quarantined(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_REPLACE_SCOPED_CLIENT_CONNECTIONS", True)
    client_key = gateway_module._yws_guard_client_history_key(
        "desktop",
        "dev-hot",
        browser_session_id="tab-a",
    )
    gateway_module._YWS_GUARD_QUARANTINE_UNTIL[client_key] = time.time() + 300.0

    class _FakeWebSocket:
        query_params = {"dev": "dev-hot", "browser_session_id": "tab-a"}

        def __init__(self) -> None:
            self.closed: list[tuple[int, str]] = []

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            self.closed.append((code, str(reason or "")))

    stale = _FakeWebSocket()
    gateway_module._track_yws_connection("desktop", stale, device_id="dev-hot")

    closed = asyncio.run(
        gateway_module._close_existing_yws_client_connections(
            "desktop",
            "dev-hot",
            browser_session_id="tab-a",
        )
    )
    reason, diag = gateway_module._yws_guard_reject_reason(
        "desktop",
        "dev-hot",
        browser_session_id="tab-a",
    )

    assert closed == 1
    assert stale.closed == [(1012, "replaced_by_new_yws_session")]
    assert reason == "client_reconnect_backoff"
    assert diag["active_total"] == 0
    assert diag["dependency_recovery_allowed"] is False
    _clear_yws_guard_state()


def test_yws_guard_observes_webspace_reconnect_storm_without_quarantine(monkeypatch) -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_RECENT_OPEN_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 10.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MAX_COOLDOWN_S", 40.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_ESCALATION_WINDOW_S", 3600.0)
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]

    gateway_module._record_yws_guard_attempt("desktop", "dev-hot-a")
    gateway_module._record_yws_guard_attempt("desktop", "dev-hot-b")
    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot-c")
    assert reason == "webspace_reconnect_storm"
    assert diag["webspace_reconnect_storm"] is True
    assert diag["quarantine_ttl_s"] == 10.0
    assert diag["webspace_distinct_clients_10s"] == 2
    assert gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    assert gateway_module._YWS_GUARD_DIAG["last_webspace_reconnect_storm_webspace_id"] == "desktop"

    gateway_module._YWS_GUARD_QUARANTINE_UNTIL.clear()
    gateway_module._YWS_CLIENT_ATTEMPT_HISTORY.clear()
    gateway_module._record_yws_guard_attempt("desktop", "dev-hot-a")
    gateway_module._record_yws_guard_attempt("desktop", "dev-hot-b")
    reason2, diag2 = gateway_module._yws_guard_reject_reason("desktop", "dev-hot-c")
    assert reason2 == "webspace_reconnect_storm"
    assert diag2["webspace_reconnect_storm"] is True
    assert diag2["quarantine_ttl_s"] == 20.0
    assert gateway_module._YWS_GUARD_INCIDENTS
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    _clear_yws_guard_state()


def test_yws_guard_allows_rescue_connection_when_webspace_backoff_has_no_active_yws() -> None:
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    gateway_module._YWS_GUARD_DIAG.clear()
    webspace_key = gateway_module._yws_guard_quarantine_key("desktop")
    gateway_module._YWS_GUARD_QUARANTINE_UNTIL[webspace_key] = time.time() + 300.0

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")

    assert reason == ""
    assert diag["webspace_quarantine_cleared"] is False
    assert webspace_key in gateway_module._YWS_GUARD_QUARANTINE_UNTIL
    _clear_yws_guard_state()


def test_acquire_yws_room_uses_cache_when_bootstrap_lags(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_TIMEOUT_S", 0.01)
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_MAX_S", 0.05)
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_POLL_S", 0.005)

    class _FakeRoom:
        pass

    room = _FakeRoom()
    original_rooms = gateway_module.y_server.rooms
    gateway_module.y_server.rooms = {}

    async def _fake_get_room(_name: str) -> object:
        await asyncio.sleep(0.2)
        return room

    async def _exercise() -> object:
        task = asyncio.create_task(gateway_module._acquire_yws_room("desktop", "dev-cache"))
        await asyncio.sleep(0.015)
        gateway_module.y_server.rooms["desktop"] = room
        return await task

    monkeypatch.setattr(gateway_module.y_server, "get_room", _fake_get_room)
    try:
        resolved = asyncio.run(_exercise())
    finally:
        gateway_module.y_server.rooms = original_rooms

    assert resolved is room


@pytest.mark.parametrize("publish_target", [True, False])
def test_cold_yws_waits_for_the_navigation_owner(monkeypatch, publish_target) -> None:
    from adaos.services.yjs import projection_convergence as convergence

    webspace = f"cold-home-attachment-{publish_target}"
    request = "nav:startup:home"
    room = object()
    convergence.publish(webspace, {
        "generation": "previous", "scenario_id": "small_cities_analytics", "complete": True,
    })
    assert convergence.claim_navigation(webspace, request, target=convergence.NavigationTarget("web_desktop"))
    monkeypatch.setattr(gateway_module.y_server, "rooms", {})
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_MAX_S", 1.0 if publish_target else 0.02)
    bootstrap_calls = []

    async def get_room(name):
        bootstrap_calls.append(name)
        assert convergence.current_navigation_projection(name)["scenario_id"] == "web_desktop"
        return gateway_module.y_server.rooms[name]

    monkeypatch.setattr(gateway_module.y_server, "get_room", get_room)

    async def exercise():
        attachment = asyncio.create_task(gateway_module._acquire_yws_room(webspace, "browser"))
        await asyncio.sleep(0)
        assert not attachment.done()
        assert bootstrap_calls == []
        if not publish_target:
            with pytest.raises(gateway_module.BrowserControlBusy, match="workspace_selection_navigation_pending"):
                await attachment
            assert bootstrap_calls == []
            assert convergence.navigation_is_current(webspace, request)
            return
        gateway_module.y_server.rooms[webspace] = room
        convergence.publish(webspace, {
            "generation": "home", "scenario_id": "web_desktop", "complete": True, "navigation_id": request,
        })
        assert await attachment is room
        assert bootstrap_calls == [webspace]

    asyncio.run(exercise())


def test_acquire_yws_room_shares_one_room_across_devices_in_same_webspace(monkeypatch) -> None:
    """Browser identity selects a connection, never a private Webspace state."""
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_TIMEOUT_S", 0.0)
    rooms: dict[str, object] = {}
    calls = []

    async def _fake_get_room(name: str) -> object:
        calls.append(name)
        await asyncio.sleep(0)
        return rooms.setdefault(name, object())

    async def _exercise() -> tuple[object, object, object]:
        first, second, other = await asyncio.gather(
            gateway_module._acquire_yws_room(
                "dev1-dev",
                "browser-device-a",
                yws_attempt_id="webrtc-yjs:page-a",
            ),
            gateway_module._acquire_yws_room(
                "dev1-dev",
                "browser-device-b",
                yws_attempt_id="webrtc-yjs:page-b",
            ),
            gateway_module._acquire_yws_room(
                "desktop",
                "browser-device-a",
                yws_attempt_id="webrtc-yjs:page-c",
            ),
        )
        return first, second, other

    monkeypatch.setattr(gateway_module.y_server, "get_room", _fake_get_room)

    first, second, other = asyncio.run(_exercise())

    assert first is second
    assert first is not other
    assert set(rooms) == {"dev1-dev", "desktop"}
    assert sorted(calls) == ["desktop", "dev1-dev"]


def test_acquire_yws_room_leaves_bootstrap_running_after_wait_timeout(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_TIMEOUT_S", 0.01)
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_MAX_S", 0.01)
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_POLL_S", 0.005)

    state = {"completed": False, "cancelled": False}

    class _FakeRoom:
        pass

    async def _fake_get_room(_name: str) -> object:
        try:
            await asyncio.sleep(0.03)
            state["completed"] = True
            return _FakeRoom()
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    async def _exercise() -> None:
        try:
            await gateway_module._acquire_yws_room("desktop", "dev-timeout")
        except asyncio.TimeoutError:
            pass
        await asyncio.sleep(0.05)

    monkeypatch.setattr(gateway_module.y_server, "get_room", _fake_get_room)

    asyncio.run(_exercise())

    assert state == {"completed": True, "cancelled": False}


@pytest.fixture
def isolated_yws_admissions(monkeypatch):
    monkeypatch.setattr(gateway_module, "_ACTIVE_YWS_CONNECTIONS", {})
    monkeypatch.setattr(gateway_module, "_ACTIVE_YWS_CLIENTS", {})
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_DIAG", {})
    transport = dict(active_connections=0, open_total=0, close_total=0)
    monkeypatch.setitem(gateway_module._TRANSPORT_STATE, "yws", transport)
    monkeypatch.setattr(gateway_module, "_IDLE_ROOM_EVICT_SEC", 0)
    _clear_yws_guard_state()
    yield transport
    _clear_yws_guard_state()


def test_yws_admission_counts_each_socket_once(isolated_yws_admissions) -> None:
    first = SimpleNamespace(query_params={})
    second = SimpleNamespace(query_params={"dev": "same-device"})
    # The fallback identity must survive cleanup even though it is absent
    # from the first socket's query parameters.
    assert gateway_module._track_yws_connection("desktop", first, device_id="same-device")
    assert gateway_module._track_yws_connection("desktop", second, device_id="same-device")
    assert not gateway_module._track_yws_connection("desktop", first, device_id="same-device")
    assert gateway_module._ACTIVE_YWS_CLIENTS["desktop"] == {"same-device": 2}
    assert gateway_module._untrack_yws_connection("desktop", first)
    assert not gateway_module._untrack_yws_connection("desktop", first)
    assert gateway_module._ACTIVE_YWS_CLIENTS["desktop"] == {"same-device": 1}
    assert isolated_yws_admissions["active_connections"] == 1
    assert gateway_module._untrack_yws_connection("desktop", second)
    assert gateway_module._ACTIVE_YWS_CONNECTIONS == {}
    assert gateway_module._ACTIVE_YWS_CLIENTS == {}
    assert isolated_yws_admissions["open_total"] == isolated_yws_admissions["close_total"] == 2


def test_yws_admission_retires_terminal_sockets_but_preserves_healthy_capacity(
    monkeypatch, isolated_yws_admissions
) -> None:
    from starlette.websockets import WebSocketState

    monkeypatch.setattr(gateway_module, "_YWS_MAX_ACTIVE_PER_WEBSPACE", 2)
    healthy = SimpleNamespace(
        query_params={"dev": "healthy"},
        client_state=WebSocketState.CONNECTED,
        application_state=WebSocketState.CONNECTED,
    )
    departed = SimpleNamespace(
        query_params={"dev": "departed"},
        client_state=WebSocketState.DISCONNECTED,
        application_state=WebSocketState.CONNECTED,
    )
    gateway_module._track_yws_connection("desktop", healthy)
    gateway_module._track_yws_connection("desktop", departed)
    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "new-device")
    assert reason == ""
    assert diag["active_total"] == 1
    assert gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] == [healthy]
    assert gateway_module._YWS_GUARD_DIAG["terminal_pruned_total"] == 1
    assert not gateway_module._untrack_yws_connection("desktop", departed)
    other = SimpleNamespace(
        query_params={"dev": "other"},
        client_state=WebSocketState.CONNECTED,
        application_state=WebSocketState.CONNECTED,
    )
    gateway_module._track_yws_connection("desktop", other)
    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "new-device")
    assert reason == "active_limit"
    assert diag["active_total"] == 2
    assert gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] == [healthy, other]
    assert isolated_yws_admissions["active_connections"] == 2
    gateway_module._untrack_yws_connection("desktop", healthy)
    gateway_module._untrack_yws_connection("desktop", other)


@pytest.mark.parametrize("stage", ["presence_cancelled", "presence_blocked", "access_watch_failed", "repair_replay_failed"])
def test_yws_admission_releases_capacity_across_setup_and_companion_exit(
    stage, monkeypatch, isolated_yws_admissions
) -> None:
    from adaos.services import access_links, desktop_access

    class _FakeWebSocket:
        query_params = {"dev": "cleanup-device", "browser_page_id": "cleanup-page"}

        async def accept(self):
            pass

    async def _exercise():
        finished_companion = asyncio.Event()
        entered_room = False

        class _Room:
            async def serve(self, _adapter):
                nonlocal entered_room
                entered_room = True
                await asyncio.wait_for(finished_companion.wait(), timeout=1)

        async def _start():
            pass

        async def _acquire(*args, **kwargs):
            return _Room()

        async def _presence(*args, **kwargs):
            if stage == "presence_cancelled":
                finished_companion.set()
                raise asyncio.CancelledError()
            if stage == "presence_blocked":
                finished_companion.set()
                await asyncio.Future()

        async def _watch(*args, **kwargs):
            if stage == "access_watch_failed":
                finished_companion.set()
                raise RuntimeError("access watcher already finished")
            await asyncio.Future()

        async def _replay(*args, **kwargs):
            if stage == "repair_replay_failed":
                finished_companion.set()
                raise RuntimeError("repair replay already finished")
            await asyncio.Future()

        monkeypatch.setattr(access_links, "authorize_link", lambda *args: (True, "ok"))
        monkeypatch.setattr(access_links, "touch_browser_session", lambda *args, **kwargs: {})
        monkeypatch.setattr(desktop_access, "watch_desktop_access", _watch)
        monkeypatch.setattr(gateway_module, "start_y_server", _start)
        monkeypatch.setattr(gateway_module, "_acquire_yws_room", _acquire)
        monkeypatch.setattr(gateway_module, "_update_device_presence", _presence)
        monkeypatch.setattr(gateway_module, "_flush_pending_effective_repair_replays", _replay)
        monkeypatch.setattr(gateway_module, "_publish_runtime_event", lambda *args, **kwargs: None)
        await gateway_module._yws_impl(_FakeWebSocket(), "desktop")
        # Best-effort presence may be cancelled or blocked independently of
        # admission. The room must serve, and capacity must still retire.
        assert entered_room
        assert gateway_module._ACTIVE_YWS_CONNECTIONS == {}
        assert gateway_module._ACTIVE_YWS_CLIENTS == {}
        assert isolated_yws_admissions["active_connections"] == 0
        assert isolated_yws_admissions["open_total"] == isolated_yws_admissions["close_total"] == 1

    asyncio.run(_exercise())


def test_yws_impl_cleans_up_after_first_message_timeout(monkeypatch) -> None:
    gateway_module._TRANSPORT_STATE["yws"].update(
        {
            "active_connections": 0,
            "open_total": 0,
            "close_total": 0,
            "last_open_at": 0.0,
            "last_close_at": 0.0,
        }
    )
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CLIENTS.clear()
    _clear_yws_guard_state()
    monkeypatch.setattr(gateway_module, "_YWS_ROOM_READY_TIMEOUT_S", 1.0)
    monkeypatch.setattr(gateway_module, "_YWS_FIRST_MESSAGE_TIMEOUT_S", 0.01)
    events: list[tuple[str, dict[str, object] | None]] = []

    class _FakeWebSocket:
        query_params = {"dev": "dev-first-timeout", "client_yws_attempt_id": "cyws-first-timeout"}
        close_code = None

        async def accept(self) -> None:
            return None

        async def send_bytes(self, _message: bytes) -> None:
            return None

        async def receive(self) -> dict[str, object]:
            await asyncio.sleep(0.05)
            return {"type": "websocket.receive", "bytes": b""}

    class _FakeRoom:
        async def serve(self, websocket) -> None:
            async for _message in websocket:
                raise AssertionError("the adapter should stop iteration before yielding a message")

    async def _fake_start_y_server() -> None:
        return None

    async def _fake_get_room(_name: str) -> object:
        return _FakeRoom()

    monkeypatch.setattr(gateway_module, "start_y_server", _fake_start_y_server)
    monkeypatch.setattr(gateway_module, "_publish_runtime_event", lambda topic, payload=None, source="yjs.gateway": events.append((topic, payload)))
    monkeypatch.setattr(gateway_module.y_server, "get_room", _fake_get_room)

    asyncio.run(gateway_module._yws_impl(_FakeWebSocket(), "desktop"))

    assert [topic for topic, _payload in events] == [
        "browser.session.changed",
        "browser.session.changed",
    ]
    assert events[0][1]["connection_state"] == "connected"
    assert events[1][1]["connection_state"] == "closed"
    assert events[0][1]["yjs_attempt_id"] == events[1][1]["yjs_attempt_id"]
    assert events[0][1]["client_yws_attempt_id"] == "cyws-first-timeout"
    assert events[1][1]["client_yws_attempt_id"] == "cyws-first-timeout"
    assert gateway_module._TRANSPORT_STATE["yws"]["active_connections"] == 0
    assert gateway_module._TRANSPORT_STATE["yws"]["open_total"] == 1
    assert gateway_module._TRANSPORT_STATE["yws"]["close_total"] == 1
    assert gateway_module._ACTIVE_YWS_CONNECTIONS == {}
    assert gateway_module._ACTIVE_YWS_CLIENTS == {}


def test_register_ws_event_subscriptions_installs_forwarder_once(monkeypatch) -> None:
    bus = _FakeBus()
    websocket = _FakeEventWebSocket()

    gateway_module._WS_EVENT_SUBSCRIBERS.clear()
    gateway_module._WS_EVENT_FORWARDER_INSTALLED = False
    monkeypatch.setattr(
        gateway_module,
        "get_agent_ctx",
        lambda: SimpleNamespace(bus=bus),
    )

    loop = asyncio.new_event_loop()
    try:
        added = gateway_module._register_ws_event_subscriptions(
            websocket,
            loop,
            ["core.update.status", "core.update.status"],
        )
        second = gateway_module._register_ws_event_subscriptions(
            websocket,
            loop,
            ["core.update.status"],
        )
    finally:
        loop.close()
        gateway_module._unregister_ws_event_subscriptions(websocket)
        gateway_module._WS_EVENT_SUBSCRIBERS.clear()
        gateway_module._WS_EVENT_FORWARDER_INSTALLED = False

    assert added == ({"core.update.status"}, set())
    assert second == (set(), set())
    assert [(prefix, getattr(handler, "__name__", "")) for prefix, handler in bus.subscriptions] == [
        ("*", "_forward_ws_bus_event")
    ]


def test_events_ws_refreshes_snapshots_for_new_shared_consumer_without_duplicate_demand(monkeypatch) -> None:
    from adaos.services import desktop_access

    bus = _FakeBus()
    snapshots: list[set[str]] = []
    stream_snapshots: list[set[str]] = []
    projection_snapshots: list[set[str]] = []
    demand_changes: list[str] = []
    owner_thread = threading.get_ident()
    approval_threads: list[int] = []
    demand_threads: list[int] = []

    class SharedConsumersWebSocket:
        query_params: dict[str, str] = {}
        headers: dict[str, str] = {}
        scope = {"client": ("127.0.0.1", 9348)}

        def __init__(self) -> None:
            self.messages = iter([
                {"type": "subscribe", "topics": ["node.status"]},
                {"type": "subscribe", "topics": ["node.status"]},
                {"type": "subscribe", "topics": ["node.status"], "refresh": True},
            ])

        async def accept(self) -> None:
            pass

        async def receive_text(self) -> str:
            message = next(self.messages, None)
            if message is None:
                # A real consumer remains connected while its ordered
                # subscription worker publishes the two requested snapshots.
                async def wait_snapshots():
                    while len(projection_snapshots) < 2:
                        await asyncio.sleep(0.001)
                await asyncio.wait_for(wait_snapshots(), timeout=2)
                raise gateway_module.WebSocketDisconnect()
            return json.dumps(message)

        async def send_text(self, _message: str) -> None:
            pass

    async def send_snapshots(_websocket, topics):
        snapshots.append(topics)

    def approve_topics(_principal, topics):
        approval_threads.append(threading.get_ident())
        return topics

    def change_demand(_topics, *, action, **_kwargs):
        demand_threads.append(threading.get_ident())
        demand_changes.append(action)

    monkeypatch.setattr(desktop_access, "filter_desktop_topics", approve_topics)
    monkeypatch.setattr(gateway_module, "get_agent_ctx", lambda: SimpleNamespace(bus=bus))
    monkeypatch.setattr(gateway_module, "_send_initial_ws_event_messages", send_snapshots)
    monkeypatch.setattr(gateway_module, "_request_webio_stream_snapshots", lambda topics, **_kwargs: stream_snapshots.append(topics))
    monkeypatch.setattr(gateway_module, "_request_webio_yjs_projection_snapshots", lambda topics, **_kwargs: projection_snapshots.append(topics))
    monkeypatch.setattr(gateway_module, "_publish_webio_stream_subscription_change", change_demand)

    gateway_module._WS_EVENT_SUBSCRIBERS.clear()
    gateway_module._WS_EVENT_FORWARDER_INSTALLED = False
    try:
        asyncio.run(gateway_module.events_ws(SharedConsumersWebSocket()))  # type: ignore[arg-type]
    finally:
        gateway_module._WS_EVENT_SUBSCRIBERS.clear()
        gateway_module._WS_EVENT_FORWARDER_INSTALLED = False

    assert snapshots == [{"node.status"}, {"node.status"}]
    assert stream_snapshots == snapshots
    assert projection_snapshots == snapshots
    assert demand_changes == ["subscribed", "unsubscribed"]
    assert len(approval_threads) == 2  # identical outstanding subscription coalesced
    assert all(thread != owner_thread for thread in approval_threads + demand_threads)


def test_events_ws_registration_ack_is_not_blocked_by_snapshot_worker(monkeypatch) -> None:
    from adaos.services import desktop_access

    snapshot_entered = threading.Event()
    release_snapshot = threading.Event()
    observed: list[str] = []
    bus = _FakeBus()

    async def _exercise() -> None:
        ack = asyncio.Event()

        class Browser:
            query_params: dict[str, str] = {}
            headers: dict[str, str] = {}
            scope = {"client": ("127.0.0.1", 9348)}
            step = 0

            async def accept(self):
                pass

            async def receive_text(self):
                self.step += 1
                if self.step == 1:
                    return json.dumps({"type": "subscribe", "topics": ["node.status"]})
                if self.step == 2:
                    async def wait_snapshot():
                        while not snapshot_entered.is_set():
                            await asyncio.sleep(0.001)
                    await asyncio.wait_for(wait_snapshot(), 2)
                    return json.dumps({"ch": "events", "t": "cmd", "id": "register", "kind": "device.register", "payload": {"device_id": "busy-browser", "webspace_id": "desktop"}})
                await asyncio.wait_for(ack.wait(), 1)
                assert not release_snapshot.is_set()
                release_snapshot.set()
                raise gateway_module.WebSocketDisconnect()

            async def send_text(self, message):
                row = json.loads(message)
                if row.get("t") == "ack" and row.get("id") == "register":
                    assert row.get("ok") is True
                    observed.append("ack")
                    ack.set()

        def blocked_snapshot(*_args):
            snapshot_entered.set()
            assert release_snapshot.wait(5)
            observed.append("snapshot_complete")

        async def register(**kwargs):
            await kwargs["send_response"]({"ch": "events", "t": "ack", "id": kwargs["cmd_id"], "ok": True})
            return "desktop"

        monkeypatch.setattr(desktop_access, "filter_desktop_topics", lambda _, topics: topics)
        monkeypatch.setattr(gateway_module, "get_agent_ctx", lambda: SimpleNamespace(bus=bus))
        monkeypatch.setattr(gateway_module, "_request_ws_subscription_snapshots", blocked_snapshot)
        monkeypatch.setattr(gateway_module, "process_events_command", register)
        monkeypatch.setattr(gateway_module, "_publish_ws_subscription_change", lambda *args: None)
        gateway_module._WS_EVENT_SUBSCRIBERS.clear()
        gateway_module._WS_EVENT_FORWARDER_INSTALLED = False
        try:
            await asyncio.wait_for(gateway_module.events_ws(Browser()), 4)
        finally:
            release_snapshot.set()
            gateway_module._WS_EVENT_SUBSCRIBERS.clear()
            gateway_module._WS_EVENT_FORWARDER_INSTALLED = False

    asyncio.run(_exercise())
    assert observed == ["ack", "snapshot_complete"]


def test_iter_initial_ws_event_messages_includes_hub_node_status(monkeypatch) -> None:
    bootstrap_module = types.ModuleType("adaos.services.bootstrap")
    bootstrap_module.load_config = lambda *args, **kwargs: SimpleNamespace(role="hub")
    bootstrap_module.is_ready = lambda *args, **kwargs: True
    monkeypatch.setitem(sys.modules, "adaos.services.bootstrap", bootstrap_module)
    from adaos.services.system_model import service as system_model_service

    monkeypatch.setattr(
        system_model_service,
        "current_node_status_push_payload",
        lambda: {
            "ready": True,
            "updated_at": 123.0,
            "heartbeat_interval_s": 5.0,
        },
    )
    monkeypatch.setattr(gateway_module.time, "time", lambda: 321.0)

    messages = gateway_module._iter_initial_ws_event_messages({"node.status"})

    assert messages == [
        {
            "ch": "events",
            "t": "evt",
            "kind": "node.status",
            "payload": {
                "ready": True,
                "updated_at": 123.0,
                "heartbeat_interval_s": 5.0,
            },
            "source": "node.status",
            "ts": 321.0,
        }
    ]


def test_iter_initial_ws_event_messages_includes_supervisor_raw_status(monkeypatch) -> None:
    from adaos.services import core_update as core_update_module

    monkeypatch.setattr(
        core_update_module,
        "read_public_update_status",
        lambda: {
            "ok": True,
            "status": {"state": "countdown", "phase": "scheduled"},
            "attempt": {"state": "planned"},
            "runtime": {"transition_mode": "warm_switch"},
            "_served_by": "supervisor",
        },
    )
    monkeypatch.setattr(gateway_module.time, "time", lambda: 654.0)

    messages = gateway_module._iter_initial_ws_event_messages({"supervisor.update.status.raw"})

    assert messages == [
        {
            "ch": "events",
            "t": "evt",
            "kind": "supervisor.update.status.raw",
            "payload": {
                "ok": True,
                "status": {"state": "countdown", "phase": "scheduled"},
                "attempt": {"state": "planned"},
                "runtime": {"transition_mode": "warm_switch"},
                "_served_by": "supervisor",
            },
            "source": "supervisor.update.status.raw",
            "ts": 654.0,
        }
    ]


def test_forward_ws_bus_event_delivers_core_update_status(monkeypatch) -> None:
    websocket = _FakeEventWebSocket()

    gateway_module._WS_EVENT_SUBSCRIBERS.clear()
    gateway_module._WS_EVENT_FORWARDER_INSTALLED = False

    loop = asyncio.new_event_loop()
    try:
        gateway_module._WS_EVENT_SUBSCRIBERS[id(websocket)] = {
            "websocket": websocket,
            "loop": loop,
            "topics": {"core.update.status"},
        }

        gateway_module._forward_ws_bus_event(
            SimpleNamespace(
                type="core.update.status",
                payload={"state": "countdown"},
                source="supervisor",
                ts=321.0,
            )
        )
        loop.run_until_complete(asyncio.sleep(0))
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()
        gateway_module._WS_EVENT_SUBSCRIBERS.clear()
        gateway_module._WS_EVENT_SEND_STATES.clear()

    assert websocket.messages == [
        {
            "ch": "events",
            "t": "evt",
            "kind": "core.update.status",
            "payload": {"state": "countdown"},
            "source": "supervisor",
            "ts": 321.0,
        }
    ]


@pytest.mark.parametrize("disconnect_type", [gateway_module.WebSocketDisconnect, RuntimeError])
def test_ws_event_send_queue_consumes_disconnect_and_does_not_count_delivery(monkeypatch, disconnect_type) -> None:
    class ClosingWebSocket:
        async def send_text(self, message):
            raise disconnect_type()

    websocket = ClosingWebSocket()
    monkeypatch.setattr(gateway_module, "_WS_EVENT_SEND_STATES", {})
    monkeypatch.setattr(gateway_module, "_WS_EVENT_SUBSCRIBERS", {id(websocket): {"topics": set()}})
    monkeypatch.setattr(gateway_module, "_WS_EVENT_SEND_DIAG", {**gateway_module._WS_EVENT_SEND_DIAG, "sent_total": 0})

    async def run():
        gateway_module._enqueue_ws_event_message(websocket, {"kind": "node.status", "payload": {"seq": 1}})
        gateway_module._enqueue_ws_event_message(websocket, {"kind": "node.status", "payload": {"seq": 2}})
        task = gateway_module._WS_EVENT_SEND_STATES[id(websocket)]["task"]
        await task
        assert task.exception() is None

    asyncio.run(run())
    assert id(websocket) not in gateway_module._WS_EVENT_SEND_STATES
    assert id(websocket) not in gateway_module._WS_EVENT_SUBSCRIBERS
    assert gateway_module._WS_EVENT_SEND_DIAG["sent_total"] == 0


def test_ws_event_send_queue_coalesces_hot_events(monkeypatch) -> None:
    websocket = _FakeEventWebSocket()
    monkeypatch.setattr(gateway_module, "_WS_EVENT_SEND_QUEUE_LIMIT", 2)
    gateway_module._WS_EVENT_SEND_STATES.clear()
    gateway_module._WS_EVENT_SEND_DIAG["coalesced_total"] = 0

    async def _run() -> None:
        gateway_module._enqueue_ws_event_message(
            websocket,
            {"ch": "events", "t": "evt", "kind": "node.status", "payload": {"seq": 1}, "source": "test", "ts": 1.0},
        )
        gateway_module._enqueue_ws_event_message(
            websocket,
            {"ch": "events", "t": "evt", "kind": "core.update.status", "payload": {"seq": 2}, "source": "test", "ts": 2.0},
        )
        gateway_module._enqueue_ws_event_message(
            websocket,
            {"ch": "events", "t": "evt", "kind": "node.status", "payload": {"seq": 3}, "source": "test", "ts": 3.0},
        )
        state = gateway_module._WS_EVENT_SEND_STATES[id(websocket)]
        queued = list(state["queue"])
        assert [item["payload"]["seq"] for item in queued] == [3, 2]
        assert int(gateway_module._WS_EVENT_SEND_DIAG["coalesced_total"]) >= 1
        gateway_module._drop_ws_event_send_state(websocket)

    asyncio.run(_run())
    gateway_module._WS_EVENT_SEND_STATES.clear()


def test_unknown_preview_url_does_not_recreate_deleted_workspace(monkeypatch) -> None:
    import pytest
    from adaos.services.yjs import gateway_ws as gateway_module

    monkeypatch.setattr(gateway_module, "observe_workspace_manifest", lambda _: None)
    monkeypatch.setattr(gateway_module, "ensure_workspace", lambda _: pytest.fail("must not create"))
    with pytest.raises(ValueError, match="Webspace not found"):
        gateway_module._workspace_bootstrap_snapshot_sync("deleted-preview")


def test_existing_workspace_bootstrap_uses_one_read_only_owner_observation(monkeypatch) -> None:
    from adaos.services.agent_context import get_ctx

    webspace_id = "existing-application-bootstrap"
    ensure_workspace(webspace_id)
    set_workspace_current_scenario_overlay(webspace_id, "applications")
    sql = get_ctx().sql
    native_connect = sql.connect
    connections: list[bool] = []

    def observe_connect(*, read_only=False):
        connections.append(read_only)
        return native_connect(read_only=read_only)

    monkeypatch.setattr(sql, "connect", observe_connect)
    snapshot = gateway_module._workspace_bootstrap_snapshot_sync(webspace_id)

    assert snapshot["current_scenario_overlay"] == "applications"
    assert connections == [True]


def test_routed_development_webspace_requires_root_admission(monkeypatch) -> None:
    row = SimpleNamespace(is_dev=True, effective_source_mode="dev")
    monkeypatch.setattr(gateway_module, "get_workspace", lambda _webspace_id: row)

    assert gateway_module._development_webspace_access_denied(
        "desktop-dev", routed=True, development_access=False
    ) is True
    assert gateway_module._development_webspace_access_denied(
        "desktop-dev", routed=True, development_access=True
    ) is False
    assert gateway_module._development_webspace_access_denied(
        "desktop-dev", routed=False, development_access=False
    ) is False

    monkeypatch.setattr(
        gateway_module,
        "get_workspace",
        lambda _webspace_id: SimpleNamespace(is_dev=False, effective_source_mode="workspace"),
    )
    assert gateway_module._development_webspace_access_denied(
        "desktop", routed=True, development_access=False
    ) is False


def test_workspace_bootstrap_snapshot_keeps_sqlite_work_off_event_loop(monkeypatch) -> None:
    from adaos.services.yjs import gateway_ws as gateway_module

    started = threading.Event()
    release = threading.Event()

    row = SimpleNamespace(
        workspace_id="existing-workspace",
        selection_revision="a" * 32,
        effective_source_mode="workspace",
        current_scenario_overlay="web_desktop",
        has_current_scenario_overlay=True,
        home_scenario="web_desktop",
        effective_home_scenario="web_desktop",
        is_dev=False,
    )

    def observe(_webspace_id: str):
        started.set()
        assert release.wait(timeout=2.0)
        return row

    monkeypatch.setattr(gateway_module, "observe_workspace_manifest", observe)

    async def _run() -> None:
        task = asyncio.create_task(gateway_module._workspace_bootstrap_snapshot("existing-workspace"))
        assert await asyncio.to_thread(started.wait, 1.0)
        loop_advanced = False

        async def _tick() -> None:
            nonlocal loop_advanced
            await asyncio.sleep(0)
            loop_advanced = True

        await _tick()
        assert loop_advanced is True
        assert task.done() is False
        release.set()
        snapshot = await task
        assert snapshot["current_scenario_overlay"] == "web_desktop"

    asyncio.run(_run())


def test_yws_guard_attempts_allow_single_client_reconnect_recovery(monkeypatch) -> None:
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_CLIENT_OPEN_15S", 3)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_WEBSPACE_MIN_CLIENTS_10S", 2)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_COOLDOWN_S", 30.0)
    monkeypatch.setattr(gateway_module, "_YWS_GUARD_MAX_COOLDOWN_S", 30.0)
    gateway_module._YWS_OPEN_HISTORY.clear()
    gateway_module._YWS_CLIENT_OPEN_HISTORY.clear()
    gateway_module._YWS_ATTEMPT_HISTORY.clear()
    gateway_module._YWS_CLIENT_ATTEMPT_HISTORY.clear()
    gateway_module._YWS_GUARD_QUARANTINE_UNTIL.clear()
    gateway_module._YWS_GUARD_INCIDENTS.clear()
    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    gateway_module._ACTIVE_YWS_CONNECTIONS["desktop"] = [object()]

    for _ in range(3):
        gateway_module._record_yws_guard_attempt("desktop", "dev-hot")

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")
    assert reason == ""
    assert diag["client_open_15s"] == 3
    assert diag["client_reconnect_storm"] is True
    assert diag["webspace_distinct_clients_10s"] == 1
    assert diag["dependency_recovery_allowed"] is True
    assert diag["dependency_recovery_reason"] == "single_client_reconnect_storm_replacement"
    assert diag["quarantine_ttl_s"] is None
    assert not gateway_module._YWS_GUARD_QUARANTINE_UNTIL

    reason, diag = gateway_module._yws_guard_reject_reason("desktop", "dev-hot")
    assert reason == ""
    assert diag["dependency_recovery_allowed"] is True

    gateway_module._ACTIVE_YWS_CONNECTIONS.clear()
    _clear_yws_guard_state()
