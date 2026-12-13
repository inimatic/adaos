import asyncio
from contextlib import nullcontext
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from adaos.services import desktop_access
from adaos.services import runtime_executor
from adaos.services.yjs import gateway_ws
from fastapi import HTTPException


@pytest.mark.asyncio
@pytest.mark.parametrize('attachment', [False, True])
async def test_desktop_access_construction_and_check_do_not_block_room_loop(monkeypatch, attachment):
    owner = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    calls = []
    principal = object()

    class SlowService:
        def __init__(self):
            assert threading.get_ident() != owner
            entered.set()
            assert release.wait(2)

        def require(self, actor, space):
            assert threading.get_ident() != owner
            calls.append(('require', actor, space))

        def require_attachment(self, actor, space):
            assert threading.get_ident() != owner
            calls.append(('require_attachment', actor, space))

    monkeypatch.setattr(desktop_access, 'DesktopAccessService', SlowService)
    task = asyncio.create_task(gateway_ws._require_gateway_desktop_access(principal, 'dev2', attachment=attachment))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        await task
    assert calls == [('require_attachment' if attachment else 'require', principal, 'dev2')]


@pytest.mark.asyncio
@pytest.mark.parametrize('attachment', [False, True])
async def test_desktop_access_revocation_is_not_swallowed(monkeypatch, attachment):
    class Denied:
        def require(self, *args):
            raise PermissionError('desktop_access_revoked')

        require_attachment = require

    monkeypatch.setattr(desktop_access, 'DesktopAccessService', Denied)
    with pytest.raises(PermissionError, match='desktop_access_revoked'):
        await gateway_ws._require_gateway_desktop_access(object(), 'dev2', attachment=attachment)


def test_explicit_root_development_admission_does_not_read_workspace_catalog(monkeypatch):
    monkeypatch.setattr(gateway_ws, 'get_workspace', lambda _: pytest.fail('unnecessary filesystem read'))
    assert gateway_ws._development_webspace_access_denied('dev2', routed=True, development_access=True) is False
    assert gateway_ws._development_webspace_access_denied('dev2', routed=False, development_access=False) is False


@pytest.mark.asyncio
async def test_browser_control_overload_is_retriable_not_access_denied_or_allowed(monkeypatch):
    async def busy(*args, **kwargs):
        raise runtime_executor.BrowserControlBusy("browser_control_busy")

    monkeypatch.setattr(gateway_ws, "run_runtime_browser_control", busy)
    monkeypatch.setattr(gateway_ws, "run_runtime_attachment_control", busy)
    with pytest.raises(HTTPException) as error:
        await gateway_ws.browser_session_authorize(
            request=None, dev="browser", ws="desktop",
            x_adaos_route_authenticated=None, x_adaos_development_access=None,
        )
    assert error.value.status_code == 503
    assert error.value.detail == "browser_control_busy"
    websocket = SimpleNamespace(query_params={}, close=AsyncMock())
    monkeypatch.setattr(gateway_ws, "_accept_websocket", AsyncMock(return_value=True))
    monkeypatch.setattr(gateway_ws, "_acquire_yws_room", AsyncMock(side_effect=AssertionError("must not admit")))
    await gateway_ws._yws_impl(websocket, "desktop")
    websocket.close.assert_awaited_once_with(code=1013, reason="browser_control_busy;retry_after_ms=3000")


@pytest.mark.asyncio
async def test_physical_yws_upgrade_precedes_slow_logical_admission_without_room_access(monkeypatch):
    from adaos.services.policy.caller import CallerAccessDenied

    physical = asyncio.Event()
    release = asyncio.Event()
    entered = asyncio.Event()
    async def accept():
        physical.set()
    websocket = SimpleNamespace(query_params={}, accept=AsyncMock(side_effect=accept),
                                close=AsyncMock(), receive=AsyncMock(), send_bytes=AsyncMock())

    async def deny_after_observation(*args, **kwargs):
        assert physical.is_set(), "sidecar upgrade must not wait for storage admission"
        entered.set()
        await release.wait()
        raise CallerAccessDenied("desktop_access_denied")

    acquire = AsyncMock(side_effect=AssertionError("unadmitted physical carrier must not reach YRoom"))
    monkeypatch.setattr(gateway_ws, "run_runtime_attachment_control", deny_after_observation)
    monkeypatch.setattr(gateway_ws, "_acquire_yws_room", acquire)
    task = asyncio.create_task(gateway_ws._yws_impl(websocket, "desktop"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert physical.is_set() and not task.done()
        websocket.receive.assert_not_awaited()
        websocket.send_bytes.assert_not_awaited()
        acquire.assert_not_awaited()
    finally:
        release.set()
        await task
    websocket.accept.assert_awaited_once()
    websocket.close.assert_awaited_once_with(code=1008, reason="desktop_access_denied")
    acquire.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_yws_admission_has_bounded_capacity_and_deadline(monkeypatch):
    monkeypatch.setattr(gateway_ws, "runtime_attachment_pending_limit", lambda: 1)
    monkeypatch.setattr(gateway_ws, "_YWS_FIRST_MESSAGE_TIMEOUT_S", 0.25)
    before = gateway_ws._yws_pre_admission_snapshot()
    entered = asyncio.Event()

    async def held(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(gateway_ws, "run_runtime_attachment_control", held)
    acquire = AsyncMock(side_effect=AssertionError("pending carriers cannot reach the room"))
    monkeypatch.setattr(gateway_ws, "_acquire_yws_room", acquire)
    first = SimpleNamespace(query_params={}, accept=AsyncMock(), close=AsyncMock())
    second = SimpleNamespace(query_params={}, accept=AsyncMock(), close=AsyncMock())
    task = asyncio.create_task(gateway_ws._yws_impl(first, "desktop"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    await gateway_ws._yws_impl(second, "desktop")
    second.accept.assert_awaited_once()
    second.close.assert_awaited_once_with(code=1013, reason=runtime_executor.BROWSER_CONTROL_BUSY_CLOSE_REASON)
    await asyncio.wait_for(task, timeout=2)
    first.close.assert_awaited_once_with(code=1013, reason=runtime_executor.BROWSER_CONTROL_BUSY_CLOSE_REASON)
    assert gateway_ws._YWS_PRE_ADMISSION_ACTIVE == 0
    after = gateway_ws._yws_pre_admission_snapshot()
    assert after["rejected_total"] == before["rejected_total"] + 1
    assert after["timeout_total"] == before["timeout_total"] + 1
    acquire.assert_not_awaited()


@pytest.mark.asyncio
async def test_unavailable_access_facts_are_retryable_not_positive_admission(monkeypatch):
    from adaos.services import access_links

    def unavailable(*_args):
        raise OSError("fixture store unavailable")

    monkeypatch.setattr(access_links, "authorize_link", unavailable)
    monkeypatch.setattr(gateway_ws, "_browser_env_rejected_reason", lambda *_args: None)
    monkeypatch.setattr(gateway_ws, "_development_webspace_access_denied", lambda *_args, **_kwargs: False)
    with pytest.raises(HTTPException) as error:
        await gateway_ws.browser_session_authorize(
            request=None, dev="fixture-browser", ws="desktop",
            x_adaos_route_authenticated=None, x_adaos_development_access=None,
        )
    assert error.value.status_code == 503
    assert error.value.detail == "browser_control_busy"


@pytest.mark.asyncio
@pytest.mark.parametrize('desktop_id', [None, 'dev2'])
async def test_idle_desktop_revocation_watcher_constructs_policy_off_loop(monkeypatch, desktop_id):
    owner = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    calls = []
    close = AsyncMock()
    principal = object()

    class Revoked:
        def __init__(self):
            assert threading.get_ident() != owner
            entered.set()
            assert release.wait(2)
            self.access = SimpleNamespace(read_batch=nullcontext)

        def require(self, actor, space, *, administer=False):
            assert threading.get_ident() != owner
            calls.append((actor, space, administer))
            raise PermissionError('desktop_access_revoked')

        require_attachment = require

    monkeypatch.setattr(desktop_access, 'DesktopAccessService', Revoked)
    task = asyncio.create_task(desktop_access.watch_desktop_access(principal, desktop_id, close, administer=True))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        await task
    assert calls == [(principal, desktop_id, desktop_id is None)]
    close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,code,reason", [
    (runtime_executor.BrowserControlBusy("browser_control_busy"), 1013,
     runtime_executor.BROWSER_CONTROL_BUSY_CLOSE_REASON),
    (desktop_access.PersonalizationAccessError("unavailable"), 1013,
     runtime_executor.BROWSER_CONTROL_BUSY_CLOSE_REASON),
    (PermissionError("revoked"), 1008, "desktop_access_revoked"),
])
async def test_rejected_frame_closes_actual_transport_once_and_prunes_room(monkeypatch, failure, code, reason):
    async def unavailable(*_args):
        raise failure

    monkeypatch.setattr(desktop_access, "observe_desktop_frame_access", unavailable)
    websocket = SimpleNamespace(close=AsyncMock(), send_bytes=AsyncMock())
    adapter = gateway_ws.FastAPIWebsocketAdapter(websocket, "desktop")
    adapter.desktop_principal = object()
    monkeypatch.setattr(adapter, "_python_room_admitted", AsyncMock(return_value=True))
    room = gateway_ws.DiagnosticYRoom()
    healthy = object()
    room.clients = [adapter, healthy]

    await asyncio.gather(*(room._tracked_client_send(adapter, b"update", 6) for _ in range(4)))
    websocket.send_bytes.assert_not_awaited()
    websocket.close.assert_awaited_once_with(code=code, reason=reason)
    assert adapter.close_code == code
    assert adapter.close_cause == reason
    assert room.clients == [healthy]
    assert room._diag_pending_send_tasks == 0


@pytest.mark.asyncio
async def test_rejected_received_frame_is_not_returned_to_room(monkeypatch):
    observed = 0

    async def check(*_args):
        nonlocal observed
        observed += 1
        if observed == 2:
            raise runtime_executor.BrowserControlBusy("browser_control_busy")

    monkeypatch.setattr(desktop_access, "observe_desktop_frame_access", check)
    websocket = SimpleNamespace(close=AsyncMock(),
        receive=AsyncMock(return_value={"type": "websocket.receive", "bytes": b"update"}))
    adapter = gateway_ws.FastAPIWebsocketAdapter(websocket, "desktop")
    adapter.desktop_principal = object()
    with pytest.raises(RuntimeError, match="desktop_frame_access_unavailable"):
        await adapter.recv()
    assert observed == 2
    websocket.close.assert_awaited_once_with(
        code=1013, reason=runtime_executor.BROWSER_CONTROL_BUSY_CLOSE_REASON,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("retired", [False, True])
async def test_pending_desktop_access_holds_yws_frames_until_rechecked(monkeypatch, retired):
    checked = AsyncMock()
    monkeypatch.setattr(desktop_access, "observe_desktop_frame_access", checked)
    websocket = SimpleNamespace(close=AsyncMock(), send_bytes=AsyncMock(),
        receive=AsyncMock(return_value={"type": "websocket.receive", "bytes": b"incoming"}))
    adapter = gateway_ws.FastAPIWebsocketAdapter(websocket, "desktop")
    adapter.desktop_principal = object()
    monkeypatch.setattr(adapter, "_python_room_admitted", AsyncMock(return_value=True))
    adapter.desktop_access_ready.clear()

    send = asyncio.create_task(adapter.send(b"outgoing"))
    recv = asyncio.create_task(adapter.recv())
    try:
        await asyncio.sleep(0)
        checked.assert_not_awaited()
        websocket.send_bytes.assert_not_awaited()
        websocket.receive.assert_not_awaited()
        if retired:
            adapter.retire_desktop_access()
            assert await send is False
            with pytest.raises(RuntimeError, match="desktop_frame_access_unavailable"):
                await recv
            checked.assert_not_awaited()
            websocket.send_bytes.assert_not_awaited()
            websocket.receive.assert_not_awaited()
        else:
            adapter.desktop_access_ready.set()
            assert await send is True and await recv == b"incoming"
            assert checked.await_count == 3
            websocket.send_bytes.assert_awaited_once_with(b"outgoing")
    finally:
        adapter.retire_desktop_access()
        await asyncio.gather(send, recv, return_exceptions=True)
