from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any
import math

from adaos.services.conversation_links import BUILDER_CHANNEL_ID
from adaos.services.builder.prototype_chat_feedback import stash_response_ref


def _voice_chat_projection_is_stale(current: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> bool:
    """Compare one clock at a time; ledger sequence numbers are not timestamps."""
    if not current or not incoming:
        return False
    previous, next_item = current[-1], incoming[-1]
    previous_id = str(previous.get("id") or "").strip()
    if previous_id and previous_id == str(next_item.get("id") or "").strip():
        # The ledger may enrich an optimistic echo or collapse duplicate ids.
        return False

    def number(item: Mapping[str, Any], key: str) -> float:
        try:
            result = float(item.get(key) or 0)
            return result if math.isfinite(result) and result > 0 else 0
        except (TypeError, ValueError, OverflowError):
            return 0

    previous_seq, next_seq = number(previous, "seq"), number(next_item, "seq")
    if previous_seq and next_seq:
        return next_seq < previous_seq
    previous_ts, next_ts = number(previous, "ts"), number(next_item, "ts")
    return bool(previous_ts and next_ts and next_ts < previous_ts)


def _merge_voice_chat_optimistic_message(cached: Mapping[str, Any], message: Mapping[str, Any]) -> dict[str, Any]:
    """Keep one identity per optimistic row, within the explicitly addressed topic."""
    def scope(item: Mapping[str, Any]) -> tuple[str, str]:
        return (str(item.get("conversation_id") or "").strip(),
                str(item.get("thread_id") or item.get("conversation_topic_id") or "").strip())

    addressed = scope(message)
    incoming_id = str(message.get("id") or "").strip()
    rows: list[dict[str, Any]] = []
    indices: dict[str, int] = {}
    dropped_scope = False
    duplicates = 0
    for item in cached.get("messages") or []:
        if not isinstance(item, Mapping):
            continue
        previous_scope = scope(item)
        if any(expected and actual != expected for expected, actual in zip(addressed, previous_scope)):
            dropped_scope = True
            continue
        identity = str(item.get("id") or "").strip()
        if identity and identity in indices:
            rows[indices[identity]] = dict(item)
            duplicates += 1
        else:
            if identity:
                indices[identity] = len(rows)
            rows.append(dict(item))
    replaced = bool(incoming_id and incoming_id in indices)
    try:
        previous_total = int(cached.get("total_message_count") or len(rows))
    except (TypeError, ValueError, OverflowError):
        previous_total = len(rows)
    previous_total = len(rows) if dropped_scope else max(len(rows), previous_total - duplicates)
    if replaced:
        rows[indices[incoming_id]] = dict(message)
    else:
        rows.append(dict(message))
    return {"messages": rows, "total_message_count": max(previous_total + int(not replaced), len(rows))}


try:
    VOICE_CHAT_VISIBLE_TAIL = max(8, min(int(str(os.getenv("ADAOS_VOICE_CHAT_VISIBLE_TAIL") or "24").strip()), 100))
except Exception:
    VOICE_CHAT_VISIBLE_TAIL = 24
VOICE_CHAT_HISTORY_LIMIT = 200
VOICE_CHAT_STREAM_TEXT_MAX_CHARS = 1200
VOICE_CHAT_STREAM_ACTION_JSON_MAX_CHARS = 4096
VOICE_CHAT_STREAM_ACTIONS_MAX = 6
VOICE_CHAT_STREAM_SNAPSHOT_HARD_MAX_BYTES = 65536

try:
    VOICE_CHAT_STREAM_SNAPSHOT_MAX_BYTES = max(
        4096,
        min(
            int(str(os.getenv("ADAOS_VOICE_CHAT_STREAM_SNAPSHOT_MAX_BYTES") or "16384").strip()),
            VOICE_CHAT_STREAM_SNAPSHOT_HARD_MAX_BYTES,
        ),
    )
except Exception:
    VOICE_CHAT_STREAM_SNAPSHOT_MAX_BYTES = 16384

def _truncate_voice_chat_stream_text(value: Any, *, max_chars: int = VOICE_CHAT_STREAM_TEXT_MAX_CHARS) -> str:
    text = str(value or "")
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "…"


def _compact_voice_chat_stream_action(action: Mapping[str, Any]) -> dict[str, Any]:
    compact: dict[str, Any] = {}
    for key in ("id", "label", "title", "icon", "fill", "command", "token"):
        value = action.get(key)
        if value is not None and value != "":
            compact[key] = value
    if action.get("disabled") is True:
        compact["disabled"] = True
    for key in ("params", "action"):
        value = action.get(key)
        if value is None:
            continue
        try:
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:
            continue
        if len(encoded) <= VOICE_CHAT_STREAM_ACTION_JSON_MAX_CHARS:
            compact[key] = value
    return compact


def _compact_voice_output_owner(value: Any) -> dict[str, str] | None:
    """Return the bounded speech sink identity understood by client surfaces."""
    if not isinstance(value, Mapping):
        return None
    kind = value.get("kind")
    endpoint_id = value.get("endpoint_id")
    if not isinstance(kind, str) or not kind.strip():
        return None
    compact = {"kind": kind.strip()[:64]}
    if isinstance(endpoint_id, str) and endpoint_id.strip():
        compact["endpoint_id"] = endpoint_id.strip()[:256]
    label = value.get("label")
    if isinstance(label, str) and label.strip():
        compact["label"] = label.strip()[:160]
    return compact


def _compact_voice_chat_stream_message(item: Mapping[str, Any]) -> dict[str, Any]:
    compact: dict[str, Any] = {}
    # Retain the identity link without exporting the full input context. An
    # overlong/invalid identity is omitted, never silently truncated into a
    # different id. Durable history remains authoritative for full details.
    meta = item.get("_meta")
    source_message_id = item.get("source_message_id") or (meta.get("source_message_id") if isinstance(meta, Mapping) else None)
    if isinstance(source_message_id, str) and source_message_id.strip() and len(source_message_id) <= 240:
        compact["source_message_id"] = source_message_id
    for key in (
        "id",
        "from",
        "ts",
        "seq",
        "conversation_id",
        "dialog_channel_id",
        "thread_id",
        "conversation_topic_id",
        "topic_id",
        "turn_trace_id",
        "active_agent_id",
        "active_agent_label",
        "active_agent_gender",
        "active_agent_voice",
        "active_agent_icon",
        "active_agent_avatar_ref",
        "agent_avatar_ref",
        "recipient_label",
        "origin_label",
        "progress_group_id",
        "progress_phase",
        "progress_status",
        "progress_label",
        "progress_seq",
    ):
        value = item.get(key)
        if value is not None and value != "":
            compact[key] = value
    text = str(item.get("text") or "")
    if compact.get("dialog_channel_id") == BUILDER_CHANNEL_ID:
        compact["text"] = text
        if response_ref := stash_response_ref(item):
            compact["interaction_consumed"] = response_ref
    else:
        compact["text"] = _truncate_voice_chat_stream_text(text)
    voice_output_owner = _compact_voice_output_owner(item.get("voice_output_owner"))
    if voice_output_owner is not None:
        compact["voice_output_owner"] = voice_output_owner
    # Presentation references only: never copy file bytes or arbitrary metadata
    # into the bounded WebIO tail. One message retains one id for all recipients.
    sender = item.get("sender_id")
    if isinstance(sender, str) and sender:
        compact["sender_id"] = sender[:256]
    recipients = item.get("recipient_ids")
    if isinstance(recipients, list):
        compact["recipient_ids"] = list(dict.fromkeys(
            value[:256] for value in recipients[:32] if isinstance(value, str) and value
        ))
    attachments = item.get("attachments")
    if isinstance(attachments, list):
        refs = []
        for attachment in attachments[:20]:
            if not isinstance(attachment, Mapping):
                continue
            ref = attachment.get("ref")
            if not isinstance(ref, str) or not ref.startswith("/api/tools/") or len(ref) > 1024:
                continue
            record = {"ref": ref}
            for field, limit in (("name", 256), ("mime", 128)):
                value = attachment.get(field)
                if isinstance(value, str):
                    record[field] = value[:limit]
            size = attachment.get("size_bytes")
            if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
                record["size_bytes"] = size
            refs.append(record)
        if refs:
            compact["attachments"] = refs
    if isinstance(meta, Mapping):
        compact_meta: dict[str, Any] = {}
        for key in (
            "route_id",
            "dialog_channel_id",
            "dialog_event_kind",
            "canonical_event_kind",
            "input_event_kind",
            "origin",
            "origin_kind",
            "actor_kind",
            "source",
        ):
            value = meta.get(key)
            if isinstance(value, str):
                value = value.strip()
                if value:
                    compact_meta[key] = value[:160]
            elif isinstance(value, (bool, int, float)):
                compact_meta[key] = value
        if compact_meta:
            compact["_meta"] = compact_meta
    actions = item.get("actions")
    if isinstance(actions, list):
        compact_actions = [
            _compact_voice_chat_stream_action(action)
            for action in actions[:VOICE_CHAT_STREAM_ACTIONS_MAX]
            if isinstance(action, Mapping)
        ]
        compact_actions = [action for action in compact_actions if action]
        if compact_actions:
            compact["actions"] = compact_actions
    return compact


def _compact_voice_chat_stream_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        _compact_voice_chat_stream_message(item)
        for item in messages
        if isinstance(item, Mapping)
    ]


def _voice_chat_stream_json_bytes(value: Any) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode(
            "utf-8", errors="replace"
        )
    )


def _bound_voice_chat_stream_messages(
    messages: list[dict[str, Any]],
    *,
    max_bytes: int = VOICE_CHAT_STREAM_SNAPSHOT_MAX_BYTES,
) -> tuple[list[dict[str, Any]], int]:
    """Keep the newest contiguous chat tail within the WebIO payload budget."""
    budget = max(1024, int(max_bytes or VOICE_CHAT_STREAM_SNAPSHOT_MAX_BYTES))
    selected_reversed: list[dict[str, Any]] = []
    used_bytes = 2  # JSON list brackets.
    for source in reversed(messages):
        candidate = dict(source)
        candidate_bytes = _voice_chat_stream_json_bytes(candidate)
        if candidate.get("dialog_channel_id") == BUILDER_CHANNEL_ID:
            # The author must be able to review the same text that Builder
            # signs. Make room for one complete message and page older rows.
            budget = max(budget, min(candidate_bytes + 2, VOICE_CHAT_STREAM_SNAPSHOT_HARD_MAX_BYTES))
        while candidate_bytes > budget - 2 and isinstance(candidate.get("actions"), list) and candidate["actions"]:
            candidate["actions"] = candidate["actions"][:-1]
            if not candidate["actions"]:
                candidate.pop("actions", None)
            candidate_bytes = _voice_chat_stream_json_bytes(candidate)
        if candidate_bytes > budget - 2:
            candidate["text"] = _truncate_voice_chat_stream_text(candidate.get("text"), max_chars=256)
            candidate_bytes = _voice_chat_stream_json_bytes(candidate)
        for field in ("attachments", "recipient_ids"):
            while candidate_bytes > budget - 2 and candidate.get(field):
                candidate[field] = candidate[field][:-1]
                candidate["details_omitted"] = True
                candidate_bytes = _voice_chat_stream_json_bytes(candidate)
        separator_bytes = 1 if selected_reversed else 0
        if selected_reversed and used_bytes + separator_bytes + candidate_bytes > budget:
            break
        selected_reversed.append(candidate)
        used_bytes += separator_bytes + candidate_bytes
        if used_bytes >= budget:
            break
    selected = list(reversed(selected_reversed))
    return selected, max(0, len(messages) - len(selected))

def _voice_chat_yjs_timeout_s() -> float:
    try:
        return max(0.05, min(float(str(os.getenv("ADAOS_VOICE_CHAT_YJS_TIMEOUT_S") or "0.75").strip()), 5.0))
    except Exception:
        return 0.75


def _voice_chat_persist_debounce_s() -> float:
    try:
        return max(0.0, min(float(str(os.getenv("ADAOS_VOICE_CHAT_PERSIST_DEBOUNCE_S") or "0.05").strip()), 5.0))
    except Exception:
        return 0.05


def _voice_chat_persist_failure_backoff_s() -> float:
    try:
        return max(0.0, min(float(str(os.getenv("ADAOS_VOICE_CHAT_PERSIST_FAILURE_BACKOFF_S") or "2.0").strip()), 60.0))
    except Exception:
        return 2.0


def _voice_chat_persist_stream_snapshots_enabled() -> bool:
    return str(os.getenv("ADAOS_VOICE_CHAT_PERSIST_STREAM_SNAPSHOTS") or "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _voice_chat_snapshot_republish_interval_s() -> float:
    try:
        return max(0.0, min(float(str(os.getenv("ADAOS_VOICE_CHAT_SNAPSHOT_REPUBLISH_INTERVAL_S") or "30.0").strip()), 300.0))
    except Exception:
        return 30.0
