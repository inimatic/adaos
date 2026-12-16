"""
Hub-side WebRTC peer connection management.

Each browser device that negotiates WebRTC gets a ``HubPeer`` instance holding
an ``RTCPeerConnection`` with two DataChannels:

* **events** – JSON commands (same protocol as the ``/ws`` endpoint)
* **yjs** – binary Yjs CRDT sync (same protocol as ``/yws``)

Signaling (SDP offer/answer + ICE candidates) flows through the existing
Events WebSocket which is already tunnelled via NATS.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
import os
import threading
import time
from typing import Any, Awaitable, Callable
from pathlib import Path

try:
    from aiortc import RTCPeerConnection, RTCSessionDescription, RTCConfiguration, RTCIceServer
    from aiortc.contrib.media import MediaRelay
    from aiortc.sdp import candidate_from_sdp
except ImportError as exc:  # pragma: no cover
    raise RuntimeError(
        "aiortc is required for WebRTC support. "
        "Install via `pip install aiortc` or add it to pyproject.toml."
    ) from exc

from adaos.services.webrtc.yjs_adapter import DataChannelYjsAdapter
from adaos.services.runtime_executor import (
    BrowserControlBusy, run_runtime_browser_control, run_runtime_attachment_control, run_runtime_interactive,
)
from adaos.services.media_library import (
    ROOT_MEDIA_RELAY_MAX_UPLOAD_BYTES,
    guess_media_type,
    media_file_path,
)
from adaos.services.media_delivery_activity import (
    begin_media_delivery,
    end_media_delivery,
    touch_media_delivery,
)
from adaos.services.agent_context import get_ctx
from adaos.services.eventbus import emit as bus_emit
from adaos.services.webio_snapshot_demand import request_snapshot_event
from adaos.domain.node_identity import node_identities_match

_log = logging.getLogger("adaos.webrtc.peer")
_media_relay = MediaRelay()
_REUSABLE_CONNECTION_STATES = {"new", "connecting", "connected"}
_TERMINAL_CONNECTION_STATES = {"failed", "closed", "disconnected"}
_LIVE_CHANNEL_STATES = {"connecting", "open"}
_REPLACE_CLOSE_TIMEOUT_SECONDS = 1.5
_PENDING_REMOTE_ICE_TTL_SECONDS = 10.0
_PENDING_REMOTE_ICE_MAX_PER_GENERATION = 32


def _env_float(name: str, default: float, *, min_value: float, max_value: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(min_value, min(max_value, value))


# Browser waits CONNECT_TIMEOUT_MS plus CONNECTED_DATA_CHANNEL_GRACE_MS before
# giving up on SCTP/datachannels. Keep server-side snapshot pruning above that
# window so reliability polling cannot kill an otherwise connected peer first.
_STUCK_PEER_GRACE_SECONDS = _env_float(
    "ADAOS_WEBRTC_STUCK_PEER_GRACE_SECONDS",
    30.0,
    min_value=5.0,
    max_value=120.0,
)

STUN_CONFIG = RTCConfiguration(
    iceServers=[
        RTCIceServer(urls=["stun:stun.l.google.com:19302"]),
        RTCIceServer(urls=["stun:stun1.l.google.com:19302"]),
    ]
)

# Active peers keyed by the page-scoped RTC peer identity.  ``device_id`` is
# intentionally stable across browser tabs and therefore cannot identify one
# RTCPeerConnection without making tabs replace each other.
_peers: dict[str, HubPeer] = {}
_pending_remote_ice: dict[tuple[str, str], list[tuple[float, dict[str, Any]]]] = {}
_EVENT_CHANNEL_SUBSCRIPTIONS_LOCK = threading.RLock()
_EVENT_CHANNEL_SUBSCRIBERS: dict[int, dict[str, Any]] = {}
_EVENT_CHANNEL_FORWARDER_INSTALLED = False
_WEBIO_CONTROL_DEDUPE_LOCK = threading.RLock()
_WEBIO_CONTROL_DEDUPE_TTL_S = max(0.0, float(os.getenv("ADAOS_WEBIO_CONTROL_DEDUPE_TTL_S", "1.5") or "1.5"))
_WEBIO_CONTROL_DEDUPE_MAX = max(32, int(os.getenv("ADAOS_WEBIO_CONTROL_DEDUPE_MAX", "512") or "512"))
_WEBIO_CONTROL_DEDUPE_LOG_INTERVAL_S = max(
    0.0,
    float(os.getenv("ADAOS_WEBIO_CONTROL_DEDUPE_LOG_INTERVAL_S", "30") or "30"),
)
_WEBIO_CONTROL_DEDUPE_RECENT: dict[str, float] = {}
_WEBIO_CONTROL_DEDUPE_LOG_RECENT: dict[str, tuple[float, int]] = {}
_WEBIO_CONTROL_EVENT_TYPES = {
    "webio.stream.snapshot.requested",
    "webio.stream.subscription.changed",
    "webio.yjs.snapshot.requested",
    "webio.yjs.subscription.changed",
}


def _ws_event_topic_matches(subscription: str, event_type: str) -> bool:
    topic = str(subscription or "").strip()
    event = str(event_type or "").strip()
    if not topic or not event:
        return False
    if topic in {"*", ""}:
        return True
    if topic.endswith("*"):
        return event.startswith(topic[:-1])
    return event == topic


def _build_event_channel_message(
    event_type: str,
    payload: Any,
    *,
    source: str = "webrtc.events",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "ch": "events",
        "t": "evt",
        "kind": str(event_type or "").strip(),
        "payload": payload if isinstance(payload, dict) else {"value": payload},
        "source": str(source or "webrtc.events").strip() or "webrtc.events",
        "ts": float(ts or time.time()),
    }


def _stable_json_for_dedupe(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except Exception:
        return str(value)


def _webio_control_dedupe_key(event_type: str, payload: dict[str, Any]) -> str:
    meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
    params = payload.get("params")
    if params is None and isinstance(meta, dict):
        params = meta.get("params")
    node_id = (
        str(payload.get("target_node_id") or "").strip()
        or str(payload.get("node_id") or "").strip()
        or str(meta.get("target_node_id") or "").strip()
        or str(meta.get("node_id") or "").strip()
    )
    return _stable_json_for_dedupe(
        {
            "type": str(event_type or "").strip(),
            "webspace_id": str(payload.get("webspace_id") or meta.get("webspace_id") or "").strip(),
            "receiver": str(payload.get("receiver") or "").strip(),
            "topic": str(payload.get("topic") or "").strip(),
            "node_id": node_id,
            "params": params if isinstance(params, (dict, list, str, int, float, bool)) or params is None else str(params),
            "action": str(payload.get("action") or "").strip(),
        }
    )


def _should_drop_duplicate_webio_control_event(event_type: str, payload: Any) -> bool:
    if event_type not in _WEBIO_CONTROL_EVENT_TYPES:
        return False
    if not isinstance(payload, dict) or _WEBIO_CONTROL_DEDUPE_TTL_S <= 0:
        return False
    now = time.monotonic()
    key = _webio_control_dedupe_key(event_type, payload)
    with _WEBIO_CONTROL_DEDUPE_LOCK:
        last_at = float(_WEBIO_CONTROL_DEDUPE_RECENT.get(key) or 0.0)
        if last_at > 0 and now - last_at < _WEBIO_CONTROL_DEDUPE_TTL_S:
            _log_deduped_webio_control_event(event_type, key, now)
            return True
        _WEBIO_CONTROL_DEDUPE_RECENT[key] = now
        if len(_WEBIO_CONTROL_DEDUPE_RECENT) > _WEBIO_CONTROL_DEDUPE_MAX:
            cutoff = now - max(_WEBIO_CONTROL_DEDUPE_TTL_S, 1.0)
            stale = [item_key for item_key, ts in _WEBIO_CONTROL_DEDUPE_RECENT.items() if ts < cutoff]
            for item_key in stale:
                _WEBIO_CONTROL_DEDUPE_RECENT.pop(item_key, None)
            while len(_WEBIO_CONTROL_DEDUPE_RECENT) > _WEBIO_CONTROL_DEDUPE_MAX:
                try:
                    _WEBIO_CONTROL_DEDUPE_RECENT.pop(next(iter(_WEBIO_CONTROL_DEDUPE_RECENT)))
                except StopIteration:
                    break
    return False


def _log_deduped_webio_control_event(event_type: str, key: str, now: float) -> None:
    if _WEBIO_CONTROL_DEDUPE_LOG_INTERVAL_S <= 0:
        return
    last_log_at, suppressed = _WEBIO_CONTROL_DEDUPE_LOG_RECENT.get(key, (0.0, 0))
    if last_log_at <= 0 or now - last_log_at >= _WEBIO_CONTROL_DEDUPE_LOG_INTERVAL_S:
        if suppressed > 0:
            _log.debug(
                "deduped webio control event type=%s key=%s suppressed=%s",
                event_type,
                key,
                suppressed,
            )
        else:
            _log.debug("deduped webio control event type=%s key=%s", event_type, key)
        _WEBIO_CONTROL_DEDUPE_LOG_RECENT[key] = (now, 0)
        return
    _WEBIO_CONTROL_DEDUPE_LOG_RECENT[key] = (last_log_at, suppressed + 1)


def _ensure_event_channel_forwarder() -> None:
    global _EVENT_CHANNEL_FORWARDER_INSTALLED
    with _EVENT_CHANNEL_SUBSCRIPTIONS_LOCK:
        if _EVENT_CHANNEL_FORWARDER_INSTALLED:
            return
        get_ctx().bus.subscribe("*", _forward_event_channel_bus_event)
        _EVENT_CHANNEL_FORWARDER_INSTALLED = True


def _publish_webio_snapshot_request(event_type: str, payload: dict[str, Any], source: str) -> None:
    ctx = get_ctx()
    verified_payload = dict(payload or {})
    try:
        from adaos.services.builder.preview_event_authority import (
            verified_builder_preview_control_payload,
        )

        verified_payload = verified_builder_preview_control_payload(event_type, payload)
    except Exception:
        _log.debug("failed to attest WebRTC preview control event", exc_info=True)

    bus_emit(
        ctx.bus,
        event_type,
        verified_payload,
        str(source or "webrtc.peer"),
    )


def _normalize_event_channel_topics(raw_topics: Any) -> set[str]:
    if not isinstance(raw_topics, list):
        return set()
    topics: set[str] = set()
    for raw in raw_topics:
        topic = str(raw or "").strip()
        if not topic:
            continue
        alias = _webio_stream_node_alias(topic)
        topics.add(str(alias.get("source") or "") if alias else topic)
    return topics


def _webio_stream_node_alias(topic: str) -> dict[str, str] | None:
    token = str(topic or "").strip()
    prefix = "webio.stream."
    if not token.startswith(prefix):
        return None
    suffix = token[len(prefix):]
    parts = [str(part or "").strip() for part in suffix.split(".") if str(part or "").strip()]
    if len(parts) < 3:
        return None
    if parts[0] == "nodes":
        webspace_id = _coerce_peer_webspace_id(None)
        node_id = parts[1]
        receiver = ".".join(parts[2:]).strip()
    else:
        webspace_id = _coerce_peer_webspace_id(parts[0])
        receiver_parts = parts[1:]
        if len(receiver_parts) < 3 or receiver_parts[0] != "nodes":
            return None
        node_id = receiver_parts[1]
        receiver = ".".join(receiver_parts[2:]).strip()
    if not webspace_id or not node_id or not receiver.startswith("slideshow_skill."):
        return None
    source = f"webio.stream.{webspace_id}.{receiver}"
    if source == token:
        return None
    return {
        "source": source,
        "target": token,
        "node_id": node_id,
    }


def _webio_stream_node_aliases(raw_topics: Any) -> list[dict[str, str]]:
    if not isinstance(raw_topics, list):
        return []
    aliases: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for raw in raw_topics:
        alias = _webio_stream_node_alias(str(raw or "").strip())
        if not alias:
            continue
        key = (
            str(alias.get("source") or ""),
            str(alias.get("target") or ""),
            str(alias.get("node_id") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        aliases.append(alias)
    return aliases


def _alias_webio_stream_payload(payload: Any, node_id: str) -> Any:
    if not isinstance(payload, dict):
        return payload
    target_node_id = str(node_id or "").strip()
    if not target_node_id:
        return payload
    aliased = dict(payload)
    source_node_id = str(
        payload.get("node_id")
        or payload.get("source_node_id")
        or (payload.get("_meta", {}).get("node_id") if isinstance(payload.get("_meta"), dict) else "")
        or ""
    ).strip()
    aliased["node_id"] = target_node_id
    aliased["source_node_id"] = target_node_id
    aliased["target_node_id"] = target_node_id
    meta = dict(payload.get("_meta") or {}) if isinstance(payload.get("_meta"), dict) else {}
    if source_node_id and not node_identities_match(source_node_id, target_node_id):
        meta.setdefault("stream_alias_source_node_id", source_node_id)
    meta["node_id"] = target_node_id
    meta["source_node_id"] = target_node_id
    meta["target_node_id"] = target_node_id
    aliased["_meta"] = meta
    return aliased


def _register_event_channel_subscriptions(
    peer: "HubPeer",
    loop: asyncio.AbstractEventLoop,
    raw_topics: Any,
    *,
    topics_admitted: bool = False,
) -> set[str]:
    from adaos.services.desktop_access import filter_desktop_topics
    if not topics_admitted:
        raw_topics = filter_desktop_topics(getattr(peer, "_desktop_principal", None), raw_topics)
    topics = _normalize_event_channel_topics(raw_topics)
    aliases = _webio_stream_node_aliases(raw_topics)
    if not topics:
        return set()
    _ensure_event_channel_forwarder()
    with _EVENT_CHANNEL_SUBSCRIPTIONS_LOCK:
        entry = _EVENT_CHANNEL_SUBSCRIBERS.setdefault(
            id(peer),
            {
                "peer": peer,
                "loop": loop,
                "topics": set(),
                "stream_aliases": {},
            },
        )
        entry["loop"] = loop
        tracked = entry.setdefault("topics", set())
        added = set(topics) - set(tracked)
        tracked.update(topics)
        alias_added: set[str] = set()
        stream_aliases = entry.setdefault("stream_aliases", {})
        if isinstance(stream_aliases, dict):
            for alias in aliases:
                source_topic = str(alias.get("source") or "").strip()
                target_topic = str(alias.get("target") or "").strip()
                target_node_id = str(alias.get("node_id") or "").strip()
                if not source_topic or not target_topic or not target_node_id:
                    continue
                rows = stream_aliases.setdefault(source_topic, [])
                if not any(
                    isinstance(item, dict)
                    and str(item.get("target") or "") == target_topic
                    and str(item.get("node_id") or "") == target_node_id
                    for item in rows
                ):
                    rows.append({"target": target_topic, "node_id": target_node_id})
                    alias_added.add(source_topic)
    if added:
        _publish_webio_stream_subscription_change(
            added,
            action="subscribed",
            transport="webrtc_data:events",
            connection_id=str(id(peer)),
        )
        _publish_webio_yjs_projection_subscription_change(
            added,
            action="subscribed",
            transport="webrtc_data:events",
            connection_id=str(id(peer)),
        )
    return added | alias_added


def _unregister_event_channel_subscriptions(peer: "HubPeer") -> None:
    with _EVENT_CHANNEL_SUBSCRIPTIONS_LOCK:
        entry = _EVENT_CHANNEL_SUBSCRIBERS.pop(id(peer), None)
    topics = set(entry.get("topics") or []) if isinstance(entry, dict) else set()
    if topics:
        _publish_webio_stream_subscription_change(
            topics,
            action="unsubscribed",
            transport="webrtc_data:events",
            connection_id=str(id(peer)),
        )
        _publish_webio_yjs_projection_subscription_change(
            topics,
            action="unsubscribed",
            transport="webrtc_data:events",
            connection_id=str(id(peer)),
        )


def _unregister_event_channel_subscription_topics(peer: "HubPeer", raw_topics: Any) -> set[str]:
    topics = _normalize_event_channel_topics(raw_topics)
    aliases = _webio_stream_node_aliases(raw_topics)
    if not topics:
        return set()
    with _EVENT_CHANNEL_SUBSCRIPTIONS_LOCK:
        entry = _EVENT_CHANNEL_SUBSCRIBERS.get(id(peer))
        if not isinstance(entry, dict):
            return set()
        stream_aliases = entry.setdefault("stream_aliases", {})
        if isinstance(stream_aliases, dict):
            for alias in aliases:
                source_topic = str(alias.get("source") or "").strip()
                target_topic = str(alias.get("target") or "").strip()
                target_node_id = str(alias.get("node_id") or "").strip()
                rows = stream_aliases.get(source_topic)
                if not isinstance(rows, list):
                    continue
                kept = [
                    item
                    for item in rows
                    if not (
                        isinstance(item, dict)
                        and str(item.get("target") or "") == target_topic
                        and str(item.get("node_id") or "") == target_node_id
                    )
                ]
                if kept:
                    stream_aliases[source_topic] = kept
                else:
                    stream_aliases.pop(source_topic, None)
        tracked = entry.setdefault("topics", set())
        removed = set(topics) & set(tracked)
        tracked.difference_update(removed)
        if not tracked:
            _EVENT_CHANNEL_SUBSCRIBERS.pop(id(peer), None)
    if removed:
        _publish_webio_stream_subscription_change(
            removed,
            action="unsubscribed",
            transport="webrtc_data:events",
            connection_id=str(id(peer)),
        )
        _publish_webio_yjs_projection_subscription_change(
            removed,
            action="unsubscribed",
            transport="webrtc_data:events",
            connection_id=str(id(peer)),
        )
    return removed


def _iter_initial_event_channel_messages(topics: set[str]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if any(_ws_event_topic_matches(topic, "node.status") for topic in topics):
        try:
            from adaos.services.bootstrap import load_config as _load_config
            from adaos.services.system_model.service import (
                current_node_status_push_payload as _current_node_status_push_payload,
            )

            conf = _load_config()
            if str(getattr(conf, "role", "") or "").strip().lower() == "hub":
                messages.append(
                    _build_event_channel_message(
                        "node.status",
                        _current_node_status_push_payload(),
                        source="node.status",
                    )
                )
        except Exception:
            _log.debug("failed to snapshot node.status for WebRTC event subscriber", exc_info=True)
    if any(_ws_event_topic_matches(topic, "core.update.status") for topic in topics):
        try:
            from adaos.services.core_update import read_status as _read_core_update_status

            messages.append(
                _build_event_channel_message(
                    "core.update.status",
                    _read_core_update_status() or {},
                    source="core.update.status",
                )
            )
        except Exception:
            _log.debug("failed to snapshot core.update.status for WebRTC event subscriber", exc_info=True)
    if any(_ws_event_topic_matches(topic, "supervisor.update.status.raw") for topic in topics):
        try:
            from adaos.services.core_update import read_public_update_status as _read_public_update_status

            messages.append(
                _build_event_channel_message(
                    "supervisor.update.status.raw",
                    _read_public_update_status(),
                    source="supervisor.update.status.raw",
                )
            )
        except Exception:
            _log.debug("failed to snapshot supervisor.update.status.raw for WebRTC event subscriber", exc_info=True)
    return messages


def _request_webio_stream_snapshots(topics: set[str], *, transport: str) -> None:
    for topic in topics:
        token = str(topic or "").strip()
        prefix = "webio.stream."
        if not token.startswith(prefix):
            continue
        suffix = token[len(prefix):]
        parts = [str(part or "").strip() for part in suffix.split(".") if str(part or "").strip()]
        if len(parts) < 2:
            continue
        node_id = None
        if parts[0] == "nodes":
            if len(parts) < 3:
                continue
            webspace_id = "default"
            node_id = parts[1]
            receiver_parts = parts[2:]
        else:
            webspace_id = parts[0]
            receiver_parts = parts[1:]
        if len(receiver_parts) >= 3 and receiver_parts[0] == "nodes":
            node_id = receiver_parts[1]
            receiver_parts = receiver_parts[2:]
        receiver = ".".join(receiver_parts).strip()
        if not webspace_id or not receiver:
            continue
        try:
            payload = {
                "topic": token,
                "webspace_id": webspace_id,
                "receiver": receiver,
                "transport": str(transport or "webrtc_data:events"),
            }
            if node_id:
                payload["node_id"] = node_id
            request_snapshot_event(
                "webio.stream.snapshot.requested",
                payload,
                "webrtc.peer",
                _publish_webio_snapshot_request,
            )
        except Exception:
            _log.debug("failed to request webio stream snapshot topic=%s", token, exc_info=True)


def _publish_webio_stream_subscription_change(
    topics: set[str],
    *,
    action: str,
    transport: str,
    connection_id: str | None = None,
) -> None:
    for topic in topics:
        token = str(topic or "").strip()
        prefix = "webio.stream."
        if not token.startswith(prefix):
            continue
        suffix = token[len(prefix):]
        parts = [str(part or "").strip() for part in suffix.split(".") if str(part or "").strip()]
        if len(parts) < 2:
            continue
        node_id = None
        if parts[0] == "nodes":
            if len(parts) < 3:
                continue
            webspace_id = "default"
            node_id = parts[1]
            receiver_parts = parts[2:]
        else:
            webspace_id = parts[0]
            receiver_parts = parts[1:]
        if len(receiver_parts) >= 3 and receiver_parts[0] == "nodes":
            node_id = receiver_parts[1]
            receiver_parts = receiver_parts[2:]
        receiver = ".".join(receiver_parts).strip()
        if not webspace_id or not receiver:
            continue
        try:
            ctx = get_ctx()
            payload = {
                "topic": token,
                "webspace_id": webspace_id,
                "receiver": receiver,
                "transport": str(transport or "webrtc_data:events"),
                "action": str(action or "").strip() or "subscribed",
            }
            if connection_id:
                payload["connection_id"] = str(connection_id)
                payload["subscription_id"] = f"{transport}:{connection_id}:{token}"
            if node_id:
                payload["node_id"] = node_id
            try:
                from adaos.services.builder.preview_event_authority import (
                    verified_builder_preview_control_payload,
                )

                payload = verified_builder_preview_control_payload(
                    "webio.stream.subscription.changed", payload
                )
            except Exception:
                _log.debug("failed to attest WebRTC stream subscription", exc_info=True)
            if _should_drop_duplicate_webio_control_event("webio.stream.subscription.changed", payload):
                continue
            bus_emit(
                ctx.bus,
                "webio.stream.subscription.changed",
                payload,
                "webrtc.peer",
            )
        except Exception:
            _log.debug("failed to publish webio stream subscription change topic=%s", token, exc_info=True)


def _coerce_peer_webspace_id(value: Any) -> str:
    raw = str(value or "").strip()
    if raw and raw != "default":
        return raw
    try:
        from adaos.services.yjs.webspace import default_webspace_id

        resolved = str(default_webspace_id() or "").strip() or "default"
    except Exception:
        resolved = "default"
    return "desktop" if resolved == "default" else resolved


def _parse_webio_yjs_projection_topic(topic: str) -> dict[str, Any] | None:
    token = str(topic or "").strip()
    prefix = "webio.yjs."
    if not token.startswith(prefix):
        return None
    suffix = token[len(prefix):]
    parts = [str(part or "").strip() for part in suffix.split(".") if str(part or "").strip()]
    if len(parts) < 2:
        return None
    node_id = None
    if parts[0] == "nodes":
        if len(parts) < 3:
            return None
        webspace_id = _coerce_peer_webspace_id(None)
        node_id = parts[1]
        slot_parts = parts[2:]
    else:
        webspace_id = _coerce_peer_webspace_id(parts[0])
        slot_parts = parts[1:]
    if len(slot_parts) >= 3 and slot_parts[0] == "nodes":
        node_id = slot_parts[1]
        slot_parts = slot_parts[2:]
    slot = ".".join(slot_parts).strip()
    if not webspace_id or not slot:
        return None
    payload: dict[str, Any] = {
        "topic": token,
        "webspace_id": webspace_id,
        "slot": slot,
        "projection": slot,
    }
    if node_id:
        payload["node_id"] = node_id
        payload["target_node_id"] = node_id
        payload["_meta"] = {"webspace_id": webspace_id, "target_node_id": node_id}
    return payload


def _request_webio_yjs_projection_snapshots(
    topics: set[str],
    *,
    transport: str,
    connection_id: str | None = None,
) -> None:
    for topic in topics:
        parsed = _parse_webio_yjs_projection_topic(topic)
        if not parsed:
            continue
        try:
            payload = dict(parsed)
            payload["transport"] = str(transport or "webrtc_data:events")
            if connection_id:
                payload["connection_id"] = str(connection_id)
                payload["subscription_id"] = f"{transport}:{connection_id}:{payload['topic']}"
            request_snapshot_event(
                "webio.yjs.snapshot.requested",
                payload,
                "webrtc.peer",
                _publish_webio_snapshot_request,
            )
        except Exception:
            _log.debug("failed to request webio yjs projection snapshot topic=%s", topic, exc_info=True)


def _publish_webio_yjs_projection_subscription_change(
    topics: set[str],
    *,
    action: str,
    transport: str,
    connection_id: str | None = None,
) -> None:
    for topic in topics:
        parsed = _parse_webio_yjs_projection_topic(topic)
        if not parsed:
            continue
        try:
            ctx = get_ctx()
            payload = dict(parsed)
            payload["transport"] = str(transport or "webrtc_data:events")
            payload["action"] = str(action or "").strip() or "subscribed"
            if connection_id:
                payload["connection_id"] = str(connection_id)
                payload["subscription_id"] = f"{transport}:{connection_id}:{payload['topic']}"
            try:
                from adaos.sdk.data.projections import record_projection_subscription_change

                record_projection_subscription_change(payload)
            except Exception:
                _log.debug("failed to record webio yjs projection demand topic=%s", topic, exc_info=True)
            try:
                from adaos.services.builder.preview_event_authority import (
                    verified_builder_preview_control_payload,
                )

                payload = verified_builder_preview_control_payload(
                    "webio.yjs.subscription.changed", payload
                )
            except Exception:
                _log.debug("failed to attest WebRTC yjs subscription", exc_info=True)
            if _should_drop_duplicate_webio_control_event("webio.yjs.subscription.changed", payload):
                continue
            bus_emit(
                ctx.bus,
                "webio.yjs.subscription.changed",
                payload,
                "webrtc.peer",
            )
        except Exception:
            _log.debug("failed to publish webio yjs projection subscription change topic=%s", topic, exc_info=True)


def _forward_event_channel_bus_event(ev: Any) -> None:
    event_type = str(getattr(ev, "type", "") or "").strip()
    if not event_type:
        return
    with _EVENT_CHANNEL_SUBSCRIPTIONS_LOCK:
        subscribers = [
            dict(entry)
            for entry in _EVENT_CHANNEL_SUBSCRIBERS.values()
            if any(_ws_event_topic_matches(topic, event_type) for topic in entry.get("topics", set()))
        ]
    if not subscribers:
        return
    message = _build_event_channel_message(
        event_type,
        getattr(ev, "payload", {}) or {},
        source=str(getattr(ev, "source", "") or "webrtc.events"),
        ts=float(getattr(ev, "ts", 0.0) or time.time()),
    )
    for entry in subscribers:
        peer = entry.get("peer")
        loop = entry.get("loop")
        if peer is None or not isinstance(loop, asyncio.AbstractEventLoop):
            continue
        messages = [message]
        stream_aliases = entry.get("stream_aliases")
        if isinstance(stream_aliases, dict):
            for alias in stream_aliases.get(event_type, []) or []:
                if not isinstance(alias, dict):
                    continue
                target_topic = str(alias.get("target") or "").strip()
                target_node_id = str(alias.get("node_id") or "").strip()
                if not target_topic or not target_node_id:
                    continue
                messages.append(
                    _build_event_channel_message(
                        target_topic,
                        _alias_webio_stream_payload(getattr(ev, "payload", {}) or {}, target_node_id),
                        source=str(getattr(ev, "source", "") or "webrtc.events"),
                        ts=float(getattr(ev, "ts", 0.0) or time.time()),
                    )
                )
        try:
            for item in messages:
                asyncio.run_coroutine_threadsafe(
                    peer._send_event_channel_message(item),
                    loop,
                )
        except Exception:
            _unregister_event_channel_subscriptions(peer)


class HubPeer:
    """Manages a single WebRTC peer connection from a browser device."""

    def __init__(
        self,
        device_id: str,
        webspace_id: str,
        send_ice_cb: Callable[[dict[str, Any]], Awaitable[None]],
        generation_id: str | None = None,
        peer_id: str | None = None,
        *,
        ice_configuration: list[dict[str, Any]] | None = None,
    ) -> None:
        self.device_id = device_id
        self.peer_id = str(peer_id or device_id or "unknown").strip() or "unknown"
        self.webspace_id = webspace_id
        self._send_ice = send_ice_cb
        self.generation_id = str(generation_id or "").strip() or None

        configuration = STUN_CONFIG if ice_configuration is None else RTCConfiguration(
            iceServers=[RTCIceServer(**server) for server in ice_configuration]
        )
        self.pc = RTCPeerConnection(configuration=configuration)
        self._yjs_adapter: DataChannelYjsAdapter | None = None
        self._yjs_task: asyncio.Task[None] | None = None
        self._local_desc_task: asyncio.Task[None] | None = None
        self._events_channel: Any | None = None
        self._yjs_channel: Any | None = None
        self._desktop_channels: dict[str, tuple[Any, DataChannelYjsAdapter, asyncio.Task]] = {}
        self._command_tasks: set[asyncio.Task] = set()
        self._media_channel: Any | None = None
        self._media_access_task: asyncio.Task | None = None
        self._incoming_tracks: dict[str, dict[str, Any]] = {}
        self._loopback_tracks: dict[str, dict[str, Any]] = {}
        self._media_upload: dict[str, Any] | None = None
        self._offer_lock = asyncio.Lock()
        self._scheduled_close_task: asyncio.Task[None] | None = None
        self._closed = False
        self._ice_route_confirmed = False
        self._created_at = time.time()
        self._last_activity_at = self._created_at
        self._last_state_change_at = self._created_at
        self._remote_ice_candidate_count = 0
        self._remote_ice_candidate_types: dict[str, int] = {}

        # Browser creates the DataChannels – hub receives them here.
        @self.pc.on("datachannel")
        def on_datachannel(channel) -> None:  # type: ignore[no-untyped-def]
            self._touch()
            _log.info(
                "datachannel opened: label=%s device=%s peer=%s",
                channel.label,
                self.device_id,
                self.peer_id,
            )
            if channel.label == "events":
                self._setup_events_channel(channel)
            elif channel.label == "yjs" or channel.label.startswith("yjs:"):
                self._setup_yjs_channel(channel)
            elif channel.label == "media":
                self._setup_media_channel(channel)
            else:
                _log.warning("unknown datachannel label=%s", channel.label)
                self._close_data_channel(channel)
                return

            @channel.on("message")
            def remember_delivered_route(_data) -> None:
                if self._closed or self._ice_route_confirmed or self._channel_state(channel) != "open":
                    return
                # ICE/DTLS connected can still stall before SCTP opens. Only
                # delivered traffic on a nominated local relay proves TURN.
                # A working direct host path must not certify an unused relay.
                ice_transport = getattr(getattr(getattr(self.pc, "sctp", None), "transport", None), "transport", None)
                nominated = getattr(getattr(ice_transport, "_connection", None), "_nominated", {})
                if not nominated or any(getattr(pair.local_candidate, "type", None) != "relay" for pair in nominated.values()):
                    return
                from adaos.services.webrtc.ice import mark_connected
                mark_connected(self.peer_id, self.generation_id or "")
                self._ice_route_confirmed = True

        @self.pc.on("icecandidate")
        def on_ice(candidate) -> None:  # type: ignore[no-untyped-def]
            if candidate is None:
                return
            asyncio.ensure_future(self._send_ice({
                "candidate": candidate.candidate,
                "sdpMid": candidate.sdpMid,
                "sdpMLineIndex": candidate.sdpMLineIndex,
            }))

        @self.pc.on("connectionstatechange")
        def on_state() -> None:  # type: ignore[no-untyped-def]
            state = self._connection_state()
            self._touch()
            self._last_state_change_at = time.time()
            _log.info(
                "peer device=%s peer=%s connectionState=%s",
                self.device_id,
                self.peer_id,
                state,
            )
            self._emit_state_event(reason=f"connection_state:{state}")
            if state == "connected":
                self._cancel_scheduled_close()
                return
            if state in _TERMINAL_CONNECTION_STATES:
                delay = 0.0 if state in {"failed", "closed"} else 1.0
                self._schedule_close(reason=f"connection_state:{state}", delay=delay)

        @self.pc.on("track")
        def on_track(track) -> None:  # type: ignore[no-untyped-def]
            self._touch()
            track_id = str(getattr(track, "id", "") or f"{track.kind}:{len(self._incoming_tracks) + 1}")
            now = time.time()
            self._incoming_tracks[track_id] = {
                "id": track_id,
                "kind": str(getattr(track, "kind", "") or "unknown"),
                "ready_state": str(getattr(track, "readyState", "") or "live"),
                "received_at": now,
                "ended_at": None,
                "loopback": False,
            }
            _log.info(
                "media track received: kind=%s id=%s device=%s",
                getattr(track, "kind", "unknown"),
                track_id,
                self.device_id,
            )
            try:
                loopback_track = _media_relay.subscribe(track)
                sender = self.pc.addTrack(loopback_track)
                self._loopback_tracks[track_id] = {
                    "id": track_id,
                    "kind": str(getattr(track, "kind", "") or "unknown"),
                    "added_at": now,
                    "sender": sender,
                    "sender_kind": str(getattr(getattr(sender, "track", None), "kind", "") or getattr(track, "kind", "unknown")),
                }
                self._incoming_tracks[track_id]["loopback"] = True
            except Exception:
                _log.warning(
                    "failed to attach loopback media track device=%s id=%s",
                    self.device_id,
                    track_id,
                    exc_info=True,
                )
            self._emit_state_event(reason=f"track:{getattr(track, 'kind', 'unknown')}:received")

            @track.on("ended")
            async def on_track_ended() -> None:  # type: ignore[no-untyped-def]
                rec = self._incoming_tracks.get(track_id)
                if rec is not None:
                    rec["ready_state"] = "ended"
                    rec["ended_at"] = time.time()
                self._touch()
                loopback = self._loopback_tracks.pop(track_id, None)
                await self._detach_loopback_sender(loopback)
                _log.info(
                    "media track ended: kind=%s id=%s device=%s",
                    getattr(track, "kind", "unknown"),
                    track_id,
                    self.device_id,
                )
                self._emit_state_event(reason=f"track:{getattr(track, 'kind', 'unknown')}:ended")
                self._touch()
                self._schedule_close_if_orphaned(reason=f"track:{getattr(track, 'kind', 'unknown')}:ended")

    def _touch(self) -> None:
        self._last_activity_at = time.time()

    def _connection_state(self) -> str:
        try:
            return str(getattr(self.pc, "connectionState", "") or "unknown").strip().lower() or "unknown"
        except Exception:
            return "unknown"

    @staticmethod
    def _channel_state(channel: Any | None) -> str:
        try:
            return str(getattr(channel, "readyState", "") or "missing").strip().lower() or "missing"
        except Exception:
            return "missing"

    def _events_state(self) -> str:
        return self._channel_state(self._events_channel)

    def _yjs_state(self) -> str:
        return self._channel_state(self._yjs_channel)

    def _media_state(self) -> str:
        return self._channel_state(self._media_channel)

    def _has_live_channels_or_tracks(self) -> bool:
        if any(
            state in _LIVE_CHANNEL_STATES
            for state in (self._events_state(), self._yjs_state(), self._media_state())
        ):
            return True
        return bool(self._incoming_tracks or self._loopback_tracks)

    def _has_bound_transport(self) -> bool:
        if self._events_channel is not None or self._yjs_channel is not None or self._media_channel is not None:
            return True
        if self._yjs_adapter is not None:
            return True
        task = self._yjs_task
        return bool(task is not None and not task.done())

    @staticmethod
    def _close_data_channel(channel: Any | None) -> None:
        if channel is None:
            return
        try:
            close = getattr(channel, "close", None)
            if callable(close):
                result = close()
                if asyncio.iscoroutine(result):
                    asyncio.create_task(result)
        except Exception:
            _log.debug("datachannel close failed", exc_info=True)

    def _close_yjs_binding(self, *, reason: str) -> None:
        for channel, adapter, task in list(self._desktop_channels.values()):
            adapter.close()
            self._cancel_task(task, label=f"desktop-detach:{reason}")
            self._close_data_channel(channel)
        self._desktop_channels.clear()
        channel = self._yjs_channel
        adapter = self._yjs_adapter
        task = self._yjs_task
        self._yjs_channel = None
        self._yjs_adapter = None
        self._yjs_task = None
        if adapter is not None:
            try:
                adapter.close()
            except Exception:
                _log.debug("yjs adapter close failed device=%s reason=%s", self.device_id, reason, exc_info=True)
        if task is not None:
            self._cancel_task(task, label=f"webrtc-yjs-{reason}:{self.device_id}")
        self._close_data_channel(channel)
        self._emit_state_event(reason=reason)

    def _set_webspace_id(self, webspace_id: str, *, reason: str) -> bool:
        # Focus is diagnostic/control compatibility state. Each Yjs channel
        # has an immutable desktop binding and outlives focus changes.
        target = _coerce_peer_webspace_id(webspace_id)
        changed = target != self.webspace_id
        self.webspace_id = target
        if changed:
            self._emit_state_event(reason=f"webspace:{reason}")
        return changed

    @staticmethod
    def _cancel_task(task: asyncio.Task[None] | None, *, label: str) -> None:
        if task is None or task.done():
            return
        task.cancel()

        async def _await_cancel() -> None:
            with suppress(asyncio.CancelledError, Exception):
                await task

        try:
            asyncio.create_task(_await_cancel(), name=label)
        except Exception:
            pass

    def _cancel_scheduled_close(self) -> None:
        task = self._scheduled_close_task
        if task is None:
            return
        if not task.done():
            task.cancel()
        self._scheduled_close_task = None

    def is_reusable_for_offer(self) -> bool:
        if self._closed:
            return False
        if self._connection_state() not in _REUSABLE_CONNECTION_STATES:
            return False
        task = self._scheduled_close_task
        if task and not task.done():
            return False
        if self._has_live_channels_or_tracks():
            return False
        if self._has_bound_transport():
            return False
        return True

    def is_stale(self, *, now_ts: float | None = None) -> bool:
        if self._closed:
            return True
        state = self._connection_state()
        if state in _TERMINAL_CONNECTION_STATES:
            return True
        if self._has_live_channels_or_tracks():
            return False
        now = time.time() if now_ts is None else float(now_ts)
        last_seen = max(self._created_at, self._last_activity_at, self._last_state_change_at)
        return (now - last_seen) >= _STUCK_PEER_GRACE_SECONDS

    def _schedule_close(self, *, reason: str, delay: float = 0.0) -> bool:
        if self._closed:
            return False
        task = self._scheduled_close_task
        if task is not None and not task.done():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        async def _runner() -> None:
            try:
                if delay > 0.0:
                    await asyncio.sleep(delay)
                if not self.is_stale():
                    return
                await self.close()
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.debug("scheduled peer close failed device=%s reason=%s", self.device_id, reason, exc_info=True)
            finally:
                try:
                    current = asyncio.current_task()
                except RuntimeError:
                    current = None
                if self._scheduled_close_task is current:
                    self._scheduled_close_task = None

        self._scheduled_close_task = loop.create_task(
            _runner(),
            name=f"webrtc-peer-close:{self.device_id}:{reason}",
        )
        return True

    def _schedule_close_if_orphaned(self, *, reason: str, delay: float = 1.0) -> bool:
        if self._has_live_channels_or_tracks():
            return False
        if self._connection_state() == "connected":
            return False
        return self._schedule_close(reason=reason, delay=delay)

    # -- DataChannel handlers -------------------------------------------------

    def _setup_events_channel(self, channel) -> None:  # type: ignore[no-untyped-def]
        """Bridge *events* DataChannel to the same command processing as ``/ws``."""
        from adaos.services.yjs.gateway_ws import process_events_command

        previous_channel = self._events_channel
        self._events_channel = channel
        self._touch()
        if previous_channel is not None and previous_channel is not channel:
            _unregister_event_channel_subscriptions(self)
            self._close_data_channel(previous_channel)
        state = {"webspace_id": self.webspace_id}
        self._emit_state_event(reason="events_channel:open")
        subscription_queue: list[tuple[str, Any]] = []
        subscription_worker: asyncio.Task | None = None

        async def _drain_subscriptions() -> None:
            from adaos.services.desktop_access import filter_desktop_topics

            loop = asyncio.get_running_loop()
            while subscription_queue and self._events_channel is channel and not self._closed:
                action, raw_topics = subscription_queue.pop(0)
                if action == "unsubscribe":
                    _unregister_event_channel_subscription_topics(self, raw_topics)
                    continue
                try:
                    admitted = await run_runtime_browser_control(
                        filter_desktop_topics, getattr(self, "_desktop_principal", None), raw_topics,
                    )
                except BrowserControlBusy:
                    _log.info("WebRTC subscription control busy device=%s", self.device_id)
                    self._close_data_channel(channel)
                    return
                except Exception:
                    _log.warning("WebRTC subscription admission unavailable device=%s", self.device_id, exc_info=True)
                    self._close_data_channel(channel)
                    return
                if self._events_channel is not channel or self._closed:
                    return
                added = _register_event_channel_subscriptions(self, loop, admitted, topics_admitted=True)
                if not added:
                    continue
                _request_webio_stream_snapshots(added, transport="webrtc_data:events")
                _request_webio_yjs_projection_snapshots(added, transport="webrtc_data:events", connection_id=str(id(self)))
                # Retained node diagnostics are not part of DataChannel
                # admission. A slow initial subscription must not stall DCEP,
                # commands, ICE, or the first Yjs messages on the same peer.
                initial = await asyncio.to_thread(_iter_initial_event_channel_messages, added)
                for item in initial:
                    if self._events_channel is not channel or self._closed:
                        return
                    await self._send_event_channel_message(item)

        async def _send(msg: dict[str, Any]) -> None:
            await self._send_event_channel_message(msg)

        @channel.on("message")
        def on_message(data: str | bytes) -> None:
            nonlocal subscription_worker
            self._touch()
            text = data if isinstance(data, str) else data.decode("utf-8", errors="replace")
            try:
                msg = json.loads(text)
            except Exception:
                return
            if msg.get("type") in {"subscribe", "unsubscribe"}:
                work = (msg["type"], msg.get("topics"))
                if subscription_queue and subscription_queue[-1] == work:
                    return
                if len(subscription_queue) >= 16:
                    self._close_data_channel(channel)
                    return
                subscription_queue.append(work)
                if subscription_worker is None or subscription_worker.done():
                    subscription_worker = asyncio.create_task(_drain_subscriptions())
                    self._command_tasks.add(subscription_worker)
                    subscription_worker.add_done_callback(self._command_tasks.discard)
                return
            ch = msg.get("ch")
            t = msg.get("t")
            if ch != "events" or t != "cmd":
                return
            cmd_id = msg.get("id", "")
            kind = msg.get("kind", "")
            payload = msg.get("payload") or {}

            async def _handle() -> None:
                new_ws = await process_events_command(
                    kind=kind,
                    cmd_id=cmd_id,
                    payload=payload,
                    device_id=self.device_id,
                    webspace_id=str(payload.get("webspace_id") or state["webspace_id"]),
                    client_label=f"webrtc:{self.device_id}",
                    send_response=_send,
                    verified_owner=getattr(self, "_verified_owner", None),
                    desktop_principal=getattr(self, "_desktop_principal", None),
                )
                if new_ws:
                    state["webspace_id"] = new_ws
                    self._set_webspace_id(new_ws, reason=str(kind or "events_command"))

            if len(self._command_tasks) >= 32:
                asyncio.create_task(_send({"ch": "events", "t": "ack", "id": cmd_id,
                    "ok": False, "error": "command_queue_full"}))
                return
            task = asyncio.create_task(_handle())
            self._command_tasks.add(task)
            task.add_done_callback(self._command_tasks.discard)

        @channel.on("close")
        def on_close() -> None:  # type: ignore[no-untyped-def]
            subscription_queue.clear()
            try:
                closing_task = asyncio.current_task()
            except RuntimeError:
                closing_task = None
            if subscription_worker is not None and subscription_worker is not closing_task:
                subscription_worker.cancel()
            if self._events_channel is not channel:
                return
            self._touch()
            _unregister_event_channel_subscriptions(self)
            self._events_channel = None
            self._emit_state_event(reason="events_channel:closed")
            self._schedule_close_if_orphaned(reason="events_channel:closed")

    async def _send_event_channel_message(self, msg: dict[str, Any]) -> None:
        if msg.get("t") == "evt":
            from adaos.services.desktop_access import desktop_event_message

            outgoing = await asyncio.to_thread(desktop_event_message, getattr(self, "_desktop_principal", None), msg)
            if outgoing is None:
                return
            msg = outgoing
        channel = self._events_channel
        if channel is None or str(getattr(channel, "readyState", "") or "").strip().lower() != "open":
            _unregister_event_channel_subscriptions(self)
            return
        try:
            channel.send(json.dumps(msg))
        except Exception:
            _unregister_event_channel_subscriptions(self)
            _log.warning("events dc send failed device=%s", self.device_id, exc_info=True)

    def _setup_yjs_channel(self, channel) -> None:
        """One immutable admitted binding per logical attachment."""
        from urllib.parse import unquote
        from adaos.services.desktop_access import DesktopAccessService
        label = str(channel.label)
        parts = label.split(":", 2)
        target = unquote(parts[1], errors="strict") if len(parts) == 3 else self.webspace_id
        principal = getattr(self, "_desktop_principal", None)
        # SCTP may deliver sync-step1 as soon as DCEP opens, before the async
        # policy lookup finishes. Buffer a bounded prefix until admission;
        # dropping it forces the browser's five-second initial-sync retry.
        pending: list[bytes] = []
        pending_bytes = 0
        pending_active = True
        @channel.on("message")
        def capture_pending(data):
            nonlocal pending_bytes, pending_active
            if not pending_active:
                return
            frame = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            pending_bytes += len(frame)
            if pending_bytes > 8 * 1024 * 1024 or len(pending) >= 512:
                pending_active = False
                pending.clear()
                self._close_data_channel(channel)
                return
            pending.append(frame)
        async def attach():
            nonlocal pending_active
            try:
                await run_runtime_attachment_control(lambda: DesktopAccessService().require_attachment(principal, target))
                if self._closed or str(getattr(channel, "readyState", "")) == "closed":
                    return
                if len(self._desktop_channels) >= 8 or label in self._desktop_channels:
                    self._close_data_channel(channel)
                    return
                adapter = DataChannelYjsAdapter(channel, target, device_id=self.device_id,
                    peer_id=f"{self.peer_id}:{label}", desktop_principal=principal)
                pending_active = False
                remove_listener = getattr(channel, "remove_listener", None)
                if callable(remove_listener):
                    remove_listener("message", capture_pending)
                for frame in pending:
                    adapter._enqueue(frame)
                pending.clear()
                task = asyncio.create_task(adapter.serve())
                self._desktop_channels[label] = (channel, adapter, task)
                self._yjs_channel, self._yjs_adapter, self._yjs_task = channel, adapter, task
                def release(_task=None):
                    binding = self._desktop_channels.get(label)
                    if binding and binding[0] is channel:
                        self._desktop_channels.pop(label, None)
                        adapter.close()
                        self._close_data_channel(channel)
                        if self._yjs_channel is channel:
                            remaining = next(iter(self._desktop_channels.values()), (None, None, None))
                            self._yjs_channel, self._yjs_adapter, self._yjs_task = remaining
                task.add_done_callback(release)
                @channel.on("close")
                def on_close():
                    release()
                    self._cancel_task(task, label=f"desktop-channel:{label}")
            except BrowserControlBusy:
                pending_active = False
                pending.clear()
                _log.info("WebRTC Yjs attachment control busy device=%s webspace=%s", self.device_id, target)
                self._close_data_channel(channel)
            except (PermissionError, ValueError, RuntimeError):
                pending_active = False
                pending.clear()
                self._close_data_channel(channel)
        asyncio.create_task(attach())

    def _setup_media_channel(self, channel) -> None:  # type: ignore[no-untyped-def]
        """Accept direct media upload chunks and serve playback chunks."""
        from adaos.services.desktop_access import DesktopAccessService, watch_desktop_access
        principal = getattr(self, "_desktop_principal", None)
        # This protocol addresses the node-wide file library. Desktop document
        # participation does not grant that separate administrative surface.
        try:
            DesktopAccessService().require(principal, None, administer=True)
        except (PermissionError, RuntimeError, ValueError):
            self._close_data_channel(channel)
            return
        self._cancel_task(self._media_access_task, label="media-access-replaced")
        async def close_media():
            self._close_data_channel(channel)
        watch = asyncio.create_task(watch_desktop_access(principal, None, close_media, administer=True))
        self._media_access_task = watch
        @channel.on("close")
        def cancel_access_watch():
            if watch is not asyncio.current_task():
                watch.cancel()
        previous_channel = self._media_channel
        self._media_channel = channel
        self._touch()
        if previous_channel is not None and previous_channel is not channel:
            self._cleanup_media_upload(remove_temp=True)
            self._close_data_channel(previous_channel)

        async def _send(msg: dict[str, Any]) -> None:
            try:
                channel.send(json.dumps(msg))
            except Exception:
                _log.warning("media dc send failed device=%s", self.device_id, exc_info=True)

        async def _fail(
            upload_id: str = "",
            detail: str = "media_failed",
            *,
            code: str = "media_upload_failed",
            request_id: str = "",
        ) -> None:
            msg = {
                "ch": "media",
                "t": "error",
                "error": code,
                "detail": detail,
            }
            if upload_id:
                msg["uploadId"] = upload_id
            if request_id:
                msg["requestId"] = request_id
            await _send(msg)

        async def _stream_download(request_id: str, target: Path) -> None:
            size_bytes = int(target.stat().st_size)
            mime_type = guess_media_type(target.name)
            lease_id = begin_media_delivery(media_type=mime_type)
            try:
                await _send({
                    "ch": "media",
                    "t": "download_ready",
                    "requestId": request_id,
                    "filename": target.name,
                    "sizeBytes": size_bytes,
                    "mimeType": mime_type,
                })
                sent = 0
                with target.open("rb") as handle:
                    while True:
                        chunk = handle.read(64 * 1024)
                        if not chunk:
                            break
                        channel.send(chunk)
                        touch_media_delivery(lease_id)
                        sent += len(chunk)
                        await _send({
                            "ch": "media",
                            "t": "download_progress",
                            "requestId": request_id,
                            "receivedBytes": sent,
                            "sizeBytes": size_bytes,
                            "mimeType": mime_type,
                        })
                        await asyncio.sleep(0)
                await _send({
                    "ch": "media",
                    "t": "download_done",
                    "requestId": request_id,
                    "filename": target.name,
                    "sizeBytes": sent,
                    "mimeType": mime_type,
                })
            except Exception as exc:
                await _fail(
                    detail=str(exc),
                    code="media_playback_stream_failed",
                    request_id=request_id,
                )
            finally:
                end_media_delivery(lease_id)

        async def _handle_json(msg: dict[str, Any]) -> None:
            kind = str(msg.get("t") or "").strip().lower()
            if kind == "download_start":
                request_id = str(msg.get("requestId") or "").strip()
                if not request_id:
                    return
                try:
                    target = media_file_path(str(msg.get("filename") or ""))
                except ValueError as exc:
                    await _fail(
                        detail=str(exc),
                        code="media_playback_bad_request",
                        request_id=request_id,
                    )
                    return
                if not target.exists() or not target.is_file():
                    await _fail(
                        detail="media_file_not_found",
                        code="media_file_not_found",
                        request_id=request_id,
                    )
                    return
                if int(target.stat().st_size) > int(ROOT_MEDIA_RELAY_MAX_UPLOAD_BYTES):
                    await _fail(
                        detail="media_file_too_large",
                        code="media_file_too_large",
                        request_id=request_id,
                    )
                    return
                await _stream_download(request_id, target)
                return
            if kind == "download_abort":
                return
            upload_id = str(msg.get("uploadId") or "").strip()
            if not upload_id:
                return
            if kind == "start":
                if self._media_upload is not None:
                    await _fail(upload_id, "media_upload_busy", code="media_upload_busy")
                    return
                try:
                    target = media_file_path(str(msg.get("filename") or ""))
                except ValueError as exc:
                    await _fail(upload_id, str(exc), code="media_upload_bad_request")
                    return
                expected_size = max(0, int(msg.get("sizeBytes") or 0))
                if expected_size > int(ROOT_MEDIA_RELAY_MAX_UPLOAD_BYTES):
                    await _fail(upload_id, "media_upload_too_large", code="media_upload_too_large")
                    return
                tmp_path = target.with_name(
                    f"{target.name}.p2p-{int(time.time() * 1000)}.part"
                )
                try:
                    handle = tmp_path.open("wb")
                except Exception as exc:
                    await _fail(upload_id, str(exc), code="media_upload_open_failed")
                    return
                self._media_upload = {
                    "upload_id": upload_id,
                    "target": target,
                    "tmp_path": tmp_path,
                    "handle": handle,
                    "size_bytes": 0,
                    "expected_size": expected_size,
                    "replaced": target.exists(),
                    "mime_type": guess_media_type(target.name),
                }
                await _send({
                    "ch": "media",
                    "t": "progress",
                    "uploadId": upload_id,
                    "receivedBytes": 0,
                })
                return
            if kind == "end":
                upload = self._media_upload
                if not upload or str(upload.get("upload_id") or "") != upload_id:
                    await _fail(upload_id, "media_upload_missing_session", code="media_upload_missing_session")
                    return
                try:
                    handle = upload.get("handle")
                    if handle:
                        handle.close()
                    target = Path(upload["target"])
                    tmp_path = Path(upload["tmp_path"])
                    tmp_path.replace(target)
                    size_bytes = int(upload.get("size_bytes") or 0)
                    mime_type = str(upload.get("mime_type") or guess_media_type(target.name))
                    self._cleanup_media_upload(remove_temp=False)
                    await _send({
                        "ch": "media",
                        "t": "done",
                        "uploadId": upload_id,
                        "sizeBytes": size_bytes,
                        "mimeType": mime_type,
                    })
                except Exception as exc:
                    self._cleanup_media_upload(remove_temp=True)
                    await _fail(upload_id, str(exc), code="media_upload_finalize_failed")
                return
            if kind == "abort":
                upload = self._media_upload
                if upload and str(upload.get("upload_id") or "") == upload_id:
                    self._cleanup_media_upload(remove_temp=True)
                return

        @channel.on("message")
        def on_message(data: str | bytes) -> None:
            self._touch()
            async def _handle() -> None:
                if self._closed or self._media_channel is not channel or self._channel_state(channel) != "open":
                    return
                if isinstance(data, str):
                    try:
                        msg = json.loads(data)
                    except Exception:
                        return
                    await _handle_json(msg if isinstance(msg, dict) else {})
                    return
                upload = self._media_upload
                if not upload:
                    return
                try:
                    blob = bytes(data)
                    size_bytes = int(upload.get("size_bytes") or 0) + len(blob)
                    if size_bytes > int(ROOT_MEDIA_RELAY_MAX_UPLOAD_BYTES):
                        upload_id = str(upload.get("upload_id") or "")
                        self._cleanup_media_upload(remove_temp=True)
                        await _fail(upload_id, "media_upload_too_large", code="media_upload_too_large")
                        return
                    handle = upload.get("handle")
                    if not handle:
                        upload_id = str(upload.get("upload_id") or "")
                        self._cleanup_media_upload(remove_temp=True)
                        await _fail(upload_id, "media_upload_no_handle", code="media_upload_no_handle")
                        return
                    handle.write(blob)
                    upload["size_bytes"] = size_bytes
                    await _send({
                        "ch": "media",
                        "t": "progress",
                        "uploadId": str(upload.get("upload_id") or ""),
                        "receivedBytes": size_bytes,
                    })
                except Exception as exc:
                    upload_id = str(upload.get("upload_id") or "")
                    self._cleanup_media_upload(remove_temp=True)
                    await _fail(upload_id, str(exc), code="media_upload_write_failed")

            if len(self._command_tasks) >= 32:
                # Dropping binary chunks would corrupt an in-flight upload.
                # Close this media attachment so both ends abort its transfer.
                self._cleanup_media_upload(remove_temp=True)
                self._close_data_channel(channel)
                return
            task = asyncio.create_task(_handle())
            self._command_tasks.add(task)
            task.add_done_callback(self._command_tasks.discard)

        @channel.on("close")
        def on_close() -> None:  # type: ignore[no-untyped-def]
            if self._media_channel is not channel:
                return
            self._touch()
            self._cleanup_media_upload(remove_temp=True)
            self._media_channel = None
            self._schedule_close_if_orphaned(reason="media_channel:closed")

    def _cleanup_media_upload(self, *, remove_temp: bool) -> None:
        upload = self._media_upload
        self._media_upload = None
        if not upload:
            return
        handle = upload.get("handle")
        try:
            if handle:
                handle.close()
        except Exception:
            pass
        if remove_temp:
            try:
                Path(upload["tmp_path"]).unlink(missing_ok=True)
            except Exception:
                pass

    async def _detach_loopback_sender(self, loopback: dict[str, Any] | None) -> None:
        if not isinstance(loopback, dict):
            return
        sender = loopback.get("sender")
        if sender is None:
            return
        try:
            remove_track = getattr(self.pc, "removeTrack", None)
            if callable(remove_track):
                result = remove_track(sender)
                if asyncio.iscoroutine(result):
                    await result
                return
        except Exception:
            _log.debug("removeTrack failed device=%s", self.device_id, exc_info=True)
        try:
            replace_track = getattr(sender, "replaceTrack", None)
            if callable(replace_track):
                result = replace_track(None)
                if asyncio.iscoroutine(result):
                    await result
                return
        except Exception:
            _log.debug("replaceTrack(None) failed device=%s", self.device_id, exc_info=True)
        try:
            stop_sender = getattr(sender, "stop", None)
            if callable(stop_sender):
                result = stop_sender()
                if asyncio.iscoroutine(result):
                    await result
        except Exception:
            _log.debug("sender stop failed device=%s", self.device_id, exc_info=True)

    # -- SDP / ICE ------------------------------------------------------------

    async def handle_offer(self, sdp: str, type: str = "offer") -> dict[str, str]:
        async with self._offer_lock:
            started_at = time.monotonic()
            self._touch()
            await self._cancel_local_desc_task()
            offer = RTCSessionDescription(sdp=sdp, type=type)
            await self.pc.setRemoteDescription(offer)
            remote_set_at = time.monotonic()
            answer = await self.pc.createAnswer()
            answer_created_at = time.monotonic()
            await self.pc.setLocalDescription(answer)
            local_set_at = time.monotonic()
            local_description = getattr(self.pc, "localDescription", None)
            answer_sdp = str(getattr(local_description, "sdp", "") or answer.sdp)
            answer_type = str(getattr(local_description, "type", "") or answer.type)
            _log.info(
                "answer prepared peer=%s remote_ms=%.1f answer_ms=%.1f local_ice_ms=%.1f total_ms=%.1f",
                self.peer_id,
                (remote_set_at - started_at) * 1000,
                (answer_created_at - remote_set_at) * 1000,
                (local_set_at - answer_created_at) * 1000,
                (local_set_at - started_at) * 1000,
            )
        return {
            "sdp": answer_sdp,
            "type": answer_type,
        }

    async def _set_local_description(self, answer: RTCSessionDescription) -> None:
        try:
            await self.pc.setLocalDescription(answer)
        except Exception:
            _log.warning("setLocalDescription failed device=%s", self.device_id, exc_info=True)

    async def _cancel_local_desc_task(self) -> None:
        task = self._local_desc_task
        if not task or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            _log.debug("previous local description task failed device=%s", self.device_id, exc_info=True)
        finally:
            if self._local_desc_task is task:
                self._local_desc_task = None

    async def add_ice_candidate(self, candidate_dict: dict[str, Any]) -> None:
        if not candidate_dict:
            return
        self._touch()
        # Parse ICE candidate from SDP string format
        sdp_line = candidate_dict.get("candidate", "")
        if not sdp_line:
            return
        candidate = candidate_from_sdp(sdp_line)
        candidate.sdpMid = candidate_dict.get("sdpMid")
        candidate.sdpMLineIndex = candidate_dict.get("sdpMLineIndex")
        await self.pc.addIceCandidate(candidate)
        parts = str(sdp_line).split()
        try:
            candidate_type = str(parts[parts.index("typ") + 1] or "unknown").strip().lower()
        except (ValueError, IndexError):
            candidate_type = "unknown"
        self._remote_ice_candidate_count += 1
        self._remote_ice_candidate_types[candidate_type] = (
            int(self._remote_ice_candidate_types.get(candidate_type) or 0) + 1
        )

    def snapshot_record(self) -> dict[str, Any]:
        connection_state = self._connection_state()
        events_state = self._events_state()
        yjs_state = self._yjs_state()
        incoming = self._incoming_tracks if isinstance(getattr(self, "_incoming_tracks", None), dict) else {}
        loopback = self._loopback_tracks if isinstance(getattr(self, "_loopback_tracks", None), dict) else {}
        incoming_audio_tracks = sum(
            1
            for item in incoming.values()
            if isinstance(item, dict)
            and str(item.get("kind") or "") == "audio"
            and str(item.get("ready_state") or "live") != "ended"
        )
        incoming_video_tracks = sum(
            1
            for item in incoming.values()
            if isinstance(item, dict)
            and str(item.get("kind") or "") == "video"
            and str(item.get("ready_state") or "live") != "ended"
        )
        loopback_audio_tracks = sum(
            1
            for item in loopback.values()
            if isinstance(item, dict) and str(item.get("kind") or "") == "audio"
        )
        loopback_video_tracks = sum(
            1
            for item in loopback.values()
            if isinstance(item, dict) and str(item.get("kind") or "") == "video"
        )
        return {
            "device_id": self.device_id,
            "peer_id": self.peer_id,
            "webspace_id": str(getattr(self, "webspace_id", "") or ""),
            "generation_id": self.generation_id,
            "browser_session_id": str(getattr(self, "browser_session_id", "") or "") or None,
            "client_build_id": str(getattr(self, "client_build_id", "") or "") or None,
            "client_build_version": str(getattr(self, "client_build_version", "") or "") or None,
            "connection_state": connection_state,
            "events_channel_state": events_state,
            "yjs_channel_state": yjs_state,
            "incoming_audio_tracks": incoming_audio_tracks,
            "incoming_video_tracks": incoming_video_tracks,
            "loopback_audio_tracks": loopback_audio_tracks,
            "loopback_video_tracks": loopback_video_tracks,
            "media_track_total": incoming_audio_tracks + incoming_video_tracks,
            "remote_ice_candidate_count": self._remote_ice_candidate_count,
            "remote_ice_candidate_types": dict(self._remote_ice_candidate_types),
        }

    def _emit_state_event(self, *, reason: str) -> None:
        active_peer = _peers.get(self.peer_id)
        if active_peer is not None and active_peer is not self:
            _log.debug(
                "suppressing stale peer state device=%s peer=%s generation=%s reason=%s",
                self.device_id,
                self.peer_id,
                self.generation_id or "-",
                reason,
            )
            return
        try:
            ctx = get_ctx()
        except Exception:
            return
        try:
            payload = {**self.snapshot_record(), "reason": str(reason or "state.changed")}
            bus_emit(ctx.bus, "webrtc.peer.state.changed", payload, "webrtc.peer")
        except Exception:
            _log.debug("failed to emit webrtc peer state device=%s reason=%s", self.device_id, reason, exc_info=True)

    # -- lifecycle ------------------------------------------------------------

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_task(getattr(self, "_media_access_task", None), label="peer-media-access-close")
        current = asyncio.current_task()
        scheduled = self._scheduled_close_task
        if scheduled is not None and scheduled is not current and not scheduled.done():
            scheduled.cancel()
        self._scheduled_close_task = None
        if _peers.get(self.peer_id) is self:
            del _peers[self.peer_id]
        pc = self.pc
        loopbacks = list(self._loopback_tracks.values())
        for loopback in loopbacks:
            with suppress(asyncio.CancelledError, Exception):
                await self._detach_loopback_sender(loopback)
        for channel, binding_adapter, task in list(self._desktop_channels.values()):
            binding_adapter.close()
            self._close_data_channel(channel)
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        self._desktop_channels.clear()
        for task in list(self._command_tasks):
            task.cancel()
        if self._command_tasks:
            await asyncio.gather(*self._command_tasks, return_exceptions=True)
        adapter = self._yjs_adapter
        if adapter is not None:
            try:
                adapter.close()
            except Exception:
                pass
        try:
            if self._yjs_task and not self._yjs_task.done():
                self._yjs_task.cancel()
        except Exception:
            pass
        try:
            if self._local_desc_task and not self._local_desc_task.done():
                self._local_desc_task.cancel()
        except Exception:
            pass
        self._close_data_channel(self._events_channel)
        self._close_data_channel(self._yjs_channel)
        self._close_data_channel(self._media_channel)
        self._incoming_tracks.clear()
        self._loopback_tracks.clear()
        self._cleanup_media_upload(remove_temp=True)
        yjs_task = self._yjs_task
        local_desc_task = self._local_desc_task
        self._yjs_task = None
        self._local_desc_task = None
        self._yjs_adapter = None
        self._events_channel = None
        self._yjs_channel = None
        self._media_channel = None
        self.pc = None  # type: ignore[assignment]
        if yjs_task is not None:
            with suppress(asyncio.CancelledError, Exception):
                await yjs_task
        if local_desc_task is not None:
            with suppress(asyncio.CancelledError, Exception):
                await local_desc_task
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass
        self._emit_state_event(reason="peer.closed")
        # Only remove ourselves — a replacement peer may already be registered.
        _log.info("peer closed device=%s peer=%s", self.device_id, self.peer_id)


# -- Public API ---------------------------------------------------------------


def _clean_generation_id(value: Any) -> str | None:
    token = str(value or "").strip()
    return token[:160] or None


def _clean_negotiation_mode(value: Any) -> str:
    token = str(value or "").strip().lower()
    if token in {"fresh_peer", "ice_restart", "renegotiate"}:
        return token
    return "legacy"


def _prune_pending_remote_ice(*, now: float | None = None) -> None:
    cutoff = (time.time() if now is None else float(now)) - _PENDING_REMOTE_ICE_TTL_SECONDS
    for key, entries in list(_pending_remote_ice.items()):
        retained = [(created_at, candidate) for created_at, candidate in entries if created_at >= cutoff]
        if retained:
            _pending_remote_ice[key] = retained[-_PENDING_REMOTE_ICE_MAX_PER_GENERATION:]
        else:
            _pending_remote_ice.pop(key, None)


def _queue_pending_remote_ice(device_id: str, generation_id: str, candidate: dict[str, Any]) -> None:
    _prune_pending_remote_ice()
    key = (device_id, generation_id)
    entries = _pending_remote_ice.setdefault(key, [])
    entries.append((time.time(), dict(candidate)))
    if len(entries) > _PENDING_REMOTE_ICE_MAX_PER_GENERATION:
        del entries[:-_PENDING_REMOTE_ICE_MAX_PER_GENERATION]


async def _apply_pending_remote_ice(peer: HubPeer) -> int:
    generation_id = _clean_generation_id(getattr(peer, "generation_id", None))
    if not generation_id:
        return 0
    _prune_pending_remote_ice()
    peer_id = str(getattr(peer, "peer_id", None) or peer.device_id).strip()
    entries = _pending_remote_ice.pop((peer_id, generation_id), [])
    applied = 0
    for _created_at, candidate in entries:
        try:
            await peer.add_ice_candidate(candidate)
            applied += 1
        except Exception:
            _log.debug(
                "failed applying buffered rtc.ice device=%s generation=%s",
                peer.device_id,
                generation_id,
                exc_info=True,
            )
    return applied


async def handle_rtc_offer(
    offer_sdp: str,
    offer_type: str,
    device_id: str,
    webspace_id: str,
    send_ice_cb: Callable[[dict[str, Any]], Awaitable[None]],
    generation_id: str | None = None,
    negotiation_mode: str | None = None,
    peer_id: str | None = None,
    browser_session_id: str | None = None,
    client_build_id: str | None = None,
    client_build_version: str | None = None,
    verified_owner=None,
    desktop_principal=None,
) -> dict[str, str]:
    """
    Called from ``gateway_ws.py`` when browser sends ``rtc.offer``.

    Returns the SDP answer payload ``{"sdp": ..., "type": "answer"}``.
    """
    from adaos.domain.personalization_access import SubjectRef

    if not isinstance(verified_owner, SubjectRef) or verified_owner.kind != "user":
        verified_owner = None
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    if desktop_principal is None and isinstance(verified_owner, SubjectRef):
        desktop_principal = DesktopPrincipal(verified_owner)
    await run_runtime_attachment_control(lambda: DesktopAccessService().require(desktop_principal, webspace_id))
    incoming_generation = _clean_generation_id(generation_id)
    mode = _clean_negotiation_mode(negotiation_mode)
    peer_key = str(peer_id or device_id or "unknown").strip()[:160] or "unknown"
    browser_session_key = str(browser_session_id or "").strip()[:128] or None
    build_id = str(client_build_id or "").strip()[:96] or None
    build_version = str(client_build_version or "").strip()[:128] or None
    existing = _peers.get(peer_key)
    if existing and getattr(existing, "_desktop_principal", None) != desktop_principal:
        raise PermissionError("peer_principal_mismatch")
    if existing:
        state = existing._connection_state() if hasattr(existing, "_connection_state") else str(getattr(existing.pc, "connectionState", "") or "").strip().lower()
        existing_generation = _clean_generation_id(getattr(existing, "generation_id", None))
        generation_changed = bool(
            incoming_generation and existing_generation != incoming_generation
        )
        explicit_fresh_peer = mode == "fresh_peer"
        same_generation_renegotiation = bool(
            incoming_generation
            and existing_generation == incoming_generation
            and mode in {"ice_restart", "renegotiate"}
            and state not in {"failed", "closed"}
        )
        reusable = (
            not generation_changed
            and not explicit_fresh_peer
            # Never grant a previously connected DataChannel a different
            # signaling user's authority by mutating a reused peer in place.
            and getattr(existing, "_verified_owner", None) == verified_owner
            and (
                same_generation_renegotiation
                or bool(getattr(existing, "is_reusable_for_offer", lambda: state in _REUSABLE_CONNECTION_STATES)())
            )
        )
        if reusable:
            state_emitted = existing._set_webspace_id(webspace_id, reason="offer.renegotiate")
            existing._send_ice = send_ice_cb
            existing.browser_session_id = browser_session_key
            existing.client_build_id = build_id
            existing.client_build_version = build_version
            existing._verified_owner = verified_owner
            if incoming_generation:
                existing.generation_id = incoming_generation
            if not state_emitted:
                existing._emit_state_event(reason="offer.renegotiate")
            answer = await existing.handle_offer(offer_sdp, offer_type)
            await _apply_pending_remote_ice(existing)
            if incoming_generation:
                answer["generation_id"] = incoming_generation
            return answer
        _log.info(
            "replacing peer for device=%s peer=%s on new offer state=%s mode=%s generation_changed=%s",
            device_id,
            peer_key,
            state or "unknown",
            mode,
            generation_changed,
        )
        try:
            await asyncio.wait_for(existing.close(), timeout=_REPLACE_CLOSE_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            _log.warning(
                "timed out closing stale peer for device=%s state=%s; continuing replacement",
                device_id,
                state or "unknown",
            )
        except Exception:
            _log.warning(
                "failed closing stale peer for device=%s state=%s; continuing replacement",
                device_id,
                state or "unknown",
                exc_info=True,
            )

    # aiortc generates an ephemeral DTLS certificate in RTCPeerConnection's
    # constructor. Keep that CPU-heavy crypto work off the channel owner loop.
    from adaos.services.webrtc.ice import native_configuration
    managed_ice = await native_configuration(peer_key, incoming_generation or "")
    peer_options = {"ice_configuration": managed_ice} if managed_ice is not None else {}
    peer = await run_runtime_interactive(
        HubPeer,
        device_id,
        webspace_id,
        send_ice_cb,
        incoming_generation,
        **peer_options,
    )
    # Assign after construction to preserve compatibility with embedders and
    # tests that provide a legacy HubPeer factory without the new keyword.
    peer.peer_id = peer_key
    peer.browser_session_id = browser_session_key
    peer.client_build_id = build_id
    peer.client_build_version = build_version
    # This identity comes from the authenticated signaling connection, never
    # from SDP, device IDs or DataChannel message bodies. Device-only peers
    # deliberately retain None and cannot borrow the node owner's AI account.
    peer._verified_owner = verified_owner
    peer._desktop_principal = desktop_principal
    _peers[peer_key] = peer
    _log.info(
        "accepted peer device=%s peer=%s browser_session=%s webspace=%s build=%s version=%s",
        device_id,
        peer_key,
        browser_session_key or "-",
        webspace_id,
        build_id or "-",
        build_version or "-",
    )
    peer._emit_state_event(reason="offer.accepted")
    answer = await peer.handle_offer(offer_sdp, offer_type)
    await _apply_pending_remote_ice(peer)
    if incoming_generation:
        answer["generation_id"] = incoming_generation
    return answer


async def handle_remote_ice(
    device_id: str,
    candidate: dict[str, Any] | None,
    generation_id: str | None = None,
    peer_id: str | None = None,
    desktop_principal=None,
) -> None:
    """Called from ``gateway_ws.py`` when browser sends ``rtc.ice``."""
    incoming_generation = _clean_generation_id(generation_id)
    peer_key = str(peer_id or device_id or "unknown").strip()[:160] or "unknown"
    peer = _peers.get(peer_key)
    if peer and getattr(peer, "_desktop_principal", None) != desktop_principal:
        raise PermissionError("peer_principal_mismatch")
    if not peer:
        if incoming_generation and candidate:
            _queue_pending_remote_ice(peer_key, incoming_generation, candidate)
            _log.debug(
                "rtc.ice buffered before offer device=%s peer=%s generation=%s",
                device_id,
                peer_key,
                incoming_generation,
            )
            return
        _log.debug("rtc.ice for unknown device=%s peer=%s (ignored)", device_id, peer_key)
        return
    peer_generation = _clean_generation_id(getattr(peer, "generation_id", None))
    if incoming_generation and peer_generation != incoming_generation:
        _log.debug(
            "stale rtc.ice ignored device=%s peer=%s generation=%s active_generation=%s",
            device_id,
            peer_key,
            incoming_generation,
            peer_generation,
        )
        return
    await peer.add_ice_candidate(candidate or {})


async def close_peers_for_webspace(
    webspace_id: str,
    *,
    reason: str = "webspace_reload",
) -> int:
    key = str(webspace_id or "").strip() or "default"
    # A desktop reset/delete releases its bindings, preserving the peer and
    # independent rooms/media. Callers historically named this close_peers.
    closed = 0
    for peer in list(_peers.values()):
        for label, (channel, adapter, task) in list(peer._desktop_channels.items()):
            if adapter.path != key:
                continue
            adapter.close()
            peer._close_data_channel(channel)
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
            closed += 1
    return closed


def webrtc_peer_snapshot(*, now_ts: float | None = None) -> dict[str, Any]:
    now = time.time() if now_ts is None else float(now_ts)
    stale_peers = [
        peer
        for peer in list(_peers.values())
        if hasattr(peer, "is_stale") and bool(peer.is_stale(now_ts=now))
    ]
    for peer in stale_peers:
        peer_key = str(getattr(peer, "peer_id", None) or getattr(peer, "device_id", "")).strip()
        if _peers.get(peer_key) is peer:
            del _peers[peer_key]
        schedule_close = getattr(peer, "_schedule_close", None)
        if callable(schedule_close):
            try:
                schedule_close(reason="stale_peer_prune", delay=0.0)
            except Exception:
                _log.debug(
                    "failed to schedule stale peer prune device=%s",
                    getattr(peer, "device_id", "unknown"),
                    exc_info=True,
                )
    peers: list[dict[str, Any]] = []
    connection_states: dict[str, int] = {}
    open_events_channels = 0
    open_yjs_channels = 0
    incoming_audio_tracks = 0
    incoming_video_tracks = 0
    loopback_audio_tracks = 0
    loopback_video_tracks = 0
    for peer_id, peer in list(_peers.items()):
        state = peer._connection_state() if hasattr(peer, "_connection_state") else str(getattr(peer.pc, "connectionState", "") or "unknown").strip().lower() or "unknown"
        connection_states[state] = int(connection_states.get(state) or 0) + 1

        events_state = peer._events_state() if hasattr(peer, "_events_state") else str(getattr(getattr(peer, "_events_channel", None), "readyState", "") or "missing").strip().lower() or "missing"
        yjs_state = peer._yjs_state() if hasattr(peer, "_yjs_state") else str(getattr(getattr(peer, "_yjs_channel", None), "readyState", "") or "missing").strip().lower() or "missing"
        if events_state == "open":
            open_events_channels += 1
        if yjs_state == "open":
            open_yjs_channels += 1
        incoming = peer._incoming_tracks if isinstance(getattr(peer, "_incoming_tracks", None), dict) else {}
        loopback = peer._loopback_tracks if isinstance(getattr(peer, "_loopback_tracks", None), dict) else {}
        peer_incoming_audio = sum(
            1
            for item in incoming.values()
            if isinstance(item, dict)
            and str(item.get("kind") or "") == "audio"
            and str(item.get("ready_state") or "live") != "ended"
        )
        peer_incoming_video = sum(
            1
            for item in incoming.values()
            if isinstance(item, dict)
            and str(item.get("kind") or "") == "video"
            and str(item.get("ready_state") or "live") != "ended"
        )
        peer_loopback_audio = sum(
            1
            for item in loopback.values()
            if isinstance(item, dict) and str(item.get("kind") or "") == "audio"
        )
        peer_loopback_video = sum(
            1
            for item in loopback.values()
            if isinstance(item, dict) and str(item.get("kind") or "") == "video"
        )
        incoming_audio_tracks += peer_incoming_audio
        incoming_video_tracks += peer_incoming_video
        loopback_audio_tracks += peer_loopback_audio
        loopback_video_tracks += peer_loopback_video
        peers.append(
            {
                "device_id": str(getattr(peer, "device_id", "") or ""),
                "peer_id": peer_id,
                "desktop_channels": sorted({binding[1].path for binding in getattr(peer, "_desktop_channels", {}).values()}),
                "webspace_id": str(getattr(peer, "webspace_id", "") or ""),
                "generation_id": _clean_generation_id(getattr(peer, "generation_id", None)),
                "browser_session_id": str(getattr(peer, "browser_session_id", "") or "") or None,
                "client_build_id": str(getattr(peer, "client_build_id", "") or "") or None,
                "client_build_version": str(getattr(peer, "client_build_version", "") or "") or None,
                "connection_state": state,
                "events_channel_state": events_state,
                "yjs_channel_state": yjs_state,
                "incoming_audio_tracks": peer_incoming_audio,
                "incoming_video_tracks": peer_incoming_video,
                "loopback_audio_tracks": peer_loopback_audio,
                "loopback_video_tracks": peer_loopback_video,
                "media_track_total": peer_incoming_audio + peer_incoming_video,
                "remote_ice_candidate_count": int(
                    getattr(peer, "_remote_ice_candidate_count", 0) or 0
                ),
                "remote_ice_candidate_types": dict(
                    getattr(peer, "_remote_ice_candidate_types", {}) or {}
                ),
            }
        )
    _prune_pending_remote_ice(now=now)
    return {
        "peer_total": len(peers),
        "connected_peers": int(connection_states.get("connected") or 0),
        "connecting_peers": int(connection_states.get("connecting") or 0),
        "open_events_channels": open_events_channels,
        "open_yjs_channels": open_yjs_channels,
        "incoming_audio_tracks": incoming_audio_tracks,
        "incoming_video_tracks": incoming_video_tracks,
        "loopback_audio_tracks": loopback_audio_tracks,
        "loopback_video_tracks": loopback_video_tracks,
        "connection_states": connection_states,
        "pruned_stale_peers": len(stale_peers),
        "pending_remote_ice_generations": len(_pending_remote_ice),
        "pending_remote_ice_candidates": sum(
            len(entries) for entries in _pending_remote_ice.values()
        ),
        "peers": peers,
        "updated_at": now,
    }
