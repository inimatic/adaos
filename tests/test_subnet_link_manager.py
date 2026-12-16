from __future__ import annotations

import asyncio
import sys
import time
import types

import pytest

from adaos.services.distributed_runtime import membership_supervisor as membership_module

y_py_module = sys.modules.get("y_py")
if y_py_module is None:
    y_py_module = types.SimpleNamespace()
    sys.modules["y_py"] = y_py_module
if not hasattr(y_py_module, "YDoc"):
    y_py_module.YDoc = type("YDoc", (), {})
if not hasattr(y_py_module, "YMap"):
    y_py_module.YMap = type("YMap", (), {})
if not hasattr(y_py_module, "YArray"):
    y_py_module.YArray = type("YArray", (), {})
if not hasattr(y_py_module, "encode_state_vector"):
    y_py_module.encode_state_vector = lambda *args, **kwargs: b""
if not hasattr(y_py_module, "encode_state_as_update"):
    y_py_module.encode_state_as_update = lambda *args, **kwargs: b""
if not hasattr(y_py_module, "apply_update"):
    y_py_module.apply_update = lambda *args, **kwargs: None
if "ypy_websocket.ystore" not in sys.modules:
    ystore_module = types.ModuleType("ypy_websocket.ystore")
    ystore_module.BaseYStore = type("BaseYStore", (), {})
    ystore_module.YDocNotFound = type("YDocNotFound", (Exception,), {})
    sys.modules["ypy_websocket.ystore"] = ystore_module
if "ypy_websocket" not in sys.modules:
    pkg = types.ModuleType("ypy_websocket")
    pkg.ystore = sys.modules["ypy_websocket.ystore"]
    sys.modules["ypy_websocket"] = pkg

from adaos.services.subnet import link_manager as mod  # noqa: E402


def test_addressed_deployment_snapshot_requires_current_physical_link(monkeypatch):
    manager = mod.HubLinkManager()
    monkeypatch.setattr(mod, "_HUB_MANAGER", manager)
    first = mod.HubMemberLink(node_id="node-first", websocket=object())
    snapshot = {"node_id": "node-first", "subnet_id": "home", "ready": True,
                "captured_at": 123.0, "deployment": {"protocols": {"distributed_runtime": "1"}, "capabilities": []},
                "desktop_catalog": {"not_a_deployment_fact": True}}
    first.node_snapshot = snapshot
    first.last_snapshot_at = 123.0
    mod._record_deployment_snapshot(first, snapshot)
    manager._links[first.node_id] = first
    manager._member_snapshots[first.node_id] = dict(snapshot)
    def fail_inventory():
        raise AssertionError("addressed snapshot enumerated the whole member inventory")
    monkeypatch.setattr(manager, "snapshot", fail_inventory)
    observed = mod.peek_member_deployment_snapshot(first.node_id)
    assert observed["node_id"] == first.node_id and observed["connected"]
    assert observed["node_snapshot"]["deployment"] == snapshot["deployment"]
    assert "desktop_catalog" not in observed["node_snapshot"]
    assert mod.peek_member_deployment_snapshot("unrelated") is None
    # Retained old reports are not current on another physical link.
    replacement = mod.HubMemberLink(node_id=first.node_id, websocket=object())
    manager._links[first.node_id] = replacement
    assert mod.peek_member_deployment_snapshot(first.node_id) is None
    # A new partial report may populate the legacy merged UI snapshot,
    # but cannot inherit its previous physical link's deployment.
    replacement.node_snapshot = dict(snapshot)
    replacement.last_snapshot_at = 123.5
    mod._record_deployment_snapshot(replacement, {"node_id": first.node_id, "ready": True, "captured_at": 123.5})
    assert mod.peek_member_deployment_snapshot(first.node_id) is None
    replacement.node_snapshot = {**snapshot, "ready": False}
    replacement.last_snapshot_at = 124.0
    mod._record_deployment_snapshot(replacement, replacement.node_snapshot)
    assert mod.peek_member_deployment_snapshot(first.node_id)["node_snapshot"]["ready"] is False
    mod._record_deployment_snapshot(replacement, {"desktop_catalog": {}, "captured_at": 125.0})
    assert mod.peek_member_deployment_snapshot(first.node_id) is not None
    mod._record_deployment_snapshot(replacement, {"ready": True, "captured_at": 126.0})
    assert mod.peek_member_deployment_snapshot(first.node_id) is None
    manager._links.pop(first.node_id)
    assert mod.peek_member_deployment_snapshot(first.node_id) is None


class _FakeBus:
    def __init__(self) -> None:
        self.events = []

    def publish(self, event) -> None:
        self.events.append(event)

    def latest_event(self, event_type: str):
        return next(
            (
                event
                for event in reversed(self.events)
                if getattr(event, "type", None) == event_type
            ),
            None,
        )


class _FailingBus:
    def publish(self, _event) -> None:
        raise RuntimeError("bus publish failed")


def test_member_membership_report_uses_authenticated_link_identity(monkeypatch) -> None:
    bus = _FakeBus()
    calls = []
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(bus))
    monkeypatch.setattr(
        membership_module,
        "ingest_remote_membership_report",
        lambda **kwargs: calls.append(kwargs) or {"ok": True},
    )

    asyncio.run(
        mod.HubLinkManager.ingest_member_bus_event(
            object(),
            node_id="authenticated-node",
            event={
                "type": "distributed.service.membership.reported",
                "payload": {"node_id": "spoofed-node", "skill": "demo"},
                "source": "member",
                "ts": 123.0,
            },
        )
    )

    assert calls == [
        {
            "node_id": "authenticated-node",
            "payload": {
                "node_id": "spoofed-node",
                "skill": "demo",
                "_meta": {"subnet_origin_node_id": "authenticated-node"},
            },
        }
    ]
    assert bus.events[0].payload["_meta"]["subnet_origin_node_id"] == "authenticated-node"


def test_member_event_preserves_correlation_and_overwrites_claimed_origin(monkeypatch) -> None:
    bus = _FakeBus()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(bus))
    invocation_ref = {
        "schema": "adaos.invocation.ref.v1",
        "invocation_id": "inv-member-1",
        "root_invocation_id": "inv-member-1",
        "parent_invocation_id": None,
        "attempt_id": "attempt-member-1",
    }
    inbound_payload = {
        "text": "hello",
        "_meta": {
            "subnet_origin_node_id": "spoofed-node",
            "trace_id": "trace-member-1",
            "cause_event_id": "evt-request-1",
            "event": {
                "event_id": "evt-member-1",
                "invocation_ref": invocation_ref,
            },
        },
    }

    asyncio.run(
        mod.HubLinkManager.ingest_member_bus_event(
            object(),
            node_id="authenticated-node",
            event={"type": "io.out.chat.append", "payload": inbound_payload},
        )
    )

    metadata = bus.events[0].payload["_meta"]
    assert metadata["subnet_origin_node_id"] == "authenticated-node"
    assert metadata["trace_id"] == "trace-member-1"
    assert metadata["cause_event_id"] == "evt-request-1"
    assert metadata["event"] == {
        "event_id": "evt-member-1",
        "invocation_ref": invocation_ref,
    }


def test_member_node_local_status_does_not_replace_hub_status(monkeypatch) -> None:
    bus = _FakeBus()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(bus))

    for event_type in (
        "core.update.status",
        "hub.core_update.status",
        "supervisor.update.status.raw",
    ):
        asyncio.run(
            mod.HubLinkManager.ingest_member_bus_event(
                object(),
                node_id="member-1",
                event={
                    "type": event_type,
                    "payload": {"state": "failed"},
                    "source": "member",
                    "ts": 123.0,
                },
            )
        )

    assert bus.events == []


class _FakeCtx:
    def __init__(self, bus) -> None:
        self.bus = bus


class _FakeDirectory:
    def __init__(self) -> None:
        self.calls = []
        self.heartbeats = []

    def on_member_runtime_snapshot(self, node_id: str, snapshot: dict) -> None:
        self.calls.append((node_id, dict(snapshot)))

    def on_member_runtime_snapshot_heartbeat(
        self,
        node_id: str,
        *,
        captured_at: float | None = None,
        node_state: str | None = None,
    ) -> None:
        self.heartbeats.append((node_id, captured_at, node_state))


class _FakeWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.closed: list[tuple[int, str]] = []

    async def send_json(self, msg: dict) -> None:
        self.messages.append(msg)
        return None

    async def close(self, *, code: int, reason: str) -> None:
        self.closed.append((code, reason))


def test_hub_member_link_observes_send_lock_pressure_and_pong_wait() -> None:
    class _BlockingWebSocket:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.messages: list[dict] = []

        async def send_json(self, msg: dict) -> None:
            self.messages.append(msg)
            if len(self.messages) == 1:
                self.started.set()
                await self.release.wait()

    async def _run() -> tuple[dict, dict]:
        ws = _BlockingWebSocket()
        link = mod.HubMemberLink(node_id="member-1", websocket=ws)
        event_task = asyncio.create_task(
            link.send_json(
                {
                    "t": "hub.event",
                    "event": {
                        "type": "io.out.large_file.progress",
                        "source": "skill:large_file",
                        "payload": {"bytes": 1024},
                    },
                }
            )
        )
        await ws.started.wait()
        pong_task = asyncio.create_task(link.send_json({"t": "pong", "ts": 1.0}))
        await asyncio.sleep(0)
        pressured = link.outbound_snapshot()
        ws.release.set()
        await asyncio.gather(event_task, pong_task)
        return pressured, link.outbound_snapshot()

    pressured, completed = asyncio.run(_run())

    assert pressured["pending"] == 2
    assert pressured["pending_high_watermark"] == 2
    assert {item["state"] for item in pressured["active_sends"]} == {"sending", "waiting_lock"}
    event = next(item for item in pressured["active_sends"] if item["message_type"].startswith("hub.event:"))
    assert event["source"] == "skill:large_file"
    assert completed["pending"] == 0
    assert completed["send_total"] == 2
    assert completed["pong"]["send_total"] == 1
    assert completed["pong"]["last_send"]["lock_wait_s"] >= 0.0


def test_hub_member_link_rejects_oversized_skill_event_with_attribution(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_SUBNET_HUB_EVENT_MAX_BYTES", "1024")
    link = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
    pressure: list[dict] = []
    monkeypatch.setattr(link, "_record_send_pressure", lambda **kwargs: pressure.append(dict(kwargs)))

    async def _run() -> None:
        await link.send_json(
            {
                "t": "hub.event",
                "event": {
                    "type": "skill.large_payload",
                    "source": "skill:noisy",
                    "payload": {"blob": "x" * 2048},
                },
            }
        )

    try:
        asyncio.run(_run())
    except RuntimeError as exc:
        assert "event_payload_too_large" in str(exc)
    else:
        raise AssertionError("oversized hub event must be rejected")

    snapshot = link.outbound_snapshot()
    assert snapshot["send_rejected_total"] == 1
    assert snapshot["send_total"] == 0
    assert pressure[0]["signal"] == "event_payload_too_large"
    assert pressure[0]["message_type"] == "hub.event:skill.large_payload"
    assert pressure[0]["source"] == "skill:noisy"


def test_unregister_does_not_remove_replacement_link(monkeypatch) -> None:
    fake_bus = _FakeBus()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    manager = mod.HubLinkManager()
    stale_link = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
    replacement_link = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
    manager._links["member-1"] = replacement_link

    asyncio.run(manager.unregister("member-1", expected_link=stale_link))

    assert manager._links["member-1"] is replacement_link
    assert fake_bus.events == []


def test_register_closes_replaced_member_session(monkeypatch) -> None:
    fake_bus = _FakeBus()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    manager = mod.HubLinkManager()
    previous_ws = _FakeWebSocket()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=previous_ws)

    replacement = asyncio.run(
        manager.register(
            "member-1",
            _FakeWebSocket(),
            hostname="member-host",
            roles=["member"],
        )
    )

    assert manager._links["member-1"] is replacement
    assert previous_ws.closed == [(4001, "link_replaced")]


def test_generic_member_rpc_preserves_method_and_payload() -> None:
    async def _run() -> tuple[dict, dict]:
        manager = mod.HubLinkManager()
        websocket = _FakeWebSocket()
        manager._links["member-1"] = mod.HubMemberLink(
            node_id="member-1", websocket=websocket
        )
        task = asyncio.create_task(
            manager.rpc_call(
                "member-1",
                method="project.deployment.phase",
                params={"schema": "adaos.project.remote_component_phase.v1"},
                timeout=5.0,
            )
        )
        for _ in range(20):
            if websocket.messages:
                break
            await asyncio.sleep(0)
        request = websocket.messages[-1]
        await manager.handle_rpc_response(
            manager._links["member-1"],
            {
                "t": "rpc.res",
                "id": request["id"],
                "ok": True,
                "result": {"schema": "result.v1"},
            },
        )
        return request, await task

    request, result = asyncio.run(_run())

    assert request["method"] == "project.deployment.phase"
    assert request["params"]["schema"] == "adaos.project.remote_component_phase.v1"
    assert result == {"schema": "result.v1"}


@pytest.mark.parametrize("cancel_send", [False, True])
def test_member_rpc_releases_reply_waiter_when_send_does_not_finish(monkeypatch, cancel_send):
    async def run():
        manager = mod.HubLinkManager()
        websocket = _FakeWebSocket()
        link = mod.HubMemberLink(node_id="member-1", websocket=websocket)
        manager._links[link.node_id] = link
        started = asyncio.Event()
        waiters = []

        async def send(message):
            waiters.append(link.pending_rpc[message["id"]])
            started.set()
            if cancel_send:
                await asyncio.Future()
            raise ConnectionError("test send closed")

        monkeypatch.setattr(websocket, "send_json", send)
        task = asyncio.create_task(manager.rpc_call(link.node_id, method="test.read", params={}, timeout=1.0))
        await asyncio.wait_for(started.wait(), timeout=2)
        if cancel_send:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(ConnectionError, match="test send closed"):
                await task
        assert not link.pending_rpc
        assert not link.send_pending
        assert waiters[0].cancelled()

    asyncio.run(run())


def test_member_rpc_ignores_reply_from_replaced_physical_link():
    async def run():
        manager = mod.HubLinkManager()
        previous = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
        current = mod.HubMemberLink(node_id=previous.node_id, websocket=_FakeWebSocket())
        manager._links[current.node_id] = current
        waiter = asyncio.get_running_loop().create_future()
        current.pending_rpc["request-1"] = waiter
        message = {"id": "request-1", "ok": True, "result": {"observed": True}}

        assert not await manager.handle_rpc_response(previous, message)
        assert current.pending_rpc["request-1"] is waiter
        assert not waiter.done()
        assert await manager.handle_rpc_response(current, message)
        assert await waiter == {"observed": True}

    asyncio.run(run())


def test_member_rpc_deadline_includes_outbound_queue(monkeypatch):
    async def run():
        manager = mod.HubLinkManager()
        manager._owner_loop = asyncio.get_running_loop()
        websocket = _FakeWebSocket()
        link = mod.HubMemberLink(node_id="member-1", websocket=websocket)
        manager._links[link.node_id] = link
        finished = asyncio.Event()
        send_json = link.send_json

        async def observe_send(message):
            try:
                await send_json(message)
            finally:
                finished.set()

        monkeypatch.setattr(link, "send_json", observe_send)
        async with link.send_lock:
            with pytest.raises(TimeoutError, match="member_link_rpc_ack_timeout"):
                await asyncio.wait_for(
                    asyncio.to_thread(manager.rpc_call_sync, link.node_id, method="test.read", params={},
                                      timeout=0.25, end_to_end_timeout=True),
                    timeout=2,
                )
            await asyncio.wait_for(finished.wait(), timeout=1)
        assert not link.pending_rpc
        assert not link.send_pending
        assert not websocket.messages

    asyncio.run(run())


@pytest.mark.parametrize("require_current_link", [False, True])
def test_member_rpc_accepts_observed_result_only_on_current_link_when_bounded(monkeypatch, require_current_link):
    async def run():
        manager = mod.HubLinkManager()
        sent = asyncio.Event()
        websocket = _FakeWebSocket()
        link = mod.HubMemberLink(node_id="member-1", websocket=websocket)
        manager._links[link.node_id] = link
        send_json = websocket.send_json

        async def send(message):
            await send_json(message)
            sent.set()

        monkeypatch.setattr(websocket, "send_json", send)
        task = asyncio.create_task(manager.rpc_call(
            link.node_id, method="test.read", params={}, timeout=1.0,
            deadline=time.monotonic() + 2.0 if require_current_link else None,
        ))
        await asyncio.wait_for(sent.wait(), timeout=1)
        message = {"id": websocket.messages[0]["id"], "ok": True, "result": {"observed": True}}
        assert await manager.handle_rpc_response(link, message)
        manager._links[link.node_id] = mod.HubMemberLink(node_id=link.node_id, websocket=_FakeWebSocket())
        if require_current_link:
            with pytest.raises(ConnectionError, match="link_replaced"):
                await task
        else:
            assert await task == {"observed": True}

    asyncio.run(run())


def test_tool_rpc_carries_retry_identity_outside_application_arguments() -> None:
    async def _run() -> tuple[dict, dict]:
        manager = mod.HubLinkManager()
        websocket = _FakeWebSocket()
        manager._links["member-1"] = mod.HubMemberLink(
            node_id="member-1", websocket=websocket
        )
        task = asyncio.create_task(
            manager.rpc_tools_call(
                "member-1",
                tool="web_desktop_runtime_skill:request_core_update",
                arguments={"target_node_id": "member-1"},
                timeout=30.0,
                dev=False,
                intent="mutation",
                request_id="tool-update-1",
                idempotency_key="skill:web_desktop:update:tool-update-1",
                caller={"kind": "user", "id": "owner"},
            )
        )
        for _ in range(20):
            if websocket.messages:
                break
            await asyncio.sleep(0)
        request = websocket.messages[-1]
        await manager.handle_rpc_response(
            manager._links["member-1"],
            {
                "t": "rpc.res",
                "id": request["id"],
                "ok": True,
                "result": {"accepted": True},
            },
        )
        return request, await task

    request, result = asyncio.run(_run())

    assert request["params"] == {
        "tool": "web_desktop_runtime_skill:request_core_update",
        "arguments": {"target_node_id": "member-1"},
        "timeout": 30.0,
        "dev": False,
        "intent": "mutation",
        "request_id": "tool-update-1",
        "idempotency_key": "skill:web_desktop:update:tool-update-1",
        "caller": {"kind": "user", "id": "owner"},
    }
    assert result == {"accepted": True}


def test_generic_member_rpc_restores_structured_remote_error() -> None:
    async def _run() -> RuntimeError:
        manager = mod.HubLinkManager()
        websocket = _FakeWebSocket()
        manager._links["member-1"] = mod.HubMemberLink(
            node_id="member-1", websocket=websocket
        )
        task = asyncio.create_task(
            manager.rpc_call(
                "member-1",
                method="project.deployment.phase",
                params={"schema": "adaos.project.remote_component_phase.v1"},
                timeout=5.0,
            )
        )
        for _ in range(20):
            if websocket.messages:
                break
            await asyncio.sleep(0)
        request = websocket.messages[-1]
        await manager.handle_rpc_response(
            manager._links["member-1"],
            {
                "t": "rpc.res",
                "id": request["id"],
                "ok": False,
                "error": {
                    "schema": "adaos.subnet.member_rpc_error.v1",
                    "code": "component_activation_failed",
                    "type": "RuntimeError",
                },
            },
        )
        try:
            await task
        except RuntimeError as exc:
            return exc
        raise AssertionError("remote failure was not raised")

    raised = asyncio.run(_run())

    assert str(raised) == "component_activation_failed"
    assert raised.code == "component_activation_failed"
    assert raised.remote_type == "runtimeerror"


async def _noop_push(*_args, **_kwargs) -> None:
    return None


def test_broadcast_yjs_update_suppresses_large_hub_updates(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_SUBNET_HUB_YJS_BROADCAST_MAX_BYTES", "8")
    fake_ws = _FakeWebSocket()
    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=fake_ws)

    asyncio.run(
        manager.broadcast_yjs_update(
            webspace_id="desktop",
            update=b"x" * 32,
            origin_node_id=None,
            metadata={"source": "projection_service", "channel": "projection.yjs"},
        )
    )

    assert fake_ws.messages == []
    yjs = manager.snapshot()["yjs_replication"]
    assert yjs["broadcast_total"] == 0
    assert yjs["broadcast_suppressed_total"] == 1
    assert yjs["last_broadcast_suppressed_reason"] == "payload_too_large"
    assert yjs["last_broadcast_suppressed_webspace_id"] == "desktop"


def test_broadcast_yjs_update_suppresses_subnet_echo_sources(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_SUBNET_HUB_YJS_BROADCAST_MAX_BYTES", "1024")
    fake_ws = _FakeWebSocket()
    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=fake_ws)

    asyncio.run(
        manager.broadcast_yjs_update(
            webspace_id="desktop",
            update=b"small",
            origin_node_id=None,
            metadata={"source": "subnet.link_manager.node_state", "channel": "core.subnet.link.node_state"},
        )
    )

    assert fake_ws.messages == []
    yjs = manager.snapshot()["yjs_replication"]
    assert yjs["broadcast_suppressed_total"] == 1
    assert yjs["last_broadcast_suppressed_reason"] == "source_suppressed"
    assert yjs["last_broadcast_suppressed_source"] == "subnet.link_manager.node_state"


def test_update_member_snapshot_publishes_only_material_changes(monkeypatch) -> None:
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)

    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())

    snapshot = {
        "captured_at": 100.0,
        "node_id": "member-1",
        "subnet_id": "sn-1",
        "role": "member",
        "ready": True,
        "node_state": "ready",
        "route_mode": "ws",
        "connected_to_hub": True,
        "capacity": {
            "io": [{"io_type": "webrtc_media"}],
            "skills": [{"name": "voice_chat_skill"}],
            "scenarios": [{"name": "web_desktop"}],
        },
        "build": {"runtime_version": "rev1", "runtime_git_short_commit": "abc1234"},
        "update_status": {"state": "succeeded", "phase": "validate", "action": "update"},
    }

    first = asyncio.run(manager.update_member_snapshot("member-1", snapshot=snapshot))
    second = asyncio.run(
        manager.update_member_snapshot(
            "member-1",
            snapshot={**snapshot, "captured_at": 101.0},
        )
    )
    third = asyncio.run(
        manager.update_member_snapshot(
            "member-1",
            snapshot={
                **snapshot,
                "captured_at": 102.0,
                "update_status": {"state": "applying", "phase": "apply", "action": "update"},
            },
        )
    )

    changed_events = [event for event in fake_bus.events if event.type == "subnet.member.snapshot.changed"]
    assert len(changed_events) == 2
    assert first["changed"] is True
    assert second["changed"] is False
    assert third["changed"] is True
    assert len(fake_directory.calls) == 2
    assert fake_directory.heartbeats == [("member-1", 101.0, "ready")]

    payload = changed_events[0].payload
    assert "snapshot" not in payload
    assert payload["snapshot_connected_to_subnet"] is None
    assert payload["snapshot_capacity"] == {"io_total": 1, "skill_total": 1, "scenario_total": 1}
    assert payload["snapshot_build"]["runtime_git_short_commit"] == "abc1234"
    assert payload["snapshot_update"]["state"] == "succeeded"


def test_update_member_snapshot_detects_modal_contract_changes(monkeypatch) -> None:
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)

    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
    base_modal = {
        "schema": {"id": "folders", "widgets": []},
        "source": "skill:slideshow_skill",
    }
    snapshot = {
        "captured_at": 100.0,
        "node_id": "member-1",
        "role": "member",
        "ready": True,
        "desktop_catalog": {
            "apps": [{"id": "slideshow"}],
            "widgets": [],
            "registry": {"modals": {"folders": base_modal}, "widgets": {}},
        },
    }

    first = asyncio.run(manager.update_member_snapshot("member-1", snapshot=snapshot))
    typed_modal = {
        **base_modal,
        "implements": ["slideshow_skill.folders"],
        "schema": {
            **base_modal["schema"],
            "interface": {
                "schema": "adaos.ui.modal.interface.v1",
                "routes": {"folders": {"view": "slideshow_skill.folders"}},
                "defaultRoute": "folders",
            },
        },
    }
    second = asyncio.run(
        manager.update_member_snapshot(
            "member-1",
            snapshot={
                **snapshot,
                "captured_at": 101.0,
                "desktop_catalog": {
                    **snapshot["desktop_catalog"],
                    "registry": {"modals": {"folders": typed_modal}, "widgets": {}},
                },
            },
        )
    )

    changed_events = [event for event in fake_bus.events if event.type == "subnet.member.snapshot.changed"]
    assert first["changed"] is True
    assert second["changed"] is True
    assert len(changed_events) == 2
    assert len(fake_directory.calls) == 2


def test_update_member_snapshot_ignores_update_status_volatile_fields(monkeypatch) -> None:
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)

    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
    snapshot = {
        "captured_at": 100.0,
        "node_id": "member-1",
        "subnet_id": "sn-1",
        "role": "member",
        "ready": True,
        "node_state": "ready",
        "route_mode": "ws",
        "connected_to_hub": True,
        "update_status": {
            "state": "succeeded",
            "phase": "validate",
            "action": "update",
            "message": "core update target already active",
            "reason": "hub.member_reconcile.snapshot",
            "target_rev": "rev2026",
            "target_version": "target-1",
            "target_slot": "B",
            "updated_at": 100.0,
            "finished_at": 90.0,
        },
    }

    first = asyncio.run(manager.update_member_snapshot("member-1", snapshot=snapshot))
    second = asyncio.run(
        manager.update_member_snapshot(
            "member-1",
            snapshot={
                **snapshot,
                "captured_at": 130.0,
                "update_status": {
                    **snapshot["update_status"],
                    "message": "core update target already active; request deduplicated",
                    "reason": "hub.member_reconcile.connect",
                    "updated_at": 130.0,
                    "finished_at": 125.0,
                },
            },
        )
    )

    changed_events = [event for event in fake_bus.events if event.type == "subnet.member.snapshot.changed"]
    assert first["changed"] is True
    assert second["changed"] is False
    assert len(changed_events) == 1
    assert fake_directory.heartbeats == [("member-1", 130.0, "ready")]


def test_update_member_snapshot_reconnect_reuses_cached_material_fingerprint(monkeypatch) -> None:
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)

    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
    snapshot = {
        "captured_at": 100.0,
        "node_id": "member-1",
        "node_names": ["Mediapoint"],
        "role": "member",
        "ready": True,
        "node_state": "ready",
        "route_mode": "ws",
        "connected_to_hub": True,
        "build": {"runtime_git_short_commit": "8b6e40e"},
        "slots": {"active_slot": "B", "active_manifest": {"git_short_commit": "8b6e40e"}},
        "desktop_catalog": {"apps": [{"id": "applications"}], "widgets": []},
    }

    first = asyncio.run(manager.update_member_snapshot("member-1", snapshot=snapshot))
    asyncio.run(manager.unregister("member-1"))
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
    status_after_reconnect = dict(snapshot)
    status_after_reconnect["captured_at"] = 130.0
    status_after_reconnect.pop("desktop_catalog", None)
    second = asyncio.run(
        manager.update_member_snapshot(
            "member-1",
            snapshot=status_after_reconnect,
        )
    )

    changed_events = [event for event in fake_bus.events if event.type == "subnet.member.snapshot.changed"]
    assert first["changed"] is True
    assert second["changed"] is False
    assert len(changed_events) == 1
    assert manager._links["member-1"].node_snapshot["desktop_catalog"]["apps"][0]["id"] == "applications"
    assert fake_directory.calls == [("member-1", snapshot)]
    assert fake_directory.heartbeats == [("member-1", 130.0, "ready")]


def test_runtime_observation_refreshes_only_on_runtime_reports_and_survives_version_skew(monkeypatch):
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)
    manager = mod.HubLinkManager()
    monkeypatch.setattr(mod, "_HUB_MANAGER", manager)
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
    first = {"node_id": "member-1", "captured_at": 100.0, "build": {"version": "0.1.2"},
             "runtime_status": {"version": "0.1.2", "runtime_instance_id": "rt-a-first",
                                "observed_at": 100.0, "received_at": 100.0}}
    assert asyncio.run(manager.update_member_status("member-1", status=first))["changed"]
    before = mod.peek_member_runtime_reports()["member-1"]
    assert before["received_at"] is not None
    heartbeat = dict(first, captured_at=101.0, runtime_status=dict(first["runtime_status"], observed_at=101.0, received_at=101.0))
    assert not asyncio.run(manager.update_member_status("member-1", status=heartbeat))["changed"]
    assert len(fake_directory.calls) == 1
    changed = dict(heartbeat, runtime_status=dict(heartbeat["runtime_status"], runtime_instance_id="rt-a-second"))
    assert asyncio.run(manager.update_member_status("member-1", status=changed))["changed"]
    asyncio.run(manager.unregister("member-1"))
    assert mod.peek_member_runtime_reports()["member-1"]["received_at"] is None
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
    assert mod.peek_member_runtime_reports()["member-1"]["received_at"] is None
    # First reconnect traffic that is not a runtime report does not make
    # the previous instance authoritative on the new physical link.
    asyncio.run(manager.update_member_status("member-1", status={"node_names": ["Member"]}))
    assert mod.peek_member_runtime_reports()["member-1"]["received_at"] is None
    older = {"node_id": "member-1", "captured_at": 104.0, "build": {"version": "0.1.1"}}
    asyncio.run(manager.update_member_status("member-1", status=older))
    recovered = mod.peek_member_runtime_reports()["member-1"]
    assert recovered["received_at"] is not None
    assert "runtime_status" not in recovered["snapshot"]
    assert recovered["snapshot"]["build"]["version"] == "0.1.1"


def test_update_member_snapshot_heartbeat_refreshes_runtime_snapshot(monkeypatch) -> None:
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)

    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())

    asyncio.run(
        manager.update_member_snapshot(
            "member-1",
            snapshot={
                "captured_at": 100.0,
                "node_id": "member-1",
                "node_names": ["Mediapoint"],
                "node_state": "ready",
                "build": {"runtime_git_short_commit": "78a00fe"},
                "slots": {
                    "active_slot": "A",
                    "active_manifest": {"git_short_commit": "78a00fe"},
                },
                "desktop_catalog": {"apps": [{"id": "applications"}], "widgets": []},
            },
        )
    )
    result = asyncio.run(
        manager.update_member_snapshot_heartbeat(
            "member-1",
            snapshot={
                "captured_at": 120.0,
                "node_id": "member-1",
                "node_names": ["Mediapoint"],
                "node_state": "ready",
                "build": {
                    "runtime_build_version": "0.1.0+1.6ae4ddb",
                    "runtime_git_short_commit": "6ae4ddb",
                },
                "update_status": {"state": "succeeded", "phase": "validate", "action": "update"},
                "slots": {
                    "active_slot": "A",
                    "active_manifest": {
                        "build_version": "0.1.0+1.6ae4ddb",
                        "git_short_commit": "6ae4ddb",
                    },
                },
            },
        )
    )

    link = manager._links["member-1"]
    assert result["changed"] is True
    assert link.node_snapshot["build"]["runtime_git_short_commit"] == "6ae4ddb"
    assert link.node_snapshot["slots"]["active_manifest"]["build_version"] == "0.1.0+1.6ae4ddb"
    assert link.node_snapshot["desktop_catalog"]["apps"][0]["id"] == "applications"
    assert fake_directory.calls[-1][0] == "member-1"
    assert fake_directory.calls[-1][1]["build"]["runtime_git_short_commit"] == "6ae4ddb"
    changed_events = [event for event in fake_bus.events if event.type == "subnet.member.snapshot.changed"]
    assert len(changed_events) == 2
    assert changed_events[-1].payload["snapshot_build"]["runtime_git_short_commit"] == "6ae4ddb"


def test_update_member_snapshot_heartbeat_does_not_publish_refresh_event_for_unchanged_desktop_material(monkeypatch) -> None:
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)

    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())
    snapshot = {
        "captured_at": 100.0,
        "node_id": "member-1",
        "node_names": ["Mediapoint"],
        "node_state": "ready",
        "build": {"runtime_git_short_commit": "78a00fe"},
        "slots": {
            "active_slot": "A",
            "active_manifest": {"git_short_commit": "78a00fe"},
        },
        "desktop_catalog": {"apps": [{"id": "applications"}], "widgets": [{"id": "weather"}]},
    }

    asyncio.run(manager.update_member_snapshot("member-1", snapshot=snapshot))
    result = asyncio.run(
        manager.update_member_snapshot_heartbeat(
            "member-1",
            snapshot={
                "captured_at": 120.0,
                "node_id": "member-1",
                "node_names": ["Mediapoint"],
                "node_state": "ready",
                "build": {"runtime_git_short_commit": "78a00fe"},
                "slots": {
                    "active_slot": "A",
                    "active_manifest": {"git_short_commit": "78a00fe"},
                },
            },
        )
    )

    assert result["changed"] is False
    refreshed_events = [event for event in fake_bus.events if event.type == "subnet.member.snapshot.refreshed"]
    assert refreshed_events == []


def test_member_node_state_ingest_uses_incoming_snapshot_as_single_source() -> None:
    existing = {
        "desktop": {"theme": "dark"},
        "legacy_projection": {"state": "stale"},
    }
    incoming = {
        "desktop": {"theme": "light"},
        "status": {"state": "ready"},
    }

    ingested = mod._member_node_state_for_ingest(existing, incoming)

    assert ingested == incoming
    assert ingested is not incoming
    assert "legacy_projection" not in ingested


def test_member_node_state_material_match_ignores_volatile_timestamps() -> None:
    existing = {
        "desktop": {"theme": "dark", "updated_at": 100.0},
        "status": {"state": "ready", "last_seen": 100.0},
        "operational": {
            "summary": {"value": "ready", "updated_at": 100.0},
            "last_refresh_ts": 100.0,
            "projection_diag": {"captured_at": 100.0},
        },
    }
    incoming = {
        "desktop": {"theme": "dark", "updated_at": 200.0},
        "status": {"state": "ready", "last_seen": 200.0},
        "operational": {
            "summary": {"value": "ready", "updated_at": 200.0},
            "last_refresh_ts": 200.0,
            "projection_diag": {"captured_at": 200.0},
        },
    }

    assert mod._member_node_state_material_matches(existing, incoming)

    incoming["desktop"]["theme"] = "light"

    assert not mod._member_node_state_material_matches(existing, incoming)


def test_member_node_branch_write_does_not_replace_shared_nodes_envelope() -> None:
    class _SharedMap:
        def __init__(self) -> None:
            self.data = {
                "member-1": {"desktop": {"theme": "dark"}},
                "sibling": {"large": "x" * 100_000},
            }
            self.set_calls: list[tuple[object, str, object]] = []

        def get(self, key: str) -> object:
            return self.data.get(key)

        def set(self, txn: object, key: str, value: object) -> None:
            self.set_calls.append((txn, key, value))
            self.data[key] = value

    class _DataMap:
        def __init__(self, nodes: _SharedMap) -> None:
            self.nodes = nodes
            self.set_calls: list[tuple[object, str, object]] = []

        def get(self, key: str) -> object:
            assert key == "nodes"
            return self.nodes

        def set(self, txn: object, key: str, value: object) -> None:
            self.set_calls.append((txn, key, value))

    txn = object()
    nodes = _SharedMap()
    data_map = _DataMap(nodes)

    nodes_value, node_state = mod._data_node_branch(data_map, "member-1")
    node_state["desktop"]["theme"] = "light"
    mode = mod._set_data_node_branch(
        data_map,
        txn,
        nodes_value=nodes_value,
        node_key="member-1",
        node_state=node_state,
    )

    assert mode == "node_branch"
    assert data_map.set_calls == []
    assert nodes.set_calls == [(txn, "member-1", node_state)]
    assert nodes.data["sibling"] == {"large": "x" * 100_000}


def test_member_node_state_ingest_skips_cached_same_material_before_live_room(monkeypatch) -> None:
    manager = mod.HubLinkManager()
    state = {
        "desktop": {"theme": "dark", "updated_at": 100.0},
        "status": {"state": "ready", "last_seen": 100.0},
    }
    manager._member_node_state_fingerprints[("member-1", "desktop")] = mod._member_node_state_fingerprint(state)
    live_calls: list[tuple] = []

    def _mutate_live_room(*args, **kwargs):
        live_calls.append((args, kwargs))
        return True

    monkeypatch.setattr(mod, "mutate_live_room", _mutate_live_room)

    asyncio.run(
        manager.ingest_member_node_state(
            node_id="member-1",
            webspace_id="desktop",
            state={
                "desktop": {"theme": "dark", "updated_at": 200.0},
                "status": {"state": "ready", "last_seen": 200.0},
            },
        )
    )

    assert live_calls == []
    assert manager._yjs_ingest_total == 1
    assert manager._yjs_live_apply_total == 0


def test_update_member_snapshot_ignores_nested_capacity_timestamps(monkeypatch) -> None:
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)

    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())

    snapshot = {
        "captured_at": 100.0,
        "node_id": "member-1",
        "subnet_id": "sn-1",
        "role": "member",
        "ready": True,
        "node_state": "ready",
        "route_mode": "ws",
        "connected_to_hub": True,
        "capacity": {
            "io": [{"io_type": "webrtc_media", "updated_at": 10.0}],
            "skills": [{"name": "voice_chat_skill", "updated_at": 10.0}],
            "scenarios": [{"name": "web_desktop", "updated_at": 10.0}],
        },
    }

    first = asyncio.run(manager.update_member_snapshot("member-1", snapshot=snapshot))
    second = asyncio.run(
        manager.update_member_snapshot(
            "member-1",
            snapshot={
                **snapshot,
                "captured_at": 101.0,
                "capacity": {
                    "io": [{"io_type": "webrtc_media", "updated_at": 20.0}],
                    "skills": [{"name": "voice_chat_skill", "updated_at": 20.0}],
                    "scenarios": [{"name": "web_desktop", "updated_at": 20.0}],
                },
            },
        )
    )

    changed_events = [event for event in fake_bus.events if event.type == "subnet.member.snapshot.changed"]
    assert first["changed"] is True
    assert second["changed"] is False
    assert len(changed_events) == 1


def test_update_member_snapshot_event_payload_carries_connected_to_subnet_alias(monkeypatch) -> None:
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)

    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())

    snapshot = {
        "captured_at": 100.0,
        "node_id": "member-1",
        "subnet_id": "sn-1",
        "role": "member",
        "ready": True,
        "node_state": "ready",
        "route_mode": "p2p",
        "connected_to_subnet": False,
    }

    asyncio.run(manager.update_member_snapshot("member-1", snapshot=snapshot))

    changed_event = next(event for event in fake_bus.events if event.type == "subnet.member.snapshot.changed")
    assert changed_event.payload["snapshot_connected_to_subnet"] is False
    assert changed_event.payload["snapshot_connected_to_hub"] is None


def test_update_member_snapshot_logs_publish_failure(monkeypatch) -> None:
    fake_directory = _FakeDirectory()
    warnings: list[tuple[str, tuple, dict]] = []

    def _capture_warning(message: str, *args, **kwargs) -> None:
        warnings.append((message, args, kwargs))

    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(_FailingBus()))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)
    monkeypatch.setattr(mod._log, "warning", _capture_warning)

    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())

    result = asyncio.run(
        manager.update_member_snapshot(
            "member-1",
            snapshot={
                "captured_at": 100.0,
                "node_id": "member-1",
                "node_state": "ready",
            },
        )
    )

    assert result["ok"] is True
    assert result["changed"] is True
    assert warnings
    assert warnings[0][0] == "failed to publish subnet link event type=%s node_id=%s"
    assert warnings[0][1] == ("subnet.member.status.changed", "member-1")
    assert warnings[0][2].get("exc_info") is True


def test_update_member_snapshot_logs_directory_failure(monkeypatch) -> None:
    fake_bus = _FakeBus()
    warnings: list[tuple[str, tuple, dict]] = []

    def _capture_warning(message: str, *args, **kwargs) -> None:
        warnings.append((message, args, kwargs))

    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr(mod._log, "warning", _capture_warning)

    class _FailingDirectory:
        def on_member_runtime_snapshot(self, _node_id: str, _snapshot: dict) -> None:
            raise RuntimeError("directory unavailable")

    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: _FailingDirectory())

    manager = mod.HubLinkManager()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=_FakeWebSocket())

    result = asyncio.run(
        manager.update_member_snapshot(
            "member-1",
            snapshot={
                "captured_at": 100.0,
                "node_id": "member-1",
                "node_state": "ready",
            },
        )
    )

    assert result["ok"] is True
    assert warnings
    assert warnings[0][0] == "failed to update subnet directory from member status node_id=%s"
    assert warnings[0][1] == ("member-1",)
    assert warnings[0][2].get("exc_info") is True


def test_broadcast_event_sends_node_targeted_payload_only_to_matching_member() -> None:
    manager = mod.HubLinkManager()
    member_1_ws = _FakeWebSocket()
    member_2_ws = _FakeWebSocket()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=member_1_ws)
    manager._links["member-2"] = mod.HubMemberLink(node_id="member-2", websocket=member_2_ws)

    result = asyncio.run(
        manager.broadcast_event(
            event_type="example.changed",
            payload={"city": "Berlin", "target_node_id": "member-2"},
            source="hub",
        )
    )

    assert result["sent"] == 1
    assert member_1_ws.messages == []
    assert len(member_2_ws.messages) == 1
    assert member_2_ws.messages[0]["event"]["payload"]["target_node_id"] == "member-2"


def test_broadcast_event_preserves_invocation_correlation() -> None:
    manager = mod.HubLinkManager()
    websocket = _FakeWebSocket()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=websocket)
    payload = {
        "status": "ready",
        "_meta": {
            "trace_id": "trace-hub-1",
            "cause_event_id": "evt-request-1",
            "event": {
                "event_id": "evt-hub-1",
                "invocation_ref": {
                    "schema": "adaos.invocation.ref.v1",
                    "invocation_id": "inv-hub-1",
                    "root_invocation_id": "inv-hub-1",
                    "parent_invocation_id": None,
                    "attempt_id": "attempt-hub-1",
                },
            },
        },
    }

    result = asyncio.run(
        manager.broadcast_event(
            event_type="example.status.changed",
            payload=payload,
            source="hub.core",
        )
    )

    assert result == {"sent": 1, "failed": 0}
    assert websocket.messages[0]["event"]["payload"] == payload


def test_broadcast_event_routes_canonical_target_to_matching_member() -> None:
    manager = mod.HubLinkManager()
    member_1_ws = _FakeWebSocket()
    member_2_ws = _FakeWebSocket()
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=member_1_ws)
    manager._links["member-2"] = mod.HubMemberLink(node_id="member-2", websocket=member_2_ws)

    result = asyncio.run(
        manager.broadcast_event(
            event_type="example.changed",
            payload={"city": "Berlin", "target_node_id": "member:member-2"},
            source="hub",
        )
    )

    assert result["sent"] == 1
    assert member_1_ws.messages == []
    assert len(member_2_ws.messages) == 1
    assert member_2_ws.messages[0]["event"]["payload"]["target_node_id"] == "member:member-2"


def test_reconnected_member_receives_retained_application_registry_revision(
    monkeypatch,
) -> None:
    bus = _FakeBus()
    bus.publish(
        mod.DomainEvent(
            type="applications.registry.updated",
            payload={"index_digest": "sha256:" + "a" * 64},
            source="registry-ci",
            ts=123.0,
        )
    )
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(bus))
    manager = mod.HubLinkManager()
    ws = _FakeWebSocket()
    manager._links["member-1"] = mod.HubMemberLink(
        node_id="member-1",
        websocket=ws,
    )

    asyncio.run(manager._push_current_application_registry_status("member-1"))

    assert ws.messages == [
        {
            "t": "hub.event",
            "event": {
                "type": "applications.registry.updated",
                "payload": {"index_digest": "sha256:" + "a" * 64},
                "source": "registry-ci",
                "ts": 123.0,
            },
        }
    ]


def test_register_requests_initial_member_refresh_after_ack(monkeypatch) -> None:
    manager = mod.HubLinkManager()
    ws = _FakeWebSocket()
    monkeypatch.setattr(manager, "_push_node_display_assignment", _noop_push)
    monkeypatch.setattr(manager, "_push_current_core_update_status", _noop_push)

    asyncio.run(
        manager.register(
            "member-1",
            ws,
            hostname="member.local",
            roles=["member"],
            node_names=["Node 1"],
        )
    )
    asyncio.run(manager.refresh_member_after_connect("member-1"))

    refresh_requests = [msg for msg in ws.messages if msg.get("t") in {"node.status.request", "node.catalog.request"}]
    assert [msg.get("t") for msg in refresh_requests] == ["node.status.request", "node.catalog.request"]
    assert {msg["reason"] for msg in refresh_requests} == {"member_link_connected"}


def test_register_does_not_send_member_refresh_before_hello_ack(monkeypatch) -> None:
    manager = mod.HubLinkManager()
    ws = _FakeWebSocket()
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)
    monkeypatch.setattr(manager, "_push_node_display_assignment", _noop_push)
    monkeypatch.setattr(manager, "_push_current_core_update_status", _noop_push)

    async def _exercise() -> None:
        await manager.register(
            "member-1",
            ws,
            hostname="member.local",
            roles=["member"],
            node_names=["Node 1"],
        )

    asyncio.run(_exercise())

    assert [msg for msg in ws.messages if msg.get("t") in {"node.status.request", "node.catalog.request"}] == []


def test_refresh_member_after_connect_requests_status_and_catalog(monkeypatch) -> None:
    manager = mod.HubLinkManager()
    ws = _FakeWebSocket()
    fake_bus = _FakeBus()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr(mod, "get_ctx", lambda: _FakeCtx(fake_bus))
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)
    monkeypatch.setattr(manager, "_push_node_display_assignment", _noop_push)
    monkeypatch.setattr(manager, "_push_current_core_update_status", _noop_push)

    async def _exercise() -> None:
        await manager.register(
            "member-1",
            ws,
            hostname="member.local",
            roles=["member"],
            node_names=["Node 1"],
        )
        await manager.refresh_member_after_connect("member-1", reason="test")

    asyncio.run(_exercise())

    refresh_requests = [msg for msg in ws.messages if msg.get("t") in {"node.status.request", "node.catalog.request"}]
    assert [msg.get("t") for msg in refresh_requests] == ["node.status.request", "node.catalog.request"]
    assert {msg["reason"] for msg in refresh_requests} == {"test"}


def test_update_member_status_reconciles_stale_core_version(monkeypatch) -> None:
    manager = mod.HubLinkManager()
    ws = _FakeWebSocket()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)
    monkeypatch.setattr(manager, "_push_node_display_assignment", _noop_push)
    monkeypatch.setattr(
        "adaos.services.core_update.read_status",
        lambda: {
            "state": "succeeded",
            "action": "update",
            "target_rev": "rev2026",
            "target_version": "new-target-abcdef0",
            "manifest": {
                "target_rev": "rev2026",
                "target_version": "new-target-abcdef0",
                "build_version": "0.1.111+1.abcdef0",
            },
        },
    )
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=ws)

    result = asyncio.run(
        manager.update_member_status(
            "member-1",
            status={
                "node_id": "member-1",
                "role": "member",
                "slots": {
                    "active_manifest": {
                        "target_version": "old-target-1234567",
                        "build_version": "0.1.109+1.1234567",
                    }
                },
                "update_status": {"state": "succeeded", "action": "update", "target_version": "old-target-1234567"},
            },
        )
    )

    update_requests = [msg for msg in ws.messages if msg.get("t") == "core.update.request"]
    assert result["ok"] is True
    assert len(update_requests) == 1
    assert update_requests[0]["action"] == "update"
    assert update_requests[0]["target_rev"] == "rev2026"
    assert update_requests[0]["target_version"] == "new-target-abcdef0"
    assert update_requests[0]["reason"] == "hub.member_reconcile.snapshot"


def test_update_member_status_does_not_reconcile_current_core_version(monkeypatch) -> None:
    manager = mod.HubLinkManager()
    ws = _FakeWebSocket()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)
    monkeypatch.setattr(manager, "_push_node_display_assignment", _noop_push)
    monkeypatch.setattr(
        "adaos.services.core_update.read_status",
        lambda: {
            "state": "succeeded",
            "action": "update",
            "target_rev": "rev2026",
            "target_version": "new-target-abcdef0",
            "manifest": {"target_version": "new-target-abcdef0", "build_version": "0.1.111+1.abcdef0"},
        },
    )
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=ws)

    asyncio.run(
        manager.update_member_status(
            "member-1",
            status={
                "node_id": "member-1",
                "role": "member",
                "slots": {
                    "active_manifest": {
                        "target_version": "new-target-abcdef0",
                        "build_version": "0.1.111+1.abcdef0",
                    }
                },
                "update_status": {"state": "succeeded", "action": "update", "target_version": "new-target-abcdef0"},
            },
        )
    )

    assert [msg for msg in ws.messages if msg.get("t") == "core.update.request"] == []


def test_update_member_status_does_not_downgrade_newer_member(monkeypatch) -> None:
    manager = mod.HubLinkManager()
    ws = _FakeWebSocket()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)
    monkeypatch.setattr(manager, "_push_node_display_assignment", _noop_push)
    monkeypatch.setattr(
        "adaos.services.core_update.read_status",
        lambda: {
            "state": "succeeded",
            "action": "update",
            "target_rev": "rev2026",
            "target_version": "hub-target-abcdef0",
            "manifest": {
                "base_version": "0.1.703",
                "build_version": "0.1.703+1.abcdef0",
                "target_version": "hub-target-abcdef0",
            },
        },
    )
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=ws)

    asyncio.run(
        manager.update_member_status(
            "member-1",
            status={
                "node_id": "member-1",
                "role": "member",
                "slots": {
                    "active_manifest": {
                        "base_version": "0.1.704",
                        "build_version": "0.1.704+1.2484e4d",
                        "target_version": "member-target-2484e4d",
                    }
                },
                "build": {
                    "runtime_base_version": "0.1.704",
                    "runtime_build_version": "0.1.704+1.2484e4d",
                },
                "update_status": {"state": "succeeded", "action": "update"},
            },
        )
    )

    assert [msg for msg in ws.messages if msg.get("t") == "core.update.request"] == []


def test_member_ahead_comparison_ignores_same_release_build_metadata() -> None:
    ahead, member_version, target_version = mod._member_snapshot_is_ahead_of_core_target(
        {
            "slots": {
                "active_manifest": {
                    "build_version": "0.1.704+2.member123",
                }
            }
        },
        {"manifest": {"build_version": "0.1.704+1.hub456"}},
    )

    assert ahead is False
    assert member_version == "0.1.704"
    assert target_version == "0.1.704"


def test_planned_member_retry_is_still_update_in_progress() -> None:
    assert mod._member_update_in_progress(
        {
            "update_status": {
                "state": "planned",
                "phase": "scheduled",
                "action": "update",
                "target_version": "new-target-abcdef0",
                "updated_at": mod.time.time(),
                "planned_reason": "candidate_cutover_failed",
            }
        },
        "new-target-abcdef0",
    ) is True


def test_update_member_status_retries_failed_member_control_request(monkeypatch) -> None:
    manager = mod.HubLinkManager()
    ws = _FakeWebSocket()
    fake_directory = _FakeDirectory()
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: fake_directory)
    monkeypatch.setattr(manager, "_push_node_display_assignment", _noop_push)
    monkeypatch.setattr(
        "adaos.services.core_update.read_status",
        lambda: {
            "state": "succeeded",
            "action": "update",
            "target_rev": "rev2026",
            "target_version": "new-target-abcdef0",
            "manifest": {"target_version": "new-target-abcdef0", "build_version": "0.1.111+1.abcdef0"},
        },
    )
    manager._links["member-1"] = mod.HubMemberLink(node_id="member-1", websocket=ws)

    asyncio.run(
        manager.update_member_status(
            "member-1",
            status={
                "node_id": "member-1",
                "role": "member",
                "slots": {"active_manifest": {"target_version": "old-target-1234567"}},
                "update_status": {"state": "preparing", "action": "update", "target_version": "new-target-abcdef0"},
                "hub_control_request": {
                    "request": {"target_version": "new-target-abcdef0"},
                    "result": {"ok": False, "error": "supervisor_update_route_unavailable"},
                },
            },
        )
    )

    update_requests = [msg for msg in ws.messages if msg.get("t") == "core.update.request"]
    assert len(update_requests) == 1
    assert update_requests[0]["target_version"] == "new-target-abcdef0"
