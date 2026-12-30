from __future__ import annotations

"""
Chat IO -> canonical dialog bridge.

This helper subscribes to generic io.input envelopes (e.g. from Telegram)
and publishes neutral ``dialog.user_message`` events. RouterService then owns
conversation selection, Builder/channel dispatch, NLU fallback, and response
projection. Transports never invoke Builder or NLU directly.
"""

import logging
import os
from typing import Any, Awaitable, Dict, Mapping, Optional, Tuple

from adaos.services.agent_context import get_ctx
from adaos.services.eventbus import LocalEventBus
from adaos.services import conversation_store
from adaos.services import conversation_interactions
from adaos.services.policy.invocation import verified_invocation
from adaos.domain import Event

_log = logging.getLogger("adaos.chat_io.nlu_bridge")

def _text(value: Any) -> str:
    return str(value or "").strip()


def _extract_text_io_input(env: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str], Dict[str, Any]]:
    """
    Extract (text, explicitly routed webspace_id, transport meta).

    Telegram normally targets the hub's default dialog webspace. A trusted
    bridge may include an explicit ``route.webspace_id``; arbitrary message
    text is never parsed as a webspace identifier.
    """
    # The primary NATS path wraps ChatInputEvent in an IO envelope. The
    # fallback HTTP webhook forwards ChatInputEvent directly. Normalize both
    # representations here so transport failover cannot change dialog
    # semantics or Unicode handling.
    direct_input = _text(env.get("type")) in {"text", "photo"} and bool(_text(env.get("source")))
    payload = env if direct_input else (env.get("payload") or {})
    if not isinstance(payload, Mapping):
        return None, None, {}
    kind = _text(payload.get("type"))
    if kind not in {"text", "photo"}:
        return None, None, {}
    inner = payload.get("payload") or {}
    if not isinstance(inner, Mapping):
        return None, None, {}
    text = inner.get("text") or ""
    if not isinstance(text, str) or (kind == "text" and not text.strip()):
        return None, None, {}

    # Preserve chat routing context so responses can be sent back to the same chat.
    # Envelope schema (from Root/Telegram): payload has bot_id/chat_id/user_id/hub_id,
    # plus optional meta/route blocks.
    source = _text(payload.get("source"))
    bot_id = _text(payload.get("bot_id"))
    hub_id = _text(payload.get("hub_id"))
    chat_id = _text(payload.get("chat_id"))
    user_id = _text(payload.get("user_id"))
    update_id = _text(payload.get("update_id"))
    meta: Dict[str, Any] = {
        key: value
        for key, value in {
            "io_type": source,
            "bot_id": bot_id,
            "hub_id": hub_id,
            "chat_id": chat_id,
            "user_id": user_id,
            "update_id": update_id,
        }.items()
        if value
    }
    if source in {"telegram", "max"} and chat_id:
        meta.update(
            {
                "route_id": source,
                "channel_capability_profile": "limited_chat",
                "channel_capabilities": {
                    "text": True,
                    "compact_status": True,
                    "deterministic_actions": True,
                    "rich_views": False,
                    "deep_links": True,
                },
            }
        )

    env_meta = (
        env.get("meta")
        if not direct_input and isinstance(env.get("meta"), Mapping)
        else {}
    )
    trace_id = _text(env_meta.get("trace_id"))
    if trace_id:
        meta["trace_id"] = trace_id
    event_id = _text(env.get("event_id")) or _text(payload.get("event_id"))
    if event_id:
        meta["transport_event_id"] = event_id
    dedup_key = _text(env.get("dedup_key")) or _text(payload.get("dedup_key")) or ":".join(
        value for value in (source or "telegram", bot_id, chat_id, update_id) if value
    )
    if dedup_key:
        meta["dedup_key"] = dedup_key
        meta["idempotency_key"] = f"transport:{dedup_key}"
    request_id = update_id or event_id
    if request_id:
        meta["request_id"] = f"{source or 'telegram'}:{bot_id or 'bot'}:{chat_id or 'chat'}:{request_id}"

    msg_meta = inner.get("meta") if isinstance(inner.get("meta"), Mapping) else {}
    topic = _text(msg_meta.get("message_thread_id") or msg_meta.get("topic_id"))
    if topic:
        meta["transport_thread_id"] = topic
    msg_id = msg_meta.get("msg_id")
    try:
        if msg_id is not None and str(msg_id).strip():
            meta["reply_to"] = str(msg_id) if source == "max" else int(msg_id)
    except (TypeError, ValueError):
        pass
    if source == "max":
        meta["binding_id"] = _text(msg_meta.get("binding_id"))
    lang = _text(msg_meta.get("lang"))
    if lang:
        meta["lang"] = lang

    route = payload.get("route") if isinstance(payload.get("route"), Mapping) else {}
    if not route and isinstance(env_meta.get("route"), Mapping):
        route = env_meta.get("route")
    if route:
        meta["transport_route"] = {
            key: route.get(key)
            for key in ("via", "alias", "session_id", "webspace_id", "dialog_channel_id")
            if route.get(key) is not None
        }
    webspace_id = _text(route.get("webspace_id")) or _text(env_meta.get("webspace_id")) or None
    dialog_channel_id = _text(route.get("dialog_channel_id")) or _text(env_meta.get("dialog_channel_id"))
    if dialog_channel_id:
        meta["dialog_channel_id"] = dialog_channel_id
    if kind == "photo":
        from adaos.services.conversation_images import ingress_attachments

        attachments = ingress_attachments(inner.get("attachments"), meta.get("idempotency_key", ""))
        if not attachments:
            return None, None, {}
        meta["input_images"] = attachments
    return text.strip(), webspace_id, meta


def _extract_action_io_input(env: Mapping[str, Any]) -> tuple[str | None, dict[str, Any]]:
    direct_input = _text(env.get("type")) == "action" and bool(_text(env.get("source")))
    payload = env if direct_input else (env.get("payload") or {})
    if not isinstance(payload, Mapping) or _text(payload.get("type")) != "action":
        return None, {}
    inner = payload.get("payload") if isinstance(payload.get("payload"), Mapping) else {}
    action = inner.get("action") if isinstance(inner.get("action"), Mapping) else {}
    token = _text(action.get("id") or action.get("token"))
    if not token:
        return None, {}
    source = _text(payload.get("source")) or "chat"
    bot_id = _text(payload.get("bot_id"))
    hub_id = _text(payload.get("hub_id"))
    chat_id = _text(payload.get("chat_id"))
    user_id = _text(payload.get("user_id"))
    update_id = _text(payload.get("update_id"))
    event_id = _text(env.get("event_id")) or _text(payload.get("event_id"))
    dedup_key = _text(env.get("dedup_key")) or _text(payload.get("dedup_key")) or ":".join(
        value for value in (source, bot_id, chat_id, update_id, token) if value
    )
    msg_meta = inner.get("meta") if isinstance(inner.get("meta"), Mapping) else {}
    route = payload.get("route") if isinstance(payload.get("route"), Mapping) else {}
    metadata = {
        "io_type": source,
        "bot_id": bot_id,
        "hub_id": hub_id,
        "chat_id": chat_id,
        "user_id": user_id,
        "update_id": update_id,
        "transport_event_id": event_id,
        "idempotency_key": f"transport:{dedup_key}" if dedup_key else f"transport-action:{token}",
    }
    if route:
        metadata["transport_route"] = {
            key: route.get(key)
            for key in ("via", "alias", "session_id", "webspace_id", "dialog_channel_id")
            if route.get(key) is not None
        }
        if _text(route.get("webspace_id")):
            metadata["webspace_id"] = _text(route.get("webspace_id"))
        if _text(route.get("dialog_channel_id")):
            metadata["dialog_channel_id"] = _text(route.get("dialog_channel_id"))
    msg_id = msg_meta.get("msg_id")
    if source == "max":
        metadata["binding_id"] = _text(msg_meta.get("binding_id"))
        metadata["max_source_message_id"] = _text(msg_id)
        metadata["max_callback_id"] = _text(msg_meta.get("callback_id"))
        metadata["source_message_ref"] = {"transport": source, "bot_id": bot_id,
                                          "chat_id": chat_id, "message_id": _text(msg_id)}
    try:
        if source != "max" and msg_id is not None and str(msg_id).strip():
            source_message_id = int(msg_id)
            metadata["reply_to"] = source_message_id
            metadata["telegram_source_message_id"] = source_message_id
            metadata["source_message_ref"] = {
                "transport": "telegram",
                "bot_id": bot_id,
                "chat_id": chat_id,
                "message_id": str(source_message_id),
            }
    except (TypeError, ValueError):
        pass
    callback_query_id = _text(msg_meta.get("callback_query_id"))
    if callback_query_id:
        metadata["telegram_callback_query_id"] = callback_query_id
    lang = _text(msg_meta.get("lang"))
    if lang:
        metadata["lang"] = lang
    return token, metadata


def _publish_rejected_action(bus: LocalEventBus, *, meta: Mapping[str, Any], reason_code: str) -> None:
    """Fail closed without reinterpreting an interaction token as dialog text."""

    bus.publish(
        Event(
            type="ui.notify",
            source="chat_io.interaction",
            ts=0.0,
            payload={
                "text": "Эта кнопка больше недоступна. Запросите текущее состояние ещё раз.",
                "_meta": {
                    **dict(meta),
                    "route_id": _text(meta.get("io_type")) if _text(meta.get("io_type")) in {"telegram", "max"} else "voice_chat",
                    "reason_code": reason_code,
                    "side_effect_class": "none",
                },
            },
        )
    )


def _bound_conversation_id(webspace_id: str | None, meta: Mapping[str, Any]) -> str:
    """Resolve a conversation eligible for a plain-text action label."""
    ws = _text(webspace_id) or "default"
    requested_channel = _text(meta.get("dialog_channel_id"))
    if requested_channel == "builder" or meta.get("active_agent_id") == "agent:builder_skill:builder":
        return ""
    if meta.get("io_type") in {"telegram", "max"}:
        from adaos.services import dialog_runtime
        if not requested_channel:
            selected = dialog_runtime.get_active_channel(ws, scope_meta=meta)
            return selected.conversation_id if selected is not None and selected.channel_id != "builder" else ""
    if requested_channel:
        channel = conversation_store.get_dialog_channel(ws, requested_channel)
        conversation_id = _text((channel or {}).get("conversation_id"))
        if conversation_id:
            return conversation_id
    active = conversation_store.get_active_dialog_channel(ws)
    return _text((active or {}).get("conversation_id")) if (active or {}).get("channel_id") != "builder" else ""


def register_chat_nlu_bridge(bus: LocalEventBus | None = None) -> None:
    """
    Attach a handler to Telegram input and dispatch canonical dialog messages.
    """
    ctx = get_ctx()
    bus = bus or ctx.bus
    from adaos.services.trial_permission_notifications import CALLBACK_PREFIX, respond_from_messenger, trusted_callback

    async def _on_trial_permission_callback(token: str, meta: Mapping[str, Any], evt: Event) -> None:
        try:
            await respond_from_messenger(ctx, token, meta, source=evt.source)
        except (ValueError, PermissionError):
            _publish_rejected_action(bus, meta=meta, reason_code="trial_permission_button_unavailable")
        # The delivery worker projects the decision onto every proven copy.
        conversation_store.mark_transport_ingress_dispatched(meta["idempotency_key"])

    def _on_io_input(evt: Event) -> Awaitable[None] | None:
        try:
            env = evt.payload or {}
            if not isinstance(env, Mapping):
                return
            action_token, action_meta = _extract_action_io_input(env)
            if action_token:
                trial_callback = action_token.startswith(CALLBACK_PREFIX)
                if trial_callback and not trusted_callback(_text(action_meta.get("io_type")), evt.source):
                    return
                idempotency_key = _text(action_meta.get("idempotency_key"))
                receipt = conversation_store.claim_transport_ingress(
                    idempotency_key=idempotency_key,
                    transport=_text(action_meta.get("io_type")) or "chat",
                    event_id=_text(action_meta.get("transport_event_id")) or None,
                    payload={"action_token": action_token, "meta": action_meta},
                    meta={"source": "chat_io", "policy": "no_automatic_retry"},
                )
                if not receipt.get("claimed"):
                    return
                if trial_callback:
                    return _on_trial_permission_callback(action_token, action_meta, evt)
                try:
                    result = conversation_interactions.submit_action_token(
                        action_token,
                        actor_id=f"transport:{_text(action_meta.get('io_type')) or 'chat'}:{_text(action_meta.get('user_id')) or 'unknown'}",
                        idempotency_key=idempotency_key,
                        metadata=action_meta,
                        transport_verified=trusted_callback(_text(action_meta.get("io_type")), evt.source),
                    )
                except conversation_interactions.ConversationInteractionError:
                    _publish_rejected_action(
                        bus,
                        meta=action_meta,
                        reason_code="interaction_action_unknown_or_expired",
                    )
                    conversation_store.mark_transport_ingress_dispatched(idempotency_key)
                    return
                bus.publish(
                    Event(
                        type="conversation.interaction.responded",
                        source="chat_io.interaction",
                        ts=evt.ts,
                        payload=result,
                    )
                )
                conversation_store.mark_transport_ingress_dispatched(idempotency_key)
                return
            text, webspace_id, meta = _extract_text_io_input(env)
            if text is None:
                return
            transport = _text(meta.get("io_type"))
            user_id = _text(meta.get("user_id"))
            transport_verified = bool(user_id and trusted_callback(transport, evt.source))
            attachments = meta.pop("input_images", [])
            if attachments and not transport_verified:
                return
            if attachments and not text:
                text = "[Image attached]" if any(image["status"] == "ready" for image in attachments) else "[Image unavailable]"
            actor_id = f"transport:{transport or 'chat'}:{user_id or 'unknown'}"
            idempotency_key = _text(meta.get("idempotency_key"))
            if idempotency_key:
                receipt = conversation_store.claim_transport_ingress(
                    idempotency_key=idempotency_key,
                    transport=_text(meta.get("io_type")) or "chat",
                    event_id=_text(env.get("event_id")) or None,
                    payload={"text": text, "webspace_id": webspace_id, "meta": meta,
                             **({"attachments": attachments} if attachments else {})},
                    meta={"source": "chat_io", "policy": "no_automatic_retry"},
                )
                if not receipt.get("claimed"):
                    if receipt.get("conflict"):
                        _log.error("transport idempotency conflict key=%s", idempotency_key)
                    else:
                        _log.info("duplicate transport update suppressed key=%s", idempotency_key)
                    return
            # Defense in depth for older relays which flattened callback_data
            # into the text field.  A token is an authority-bearing action, not
            # natural language, and must never reach Builder Automation/LLM.
            if text.startswith(CALLBACK_PREFIX):
                if idempotency_key:
                    conversation_store.mark_transport_ingress_dispatched(idempotency_key)
                return
            if not attachments and text.startswith("ia:"):
                try:
                    action_result = conversation_interactions.submit_action_token(
                        text,
                        actor_id=actor_id,
                        idempotency_key=idempotency_key or f"transport-raw-action:{text}",
                        metadata={**dict(meta), "legacy_text_action": True},
                        transport_verified=transport_verified,
                    )
                except conversation_interactions.ConversationInteractionError:
                    _publish_rejected_action(
                        bus,
                        meta=meta,
                        reason_code="legacy_text_action_unknown_or_expired",
                    )
                else:
                    bus.publish(
                        Event(
                            type="conversation.interaction.responded",
                            source="chat_io.interaction_legacy_text",
                            ts=evt.ts,
                            payload=action_result,
                        )
                    )
                if idempotency_key:
                    conversation_store.mark_transport_ingress_dispatched(idempotency_key)
                return
            # Some channels support exact label shortcuts. Builder reserves free
            # text for dialogue. Verified button callbacks were handled above.
            if transport_verified:
                # The relay can omit the workspace or use its historical "default"
                # alias. Publish the same address that authorizes the invocation.
                from adaos.services.yjs.webspace import coerce_webspace_id
                webspace_id = coerce_webspace_id(webspace_id)
            conversation_id = _bound_conversation_id(webspace_id, meta) if not attachments else ""
            if conversation_id and bool(dict(meta.get("channel_capabilities") or {}).get("deterministic_actions")):
                action_result = conversation_interactions.submit_exact_action_label(
                    conversation_id,
                    text,
                    actor_id=actor_id,
                    idempotency_key=idempotency_key or f"transport-text-action:{conversation_id}:{text}",
                    metadata=meta,
                    transport_verified=transport_verified,
                )
                if action_result.get("status") == "resolved":
                    bus.publish(
                        Event(
                            type="conversation.interaction.responded",
                            source="chat_io.interaction_text_fallback",
                            ts=evt.ts,
                            payload={
                                "interaction": action_result["interaction"],
                                "response": action_result["response"],
                                "duplicate": bool(action_result.get("duplicate")),
                            },
                        )
                    )
                    if idempotency_key:
                        conversation_store.mark_transport_ingress_dispatched(idempotency_key)
                    return
            try:
                if os.getenv("HUB_TG_DEBUG", "0") == "1" and isinstance(meta, dict) and meta.get("io_type") == "telegram":
                    _log.info(
                        "tg.input received hub_id=%s chat_id=%s text=%r",
                        meta.get("hub_id"),
                        meta.get("chat_id"),
                        text[:200],
                    )
            except Exception:
                pass
            payload: Dict[str, Any] = {"text": text}
            if attachments:
                payload["attachments"] = attachments
            if webspace_id:
                payload["webspace_id"] = webspace_id
            if meta:
                payload["_meta"] = meta
            from adaos.services import dialog_runtime
            addressed = webspace_id if transport_verified else None
            try:
                focus = dialog_runtime.transport_focus_scope(addressed, meta) if addressed else None
            except ValueError:
                focus = None
            with verified_invocation(
                request_id=idempotency_key if transport_verified else None,
                idempotency_key=idempotency_key if transport_verified else None,
                webspace_id=addressed,
                conversation_actor_id=actor_id if transport_verified else None,
                conversation_focus_ref=focus,
            ):
                bus.publish(
                    Event(
                        type="dialog.user_message",
                        source="chat_io." + (transport or "telegram"),
                        ts=evt.ts,
                        payload=payload,
                    )
                )
            if idempotency_key:
                conversation_store.mark_transport_ingress_dispatched(idempotency_key)
        except Exception:
            # Best-effort bridge; do not crash on malformed envelopes.
            return

    # Subscribe to the tg.input.<hub_id> subject emitted by bootstrap.
    bus.subscribe(f"tg.input.{ctx.config.subnet_id}", _on_io_input)
    bus.subscribe(f"max.input.{ctx.config.subnet_id}", _on_io_input)
