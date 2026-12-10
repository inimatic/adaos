from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
import y_py as Y

from adaos.services.yjs import branch_read_model as model


def _updates():
    doc = Y.YDoc()
    with doc.begin_transaction() as txn:
        data = doc.get_map("data")
        data.set(txn, "unrelated_history", "x" * 680_000)
        data.set(txn, "webio", {"receivers": {"feed": {"budget": {"maxPayloadBytes": 1024}}}})
        data.set(txn, "routing", {"routes": {"feed": ["desktop", "member"]}})
    initial = Y.encode_state_as_update(doc)
    vector = Y.encode_state_vector(doc)
    with doc.begin_transaction() as txn:
        doc.get_map("data").set(txn, "webio", {"receivers": {"feed": {"budget": {"maxPayloadBytes": 512}}}})
    return initial, Y.encode_state_as_update(doc, vector)


@pytest.mark.asyncio
async def test_native_projection_isolated_process_reuses_exact_content_version(monkeypatch):
    from adaos.services import agent_context

    context = SimpleNamespace()
    monkeypatch.setattr(agent_context, "get_ctx", lambda: context)
    monkeypatch.setattr(model, "_live_branch", lambda *_: (False, {}))
    first, diff = _updates()
    current = (first,)
    async def capture(_):
        return current
    monkeypatch.setattr(model, "_capture_update_bytes", capture)
    original = model.subprocess.run
    calls = []
    owner = threading.get_ident()

    def run(*args, **kwargs):
        assert threading.get_ident() != owner
        calls.append(len(kwargs["input"]))
        return original(*args, **kwargs)

    monkeypatch.setattr(model.subprocess, "run", run)
    reader = model.WebioBranchReadModel()
    webio, routing = await asyncio.gather(reader.read("desktop", "webio"), reader.read("desktop", "routing"))
    assert webio["receivers"]["feed"]["budget"]["maxPayloadBytes"] == 1024
    assert routing["routes"]["feed"] == ["desktop", "member"]
    assert len(calls) == 1 and calls[0] > 680_000
    assert await reader.read("desktop", "webio") == webio
    assert len(calls) == 1
    current = (first, diff)
    updated = await reader.read("desktop", "webio")
    assert updated["receivers"]["feed"]["budget"]["maxPayloadBytes"] == 512
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_expired_caller_does_not_cancel_singleflight_projection(monkeypatch):
    from adaos.services import agent_context

    context = SimpleNamespace()
    monkeypatch.setattr(agent_context, "get_ctx", lambda: context)
    monkeypatch.setattr(model, "_live_branch", lambda *_: (False, {}))
    first, _ = _updates()
    async def capture(_):
        return (first,)
    monkeypatch.setattr(model, "_capture_update_bytes", capture)
    started = threading.Event()
    release = threading.Event()
    calls = []
    def worker(updates, previous):
        calls.append(updates)
        started.set()
        assert release.wait(timeout=5)
        return "digest", {"webio": {"receivers": {"feed": {}}}, "routing": {}}
    monkeypatch.setattr(model, "_decode_or_reuse", worker)
    reader = model.WebioBranchReadModel()
    first_waiter = asyncio.create_task(reader.read("desktop", "webio"))
    try:
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        first_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_waiter
        second = asyncio.create_task(reader.read("desktop", "webio"))
        for _ in range(10):
            await asyncio.sleep(0.005)
        assert len(calls) == 1 and not second.done()
        release.set()
        assert await asyncio.wait_for(second, timeout=5) == {"receivers": {"feed": {}}}
        assert len(calls) == 1
    finally:
        release.set()

