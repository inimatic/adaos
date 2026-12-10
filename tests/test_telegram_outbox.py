from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from adaos.domain import Event
from adaos.services import hub_root_outbox_store as store
from adaos.services.bootstrap_runtime.telegram_outbox import TelegramOutboxBridge
from adaos.services.eventbus import LocalEventBus


@pytest.mark.asyncio
async def test_outbox_reconnect_preserves_fifo_and_only_removes_confirmed_batches(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "_base_state_dir", lambda: tmp_path)
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    monkeypatch.setenv("HUB_TG_OUTBOX_DRAIN_MAX", "2")
    bus = LocalEventBus()
    bridge = await TelegramOutboxBridge.open(bus, "test-hub")
    subject = "tg.output.test.chat.1"

    class Nats:
        def __init__(self, confirm):
            self.confirm = confirm
            self.sent = []
            self.attempted = asyncio.Event()
            self.batches = 0

        async def publish(self, subj, data):
            assert subj == subject
            self.sent.append(json.loads(data))

        async def flush(self, *, timeout):
            self.batches += 1
            self.attempted.set()
            if not self.confirm:
                raise TimeoutError("injected missing NATS confirmation")

    def publish(start, stop):
        for i in range(start, stop):
            bus.publish(Event(type=subject, payload={"text": str(i)}, source="test", ts=time.time()))

    task = None
    try:
        publish(0, 4)
        assert await bus.wait_for_idle(timeout=5)
        expected = list(store.load_outbox_items("telegram"))
        assert [json.loads(item[1])["text"] for item in expected] == ["0", "1", "2", "3"]

        bad = Nats(confirm=False)
        task = asyncio.create_task(bridge.run_connected(bad, is_current=lambda: True))
        await asyncio.wait_for(bad.attempted.wait(), timeout=5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert list(store.load_outbox_items("telegram")) == expected

        good = Nats(confirm=True)
        task = asyncio.create_task(bridge.run_connected(good, is_current=lambda: True))
        # Include a concurrent producer from another thread. LocalEventBus
        # dispatches the async handler back to the bound owner loop.
        producer = threading.Thread(target=publish, args=(4, 5))
        producer.start()
        producer.join(timeout=1)
        assert not producer.is_alive()
        assert await bus.wait_for_idle(timeout=5)
        for _ in range(300):
            if len(good.sent) == 5 and not bridge.writer.dirty:
                break
            await asyncio.sleep(0.01)
        assert [msg["text"] for msg in good.sent] == ["0", "1", "2", "3", "4"]
        assert len(good.sent) == 5 and good.batches == 3
        assert [msg["_protocol"]["operation_key"] for msg in good.sent[:2]] == [
            msg["_protocol"]["operation_key"] for msg in bad.sent
        ]
        assert not store.load_outbox_items("telegram")
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await bridge.close()
    publish(6, 7)
    assert await bus.wait_for_idle(timeout=2)
    assert not store.load_outbox_items("telegram")
