"""Reconcile the presentation of a Builder turn without submitting inference."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid

import psutil

from adaos.domain import Event
from adaos.services import (
    conversation_inference as inference,
    conversation_store as store,
)


INTERRUPTION_GRACE_SECONDS = 30
RECEIPT_RETENTION_SECONDS = 7 * 86400


def owns_copy(payload, meta):
    key = payload.get("id")
    inference_id = isinstance(key, str) and key.startswith("m.inference.")
    if (
        meta.get("io_type") not in {"telegram", "max"}
        or not isinstance(key, str)
        or not (inference_id or (meta.get("dialog_channel_id") == "builder" and meta.get("source_message_id")))
        or not store.ensure_schema()
    ):
        return False
    with store._sql().connect(read_only=True) as con:
        # Only the durable worker may choose a personal destination. Later append
        # events cannot change it, even after the delivery receipt has expired.
        return (
            con.execute(
                """SELECT 1 FROM conversation_messages m WHERE m.message_id=?
            AND m.owner='skill:builder_skill' AND m.channel_id='builder' AND
            (EXISTS (SELECT 1 FROM conversation_inference_turns t WHERE t.reply_id=m.message_id AND t.route_json IS NOT NULL)
              OR (? AND json_extract(m.meta_json,'$.io_type') IN ('telegram','max')))""",
                (key, inference_id),
            ).fetchone()
            is not None
        )


def _deliver(bus, route, key, messages, external_id):
    from adaos.services import max_delivery, telegram_delivery

    transport = route["io_type"]
    options = (
        {
            "edit_message_id": int(external_id)
            if transport == "telegram"
            else external_id
        }
        if external_id
        else None
    )
    if transport == "max":
        attempt = max_delivery.queue(
            operation_key=key, target=route, messages=messages, options=options
        )
        receipt = json.loads(attempt.get("receipt_json") or "{}")
    else:
        content = json.dumps([messages, options], sort_keys=True).encode()
        attempt = telegram_delivery.claim_outbound(
            key,
            hub_id=route["hub_id"],
            bot_id=route["bot_id"],
            chat_id=route["chat_id"],
            message_count=len(messages),
            content_digest="sha256:" + hashlib.sha256(content).hexdigest(),
        )
        receipt = attempt.get("receipt") or {}
        if attempt["status"] == "claimed":
            protocol = {
                "delivery_class": "must_not_lose",
                "message_type": "command",
                "flow_id": "hub_root.integration.telegram",
                "operation_key": key,
                "delivery_attempt_id": attempt["attempt_id"],
                "issued_at": time.time(),
                "message_id": "tgmsg:" + hashlib.sha256(key.encode()).hexdigest()[:24],
                "ttl_ms": 600000,
                "authority_epoch": "hub:" + route["hub_id"],
                "receipt_subject": "tg.receipt." + route["hub_id"],
                "stream_id": "hub-integration:telegram:"
                + ":".join(route[k] for k in ("hub_id", "bot_id", "chat_id")),
            }
            target = {k: route[k] for k in ("hub_id", "bot_id", "chat_id")}
            bus.publish(
                Event(
                    type=f"tg.output.{route['bot_id']}.chat.{route['chat_id']}",
                    source="router.dialog.transport",
                    ts=time.time(),
                    payload={
                        "target": target,
                        "messages": messages,
                        "options": options,
                        "_protocol": protocol,
                    },
                )
            )
    ids = receipt.get("external_message_ids") or []
    if (
        attempt["status"] == "delivered"
        and receipt.get("delivered") is True
        and receipt.get("operation_key") == key
        and receipt.get("transport") == transport
        and receipt.get("delivery_attempt_id") == attempt["attempt_id"]
        and len(ids) == len(messages)
        and all(isinstance(item, (int, str)) and str(item) for item in ids)
        and (not external_id or str(ids[0]) == str(external_id))
    ):
        return "delivered", str(ids[0])
    # A missing acknowledgement can represent a send already accepted by the provider.
    # Only an authoritative refusal with zero delivered parts permits a fresh final send.
    if (
        attempt["status"] == "failed"
        and receipt.get("delivered") is False
        and receipt.get("external_message_ids") == []
    ):
        return "failed", None
    return "waiting", None


def _abandoned(row):
    if not row["pid"]:
        return True
    try:
        return int(psutil.Process(row["pid"]).create_time() * 1000) != row["birth"]
    except psutil.NoSuchProcess:
        return True
    except psutil.AccessDenied:
        return False


def _recovery_reply(row, human, message):
    from adaos.services import conversation_response

    conversation_response.materialize_response(
        {
            "message_id": row["reply_id"],
            "message": message,
            "content": [{"type": "text", "text": message}],
        },
        webspace_id=human["webspace_id"],
        conversation_id=human["conversation_id"],
        channel_id=human["dialog_channel_id"],
        thread_id=human.get("thread_id"),
        owner="skill:builder_skill",
        actor_id=human.get("active_agent_id"),
        route_id="voice_chat",
        meta={
            "source_message_id": row["source_id"],
            "response_idempotency_key": row["reply_id"],
        },
        source="conversation.inference.recovery",
        publish_chat_event=False,
    )


def _existing_alias_reply(human, message):
    """Find a pre-migration Router answer to this exact verified turn, keeping its ledger ID."""
    from adaos.services.conversation_links import BUILDER_CONVERSATION_ID
    from adaos.services.conversation_response import _response_idempotency_key

    meta = human.get("_meta") or {}
    trace, request = human.get("turn_trace_id"), meta.get("request_id")
    if not trace or not request or human["conversation_id"] != BUILDER_CONVERSATION_ID:
        return None
    response_key = _response_idempotency_key(meta={}, request_id=request, turn_trace_id=trace)
    with store._sql().connect(read_only=True) as con:
        found = con.execute(
            """SELECT m.message_id FROM conversation_messages h JOIN conversation_messages m
                   ON m.conversation_id=h.conversation_id AND m.idempotency_key=?
               WHERE h.message_id=? AND h.role='user' AND h.redaction_state='active'
                 AND json_extract(h.payload_json,'$.conversation_id')=h.conversation_id||'.'||h.webspace_id
                 AND m.role='hub' AND m.owner=h.owner AND m.channel_id=h.channel_id
                 AND h.owner='skill:builder_skill' AND h.channel_id='builder'
                 AND m.webspace_id=h.webspace_id AND m.thread_id=h.thread_id
                 AND m.request_id=h.request_id AND m.turn_trace_id=h.turn_trace_id
                 AND json_extract(m.meta_json,'$.source_message_id')=h.message_id
                 AND (m.redaction_state!='active' OR
                     (m.text=? AND COALESCE(json_array_length(m.payload_json,'$.actions'),0)=0
                       AND json_extract(m.payload_json,'$.interaction') IS NULL))""",
            (response_key, human["id"], message),
        ).fetchone()
    return found[0] if found else None


def reconcile_once(bus, *, now=None):
    now = time.time() if now is None else now
    if not store.ensure_schema():
        return False
    lease = uuid.uuid4().hex
    with store._sql().connect() as con:
        con.row_factory = sqlite3.Row
        # Indexed terminal expiry. Retain active/uncertain deliveries for reconciliation.
        due = con.execute(
            """SELECT 1 FROM conversation_inference_turns WHERE
            (delivery_done=0 AND next_at<=? AND lease_until<=?) OR (delivery_done=1 AND next_at<?) LIMIT 1""",
            (now, now, now - RECEIPT_RETENTION_SECONDS),
        ).fetchone()
        if due is None:
            return False
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            """DELETE FROM conversation_inference_turns WHERE source_id IN (
            SELECT source_id FROM conversation_inference_turns WHERE delivery_done=1 AND next_at<? LIMIT 128)""",
            (now - RECEIPT_RETENTION_SECONDS,),
        )
        row = con.execute(
            """SELECT * FROM conversation_inference_turns WHERE delivery_done=0
            AND next_at<=? AND lease_until<=? ORDER BY next_at,opened_at LIMIT 1""",
            (now, now),
        ).fetchone()
        if row is None:
            con.commit()
            return False
        con.execute(
            "UPDATE conversation_inference_turns SET lease_token=?,lease_until=? WHERE source_id=?",
            (lease, now + 30, row["source_id"]),
        )
        con.commit()
        row = dict(row)
    source = row["source_id"]

    def update(**fields):
        columns = ",".join(k + "=?" for k in fields)
        with store._sql().connect() as con:
            changed = con.execute(
                "UPDATE conversation_inference_turns SET "
                + columns
                + " WHERE source_id=? AND lease_token=?",
                (*fields.values(), source, lease),
            )
            con.commit()
            return changed.rowcount == 1

    def finish(*, done=False, after=2, **fields):
        return update(
            lease_token=None,
            lease_until=0,
            next_at=now + after,
            delivery_done=int(done),
            **fields,
        )

    human = store.get_message(source)
    if not human or human.get("redaction_state") != "active":
        return finish(done=True, inflight_json=None, delivery_outcome="source_removed")
    final = store.get_message(row["reply_id"])
    if not final and now >= row["observe_after"] and _abandoned(row):
        if row["abandoned_since"] is None:
            update(abandoned_since=now)
        elif now - row["abandoned_since"] >= INTERRUPTION_GRACE_SECONDS:
            if row["recovery_json"]:
                from adaos.services.builder.dialogue_recovery import read_accepted

                observation = read_accepted(row)
            else:
                observation = {
                    "message": (
                        "Обработка диалога прервалась при перезапуске Hub. Готовый ответ не сохранился. "
                        "Проверьте состояние исходной задачи в Builder."
                        if row["language"] == "ru"
                        else "Hub restarted before saving the reply. Check the original task in Builder."
                    )
                }
            if "message" in observation:
                # The human can redact a turn while Root is being polled.
                human = store.get_message(source)
                if not human or human.get("redaction_state") != "active":
                    return finish(
                        done=True, inflight_json=None, delivery_outcome="source_removed"
                    )
                existing_id = _existing_alias_reply(human, observation["message"])
                if existing_id:
                    if not update(reply_id=existing_id):
                        return False
                    row["reply_id"] = existing_id
                else:
                    _recovery_reply(row, human, observation["message"])
                final = store.get_message(row["reply_id"])
            else:
                fields = {"observe_after": now + 10}
                if observation["reason"] != row["reason"]:
                    fields.update(
                        reason=observation["reason"], revision=row["revision"] + 1
                    )
                if not update(**fields):
                    return False
                row.update(fields)
    if final and final.get("redaction_state") != "active":
        return finish(done=True, inflight_json=None, delivery_outcome="reply_removed")
    web_revision = -1 if final else row["revision"]
    if row["web_revision"] != web_revision:
        # A content-free invalidation is harmless if the worker dies before checkpointing.
        bus.publish(
            Event(
                type="conversation.inference.changed",
                source="core.inference",
                ts=now,
                payload={"source_message_id": source},
            )
        )
    if not row["route_json"]:
        return finish(
            done=bool(final),
            web_revision=web_revision,
            after=5,
            delivery_outcome="web" if final else None,
        )

    route = json.loads(row["route_json"])
    from adaos.services.notifications.endpoints import EndpointService

    if (
        row["delivery_outcome"] == "binding_revoked"
        or EndpointService().personal_dialog_principal(route["io_type"], route)
        != row["principal"]
    ):
        # The Web reply still needs its eventual final/restart invalidation.
        return finish(
            done=bool(final),
            inflight_json=None,
            web_revision=web_revision,
            after=5,
            delivery_outcome="binding_revoked",
        )
    inflight = json.loads(row["inflight_json"]) if row["inflight_json"] else None
    if not inflight:
        if final:
            from adaos.services.router.max_projection import messages_for

            messages = messages_for(final)
            if not messages:
                return finish(
                    done=True,
                    web_revision=web_revision,
                    delivery_outcome="no_transport_content",
                )
            inflight = {"version": -1, "messages": messages, "edit": row["external_id"]}
        elif row["revision"] > row["delivered_revision"]:
            text = inference.notice(row["reason"], row["language"], personal=True)
            inflight = {
                "version": row["revision"],
                "messages": [{"type": "text", "text": text}],
                "edit": row["external_id"],
            }
        else:
            return finish(web_revision=web_revision)
        if not update(inflight_json=json.dumps(inflight), web_revision=web_revision):
            return False

    version = inflight["version"]
    # Provider keys address the original wait even when a legacy reply already has a ledger ID.
    presentation_id = inference._reply_id(source)
    key = f"inference:{presentation_id}:{version}"
    # An edit addresses only the first provider message. Preserve long answers and controls.
    edit = inflight.get("edit")
    messages = inflight["messages"]
    tail = bool(inflight.get("tail"))
    parts = messages[1:] if tail else messages[:1] if edit else messages
    if tail:
        key += ":tail"
    elif edit:
        from adaos.services.conversation_interaction_updates import edit_address_digest

        key = f"inference-edit:{presentation_id}.{version}:" + edit_address_digest(
            route["io_type"], str(edit)
        )
    state, message_id = _deliver(bus, route, key, parts, None if tail else edit)
    if state == "delivered":
        if edit and len(messages) > 1 and not tail:
            inflight["tail"] = True
            return finish(
                after=0, inflight_json=json.dumps(inflight), web_revision=web_revision
            )
        return finish(
            done=version < 0,
            after=0,
            external_id=row["external_id"] or message_id,
            delivered_revision=version,
            inflight_json=None,
            web_revision=web_revision,
            delivery_outcome="delivered" if version < 0 else None,
        )
    if state == "failed":
        if version > 0:
            return finish(
                after=0,
                delivered_revision=version,
                inflight_json=None,
                web_revision=web_revision,
            )
        if edit and not tail and not inflight.get("replacement"):
            inflight.update(edit=None, replacement=True)
            # A refused edit and a replacement have different immutable transport keys.
            inflight["version"] = -2
            return finish(
                after=0, inflight_json=json.dumps(inflight), web_revision=web_revision
            )
        return finish(
            done=True,
            web_revision=web_revision,
            inflight_json=None,
            delivery_outcome="provider_refused",
        )
    return finish(after=3, web_revision=web_revision)
