from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi.websockets import WebSocketDisconnect

from adaos.services import access_links
from adaos.services.bootstrap_runtime.route_http_auth import ROUTED_MEMBER_CREDENTIAL_HEADER, local_member_link_headers
from adaos.services.subnet import link_ws, member_rpc


class _FakeWebSocket:
    def __init__(self, *, terminal_error: BaseException | None = None) -> None:
        self.headers = {"x-adaos-token": "dev-local-token"}
        self.query_params = {}
        self.sent: list[dict[str, object]] = []
        self.closed: list[int] = []
        self.accepted = False
        self.receive_calls = 0
        self._terminal_error = terminal_error
        self._messages = [
            {
                "t": "hello",
                "node_id": "member-1",
                "subnet_id": "subnet-1",
                "hostname": "member-host",
                "roles": ["member"],
                "node_names": ["Member 1"],
            }
        ]

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, payload: dict[str, object]) -> None:
        self.sent.append(dict(payload))

    async def receive_json(self) -> dict[str, object]:
        self.receive_calls += 1
        if self._messages:
            return dict(self._messages.pop(0))
        if self._terminal_error is not None:
            raise self._terminal_error
        raise WebSocketDisconnect(code=1000)

    async def close(self, code: int = 1000) -> None:
        self.closed.append(code)


class _FakeLink:
    async def send_json(self, payload: dict[str, object]) -> None:  # noqa: ARG002
        raise AssertionError("hub frames must not be sent before the handshake test completes")


class _FakeManager:
    def __init__(self, websocket: _FakeWebSocket, events: list[str]) -> None:
        self._websocket = websocket
        self._events = events

    async def register(self, node_id: str, *args, **kwargs) -> _FakeWebSocket:  # noqa: ANN002, ANN003, ARG002
        assert self._websocket.sent
        assert self._websocket.sent[0]["t"] == "hello.ack"
        assert self._websocket.sent[0]["ok"] is True
        self._events.append(f"register:{node_id}")
        return self._websocket

    async def refresh_member_after_connect(self, node_id: str, *, reason: str) -> dict[str, object]:
        self._events.append(f"refresh:{node_id}:{reason}")
        return {"ok": True}

    async def ingest_member_bus_event(
        self, *, node_id: str, event: dict[str, object]
    ) -> None:
        self._events.append({"ingest_node_id": node_id, "event": event})

    async def unregister(self, node_id: str, **kwargs) -> dict[str, object]:  # noqa: ANN003
        assert kwargs.get("expected_link") is not None
        self._events.append(f"unregister:{node_id}")
        return {"ok": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("route, expected", [
    ("private", "accepted"),
    ("public", "invalid_token"),
    ("other_node", "device_invalid_member_credential"),
    ("replaced", "device_invalid_member_credential"),
    ("legacy", "observed"),
])
async def test_root_member_route_uses_the_current_native_pairing(monkeypatch, route, expected):
    conf = SimpleNamespace(role="hub", token="fixture-core-control", node_id="hub-1", subnet_id="subnet-1")
    websocket = _FakeWebSocket()
    websocket.scope = {"scheme": "ws"}
    websocket.client = SimpleNamespace(host="192.0.2.1" if route == "public" else "127.0.0.1")
    websocket._messages[0]["application_execution_version"] = link_ws.MEMBER_EXECUTION_VERSION
    member = "different-member" if route == "other_node" else "member-1"
    if route == "legacy":
        websocket.headers = {"x-adaos-token": conf.token}
    else:
        credential = access_links.issue_member_link_bearer(member, conf.subnet_id)
        if route == "replaced":
            access_links.issue_member_link_bearer(member, conf.subnet_id)
        trusted = {ROUTED_MEMBER_CREDENTIAL_HEADER: credential, "x-adaos-route-authenticated": "1",
                   "x-adaos-route-principal": "verified"}
        websocket.headers = {key.lower(): value for key, value in local_member_link_headers(
            trusted, token_local=conf.token,
        ).items()}
    events = []
    manager = _FakeManager(websocket, events)
    monkeypatch.setattr(link_ws, "get_ctx", lambda: SimpleNamespace(config=conf))
    monkeypatch.setattr(link_ws, "get_hub_link_manager", lambda: manager)

    await link_ws.subnet_ws(websocket)

    ack = websocket.sent[0]
    if expected in {"accepted", "observed"}:
        assert ack["ok"] and events[0] == "register:member-1"
        assert (ack.get("application_execution_version") == link_ws.MEMBER_EXECUTION_VERSION) == (expected == "accepted")
    else:
        assert ack == {"t": "hello.ack", "ok": False, "error": expected}
        assert websocket.closed == [1008] and events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("observe_operations", "owner_unavailable"), [(False, False), (True, False), (True, True)])
async def test_subnet_ws_sends_hello_ack_before_member_registration(monkeypatch, tmp_path, observe_operations, owner_unavailable) -> None:
    websocket = _FakeWebSocket()
    if observe_operations:
        from adaos.services.operation_registry import OperationRegistry
        member = OperationRegistry(tmp_path / "member", "subnet-1", "member-1")
        with member.connect() as db, db:
            member.store(db, {"node_id": "member-1", "operation_id": "update.1", "revision": 1,
                              "kind": "automatic_update", "status": "running",
                              "started_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"})
        websocket._messages[0]["operation_exchange_version"] = 1
        websocket._messages.append(member.request("hub-1"))
        received = asyncio.Event()
        original_send = websocket.send_json
        original_receive = websocket.receive_json
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        async def send(payload):
            await original_send(payload)
            if payload.get("t") == ("pong" if owner_unavailable else "operations.exchange.ack"):
                received.set()

        async def receive():
            if not websocket._messages:
                # A real peer waits for its reply rather than disconnecting
                # before the independent metadata lane has run.
                await asyncio.wait_for(received.wait(), timeout=3)
                if owner_unavailable:
                    release.set()
                    assert await asyncio.to_thread(finished.wait, 3)
            elif owner_unavailable and websocket._messages[0]["t"] == "ping":
                assert await asyncio.to_thread(started.wait, 3)
            return await original_receive()

        monkeypatch.setattr(websocket, "send_json", send)
        monkeypatch.setattr(websocket, "receive_json", receive)
        if owner_unavailable:
            from adaos.services.storage.owner_protocol import StorageOwnerUnavailable
            def respond(*args):
                started.set()
                try:
                    assert release.wait(3), "ping was blocked by operation storage"
                    raise StorageOwnerUnavailable("storage_owner_unavailable")
                finally:
                    finished.set()
            monkeypatch.setattr(OperationRegistry, "from_context", lambda ctx: SimpleNamespace(respond=respond))
            websocket._messages.append({"t": "ping"})
    events: list[str] = []
    manager = _FakeManager(websocket, events)
    owner_thread = threading.get_ident()
    access_threads: list[int] = []

    monkeypatch.setattr(
        link_ws,
        "get_ctx",
        lambda: SimpleNamespace(
            paths=SimpleNamespace(state_dir=lambda: tmp_path / "hub"),
            config=SimpleNamespace(
                role="hub",
                token="dev-local-token",
                node_id="hub-1",
                subnet_id="subnet-1",
            )
        ),
    )
    monkeypatch.setattr(link_ws, "get_hub_link_manager", lambda: manager)
    def authorize_link(node_id, subnet_id, bearer):  # noqa: ANN001, ANN202, ARG001
        access_threads.append(threading.get_ident())
        return None, None

    def touch_member_link(node_id, **kwargs):  # noqa: ANN001, ANN202
        access_threads.append(threading.get_ident())
        events.append(f"touch:{node_id}:{kwargs.get('connection_state')}")

    monkeypatch.setattr(link_ws, "authorize_member_connection", authorize_link)
    monkeypatch.setattr(
        access_links,
        "touch_member_link",
        touch_member_link,
    )

    await link_ws.subnet_ws(websocket)  # type: ignore[arg-type]

    assert websocket.accepted is True
    hello = {
            "t": "hello.ack",
            "ok": True,
            "hub_node_id": "hub-1",
            "subnet_id": "subnet-1",
            "server_time": websocket.sent[0]["server_time"],
            "source_policy": websocket.sent[0]["source_policy"],
        }
    if observe_operations:
        hello["operation_exchange_version"] = 1
        assert len(websocket.sent) == 2
        if owner_unavailable:
            assert websocket.sent[1]["t"] == "pong"
            assert not websocket.closed
        else:
            member.acknowledge("hub-1", websocket.sent[1])
            hub = OperationRegistry(tmp_path / "hub", "subnet-1", "hub-1")
            assert hub.history("member-1","update.1")[0]["status"] == "running"
    else:
        assert len(websocket.sent) == 1
    assert websocket.sent[0] == hello
    assert websocket.sent[0]["source_policy"]["branch"] == "main"
    assert events == [
        "register:member-1",
        "touch:member-1:connected",
        "refresh:member-1:member_link_connected",
        "touch:member-1:closed",
        "unregister:member-1",
    ]
    assert access_threads
    assert all(thread_id != owner_thread for thread_id in access_threads)


@pytest.mark.asyncio
async def test_subnet_ws_binds_bus_event_to_authorized_member_identity(monkeypatch, tmp_path) -> None:
    websocket = _FakeWebSocket()
    event = {
        "type": "io.out.chat.append",
        "payload": {
            "text": "hello",
            "_meta": {
                "event": {
                    "event_id": "evt-member-1",
                    "trace_id": "trace-member-1",
                    "cause_event_id": "evt-request-1",
                    "invocation_ref": {
                        "schema": "adaos.invocation.ref.v1",
                        "invocation_id": "inv-member-1",
                        "root_invocation_id": "inv-member-1",
                        "parent_invocation_id": None,
                        "attempt_id": "attempt-member-1",
                    },
                }
            },
        },
        "source": "skill:chat",
        "ts": 123.0,
    }
    websocket._messages.append({"t": "bus.emit", "event": event})
    events: list[object] = []
    manager = _FakeManager(websocket, events)  # type: ignore[arg-type]
    authorization: list[tuple[str, str, str | None]] = []

    monkeypatch.setattr(
        link_ws,
        "get_ctx",
        lambda: SimpleNamespace(
            paths=SimpleNamespace(state_dir=lambda: tmp_path / "hub"),
            config=SimpleNamespace(
                role="hub",
                token="dev-local-token",
                node_id="hub-1",
                subnet_id="subnet-1",
            ),
        ),
    )
    monkeypatch.setattr(link_ws, "get_hub_link_manager", lambda: manager)
    monkeypatch.setattr(
        link_ws,
        "authorize_member_connection",
        lambda node_id, subnet_id, bearer: authorization.append((node_id, subnet_id, bearer)) or (None, None),
    )
    monkeypatch.setattr(access_links, "touch_member_link", lambda *args, **kwargs: None)

    await link_ws.subnet_ws(websocket)  # type: ignore[arg-type]

    ingested = next(item for item in events if isinstance(item, dict))
    assert authorization == [("member-1", "subnet-1", None)]
    assert ingested == {"ingest_node_id": "member-1", "event": event}


@pytest.mark.asyncio
async def test_subnet_ws_stops_after_closed_websocket_runtime_error(monkeypatch) -> None:
    websocket = _FakeWebSocket(
        terminal_error=RuntimeError('Cannot call "receive" once a disconnect message has been received.'),
    )
    events: list[str] = []
    manager = _FakeManager(websocket, events)

    monkeypatch.setattr(
        link_ws,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                role="hub",
                token="dev-local-token",
                node_id="hub-1",
                subnet_id="subnet-1",
            )
        ),
    )
    monkeypatch.setattr(link_ws, "get_hub_link_manager", lambda: manager)
    monkeypatch.setattr(link_ws, "authorize_member_connection", lambda *args: (None, None))  # noqa: ARG005
    monkeypatch.setattr(access_links, "touch_member_link", lambda *args, **kwargs: None)

    await link_ws.subnet_ws(websocket)  # type: ignore[arg-type]

    assert websocket.receive_calls == 2
    assert events[-1] == "unregister:member-1"


@pytest.mark.asyncio
async def test_member_rpc_routes_allowlisted_tool_with_member_identity(monkeypatch) -> None:
    sent: list[dict[str, object]] = []
    link = SimpleNamespace(send_json=lambda payload: None)

    async def send_json(payload: dict[str, object]) -> None:
        sent.append(payload)

    link.send_json = send_json
    calls: list[dict[str, object]] = []

    def run_member_tool(**kwargs):  # noqa: ANN003, ANN202
        calls.append(kwargs)
        return {"response": "Ответ Арсения", "used_llm": True}

    monkeypatch.setattr(member_rpc, "run_member_tool", run_member_tool)

    await link_ws._handle_member_rpc_request(
        node_id="android-1",
        link=link,
        message={
            "t": "rpc.req",
            "id": "request-1",
            "method": "tools.call",
            "params": {
                "tool": "conversation_companions:talk",
                "arguments": {"message": "Привет"},
                "timeout": 40,
            },
        },
    )

    assert calls == [
        {
            "node_id": "android-1",
            "tool": "conversation_companions:talk",
            "arguments": {"message": "Привет"},
            "timeout": 40,
        }
    ]
    assert sent == [
        {
            "t": "rpc.res",
            "id": "request-1",
            "ok": True,
            "result": {"response": "Ответ Арсения", "used_llm": True},
        }
    ]


def test_member_rpc_rejects_non_allowlisted_tools_before_context_access() -> None:
    with pytest.raises(PermissionError, match="member_rpc_tool_not_allowed"):
        member_rpc.run_member_tool(
            node_id="android-1",
            tool="shell:run",
            arguments={"command": "whoami"},
            timeout=40,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "link_replaced", "key_rotated"])
async def test_member_authorization_replies_only_on_the_original_physical_link(monkeypatch, change):
    from adaos.services.applications import member_invocation

    websocket = _FakeWebSocket()
    link = SimpleNamespace(invocation_link_ref="member-link:" + "a" * 32, send_json=websocket.send_json,
                           identity_verifier="fixture-verifier")
    current_link = link
    identity_current = True
    observed = []

    async def current(node_id):
        assert node_id == "member-1"
        return current_link

    def authorize(_ctx, request, **authority):
        nonlocal current_link, identity_current
        observed.append((request, authority))
        if change == "link_replaced":
            current_link = SimpleNamespace(invocation_link_ref="member-link:" + "b" * 32)
        elif change == "key_rotated":
            identity_current = False
        return {"schema": member_invocation.MEMBER_AUTHORIZATION_RESULT_SCHEMA}

    monkeypatch.setattr(link_ws, "get_hub_link_manager", lambda: SimpleNamespace(_get_link=current))
    monkeypatch.setattr(link_ws, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(subnet_id="subnet-1")))
    monkeypatch.setattr(link_ws, "member_connection_identity_current", lambda *_: identity_current)
    monkeypatch.setattr(member_invocation, "authorize_member_dispatch", authorize)
    request = member_invocation.MemberAuthorizationRequest(
        "inv:" + "1" * 32, "attempt:" + "2" * 32, "sha256:" + "3" * 64,
    )
    request_id = "rpc_" + "4" * 32
    await link_ws._handle_member_rpc_request(node_id="member-1", link=link, message={
        "id": request_id, "method": "distributed.application.authorize", "params": request.to_dict(),
    })
    assert observed == [(request, {"authenticated_member_id": "member-1",
                                   "member_link_ref": link.invocation_link_ref, "request_id": request_id})]
    if change == "link_replaced":
        assert websocket.sent == []
    elif change == "key_rotated":
        assert websocket.sent[0]["ok"] is False
        assert websocket.sent[0]["error"]["reason"] == "member_connection_identity_changed"
    else:
        assert websocket.sent == [{"t": "rpc.res", "id": request_id, "ok": True,
                                   "result": {"schema": member_invocation.MEMBER_AUTHORIZATION_RESULT_SCHEMA}}]


def test_member_rpc_allows_desktop_owned_connection_prepare() -> None:
    assert (
        "web_desktop_runtime_skill:prepare_connection"
        in member_rpc.MEMBER_RPC_ALLOWED_TOOLS
    )


def test_member_rpc_voice_activation_claim_uses_authenticated_node_id(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def claim(candidate, *, window_ms):  # noqa: ANN001, ANN202
        captured.update({"candidate": candidate, "window_ms": window_ms})
        return {"ok": True, "admitted": True, "winner_device_id": "android-1"}

    monkeypatch.setattr("adaos.services.voice_runtime.claim_voice_activation", claim)

    result = member_rpc.run_member_tool(
        node_id="android-1",
        tool="node.voice.activation.claim",
        arguments={
            "device_id": "spoofed-browser",
            "room_id": "subnet-1",
            "phrase_fingerprint": "phrase:hello",
            "window_ms": 280,
        },
        timeout=5,
    )

    assert result["admitted"] is True
    assert captured["candidate"]["device_id"] == "android-1"
    assert captured["candidate"]["_meta"]["member_rpc"] is True
