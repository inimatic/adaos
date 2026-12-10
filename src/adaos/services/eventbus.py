from __future__ import annotations
import asyncio
import inspect
import json
import logging
import os
import time
from collections import defaultdict, deque
from contextvars import Context, copy_context
from dataclasses import replace
from threading import RLock
from typing import Callable, Awaitable, Any, DefaultDict, List, Mapping

from adaos.domain import Event, enrich_event_payload
from adaos.domain.event_envelope import event_payload_envelope_meta
from adaos.ports import EventBus


Handler = Callable[[Event], Any] | Callable[[Event], Awaitable[Any]]
QueuedHandler = tuple[Awaitable[Any], Handler, Event, str, str, tuple[Any, ...] | None, float, Context]

_log = logging.getLogger("adaos.eventbus")
_WEBIO_STREAM_CONTROL_EVENTS = {
    "webio.stream.snapshot.requested",
    "webio.stream.subscription.changed",
    "webio.yjs.snapshot.requested",
    "webio.yjs.subscription.changed",
}
_IO_OUT_STREAM_PUBLISH_EVENT = "io.out.stream.publish"
_BROWSER_SESSION_CHANGED_EVENT = "browser.session.changed"
_STATUS_CARD_CHANGED_EVENT = "adaos.status.card.changed"
_PROJECTION_LIFECYCLE_EVENT = "adaos.projection.lifecycle.changed"


def _bind_current_invocation_reference(event: Event) -> Event:
    """Bind local event correlation to the current admitted Core context."""
    try:
        from adaos.services.policy.invocation import current_invocation_ref

        invocation_ref = current_invocation_ref()
        if invocation_ref is None:
            return event
        payload = getattr(event, "payload", None)
        if not isinstance(payload, Mapping):
            return event
        existing = event_payload_envelope_meta(payload).get("invocation_ref")
        try:
            from adaos.domain.event_envelope import InvocationRef

            if existing is not None and InvocationRef.from_value(existing) == invocation_ref:
                return event
        except (TypeError, ValueError):
            # A stale/self-asserted ref is replaced by the current admitted
            # execution's correlation at this local publish boundary.
            pass
        enriched = enrich_event_payload(payload, invocation_ref=invocation_ref)
        try:
            return replace(event, payload=enriched)
        except (TypeError, ValueError):
            return Event(
                type=str(getattr(event, "type", "")), payload=enriched,
                source=str(getattr(event, "source", "")), ts=float(getattr(event, "ts", time.time())),
            )
    except Exception:
        _log.debug("could not attach current invocation reference to event", exc_info=True)
        return event


def _trace_subscribe_enabled() -> bool:
    raw = str(os.getenv("ADAOS_EVENTBUS_TRACE_SUBSCRIBE", "") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _handler_label(handler: Handler) -> str:
    """
    Build a human-readable label for a handler, including optional skill/topic
    hints injected by the SDK decorators.
    """
    mod = getattr(handler, "__module__", None) or "<?>"
    name = getattr(handler, "__name__", None) or repr(handler)
    skill = getattr(handler, "_adaos_skill", None)
    topic = getattr(handler, "_adaos_topic", None)
    adapted = getattr(handler, "_adaos_handler", None)
    parts = [f"{mod}.{name}"]
    if adapted:
        parts.append(f"adapted={adapted}")
    if skill:
        parts.append(f"skill={skill}")
    if topic:
        parts.append(f"topic={topic}")
    return " ".join(parts)


def _record_slow_handler_incident(
    *,
    handler_label: str,
    event_type: str,
    duration_s: float,
    kind: str,
    threshold_s: float,
) -> None:
    try:
        from adaos.services.incident_registry import record_slow_event_handler

        record_slow_event_handler(
            handler_label=handler_label,
            event_type=event_type,
            duration_s=duration_s,
            kind=kind,
            threshold_s=threshold_s,
        )
    except Exception:
        pass


def _record_handler_crash_incident(*, handler_label: str, event_type: str, exc: BaseException) -> None:
    try:
        from adaos.services.incident_registry import record_event_handler_crash

        record_event_handler_crash(handler_label=handler_label, event_type=event_type, exc=exc)
    except Exception:
        pass


def _stable_mapping_key(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    except Exception:
        return str(value)


def _slow_handler_threshold_s(kind: str, default: float) -> float:
    env_name = f"ADAOS_EVENTBUS_SLOW_{kind.upper()}_WARN_S"
    try:
        value = float(os.getenv(env_name, str(default)) or str(default))
    except Exception:
        value = default
    return max(0.0, value)


def _pending_backlog_warn_threshold() -> int:
    try:
        value = int(str(os.getenv("ADAOS_EVENTBUS_PENDING_WARN_THRESHOLD", "64") or "64").strip())
    except Exception:
        value = 64
    return max(1, min(value, 100000))


def _pending_backlog_warn_interval_s() -> float:
    try:
        value = float(str(os.getenv("ADAOS_EVENTBUS_PENDING_WARN_INTERVAL_S", "5.0") or "5.0").strip())
    except Exception:
        value = 5.0
    return max(0.0, min(value, 300.0))


def _bounded_event_topics() -> tuple[str, ...]:
    raw = str(
        os.getenv(
            "ADAOS_EVENTBUS_BOUNDED_TOPICS",
            "webio.stream.snapshot.requested,webio.stream.subscription.changed,"
            "webio.yjs.snapshot.requested,webio.yjs.subscription.changed,"
            "io.out.stream.publish,"
            "subnet.member.snapshot.changed,browser.session.changed,"
            "operations.*,"
            "core.update.status,hub.core_update.status,applications.registry.updated,"
            "adaos.status.card.changed,adaos.projection.lifecycle.changed",
        )
        or ""
    ).strip()
    items = [str(item or "").strip() for item in raw.split(",") if str(item or "").strip()]
    return tuple(items)


def _bounded_supersede_by_handler_topics() -> tuple[str, ...]:
    raw = str(
        os.getenv(
            "ADAOS_EVENTBUS_SUPERSEDE_BY_HANDLER_TOPICS",
            "webio.stream.snapshot.requested,webio.stream.subscription.changed,"
            "webio.yjs.snapshot.requested,webio.yjs.subscription.changed,"
            "io.out.stream.publish,"
            "browser.session.changed,operations.*,core.update.status,hub.core_update.status,"
            "applications.registry.updated,"
            "adaos.status.card.changed,adaos.projection.lifecycle.changed",
        )
        or ""
    ).strip()
    items = [str(item or "").strip() for item in raw.split(",") if str(item or "").strip()]
    return tuple(items)


def _bounded_event_concurrency() -> int:
    try:
        value = int(str(os.getenv("ADAOS_EVENTBUS_BOUNDED_CONCURRENCY", "1") or "1").strip())
    except Exception:
        value = 1
    return max(1, min(value, 32))


def _bounded_stream_concurrency(default: int) -> int:
    """Bound independent WebIO receiver lanes without unbounding the bus.

    A slow snapshot for one receiver must not head-of-line block unrelated
    dashboards. Ordering is still preserved inside a receiver lane.
    """

    try:
        value = int(
            str(
                os.getenv(
                    "ADAOS_EVENTBUS_STREAM_CONCURRENCY",
                    str(max(4, int(default))),
                )
                or str(max(4, int(default)))
            ).strip()
        )
    except Exception:
        value = max(4, int(default))
    return max(1, min(value, 16))


def _bounded_event_queue_limit() -> int:
    try:
        value = int(str(os.getenv("ADAOS_EVENTBUS_BOUNDED_QUEUE_LIMIT", "128") or "128").strip())
    except Exception:
        value = 128
    return max(1, min(value, 100000))


def _retained_event_topics() -> tuple[str, ...]:
    raw = str(
        os.getenv(
            "ADAOS_EVENTBUS_RETAINED_TOPICS",
            "core.update.status,hub.core_update.status,supervisor.update.status.raw,"
            "applications.registry.updated",
        )
        or ""
    ).strip()
    return tuple(
        dict.fromkeys(
            str(item or "").strip()
            for item in raw.split(",")
            if str(item or "").strip()
        )
    )


async def _run_coro_with_timing(
    coro: Awaitable[Any],
    handler: Handler,
    event: Event,
    *,
    queue_wait_s: float = 0.0,
) -> float:
    """
    Wrapper for async handlers that records execution time and logs slow/crashing
    handlers for debugging high CPU usage in the hub.
    """
    started = time.perf_counter()
    try:
        await coro
    except Exception as exc:  # pragma: no cover - defensive logging
        handler_label = _handler_label(handler)
        event_type = getattr(event, "type", "<unknown>")
        _log.warning(
            "event handler crashed handler=%s type=%s",
            handler_label,
            event_type,
            exc_info=True,
        )
        _record_handler_crash_incident(handler_label=handler_label, event_type=str(event_type), exc=exc)
        return max(0.0, time.perf_counter() - started)
    else:
        duration = time.perf_counter() - started
        threshold = _slow_handler_threshold_s("async", 0.25)
        if duration >= threshold:
            handler_label = _handler_label(handler)
            event_type = getattr(event, "type", "<unknown>")
            _log.warning(
                "async event handler wall time exceeded handler=%s type=%s wall=%.3fs "
                "queue_wait=%.3fs blocker_attribution=unconfirmed",
                handler_label,
                event_type,
                duration,
                max(0.0, float(queue_wait_s)),
            )
        return max(0.0, duration)


class LocalEventBus(EventBus):
    """
    Локальная неблокирующая шина событий для одного процесса.
      - subscribe(prefix, handler)
      - publish(event)

    Особенности:
      * prefix = "" или "*" — подписка на все события.
      * вызовы обработчиков делаются в текущем или уже запущенном event loop.

    Дополнительно эта реализация логирует медленные/падающие обработчики,
    чтобы упростить отладку случаев, когда какой‑то skill «крутит» CPU.
    """

    def __init__(self) -> None:
        self._subs: DefaultDict[str, List[Handler]] = defaultdict(list)
        self._lock = RLock()
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._threadsafe_scheduled = 0
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._pending_task_meta: dict[asyncio.Task[Any], tuple[str, str, float]] = {}
        self._pending_by_type: DefaultDict[str, int] = defaultdict(int)
        self._pending_by_handler: DefaultDict[str, int] = defaultdict(int)
        self._pending_peak = 0
        self._last_pending_warn_at = 0.0
        self._incoming_total = 0
        self._incoming_by_type: DefaultDict[str, int] = defaultdict(int)
        self._prefiltered_total = 0
        self._prefiltered_by_type: DefaultDict[str, int] = defaultdict(int)
        self._prefiltered_by_handler: DefaultDict[str, int] = defaultdict(int)
        self._bounded_topics = _bounded_event_topics()
        self._bounded_supersede_by_handler_topics = _bounded_supersede_by_handler_topics()
        self._bounded_concurrency = _bounded_event_concurrency()
        self._bounded_stream_concurrency = _bounded_stream_concurrency(self._bounded_concurrency)
        self._bounded_queue_limit = _bounded_event_queue_limit()
        self._bounded_queues: DefaultDict[
            str,
            deque[QueuedHandler],
        ] = defaultdict(deque)
        self._bounded_worker_tasks: set[asyncio.Task[Any]] = set()
        self._bounded_active_workers: DefaultDict[str, int] = defaultdict(int)
        self._bounded_active_lanes: set[tuple[str, tuple[Any, ...]]] = set()
        self._bounded_active_meta: dict[asyncio.Task[Any], dict[str, Any]] = {}
        self._bounded_peak_workers: DefaultDict[str, int] = defaultdict(int)
        self._bounded_queued_by_type: DefaultDict[str, int] = defaultdict(int)
        self._bounded_queued_by_handler: DefaultDict[str, int] = defaultdict(int)
        self._bounded_dropped_by_topic: DefaultDict[str, int] = defaultdict(int)
        self._bounded_dropped_by_type: DefaultDict[str, int] = defaultdict(int)
        self._bounded_superseded_by_topic: DefaultDict[str, int] = defaultdict(int)
        self._bounded_superseded_by_type: DefaultDict[str, int] = defaultdict(int)
        self._bounded_queue_peak = 0
        self._bounded_handler_timing: dict[str, dict[str, Any]] = {}
        self._webio_stream_control_stats: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self._retained_topics = frozenset(_retained_event_topics())
        self._retained_events: dict[str, Event] = {}

    def _bounded_topic_key(self, event_type: str) -> str | None:
        for spec in self._bounded_topics:
            if spec.endswith("*"):
                prefix = spec[:-1]
                if prefix and event_type.startswith(prefix):
                    return spec
            elif event_type == spec:
                return spec
        return None

    def _bounded_supersede_by_handler_enabled(self, event_type: str) -> bool:
        for spec in self._bounded_supersede_by_handler_topics:
            if spec.endswith("*"):
                prefix = spec[:-1]
                if prefix and event_type.startswith(prefix):
                    return True
            elif event_type == spec:
                return True
        return False

    def _bounded_concurrency_for_topic(self, topic_key: str) -> int:
        if topic_key in _WEBIO_STREAM_CONTROL_EVENTS:
            return self._bounded_stream_concurrency
        return self._bounded_concurrency

    @staticmethod
    def _bounded_lane_key(
        topic_key: str,
        item: QueuedHandler,
    ) -> tuple[str, tuple[Any, ...]]:
        supersede_key = item[5]
        if supersede_key is not None:
            return (topic_key, tuple(supersede_key))
        # Topics without a projection identity retain per-handler ordering.
        return (topic_key, (str(item[3] or ""), str(item[4] or "")))

    def _event_field(self, event: Any, *names: str) -> Any:
        payload = getattr(event, "payload", None)
        for candidate in (payload, event):
            if candidate is None:
                continue
            getter = getattr(candidate, "get", None)
            if callable(getter):
                for name in names:
                    try:
                        value = getter(name)
                    except Exception:
                        value = None
                    if value not in (None, ""):
                        return value
            for name in names:
                try:
                    value = getattr(candidate, name)
                except Exception:
                    value = None
                if value not in (None, ""):
                    return value
        return None

    def _bounded_supersede_key(self, event_type: str, event: Event) -> tuple[Any, ...] | None:
        if event_type in _WEBIO_STREAM_CONTROL_EVENTS:
            return self._webio_stream_control_key(event_type, event)
        if event_type == _IO_OUT_STREAM_PUBLISH_EVENT:
            return self._io_out_stream_publish_key(event_type, event)
        if event_type == "subnet.member.snapshot.changed":
            node_id = str(self._event_field(event, "target_node_id", "node_id", "member_id") or "").strip()
            webspace_id = str(self._event_field(event, "webspace_id") or "").strip()
            return (event_type, node_id, webspace_id)
        if event_type in {"core.update.status", "hub.core_update.status"}:
            node_id = str(
                self._event_field(event, "target_node_id", "node_id", "member_id") or "local"
            ).strip() or "local"
            return (event_type, node_id)
        if event_type == _BROWSER_SESSION_CHANGED_EVENT:
            webspace_id = str(self._event_field(event, "webspace_id", "workspace_id") or "default").strip() or "default"
            device_id = str(
                self._event_field(event, "device_id", "dev_id", "browser_key_id", "session_id") or ""
            ).strip()
            return (event_type, webspace_id, device_id)
        if event_type == _STATUS_CARD_CHANGED_EVENT:
            payload = getattr(event, "payload", None)
            card = payload.get("card") if isinstance(payload, dict) and isinstance(payload.get("card"), dict) else {}
            webspace_id = str(
                self._event_field(event, "webspace_id", "workspace_id") or card.get("webspace_id") or "default"
            ).strip() or "default"
            card_id = str(card.get("id") or self._event_field(event, "card_id", "id") or "").strip()
            return (event_type, webspace_id, card_id)
        if event_type == _PROJECTION_LIFECYCLE_EVENT:
            webspace_id = str(self._event_field(event, "webspace_id", "workspace_id") or "default").strip() or "default"
            projection_key = str(self._event_field(event, "projection_key", "projection") or "").strip()
            return (event_type, webspace_id, projection_key)
        return None

    def _webio_stream_control_key(
        self,
        event_type: str,
        event: Event,
    ) -> tuple[str, str, str, str, str, str] | None:
        if event_type not in _WEBIO_STREAM_CONTROL_EVENTS:
            return None
        webspace_id = str(self._event_field(event, "webspace_id") or "default").strip() or "default"
        target_node_id = str(self._event_field(event, "target_node_id", "node_id") or "").strip()
        stream_id = str(self._event_field(event, "stream_id", "receiver", "slot", "projection", "id") or "").strip()
        source = str(self._event_field(event, "source") or getattr(event, "source", "") or "").strip()
        payload = getattr(event, "payload", None)
        params: Any = None
        if isinstance(payload, dict):
            params = payload.get("params")
            meta = payload.get("_meta")
            if not isinstance(params, dict) and isinstance(meta, dict):
                params = meta.get("params")
        return (event_type, webspace_id, target_node_id, stream_id, source, _stable_mapping_key(params))

    def _io_out_stream_publish_key(
        self,
        event_type: str,
        event: Event,
    ) -> tuple[str, str, str, str, str, str, str, str] | None:
        payload = getattr(event, "payload", None)
        if not isinstance(payload, dict):
            return None
        meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
        webspace_id = str(
            payload.get("webspace_id")
            or payload.get("workspace_id")
            or meta.get("webspace_id")
            or meta.get("workspace_id")
            or "default"
        ).strip() or "default"
        webspace_ids = meta.get("webspace_ids")
        if isinstance(webspace_ids, list) and webspace_ids:
            webspace_id = ",".join(str(item or "").strip() for item in webspace_ids if str(item or "").strip()) or webspace_id
        node_id = str(
            payload.get("target_node_id")
            or payload.get("node_target_id")
            or payload.get("node_id")
            or payload.get("source_node_id")
            or meta.get("target_node_id")
            or meta.get("node_target_id")
            or meta.get("node_id")
            or meta.get("source_node_id")
            or ""
        ).strip()
        receiver = str(payload.get("receiver") or "").strip()
        source = str(getattr(event, "source", "") or payload.get("source") or meta.get("source") or "").strip()
        semantics = str(meta.get("stream_semantics") or payload.get("stream_semantics") or "").strip()
        params = meta.get("params") if isinstance(meta.get("params"), dict) else payload.get("params")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        variable_id = str(data.get("id") or "").strip() if semantics == "replace_variable" else ""
        return (
            event_type,
            webspace_id,
            node_id,
            receiver,
            source,
            semantics,
            _stable_mapping_key(params),
            variable_id,
        )

    def _prune_webio_stream_control_stats_locked(self, *, limit: int = 500) -> None:
        if len(self._webio_stream_control_stats) <= limit:
            return
        stale = sorted(
            self._webio_stream_control_stats.items(),
            key=lambda item: float(item[1].get("last_at") or 0.0),
        )
        for key, _item in stale[: max(0, len(stale) - limit)]:
            self._webio_stream_control_stats.pop(key, None)

    def _record_webio_stream_control_locked(
        self,
        event_type: str,
        event: Event,
        field: str,
        *,
        handler_name: str | None = None,
    ) -> None:
        key = self._webio_stream_control_key(event_type, event)
        if key is None:
            return
        current = dict(self._webio_stream_control_stats.get(key) or {})
        current["event_type"] = key[0]
        current["webspace_id"] = key[1]
        current["target_node_id"] = key[2] or None
        current["receiver"] = key[3] or None
        current["source"] = key[4] or None
        current["params"] = key[5] or None
        current["last_action"] = str(self._event_field(event, "action", "change") or "").strip() or None
        if handler_name:
            current["last_handler"] = handler_name
        current["last_at"] = time.time()
        counter = f"{field}_total"
        current[counter] = int(current.get(counter) or 0) + 1
        self._webio_stream_control_stats[key] = current
        self._prune_webio_stream_control_stats_locked()

    def _bounded_remove_superseded_locked(
        self,
        topic_key: str,
        supersede_key: tuple[Any, ...] | None,
    ) -> Awaitable[Any] | None:
        if not supersede_key:
            return None
        queue = self._bounded_queues.get(topic_key)
        if not queue:
            return None
        kept: deque[QueuedHandler] = deque()
        removed: QueuedHandler | None = None
        while queue:
            item = queue.popleft()
            if removed is None and item[5] == supersede_key:
                removed = item
                continue
            kept.append(item)
        self._bounded_queues[topic_key] = kept
        if removed is None:
            return None
        removed_type = self._bounded_decrement_queued_locked(removed)
        self._bounded_superseded_by_topic[topic_key] += 1
        self._bounded_superseded_by_type[removed_type] += 1
        self._record_webio_stream_control_locked(
            removed_type,
            removed[2],
            "superseded",
            handler_name=removed[4],
        )
        return removed[0]

    def _bounded_decrement_queued_locked(
        self,
        item: QueuedHandler,
    ) -> str:
        removed_type = str(item[3] or "")
        self._bounded_queued_by_type[removed_type] = max(0, int(self._bounded_queued_by_type.get(removed_type, 0)) - 1)
        if self._bounded_queued_by_type[removed_type] <= 0:
            self._bounded_queued_by_type.pop(removed_type, None)
        handler_name = str(item[4] or "")
        self._bounded_queued_by_handler[handler_name] = max(0, int(self._bounded_queued_by_handler.get(handler_name, 0)) - 1)
        if self._bounded_queued_by_handler[handler_name] <= 0:
            self._bounded_queued_by_handler.pop(handler_name, None)
        return removed_type

    def _bounded_remove_handler_superseded_locked(
        self,
        topic_key: str,
        event_type: str,
        handler_name: str,
        supersede_key: tuple[Any, ...] | None,
    ) -> list[Awaitable[Any]]:
        if not handler_name or not self._bounded_supersede_by_handler_enabled(event_type):
            return []
        queue = self._bounded_queues.get(topic_key)
        if not queue:
            return []
        preserve_distinct_bounded_keys = (
            event_type in _WEBIO_STREAM_CONTROL_EVENTS or event_type == _IO_OUT_STREAM_PUBLISH_EVENT
        ) and supersede_key is not None
        kept: deque[QueuedHandler] = deque()
        removed: list[QueuedHandler] = []
        while queue:
            item = queue.popleft()
            if item[3] == event_type and item[4] == handler_name:
                if preserve_distinct_bounded_keys and item[5] != supersede_key:
                    kept.append(item)
                    continue
                removed.append(item)
                continue
            kept.append(item)
        self._bounded_queues[topic_key] = kept
        for item in removed:
            removed_type = self._bounded_decrement_queued_locked(item)
            self._bounded_superseded_by_topic[topic_key] += 1
            self._bounded_superseded_by_type[removed_type] += 1
            self._record_webio_stream_control_locked(
                removed_type,
                item[2],
                "superseded",
                handler_name=item[4],
            )
        return [item[0] for item in removed]

    def _pending_backlog_snapshot_locked(self) -> dict[str, Any]:
        now = time.monotonic()
        oldest_age_s = 0.0
        for pending_task, (_event_type, _handler_name, started) in self._pending_task_meta.items():
            if pending_task.done():
                continue
            oldest_age_s = max(oldest_age_s, max(0.0, now - float(started or now)))
        top_types = sorted(
            ((event_type, count) for event_type, count in self._pending_by_type.items() if count > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        top_handlers = sorted(
            ((handler_name, count) for handler_name, count in self._pending_by_handler.items() if count > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        active_tasks = []
        for pending_task, (event_type, handler_name, started) in self._pending_task_meta.items():
            if pending_task.done():
                continue
            active_tasks.append(
                {
                    "task": pending_task.get_name(),
                    "event_type": event_type,
                    "handler": handler_name,
                    "age_s": round(max(0.0, now - float(started or now)), 3),
                }
            )
        active_tasks.sort(key=lambda item: (-float(item.get("age_s") or 0.0), str(item.get("handler") or "")))
        active_tasks = active_tasks[:10]
        bounded_queue_total = sum(len(queue) for queue in self._bounded_queues.values())
        bounded_active_workers = sum(int(count or 0) for count in self._bounded_active_workers.values())
        active_bounded_handlers = []
        for task, meta in self._bounded_active_meta.items():
            if task.done():
                continue
            started = float(meta.get("started") or now)
            active_bounded_handlers.append(
                {
                    "task": task.get_name(),
                    "topic": str(meta.get("topic") or ""),
                    "event_type": str(meta.get("event_type") or ""),
                    "handler": str(meta.get("handler") or ""),
                    "source": str(meta.get("source") or ""),
                    "webspace_id": str(meta.get("webspace_id") or ""),
                    "receiver": str(meta.get("receiver") or ""),
                    "node_id": str(meta.get("node_id") or ""),
                    "queue_wait_s": round(max(0.0, float(meta.get("queue_wait_s") or 0.0)), 6),
                    "age_s": round(max(0.0, now - started), 3),
                }
            )
        active_bounded_handlers.sort(
            key=lambda item: (-float(item.get("age_s") or 0.0), str(item.get("handler") or ""))
        )
        active_bounded_handlers = active_bounded_handlers[:10]
        top_queued_types = sorted(
            ((event_type, count) for event_type, count in self._bounded_queued_by_type.items() if count > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        top_queued_handlers = sorted(
            ((handler_name, count) for handler_name, count in self._bounded_queued_by_handler.items() if count > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        top_bounded_topics = sorted(
            ((topic, len(queue)) for topic, queue in self._bounded_queues.items() if len(queue) > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        top_bounded_drops = sorted(
            ((topic, count) for topic, count in self._bounded_dropped_by_topic.items() if count > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        top_bounded_superseded_topics = sorted(
            ((topic, count) for topic, count in self._bounded_superseded_by_topic.items() if count > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        top_bounded_superseded_types = sorted(
            ((event_type, count) for event_type, count in self._bounded_superseded_by_type.items() if count > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        top_incoming_types = sorted(
            ((event_type, count) for event_type, count in self._incoming_by_type.items() if count > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        top_prefiltered_types = sorted(
            ((event_type, count) for event_type, count in self._prefiltered_by_type.items() if count > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        top_prefiltered_handlers = sorted(
            ((handler_name, count) for handler_name, count in self._prefiltered_by_handler.items() if count > 0),
            key=lambda item: (-item[1], item[0]),
        )[:5]
        top_webio_stream_controls = sorted(
            (dict(item) for item in self._webio_stream_control_stats.values()),
            key=lambda item: (
                -int(item.get("superseded_total") or 0),
                -int(item.get("dropped_total") or 0),
                -int(item.get("prefiltered_total") or 0),
                -int(item.get("incoming_total") or 0),
                str(item.get("event_type") or ""),
                str(item.get("receiver") or ""),
            ),
        )[:10]
        top_bounded_handler_timing = sorted(
            (dict(item) for item in self._bounded_handler_timing.values()),
            key=lambda item: (
                -float(item.get("max_wall_s") or 0.0),
                -float(item.get("max_queue_wait_s") or 0.0),
                str(item.get("handler") or ""),
            ),
        )[:10]
        return {
            "pending_tasks": len(self._pending_tasks),
            "pending_peak": int(self._pending_peak),
            "oldest_age_s": float(oldest_age_s),
            "top_types": top_types,
            "top_handlers": top_handlers,
            "top_active_tasks": active_tasks,
            "incoming_total": int(self._incoming_total),
            "top_incoming_types": top_incoming_types,
            "prefiltered_total": int(self._prefiltered_total),
            "top_prefiltered_types": top_prefiltered_types,
            "top_prefiltered_handlers": top_prefiltered_handlers,
            "bounded_topics": list(self._bounded_topics),
            "bounded_concurrency": int(self._bounded_concurrency),
            "bounded_queue_limit": int(self._bounded_queue_limit),
            "bounded_queue_total": int(bounded_queue_total),
            "bounded_queue_peak": int(self._bounded_queue_peak),
            "bounded_active_workers": int(bounded_active_workers),
            "top_active_bounded_handlers": active_bounded_handlers,
            "top_queued_types": top_queued_types,
            "top_queued_handlers": top_queued_handlers,
            "top_bounded_topics": top_bounded_topics,
            "top_bounded_drops": top_bounded_drops,
            "top_bounded_superseded_topics": top_bounded_superseded_topics,
            "top_bounded_superseded_types": top_bounded_superseded_types,
            "top_bounded_handler_timing": top_bounded_handler_timing,
            "top_webio_stream_controls": top_webio_stream_controls,
        }

    def backlog_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._pending_backlog_snapshot_locked()

    def _maybe_log_pending_backlog_locked(self) -> None:
        pending_total = len(self._pending_tasks)
        bounded_queue_total = sum(len(queue) for queue in self._bounded_queues.values())
        if pending_total < _pending_backlog_warn_threshold() and bounded_queue_total < _pending_backlog_warn_threshold():
            return
        now = time.monotonic()
        if now - float(self._last_pending_warn_at or 0.0) < _pending_backlog_warn_interval_s():
            return
        snapshot = self._pending_backlog_snapshot_locked()
        self._last_pending_warn_at = now
        _log.warning(
            "eventbus backlog pending_tasks=%s peak_pending_tasks=%s oldest_age_s=%.3fs "
            "bounded_queue_total=%s bounded_queue_peak=%s bounded_active_workers=%s "
            "top_types=%s top_handlers=%s top_queued_types=%s top_queued_handlers=%s "
            "top_active_bounded_handlers=%s top_bounded_topics=%s top_bounded_drops=%s "
            "top_bounded_superseded_topics=%s",
            int(snapshot["pending_tasks"]),
            int(snapshot["pending_peak"]),
            float(snapshot["oldest_age_s"]),
            int(snapshot["bounded_queue_total"]),
            int(snapshot["bounded_queue_peak"]),
            int(snapshot["bounded_active_workers"]),
            snapshot["top_types"],
            snapshot["top_handlers"],
            snapshot["top_queued_types"],
            snapshot["top_queued_handlers"],
            snapshot["top_active_bounded_handlers"],
            snapshot["top_bounded_topics"],
            snapshot["top_bounded_drops"],
            snapshot["top_bounded_superseded_topics"],
        )

    def _resolve_dispatch_loop(self) -> tuple[asyncio.AbstractEventLoop | None, bool]:
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        with self._lock:
            owner_loop = self._owner_loop
            if owner_loop is not None and owner_loop.is_closed():
                self._owner_loop = None
                owner_loop = None
            if owner_loop is None:
                if current_loop is not None and not current_loop.is_closed():
                    self._owner_loop = current_loop
                    return current_loop, False
                return None, False
            if current_loop is owner_loop:
                return owner_loop, False
            return owner_loop, True

    def _forget_owner_loop_locked(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._owner_loop is loop:
            self._owner_loop = None

    def _call_soon_threadsafe(self, loop: asyncio.AbstractEventLoop, callback: Callable[[], None]) -> bool:
        if loop.is_closed():
            with self._lock:
                self._forget_owner_loop_locked(loop)
            return False

        with self._lock:
            self._threadsafe_scheduled += 1

        def _wrapped() -> None:
            try:
                callback()
            except Exception:  # pragma: no cover - defensive logging
                _log.warning("eventbus cross-thread dispatch failed", exc_info=True)
            finally:
                with self._lock:
                    self._threadsafe_scheduled = max(0, int(self._threadsafe_scheduled) - 1)

        try:
            loop.call_soon_threadsafe(_wrapped)
        except RuntimeError:
            with self._lock:
                self._threadsafe_scheduled = max(0, int(self._threadsafe_scheduled) - 1)
                self._forget_owner_loop_locked(loop)
            return False
        return True

    def _schedule_task_threadsafe(
        self,
        loop: asyncio.AbstractEventLoop,
        coro: Awaitable[Any],
        handler: Handler,
        event: Event,
    ) -> bool:
        def _create_task() -> None:
            task = loop.create_task(_run_coro_with_timing(coro, handler, event))
            self._track_task(task, handler, event)

        return self._call_soon_threadsafe(loop, _create_task)

    def _ensure_bounded_workers_threadsafe(self, loop: asyncio.AbstractEventLoop, topic_key: str) -> bool:
        def _ensure_workers() -> None:
            with self._lock:
                self._ensure_bounded_workers_locked(loop, topic_key)

        return self._call_soon_threadsafe(loop, _ensure_workers)

    def _track_task(self, task: asyncio.Task[Any], handler: Handler, event: Event) -> None:
        event_type = str(getattr(event, "type", "<unknown>") or "<unknown>")
        handler_name = _handler_label(handler)
        started = time.monotonic()
        with self._lock:
            self._pending_tasks.add(task)
            self._pending_task_meta[task] = (event_type, handler_name, started)
            self._pending_by_type[event_type] += 1
            self._pending_by_handler[handler_name] += 1
            if len(self._pending_tasks) > self._pending_peak:
                self._pending_peak = len(self._pending_tasks)
            self._maybe_log_pending_backlog_locked()

        def _cleanup(done: asyncio.Task[Any]) -> None:
            with self._lock:
                self._pending_tasks.discard(done)
                meta = self._pending_task_meta.pop(done, None)
                if meta is None:
                    return
                done_event_type, done_handler_name, _done_started = meta
                if done_event_type in self._pending_by_type:
                    self._pending_by_type[done_event_type] = max(0, int(self._pending_by_type[done_event_type]) - 1)
                    if self._pending_by_type[done_event_type] <= 0:
                        self._pending_by_type.pop(done_event_type, None)
                if done_handler_name in self._pending_by_handler:
                    self._pending_by_handler[done_handler_name] = max(0, int(self._pending_by_handler[done_handler_name]) - 1)
                    if self._pending_by_handler[done_handler_name] <= 0:
                        self._pending_by_handler.pop(done_handler_name, None)

        task.add_done_callback(_cleanup)

    async def _bounded_worker(self, topic_key: str) -> None:
        try:
            while True:
                queued: QueuedHandler | None = None
                active_lane: tuple[str, tuple[Any, ...]] | None = None
                with self._lock:
                    queue = self._bounded_queues.get(topic_key)
                    if queue:
                        # Pick the oldest receiver lane that is not already
                        # running. This removes cross-receiver head-of-line
                        # blocking while preserving order within each lane.
                        for index, candidate in enumerate(queue):
                            candidate_lane = self._bounded_lane_key(topic_key, candidate)
                            if candidate_lane in self._bounded_active_lanes:
                                continue
                            queue.rotate(-index)
                            queued = queue.popleft()
                            queue.rotate(index)
                            active_lane = candidate_lane
                            self._bounded_active_lanes.add(candidate_lane)
                            break
                    if queued is not None:
                        _coro, _handler, _event, event_type, handler_name, _supersede_key, _queued_at, _context = queued
                        if event_type in self._bounded_queued_by_type:
                            self._bounded_queued_by_type[event_type] = max(0, int(self._bounded_queued_by_type[event_type]) - 1)
                            if self._bounded_queued_by_type[event_type] <= 0:
                                self._bounded_queued_by_type.pop(event_type, None)
                        if handler_name in self._bounded_queued_by_handler:
                            self._bounded_queued_by_handler[handler_name] = max(0, int(self._bounded_queued_by_handler[handler_name]) - 1)
                            if self._bounded_queued_by_handler[handler_name] <= 0:
                                self._bounded_queued_by_handler.pop(handler_name, None)
                    if queued is None:
                        break
                coro, handler, event, _event_type, _handler_name, _supersede_key, _queued_at, dispatch_context = queued
                started_at = time.monotonic()
                queue_wait_s = max(0.0, started_at - float(_queued_at or started_at))
                task = asyncio.current_task()
                if task is not None:
                    with self._lock:
                        self._bounded_active_meta[task] = {
                            "topic": topic_key,
                            "event_type": _event_type,
                            "handler": _handler_name,
                            "source": str(getattr(event, "source", "") or ""),
                            "webspace_id": str(self._event_field(event, "webspace_id", "workspace_id") or ""),
                            "receiver": str(
                                self._event_field(event, "receiver", "stream_id", "slot", "projection", "id") or ""
                            ),
                            "node_id": str(self._event_field(event, "target_node_id", "node_id") or ""),
                            "queued_at": float(_queued_at or started_at),
                            "queue_wait_s": queue_wait_s,
                            "started": started_at,
                        }
                try:
                    # A queue worker outlives individual publications. Its
                    # ambient context must never become the next caller's
                    # identity, invocation, skill or Application authority.
                    wall_s = await asyncio.create_task(
                        _run_coro_with_timing(coro, handler, event, queue_wait_s=queue_wait_s),
                        context=dispatch_context,
                    )
                    with self._lock:
                        timing = dict(self._bounded_handler_timing.get(_handler_name) or {})
                        timing.update(
                            {
                                "handler": _handler_name,
                                "event_type": _event_type,
                                "completed_total": int(timing.get("completed_total") or 0) + 1,
                                "last_queue_wait_s": round(queue_wait_s, 6),
                                "max_queue_wait_s": round(
                                    max(float(timing.get("max_queue_wait_s") or 0.0), queue_wait_s), 6
                                ),
                                "last_wall_s": round(wall_s, 6),
                                "max_wall_s": round(max(float(timing.get("max_wall_s") or 0.0), wall_s), 6),
                                "last_completed_at": time.time(),
                            }
                        )
                        self._bounded_handler_timing[_handler_name] = timing
                finally:
                    if active_lane is not None:
                        with self._lock:
                            self._bounded_active_lanes.discard(active_lane)
                    if task is not None:
                        with self._lock:
                            self._bounded_active_meta.pop(task, None)
        finally:
            with self._lock:
                task = asyncio.current_task()
                if task is not None:
                    self._bounded_worker_tasks.discard(task)
                    self._bounded_active_meta.pop(task, None)
                if topic_key in self._bounded_active_workers:
                    self._bounded_active_workers[topic_key] = max(0, int(self._bounded_active_workers[topic_key]) - 1)
                    if self._bounded_active_workers[topic_key] <= 0:
                        self._bounded_active_workers.pop(topic_key, None)
                queue = self._bounded_queues.get(topic_key)
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if queue and loop is not None:
                    self._ensure_bounded_workers_locked(loop, topic_key)

    def _ensure_bounded_workers_locked(self, loop: asyncio.AbstractEventLoop, topic_key: str) -> None:
        queue = self._bounded_queues.get(topic_key)
        if not queue:
            return
        active = int(self._bounded_active_workers.get(topic_key) or 0)
        eligible_lanes = {
            self._bounded_lane_key(topic_key, item)
            for item in queue
            if self._bounded_lane_key(topic_key, item) not in self._bounded_active_lanes
        }
        target = min(
            self._bounded_concurrency_for_topic(topic_key),
            active + len(eligible_lanes),
        )
        while active < target:
            task = loop.create_task(self._bounded_worker(topic_key), name=f"eventbus-bounded:{topic_key}")
            self._bounded_worker_tasks.add(task)
            active += 1
            self._bounded_active_workers[topic_key] = active
            if active > int(self._bounded_peak_workers.get(topic_key) or 0):
                self._bounded_peak_workers[topic_key] = active

    async def wait_for_idle(self, timeout: float = 5.0) -> bool:
        """
        Wait until all async handlers spawned by ``publish()`` finish.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout))
        while True:
            with self._lock:
                pending = [task for task in self._pending_tasks if not task.done()]
                worker_pending = [task for task in self._bounded_worker_tasks if not task.done()]
                bounded_queued = sum(len(queue) for queue in self._bounded_queues.values())
                threadsafe_scheduled = int(self._threadsafe_scheduled)
            if not pending and not worker_pending and bounded_queued <= 0 and threadsafe_scheduled <= 0:
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            wait_on = pending + worker_pending
            if wait_on:
                await asyncio.wait(wait_on, timeout=min(0.1, remaining), return_when=asyncio.FIRST_COMPLETED)
            else:
                await asyncio.sleep(min(0.1, remaining))

    def subscribe(self, type_prefix: str, handler: Handler) -> None:
        with self._lock:
            handlers = self._subs[type_prefix]
            if handler in handlers:
                return
            handlers.append(handler)
        if _trace_subscribe_enabled():
            _log.debug("bus.subscribe prefix=%r handler=%s", type_prefix, _handler_label(handler))

    def latest_event(self, event_type: str) -> Event | None:
        """Return the latest retained exact-topic event without I/O."""

        topic = str(event_type or "").strip()
        if not topic:
            return None
        with self._lock:
            return self._retained_events.get(topic)

    def unsubscribe(self, type_prefix: str, handler: Handler) -> bool:
        with self._lock:
            handlers = self._subs.get(type_prefix)
            if not handlers:
                return False
            kept = [item for item in handlers if item is not handler]
            removed = len(handlers) - len(kept)
            if kept:
                self._subs[type_prefix] = kept
            else:
                self._subs.pop(type_prefix, None)
        if removed and _trace_subscribe_enabled():
            _log.debug("bus.unsubscribe prefix=%r handler=%s removed=%d", type_prefix, _handler_label(handler), removed)
        return removed > 0

    def unsubscribe_matching(
        self,
        predicate: Callable[[str, Handler], bool],
        *,
        type_prefix: str | None = None,
    ) -> int:
        removed = 0
        with self._lock:
            prefixes = [type_prefix] if type_prefix is not None else list(self._subs.keys())
            for prefix in prefixes:
                if prefix is None:
                    continue
                handlers = self._subs.get(prefix)
                if not handlers:
                    continue
                kept: list[Handler] = []
                for handler in handlers:
                    try:
                        matched = bool(predicate(prefix, handler))
                    except Exception:
                        _log.warning(
                            "eventbus unsubscribe predicate crashed prefix=%r handler=%s",
                            prefix,
                            _handler_label(handler),
                            exc_info=True,
                        )
                        matched = False
                    if matched:
                        removed += 1
                    else:
                        kept.append(handler)
                if kept:
                    self._subs[prefix] = kept
                else:
                    self._subs.pop(prefix, None)
        if removed and _trace_subscribe_enabled():
            _log.debug("bus.unsubscribe_matching prefix=%r removed=%d", type_prefix or "*", removed)
        return removed

    def publish(self, event: Event) -> None:
        event = _bind_current_invocation_reference(event)
        event_type = str(getattr(event, "type", "<unknown>") or "<unknown>")
        dispatch_loop, dispatch_threadsafe = self._resolve_dispatch_loop()
        with self._lock:
            self._incoming_total += 1
            self._incoming_by_type[event_type] += 1
            if event_type in self._retained_topics:
                self._retained_events[event_type] = event
            self._record_webio_stream_control_locked(event_type, event, "incoming")
            pairs = [(p, hs[:]) for p, hs in self._subs.items()]

        if _log.isEnabledFor(logging.DEBUG):
            total_handlers = sum(
                len(hs) for p, hs in pairs if p == "" or p == "*" or event_type.startswith(p)
            )
            _log.debug(
                "bus.publish type=%s source=%s handlers=%d",
                getattr(event, "type", "<unknown>"),
                getattr(event, "source", "<unknown>"),
                total_handlers,
            )

        for prefix, handlers in pairs:
            if prefix != "*" and prefix != "" and not event_type.startswith(prefix):
                continue
            for h in handlers:
                event_filter = getattr(h, "_adaos_event_filter", None)
                if callable(event_filter):
                    handler_label = _handler_label(h)
                    try:
                        filter_result = event_filter(event)
                        if inspect.isawaitable(filter_result):
                            if inspect.iscoroutine(filter_result):
                                filter_result.close()
                            raise TypeError("event prefilter must be synchronous")
                    except Exception:
                        _log.warning(
                            "event prefilter failed open handler=%s type=%s",
                            handler_label,
                            event_type,
                            exc_info=True,
                        )
                    else:
                        if not bool(filter_result):
                            with self._lock:
                                self._prefiltered_total += 1
                                self._prefiltered_by_type[event_type] += 1
                                self._prefiltered_by_handler[handler_label] += 1
                                self._record_webio_stream_control_locked(
                                    event_type,
                                    event,
                                    "prefiltered",
                                    handler_name=handler_label,
                                )
                            continue
                started = time.perf_counter()
                try:
                    res = h(event)
                except Exception as exc:  # pragma: no cover - defensive logging
                    handler_label = _handler_label(h)
                    _log.warning(
                        "event handler crashed handler=%s type=%s",
                        handler_label,
                        getattr(event, "type", "<unknown>"),
                        exc_info=True,
                    )
                    _record_handler_crash_incident(
                        handler_label=handler_label,
                        event_type=str(getattr(event, "type", "<unknown>")),
                        exc=exc,
                    )
                    continue

                if asyncio.iscoroutine(res):
                    loop = dispatch_loop
                    if loop is None:
                        asyncio.run(res)
                    else:
                        topic_key = self._bounded_topic_key(event_type)
                        if topic_key:
                            handler_name = _handler_label(h)
                            dropped_total = 0
                            superseded_coros: list[Awaitable[Any]] = []
                            supersede_key = self._bounded_supersede_key(event_type, event)
                            with self._lock:
                                queue = self._bounded_queues[topic_key]
                                if not self._bounded_supersede_by_handler_enabled(event_type):
                                    superseded_coro = self._bounded_remove_superseded_locked(topic_key, supersede_key)
                                    if superseded_coro is not None:
                                        superseded_coros.append(superseded_coro)
                                superseded_coros.extend(
                                    self._bounded_remove_handler_superseded_locked(
                                        topic_key,
                                        event_type,
                                        handler_name,
                                        supersede_key,
                                    )
                                )
                                queue = self._bounded_queues[topic_key]
                                if len(queue) >= self._bounded_queue_limit:
                                    self._bounded_dropped_by_topic[topic_key] += 1
                                    self._bounded_dropped_by_type[event_type] += 1
                                    self._record_webio_stream_control_locked(
                                        event_type,
                                        event,
                                        "dropped",
                                        handler_name=handler_name,
                                    )
                                    dropped_total = int(self._bounded_dropped_by_topic[topic_key] or 0)
                                else:
                                    queue.append(
                                        (res, h, event, event_type, handler_name, supersede_key, time.monotonic(), copy_context())
                                    )
                                    self._bounded_queued_by_type[event_type] += 1
                                    self._bounded_queued_by_handler[handler_name] += 1
                                    self._record_webio_stream_control_locked(
                                        event_type,
                                        event,
                                        "queued",
                                        handler_name=handler_name,
                                    )
                                    bounded_total = sum(len(items) for items in self._bounded_queues.values())
                                    if bounded_total > self._bounded_queue_peak:
                                        self._bounded_queue_peak = bounded_total
                                    if dispatch_threadsafe:
                                        self._ensure_bounded_workers_threadsafe(loop, topic_key)
                                    else:
                                        self._ensure_bounded_workers_locked(loop, topic_key)
                                    self._maybe_log_pending_backlog_locked()
                            for superseded_coro in superseded_coros:
                                try:
                                    superseded_coro.close()
                                except Exception:
                                    pass
                            if dropped_total > 0:
                                try:
                                    res.close()
                                except Exception:
                                    pass
                                if dropped_total == 1 or dropped_total % 25 == 0:
                                    _log.warning(
                                        "eventbus bounded queue dropped topic=%s type=%s handler=%s dropped_total=%s queue_limit=%s",
                                        topic_key,
                                        event_type,
                                        handler_name,
                                        dropped_total,
                                        int(self._bounded_queue_limit),
                                    )
                                continue
                        else:
                            if dispatch_threadsafe:
                                if self._schedule_task_threadsafe(loop, res, h, event):
                                    continue
                                asyncio.run(res)
                            else:
                                task = loop.create_task(_run_coro_with_timing(res, h, event))
                                self._track_task(task, h, event)
                else:
                    duration = time.perf_counter() - started
                    threshold = _slow_handler_threshold_s("sync", 0.1)
                    if duration >= threshold:
                        handler_label = _handler_label(h)
                        _log.warning(
                            "slow sync event handler handler=%s type=%s duration=%.3fs",
                            handler_label,
                            getattr(event, "type", "<unknown>"),
                            duration,
                        )
                        _record_slow_handler_incident(
                            handler_label=handler_label,
                            event_type=str(getattr(event, "type", "<unknown>")),
                            duration_s=duration,
                            kind="sync",
                            threshold_s=threshold,
                        )


def emit(
    bus: EventBus,
    type_: str,
    payload: dict,
    source: str,
    *,
    source_authority: str | None = None,
    actor: Any | None = None,
    scope: Any | None = None,
    trace_id: str | None = None,
    cause_event_id: str | None = None,
    schema: str | None = None,
    version: str | int | None = None,
    priority: str | int | None = None,
    event_id: str | None = None,
    generate_event_id: bool = False,
    ts: float | None = None,
) -> None:
    data = enrich_event_payload(
        payload,
        event_id=event_id,
        generate_event_id=generate_event_id,
        source_authority=source_authority,
        actor=actor,
        scope=scope,
        trace_id=trace_id,
        cause_event_id=cause_event_id,
        schema=schema,
        version=version,
        priority=priority,
    )
    bus.publish(Event(type=type_, payload=data, source=source, ts=float(ts if ts is not None else time.time())))

