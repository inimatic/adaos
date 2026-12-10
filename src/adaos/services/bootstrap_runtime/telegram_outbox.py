"""Durable Telegram output lane, independent of browser/control traffic."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from typing import Any

from adaos.domain import Event
from adaos.services.hub_root_outbox_store import AsyncOutboxSnapshotWriter, OutboxItem
from adaos.services.reliability import (
    observe_hub_root_integration_outbox,
    observe_hub_root_protocol_publish,
)
from adaos.services.runtime_identity import runtime_shared_state_write_authorized

_LOG = logging.getLogger("adaos.hub-io")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or str(default))
    except ValueError:
        return default


def _tg_subject_protocol(subj0: str, payload0: Any, hub_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    try:
        payload_dict = dict(payload0 or {}) if isinstance(payload0, dict) else {}
    except Exception:
        payload_dict = {}
    existing = payload_dict.get("_protocol")
    if isinstance(existing, dict) and str(existing.get("operation_key") or "").strip():
        return payload_dict, existing
    parts = str(subj0 or "").split(".")
    bot_id = ""
    chat_id = ""
    if len(parts) >= 5 and parts[0] == "tg" and parts[1] == "output":
        bot_id = str(parts[2] or "").strip()
        if str(parts[3] or "").strip() == "chat":
            chat_id = ".".join(parts[4:]).strip()
    target = payload_dict.get("target") if isinstance(payload_dict.get("target"), dict) else {}
    bot_id = str(target.get("bot_id") or bot_id or "main-bot").strip() or "main-bot"
    chat_id = str(target.get("chat_id") or chat_id).strip()
    hub_ref = str(target.get("hub_id") or hub_id or "").strip() or "unknown_hub"
    normalized = dict(payload_dict)
    normalized.pop("_protocol", None)
    try:
        raw = json.dumps(
            {"subject": subj0, "payload": normalized},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except Exception:
        raw = json.dumps({"subject": subj0, "repr": repr(normalized)}, ensure_ascii=False)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    protocol = {
        "flow_id": "hub_root.integration.telegram",
        "message_type": "command",
        "delivery_class": "must_not_lose",
        "stream_id": f"hub-integration:telegram:{hub_ref}:{bot_id}:{chat_id or 'unknown_chat'}",
        "message_id": f"tgmsg:{digest[:24]}",
        "operation_key": f"tgop:{hub_ref}:{bot_id}:{chat_id or 'unknown_chat'}:{digest[:24]}",
        "authority_epoch": f"hub:{hub_ref}",
        "issued_at": time.time(),
        "ttl_ms": 600_000,
    }
    payload_dict["_protocol"] = protocol
    return payload_dict, protocol


def _operation_key(item: OutboxItem) -> str | None:
    return str((item[2] or {}).get("operation_key") or "").strip() or None


class TelegramOutboxBridge:
    """Own one persisted queue across NATS reconnects.

    EventBus handlers only enqueue on the owner loop. A single connection
    worker sends bounded FIFO batches after persistence; a confirmed NATS
    roundtrip, not a local socket-buffer write, allows their removal. Failed
    sends can be replayed with the original operation keys.
    """

    def __init__(self, writer: AsyncOutboxSnapshotWriter, bus: Any, hub_id: str) -> None:
        self.writer = writer
        self._bus = bus
        self._hub_id = hub_id
        self._wake = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._max_size = _env_int("HUB_TG_OUTBOX_MAX", 200)
        configured_batch = _env_int("HUB_TG_OUTBOX_DRAIN_MAX", 200)
        self._batch_size = min(16, configured_batch) if configured_batch > 0 else 16
        self._closed = False
        self._connected = False
        # Bound methods are not identical on repeated attribute lookups.
        self._handler = self._on_local_output
        bus.subscribe("tg.output.", self._handler)
        self._report()

    @classmethod
    async def open(cls, bus: Any, hub_id: str) -> TelegramOutboxBridge:
        writer = await AsyncOutboxSnapshotWriter.open(
            "telegram", authorized=runtime_shared_state_write_authorized,
        )
        if writer.last_error:
            _LOG.error("Telegram outbox could not be loaded; retained bytes require explicit recovery")
        return cls(writer, bus, hub_id)

    def _report(self, **fields: Any) -> None:
        observe_hub_root_integration_outbox(
            "telegram",
            size=len(self.writer.items),
            max_size=self._max_size,
            durable_store=not bool(self.writer.last_error),
            persist_path=str(self.writer.path or ""),
            persisted_size=self.writer.persisted_size,
            connected=self._connected,
            last_error=fields.pop("last_error", None) or self.writer.last_error,
            **fields,
        )

    async def _on_local_output(self, ev: Event) -> None:
        if self._closed or not runtime_shared_state_write_authorized():
            return
        subj = ev.type
        if not isinstance(subj, str) or not subj.startswith("tg.output."):
            return
        try:
            payload, protocol = _tg_subject_protocol(subj, ev.payload or {}, self._hub_id)
            item = (subj, json.dumps(payload, ensure_ascii=False).encode("utf-8"), protocol)
        except Exception:
            _LOG.warning("Telegram outbox message serialization failed", exc_info=True)
            self._report(last_error="serialization_failed")
            return
        dropped = self.writer.append(item, max_size=self._max_size)
        if dropped:
            _LOG.warning("Telegram outbox overflow: dropped oldest pending messages count=%d", dropped)
        self._wake.set()
        try:
            await self.writer.persist()
        except Exception:
            self._report(dropped=dropped, operation_key=_operation_key(item), last_error="persist_failed")
        else:
            self._report(dropped=dropped, operation_key=_operation_key(item))

    async def run_connected(self, nc: Any, *, is_current: Callable[[], bool]) -> None:
        # Reconnect/cancellation cannot create two consumers of the queue.
        async with self._send_lock:
            self._connected = True
            self._report()
            try:
                while not self._closed and is_current() and runtime_shared_state_write_authorized():
                    if not self.writer.items and not self.writer.dirty:
                        self._wake.clear()
                        # Periodically check authority/connection even when idle.
                        try:
                            await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                        except asyncio.TimeoutError:
                            pass
                        continue
                    try:
                        await self.writer.persist()
                    except Exception:
                        self._report(last_error="persist_failed")
                        await asyncio.sleep(1.0)
                        continue
                    batch = self.writer.durable_batch(self._batch_size)
                    if not batch:
                        await asyncio.sleep(0)
                        continue
                    try:
                        for subj, data, _ in batch:
                            await nc.publish(subj, data)
                        await nc.flush(timeout=5)
                    except Exception:
                        for subj, data, _ in batch:
                            observe_hub_root_protocol_publish(
                                subj, ok=False, traffic_class="integration",
                                payload_bytes=len(data), error="publish_failed",
                            )
                        self._report(publish_fail=len(batch), last_error="publish_failed")
                        # A broken integration does not stall the NATS control lane.
                        await asyncio.sleep(1.0)
                        continue
                    self.writer.acknowledge(batch)
                    for item in batch:
                        observe_hub_root_protocol_publish(
                            item[0], ok=True, traffic_class="integration", payload_bytes=len(item[1]),
                        )
                    self._report(drained=len(batch), publish_ok=len(batch), operation_key=_operation_key(batch[-1]))
                    # Persist acknowledged removals before making the next
                    # replay decision. One write per batch, not per message.
                    try:
                        await self.writer.persist()
                    except Exception:
                        self._report(last_error="persist_failed")
                        await asyncio.sleep(1.0)
                    else:
                        self._report()
                    await asyncio.sleep(0)
            finally:
                self._connected = False
                self._report()

    async def close(self) -> None:
        self._closed = True
        self._bus.unsubscribe("tg.output.", self._handler)
        self._wake.set()
        # The lifecycle stops the connection worker before closing the store.
        try:
            await self.writer.close()
        except Exception:
            self._report(last_error="persist_failed")
            _LOG.error("Telegram outbox shutdown persistence failed; retained bytes unchanged", exc_info=True)
        else:
            self._report()
