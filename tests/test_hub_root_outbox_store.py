from __future__ import annotations

import asyncio
import base64
import importlib
import json
import threading
from collections import deque

import pytest

from adaos.services import conversation_store, hub_root_outbox_store as store
from adaos.services.artifact_pipeline import storage


@pytest.fixture(autouse=True)
def isolated_outbox(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "_base_state_dir", lambda: tmp_path)


def test_missing_outbox_is_empty():
    assert store.load_outbox_items("telegram") == deque()


@pytest.mark.parametrize("raw", [b"{", b"\xff", b"[]", b'{"items":null}',
    b'{"items":[{}]}', b'{"items":[{"subject":"tg.output.test","data_b64":"!!"}]}'])
def test_corruption_is_not_an_empty_queue_or_silent_overwrite(raw):
    path = store.outbox_store_path("telegram")
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        store.load_outbox_items("telegram")
    with pytest.raises(ValueError):
        store.save_outbox_items("telegram", deque())
    assert path.read_bytes() == raw


def test_partial_corruption_does_not_silently_drop_one_message():
    path = store.outbox_store_path("telegram")
    path.write_text(json.dumps({"items": [
        {"subject": "tg.output.test", "data_b64": base64.b64encode(b"kept").decode()},
        {"subject": "tg.output.test", "data_b64": "broken!"},
    ]}), encoding="utf-8")
    with pytest.raises(ValueError):
        store.load_outbox_items("telegram")


@pytest.mark.parametrize("failure", ["sync", "replace"])
def test_interrupted_save_preserves_last_acknowledged_queue(monkeypatch, failure):
    old = deque([("tg.output.test", b"acknowledged", {"operation_key": "old"})])
    store.save_outbox_items("telegram", old)
    path = store.outbox_store_path("telegram")
    before = path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("injected disk/rename failure")

    monkeypatch.setattr(storage.os, "fsync", fail) if failure == "sync" else monkeypatch.setattr(storage, "replace_with_retry", fail)
    with pytest.raises(OSError):
        store.save_outbox_items("telegram", deque([("tg.output.test", b"new", None)]))
    assert path.read_bytes() == before
    assert store.load_outbox_items("telegram") == old
    assert list(path.parent.iterdir()) == [path]


def test_long_unicode_canonical_message_outbox_restart_and_duplicate_ingress(monkeypatch):
    text = ("Сохрани фактуру кожи, ёлку и фон. 👩🏽‍💻🧪 — этап завершён.\n" * 1800)
    payload = {"id": "unicode.message", "text": text, "from": "hub"}
    conversation_store.upsert_conversation(conversation_id="unicode.conversation", webspace_id="desktop", owner="core:test")
    first = conversation_store.append_message(conversation_id="unicode.conversation", webspace_id="desktop",
        channel_id="general", owner="core:test", role="hub", text=text, payload=payload,
        idempotency_key="unicode.message")
    duplicate = conversation_store.append_message(conversation_id="unicode.conversation", webspace_id="desktop",
        channel_id="general", owner="core:test", role="hub", text=text, payload=payload,
        idempotency_key="unicode.message")
    assert first["id"] == duplicate["id"]
    restored = conversation_store.get_message(first["id"])
    assert restored["text"] == text
    encoded = json.dumps(restored, ensure_ascii=False).encode("utf-8")
    queue = deque([("tg.output.test.chat.1", encoded, {"operation_key": "unicode.message", "label": "Готово ✅"})])
    assert store.save_outbox_items("telegram", queue) == 1
    # New module instance and DB connections model transport reconnect/restart.
    state_dir = store._base_state_dir()
    importlib.reload(store)
    monkeypatch.setattr(store, "_base_state_dir", lambda: state_dir)
    assert store.load_outbox_items("telegram") == queue
    decoded = json.loads(store.load_outbox_items("telegram")[0][1])
    assert decoded["text"] == text
    claim = conversation_store.claim_transport_ingress(idempotency_key="unicode.delivery", transport="test",
        event_id="unicode.message", payload=decoded)
    again = conversation_store.claim_transport_ingress(idempotency_key="unicode.delivery", transport="test",
        event_id="unicode.message", payload=decoded)
    assert claim["claimed"] and again["duplicate"] and not again["claimed"]
    assert len(conversation_store.list_messages("unicode.conversation")) == 1


@pytest.mark.asyncio
async def test_ordered_writer_coalesces_under_disk_pressure_and_survives_cancellation(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = []
    original = store.save_outbox_items
    owner_thread = threading.get_ident()

    def save(name, snapshot):
        assert threading.get_ident() != owner_thread
        calls.append(list(snapshot))
        if len(calls) == 1:
            started.set()
            assert release.wait(timeout=5)
        return original(name, snapshot)

    monkeypatch.setattr(store, "save_outbox_items", save)
    writer = await store.AsyncOutboxSnapshotWriter.open("telegram", authorized=lambda: True)
    first = ("tg.output.test", b"first", None)
    writer.append(first, max_size=200)
    waiting = asyncio.create_task(writer.persist())
    try:
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        more = [("tg.output.test", str(i).encode(), None) for i in range(30)]
        waiters = []
        for item in more:
            writer.append(item, max_size=200)
            waiters.append(asyncio.create_task(writer.persist()))
            await asyncio.sleep(0)
        # Heartbeat and new producers progress while filesystem write is held.
        heartbeat = 0
        for _ in range(10):
            await asyncio.sleep(0.005)
            heartbeat += 1
        assert heartbeat == 10
        assert len(calls) == 1
        assert writer.durable_batch(16) == ()
        release.set()
        await asyncio.wait_for(asyncio.gather(*waiters), timeout=5)
        assert len(calls) == 2
        assert store.load_outbox_items("telegram") == deque([first, *more])
        batch = writer.durable_batch(16)
        writer.acknowledge(batch)
        await writer.persist()
        assert store.load_outbox_items("telegram") == deque([first, *more][16:])
        assert len(calls) == 3
    finally:
        release.set()
        await writer.close()


@pytest.mark.asyncio
async def test_acknowledgment_does_not_remove_equal_successor_after_overflow():
    writer = await store.AsyncOutboxSnapshotWriter.open("telegram", authorized=lambda: True)
    try:
        original = ("tg.output.test", b"same", {"operation_key": "same"})
        equal = ("tg.output.test", b"same", {"operation_key": "same"})
        assert equal == original and equal is not original
        writer.append(original, max_size=1)
        await writer.persist()
        pending_ack = writer.durable_batch(1)
        assert writer.append(equal, max_size=1) == 1
        writer.acknowledge(pending_ack)
        assert writer.items[0] is equal
        assert writer.durable_batch(1) == ()
        await writer.persist()
        assert store.load_outbox_items("telegram") == deque([equal])
    finally:
        await writer.close()


@pytest.mark.asyncio
async def test_async_writer_preserves_corruption_and_authority(monkeypatch):
    path = store.outbox_store_path("telegram")
    path.write_bytes(b"{broken")
    authorized = True
    writer = await store.AsyncOutboxSnapshotWriter.open("telegram", authorized=lambda: authorized)
    try:
        assert writer.last_error == "load_failed:explicit_recovery_required"
        writer.append(("tg.output.test", b"new", None), max_size=200)
        with pytest.raises(ValueError):
            await writer.persist()
        assert writer.last_error == "persist_failed"
        assert writer.durable_batch(16) == ()
        assert path.read_bytes() == b"{broken"
        authorized = False
        with pytest.raises(RuntimeError, match="not authorized"):
            writer.append(("tg.output.test", b"other", None), max_size=200)
    finally:
        with pytest.raises(RuntimeError, match="lost shared-state authority"):
            await writer.close()
    assert path.read_bytes() == b"{broken"
