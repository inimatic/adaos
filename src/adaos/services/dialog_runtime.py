from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import re
import threading
import time
from typing import Any, Callable, Mapping

from adaos.services import conversation_links, conversation_store
from adaos.services.eventbus import emit as bus_emit


@dataclass
class DialogChannelState:
    webspace_id: str
    channel_id: str
    owner: str
    default_skill: str
    default_tool: str
    conversation_id: str
    active_agent_id: str | None = None
    active_agent_label: str | None = None
    active_agent_owner: str | None = None
    active_agent_kind: str | None = None
    active_agent_gender: str | None = None
    active_agent_voice: str | None = None
    active_agent_icon: str | None = None
    active_agent_avatar_ref: str | None = None
    route_id: str | None = None
    source_request_id: str | None = None
    activated_at: float = 0.0
    updated_at: float = 0.0
    ttl_s: float | None = None
    focus_scope_ref: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DialogFrameState:
    webspace_id: str
    frame_id: str
    kind: str = "slot_collection"
    state: str = "collecting"
    owner: str | None = None
    conversation_id: str | None = None
    slots: dict[str, Any] | None = None
    required_slots: tuple[str, ...] = ()
    validation: dict[str, Any] | None = None
    policy: dict[str, Any] | None = None
    updated_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["slots"] = dict(self.slots or {})
        data["validation"] = dict(self.validation or {})
        data["policy"] = dict(self.policy or {})
        return data


_LOCK = threading.RLock()
_ACTIVE_BY_WEBSPACE: dict[str, DialogChannelState] = {}
_FRAMES_BY_WEBSPACE: dict[str, DialogFrameState] = {}

_EXIT_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE | re.UNICODE)
    for pattern in (
        r"^\s*(?:stop|exit|general|back to general)\s*[.!?]*\s*$",
        r"^\s*(?:\u0441\u0442\u043e\u043f|\u0445\u0432\u0430\u0442\u0438\u0442)\s+(?:\u0440\u0430\u0437\u0433\u043e\u0432\u043e\u0440|\u0434\u0438\u0430\u043b\u043e\u0433)\s*[.!?]*\s*$",
        r"^\s*(?:\u0437\u0430\u043a\u043e\u043d\u0447\u0438|\u0437\u0430\u0432\u0435\u0440\u0448\u0438)\s+(?:\u0440\u0430\u0437\u0433\u043e\u0432\u043e\u0440|\u0434\u0438\u0430\u043b\u043e\u0433)\s*[.!?]*\s*$",
        r"^\s*(?:\u0432\u0435\u0440\u043d\u0438\u0441\u044c\s+)?\u0432\s+(?:\u043e\u0431\u0449\u0438\u0439|general)(?:\s+\u043a\u0430\u043d\u0430\u043b|\s+\u0440\u0435\u0436\u0438\u043c)?\s*[.!?]*\s*$",
    )
)
_REPAIR_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "cancel",
        tuple(
            re.compile(pattern, re.IGNORECASE | re.UNICODE)
            for pattern in (
                r"^\s*(?:cancel|never mind|forget it)\s*[.!?]*\s*$",
                r"^\s*(?:\u043e\u0442\u043c\u0435\u043d\u0438|\u043d\u0435\s+ надо|\u0437\u0430\u0431\u0443\u0434\u044c)\s*[.!?]*\s*$",
            )
        ),
    ),
    (
        "resume",
        tuple(
            re.compile(pattern, re.IGNORECASE | re.UNICODE)
            for pattern in (
                r"\b(?:resume|continue|go on)\b",
                r"(?:\u043f\u0440\u043e\u0434\u043e\u043b\u0436\u0438|\u0432\u0435\u0440\u043d\u0435\u043c\u0441\u044f)",
            )
        ),
    ),
    (
        "interruption",
        tuple(
            re.compile(pattern, re.IGNORECASE | re.UNICODE)
            for pattern in (
                r"\b(?:wait|pause|hold on)\b",
                r"(?:\u043f\u043e\u0434\u043e\u0436\u0434\u0438|\u043f\u0430\u0443\u0437\u0430|\u0441\u0442\u043e\u043f)",
            )
        ),
    ),
    (
        "correction",
        tuple(
            re.compile(pattern, re.IGNORECASE | re.UNICODE)
            for pattern in (
                r"\b(?:correction|I meant|not that|actually)\b",
                r"(?:\u0438\u0441\u043f\u0440\u0430\u0432\u044c|\u044f\s+\u0438\u043c\u0435\u043b|\u043d\u0435\s+то|точнее)",
            )
        ),
    ),
    (
        "parameter_change",
        tuple(
            re.compile(pattern, re.IGNORECASE | re.UNICODE)
            for pattern in (
                r"\b(?:change|set|use instead)\b",
                r"(?:\u0438\u0437\u043c\u0435\u043d\u0438|\u043f\u043e\u043c\u0435\u043d\u044f\u0439|\u0432\u043c\u0435\u0441\u0442\u043e)",
            )
        ),
    ),
)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _webspace_id(value: str | None) -> str:
    return _clean(value) or "default"


def _target_owner(target: str) -> str:
    skill, _, _tool = _clean(target).partition(".")
    return f"skill:{skill}" if skill else ""


def _split_tool_reference(value: Any, *, fallback_skill: str, fallback_tool: str) -> tuple[str, str]:
    token = _clean(value)
    if "." in token:
        skill, _, tool = token.partition(".")
        return _clean(skill) or fallback_skill, _clean(tool) or fallback_tool
    if token:
        return fallback_skill, token
    return fallback_skill, fallback_tool


def _active_state(state: DialogChannelState, *, now: float | None = None) -> bool:
    if state.ttl_s is None:
        return True
    current = time.time() if now is None else float(now)
    return current - float(state.updated_at or state.activated_at or 0.0) <= float(state.ttl_s)


def reset_all() -> None:
    with _LOCK:
        _ACTIVE_BY_WEBSPACE.clear()
        _FRAMES_BY_WEBSPACE.clear()
    try:
        conversation_store.clear_dialog_frame()
    except Exception:
        pass


def transport_focus_scope(webspace_id: str | None, meta: Mapping[str, Any] | None) -> str | None:
    """Core-derived scope, never a caller-selected focus ID or shared desktop tab.

    Message/update IDs deliberately do not participate: consecutive turns keep
    their selection. A changed binding, actor, bot, subnet or topic is separate.
    """
    metadata = meta or {}
    transport = _clean(metadata.get("io_type"))
    if transport not in {"telegram", "max"}:
        return None
    identity = [_clean(metadata.get(key)) for key in ("hub_id", "bot_id", "chat_id", "user_id")]
    if any(not value or len(value) > 256 for value in identity):
        raise ValueError("transport dialog focus requires exact Hub/bot/chat/actor identity")
    raw = [_webspace_id(webspace_id), transport, *identity,
           _clean(metadata.get("binding_id")), _clean(metadata.get("transport_thread_id"))]
    return "dialog-focus:" + hashlib.sha256(json.dumps(raw, ensure_ascii=True).encode()).hexdigest()


def get_active_channel(webspace_id: str | None, *, scope_meta: Mapping[str, Any] | None = None) -> DialogChannelState | None:
    ws = _webspace_id(webspace_id)
    try:
        scope = transport_focus_scope(ws, scope_meta)
    except ValueError:
        return None  # Incomplete legacy input cannot borrow the desktop's agent.
    if scope:
        # The owning Core table survives process restart; another surface never
        # supplies a fallback selection for this recipient scope.
        saved = conversation_store.get_transport_dialog_focus(scope, ws)
        if not saved:
            return None
        state = DialogChannelState(**saved)
        if state.focus_scope_ref != scope or not _active_state(state):
            return None
        return state
    with _LOCK:
        state = _ACTIVE_BY_WEBSPACE.get(ws)
        if state is None:
            return None
        if not _active_state(state):
            _ACTIVE_BY_WEBSPACE.pop(ws, None)
            return None
        return DialogChannelState(**state.as_dict())


def activate_channel(
    *,
    webspace_id: str,
    channel_id: str,
    owner: str,
    default_skill: str,
    default_tool: str,
    conversation_id: str | None = None,
    active_agent_id: str | None = None,
    active_agent_label: str | None = None,
    active_agent_owner: str | None = None,
    active_agent_kind: str | None = None,
    active_agent_gender: str | None = None,
    active_agent_voice: str | None = None,
    active_agent_icon: str | None = None,
    active_agent_avatar_ref: str | None = None,
    route_id: str | None = None,
    source_request_id: str | None = None,
    ttl_s: float | None = None,
    bus: Any | None = None,
    source: str = "dialog.runtime",
    scope_meta: Mapping[str, Any] | None = None,
) -> DialogChannelState:
    now = time.time()
    ws = _webspace_id(webspace_id)
    scope = transport_focus_scope(ws, scope_meta)
    if channel_id == conversation_links.BUILDER_CHANNEL_ID and owner == conversation_links.BUILDER_OWNER:
        conversation_id = conversation_links.builder_conversation_id(ws, _clean(conversation_id))
    state = DialogChannelState(
        webspace_id=ws,
        channel_id=_clean(channel_id) or "general",
        owner=_clean(owner),
        default_skill=_clean(default_skill),
        default_tool=_clean(default_tool),
        conversation_id=_clean(conversation_id) or f"conv.{ws}.{_clean(channel_id) or 'general'}",
        active_agent_id=_clean(active_agent_id) or None,
        active_agent_label=_clean(active_agent_label) or None,
        active_agent_owner=_clean(active_agent_owner) or None,
        active_agent_kind=_clean(active_agent_kind) or None,
        active_agent_gender=_clean(active_agent_gender) or None,
        active_agent_voice=_clean(active_agent_voice) or None,
        active_agent_icon=_clean(active_agent_icon) or None,
        active_agent_avatar_ref=_clean(active_agent_avatar_ref) or None,
        route_id=_clean(route_id) or None,
        source_request_id=_clean(source_request_id) or None,
        activated_at=now,
        updated_at=now,
        ttl_s=ttl_s,
        focus_scope_ref=scope,
    )
    if scope:
        conversation_store.put_transport_dialog_focus(state.as_dict())
    else:
        with _LOCK:
            _ACTIVE_BY_WEBSPACE[ws] = state
    if bus is not None:
        bus_emit(bus, "dialog.channel.activated", state.as_dict(), source=source)
    return DialogChannelState(**state.as_dict())


def restore_channel_if_current(
    *, webspace_id: str, selection_is_current: Callable[[], bool], **channel: Any
) -> DialogChannelState | None:
    """Recheck a cold desktop selection at the point it enters the live routing cache."""
    with _LOCK:
        active = get_active_channel(webspace_id)
        if active is not None or not selection_is_current():
            return active
        return activate_channel(webspace_id=webspace_id, **channel)


def deactivate_channel(
    *,
    webspace_id: str,
    channel_id: str | None = None,
    bus: Any | None = None,
    source: str = "dialog.runtime",
    reason: str = "explicit_exit",
    scope_meta: Mapping[str, Any] | None = None,
) -> DialogChannelState | None:
    ws = _webspace_id(webspace_id)
    try:
        scope = transport_focus_scope(ws, scope_meta)
    except ValueError:
        return None
    if scope:
        removed = get_active_channel(ws, scope_meta=scope_meta)
        if removed is None or channel_id and removed.channel_id != channel_id:
            return None
        conversation_store.clear_transport_dialog_focus(scope)
        if bus is not None:
            bus_emit(bus, "dialog.channel.deactivated", {**removed.as_dict(), "reason": reason}, source=source)
        return removed
    with _LOCK:
        state = _ACTIVE_BY_WEBSPACE.get(ws)
        if state is None:
            return None
        if channel_id and state.channel_id != channel_id:
            return None
        removed = _ACTIVE_BY_WEBSPACE.pop(ws, None)
    if removed is not None and bus is not None:
        payload = removed.as_dict()
        payload["reason"] = reason
        bus_emit(bus, "dialog.channel.deactivated", payload, source=source)
    return DialogChannelState(**removed.as_dict()) if removed is not None else None


def is_exit_text(text: str) -> bool:
    value = _clean(text)
    if not value:
        return False
    return any(pattern.search(value) for pattern in _EXIT_PATTERNS)


def repair_state_for_input(text: str, meta: Mapping[str, Any] | None = None) -> str:
    explicit = _clean((meta or {}).get("dialog_repair_state") or (meta or {}).get("repair_state"))
    if explicit:
        return explicit
    value = _clean(text)
    if not value:
        return "no_input"
    reason = _clean((meta or {}).get("reason"))
    if reason in {"low_confidence", "rasa_low_confidence", "no_intent_mapping", "no_match"}:
        return "no_match"
    if _clean((meta or {}).get("disambiguation")):
        return "disambiguation"
    for state, patterns in _REPAIR_PATTERNS:
        if any(pattern.search(value) for pattern in patterns):
            return state
    return "none"


def set_active_frame(
    *,
    webspace_id: str,
    frame_id: str,
    kind: str = "slot_collection",
    owner: str | None = None,
    conversation_id: str | None = None,
    slots: Mapping[str, Any] | None = None,
    required_slots: tuple[str, ...] | list[str] = (),
    validation: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
    state: str = "collecting",
) -> DialogFrameState:
    ws = _webspace_id(webspace_id)
    frame = DialogFrameState(
        webspace_id=ws,
        frame_id=_clean(frame_id) or f"frame.{ws}",
        kind=_clean(kind) or "slot_collection",
        state=_clean(state) or "collecting",
        owner=_clean(owner) or None,
        conversation_id=_clean(conversation_id) or None,
        slots=dict(slots or {}),
        required_slots=tuple(_clean(item) for item in required_slots if _clean(item)),
        validation=dict(validation or {}),
        policy=dict(policy or {}),
        updated_at=time.time(),
    )
    with _LOCK:
        _FRAMES_BY_WEBSPACE[ws] = frame
    try:
        conversation_store.upsert_dialog_frame(
            webspace_id=frame.webspace_id,
            frame_id=frame.frame_id,
            kind=frame.kind,
            state=frame.state,
            owner=frame.owner,
            conversation_id=frame.conversation_id,
            slots=frame.slots,
            required_slots=frame.required_slots,
            validation=frame.validation,
            policy=frame.policy,
            updated_at=frame.updated_at,
        )
    except Exception:
        pass
    return DialogFrameState(**frame.as_dict())


def get_active_frame(webspace_id: str | None) -> DialogFrameState | None:
    ws = _webspace_id(webspace_id)
    with _LOCK:
        frame = _FRAMES_BY_WEBSPACE.get(ws)
        if frame is not None:
            return DialogFrameState(**frame.as_dict())
    try:
        row = conversation_store.get_dialog_frame(ws)
    except Exception:
        row = None
    if not isinstance(row, Mapping):
        return None
    restored = DialogFrameState(
        webspace_id=ws,
        frame_id=_clean(row.get("frame_id")) or f"frame.{ws}",
        kind=_clean(row.get("kind")) or "slot_collection",
        state=_clean(row.get("state")) or "collecting",
        owner=_clean(row.get("owner")) or None,
        conversation_id=_clean(row.get("conversation_id")) or None,
        slots=dict(row.get("slots") or {}),
        required_slots=tuple(_clean(item) for item in row.get("required_slots") or () if _clean(item)),
        validation=dict(row.get("validation") or {}),
        policy=dict(row.get("policy") or {}),
        updated_at=float(row.get("updated_at") or time.time()),
    )
    with _LOCK:
        _FRAMES_BY_WEBSPACE[ws] = restored
    return DialogFrameState(**restored.as_dict())


def clear_active_frame(webspace_id: str | None) -> DialogFrameState | None:
    ws = _webspace_id(webspace_id)
    with _LOCK:
        frame = _FRAMES_BY_WEBSPACE.pop(ws, None)
    if frame is None:
        frame = get_active_frame(ws)
        with _LOCK:
            _FRAMES_BY_WEBSPACE.pop(ws, None)
    try:
        conversation_store.clear_dialog_frame(ws)
    except Exception:
        pass
    return DialogFrameState(**frame.as_dict()) if frame is not None else None


def apply_frame_input(
    *,
    webspace_id: str,
    text: str,
    slot: str | None = None,
) -> DialogFrameState | None:
    frame = get_active_frame(webspace_id)
    if frame is None:
        return None
    slots = dict(frame.slots or {})
    target_slot = _clean(slot)
    if not target_slot:
        target_slot = next((item for item in frame.required_slots if not _clean(slots.get(item))), "")
    if target_slot:
        slots[target_slot] = text
    missing = [item for item in frame.required_slots if not _clean(slots.get(item))]
    state = "collecting" if missing else "validating"
    validation = {**dict(frame.validation or {}), "missing_slots": missing}
    return set_active_frame(
        webspace_id=frame.webspace_id,
        frame_id=frame.frame_id,
        kind=frame.kind,
        owner=frame.owner,
        conversation_id=frame.conversation_id,
        slots=slots,
        required_slots=frame.required_slots,
        validation=validation,
        policy=frame.policy,
        state=state,
    )


def apply_tool_result(
    result: Any,
    *,
    webspace_id: str,
    target: str,
    raw_meta: Mapping[str, Any] | None = None,
    payload_meta: Mapping[str, Any] | None = None,
    bus: Any | None = None,
    source: str = "dialog.runtime",
) -> DialogChannelState | None:
    if not isinstance(result, Mapping) or result.get("ok") is False:
        return None
    dialog = result.get("dialog") if isinstance(result.get("dialog"), Mapping) else None
    if dialog is None:
        return None

    meta: dict[str, Any] = {}
    if isinstance(raw_meta, Mapping):
        meta.update(dict(raw_meta))
    if isinstance(payload_meta, Mapping):
        meta.update(dict(payload_meta))

    state = _clean(dialog.get("state") or dialog.get("status") or "active").lower()
    channel_id = _clean(dialog.get("dialog_channel_id") or dialog.get("channel_id") or meta.get("dialog_channel_id"))
    if state in {"inactive", "closed", "exit", "deactivated"}:
        return deactivate_channel(
            webspace_id=webspace_id,
            channel_id=channel_id or None,
            bus=bus,
            source=source,
            reason=state,
            scope_meta=meta,
        )
    if state not in {"active", "open", "started"}:
        return None

    target_skill, _, target_tool = _clean(target).partition(".")
    fallback_skill = target_skill or _clean(dialog.get("default_skill"))
    fallback_tool = target_tool or _clean(dialog.get("default_tool")) or "talk"
    default_skill, default_tool = _split_tool_reference(
        dialog.get("default_tool_ref") or dialog.get("default_tool"),
        fallback_skill=fallback_skill,
        fallback_tool=fallback_tool,
    )
    owner = _clean(dialog.get("owner")) or _target_owner(target)
    ttl_raw = dialog.get("ttl_s")
    ttl_s = float(ttl_raw) if isinstance(ttl_raw, (int, float)) and float(ttl_raw) > 0 else None
    active_agent = dialog.get("active_agent") if isinstance(dialog.get("active_agent"), Mapping) else {}
    return activate_channel(
        webspace_id=webspace_id,
        channel_id=channel_id or "conversational",
        owner=owner,
        default_skill=default_skill,
        default_tool=default_tool,
        conversation_id=_clean(dialog.get("conversation_id")) or None,
        active_agent_id=_clean(dialog.get("active_agent_id") or result.get("active_character")) or None,
        active_agent_label=_clean(
            dialog.get("active_agent_label")
            or dialog.get("active_agent_name")
            or active_agent.get("label")
            or active_agent.get("name")
        )
        or None,
        active_agent_owner=_clean(active_agent.get("owner") or dialog.get("active_agent_owner") or owner) or None,
        active_agent_kind=_clean(active_agent.get("kind") or dialog.get("active_agent_kind")) or None,
        active_agent_gender=_clean(active_agent.get("gender") or dialog.get("active_agent_gender")) or None,
        active_agent_voice=_clean(
            active_agent.get("voice")
            or dialog.get("active_agent_voice")
            or (
                active_agent.get("voice_profile", {}).get("voice")
                if isinstance(active_agent.get("voice_profile"), Mapping)
                else None
            )
        )
        or None,
        active_agent_icon=_clean(
            active_agent.get("icon")
            or dialog.get("active_agent_icon")
            or dialog.get("agent_icon")
        )
        or None,
        active_agent_avatar_ref=_clean(
            active_agent.get("avatar_ref")
            or active_agent.get("avatar")
            or dialog.get("active_agent_avatar_ref")
            or dialog.get("agent_avatar_ref")
        )
        or None,
        route_id=_clean(meta.get("route_id") or meta.get("route")) or None,
        source_request_id=_clean(meta.get("request_id")) or None,
        ttl_s=ttl_s,
        bus=bus,
        source=source,
        scope_meta=meta,
    )


def resolve_followup_action(
    *,
    webspace_id: str,
    text: str,
    route_id: str | None = None,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    state = get_active_channel(webspace_id, scope_meta=meta)
    if state is None:
        return None
    route = _clean(route_id or (meta or {}).get("route_id") or (meta or {}).get("route"))
    if route and state.route_id and route != state.route_id:
        return None
    builder_turn = state.channel_id == "builder" and state.owner == conversation_links.BUILDER_OWNER
    repair_state = "none" if builder_turn else repair_state_for_input(text, meta)
    if not builder_turn and is_exit_text(text):
        return {
            "kind": "exit",
            "channel": state.as_dict(),
            "message": "\u0412\u0435\u0440\u043d\u0443\u043b\u0441\u044f \u0432 \u043e\u0431\u0449\u0438\u0439 \u0440\u0435\u0436\u0438\u043c.",
            "repair_state": "cancel" if repair_state == "cancel" else "none",
        }
    frame = None if state.focus_scope_ref else get_active_frame(webspace_id)
    if frame is not None and repair_state == "cancel":
        clear_active_frame(webspace_id)
    action_meta = dict(meta or {})
    action_meta.setdefault("dialog_channel_id", state.channel_id)
    action_meta.setdefault("conversation_id", state.conversation_id)
    action_meta.setdefault("conversation_owner", state.owner)
    if repair_state != "none":
        action_meta.setdefault("dialog_repair_state", repair_state)
    if frame is not None:
        action_meta.setdefault("dialog_frame_id", frame.frame_id)
        action_meta.setdefault("dialog_frame_state", frame.state)
        action_meta.setdefault("dialog_frame_kind", frame.kind)
    if state.active_agent_id:
        action_meta.setdefault("active_agent_id", state.active_agent_id)
    if state.active_agent_label:
        action_meta.setdefault("active_agent_label", state.active_agent_label)
    if state.active_agent_gender:
        action_meta.setdefault("active_agent_gender", state.active_agent_gender)
    if state.active_agent_voice:
        action_meta.setdefault("active_agent_voice", state.active_agent_voice)
    if state.active_agent_icon:
        action_meta.setdefault("active_agent_icon", state.active_agent_icon)
    if state.active_agent_avatar_ref:
        action_meta.setdefault("active_agent_avatar_ref", state.active_agent_avatar_ref)
    return {
        "kind": "skill_tool",
        "skill": state.default_skill,
        "tool": state.default_tool,
        "channel": state.as_dict(),
        "repair_state": repair_state,
        "frame": frame.as_dict() if frame is not None else None,
        "payload": {
            "text": text,
            "webspace_id": state.webspace_id,
            "_meta": action_meta,
        },
    }
