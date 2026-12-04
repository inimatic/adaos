"""Reconcile previously delivered interactive messages with their source outcome."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from adaos.domain.notifications import digest
from adaos.services.durable_delivery import _expired


_LOG = logging.getLogger(__name__)
_CHECK_SECONDS = 10
_BATCH = 8
# The send adapters put the keyboard on these parts of a split message.
# A channel needs an edit operation and a provider receipt to participate.
_BUTTON_PART = {"telegram": -1, "max": 0}
_CLOSED = {
    "expired": ("Срок запроса истёк", "Request expired"),
    "cancelled": ("Запрос отменён", "Request cancelled"),
    "superseded": ("Запрос заменён", "Request superseded"),
}


def _delivered_copy(con, intent_id):
    row = con.execute(
        """SELECT o.*, i.route_id, i.transport_attempt_id, e.payload_json AS envelope,
                  a.payload_json AS attempt, r.transport
             FROM notification_outputs o
             JOIN conversation_output_intents i ON i.intent_id=o.intent_id
             JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
             JOIN conversation_delivery_attempts a ON a.attempt_id=i.attempt_id
             JOIN conversation_reply_routes r ON r.route_id=i.route_id
            WHERE o.intent_id=? AND o.digest_window_id IS NULL
              AND i.status='delivered' AND a.status='delivered'""", (intent_id,),
    ).fetchone()
    if not row or row["transport"] not in _BUTTON_PART:
        return None
    payload = json.loads(row["envelope"])["payload"]
    data = payload["data"]
    proof = json.loads(row["attempt"]).get("receipt") or {}
    ids = proof.get("external_message_ids") or []
    if (not data.get("trial_permission_buttons") or not ids or proof.get("delivered") is not True
        or proof.get("transport") != row["transport"]
        or proof.get("delivery_attempt_id") != row["transport_attempt_id"]):
        return None
    if row["transport"] == "telegram":
        send = con.execute("SELECT payload_json FROM telegram_outbound_attempts WHERE attempt_id=?",
                           (row["transport_attempt_id"],)).fetchone()
        if not send or json.loads(send[0]).get("message_count") != len(ids):
            return None
    message_id = ids[_BUTTON_PART[row["transport"]]]
    if not isinstance(message_id, str) or not message_id or len(message_id) > 240:
        return None
    if row["transport"] == "telegram":
        if not (message_id.isascii() and message_id.isdigit() and 0 < int(message_id) < 2**53):
            return None
        message_id = str(int(message_id))
    return row, payload, message_id


def edit_digest(route, message_id, text):
    address = route["destination_ref"]
    return digest([route["transport"], address["hub_id"], address["bot_id"], address["chat_id"], message_id, text])


def _editable_binding(endpoint, route, record, route_digest, now):
    if not endpoint or not route or not record:
        return False
    caps = json.loads(endpoint["capabilities_json"])
    levels = ("public", "private", "sensitive")
    return (
        record["source_state"] == "active" and record["expires_at"] > now
        and endpoint["status"] == "active" and endpoint["binding_digest"] == route_digest
        and (endpoint["expires_at"] is None or endpoint["expires_at"] > now)
        and endpoint["principal_ref"] == record["principal_ref"]
        and endpoint["subnet_ref"] == record["subnet_ref"]
        and caps.get("source_audience") == "personal"
        and levels.index(record["sensitivity"]) <= levels.index(caps.get("maximum_sensitivity", "public"))
        and route["status"] == "active" and route["principal_scope"] == [record["principal_ref"]]
        and all(isinstance(route["destination_ref"].get(key), str) and route["destination_ref"][key]
                for key in ("hub_id", "bot_id", "chat_id"))
        and not _expired(route.get("expires_at"), now=datetime.fromtimestamp(now, timezone.utc).isoformat())
        and route_digest == digest({key: route[key] for key in (
            "route_id", "conversation_id", "transport", "destination_ref", "principal_scope",
        )})
    )


def authorize_edit(con, record, endpoint, route, envelope, ctx, *, now):
    """Only the registered edit of this exact delivered copy may leave Core."""
    from adaos.services.trial_permission_actions import owner_ref

    data = envelope["payload"]["data"]
    edit = data["message_update"]
    registered = con.execute(
        """SELECT 1 FROM notification_message_updates
             WHERE original_intent_id=? AND update_intent_id=?""",
        (edit["original_intent_id"], envelope["envelope_id"]),
    ).fetchone()
    copy = _delivered_copy(con, edit["original_intent_id"]) if registered else None
    if (not copy or not _editable_binding(endpoint, route, record, data["route_digest"], now)
        or record["principal_ref"] != owner_ref(ctx)):
        return None
    original, old_payload, message_id = copy
    if (
        original["notification_id"] != record["notification_id"]
        or original["content_revision"] != record["content_revision"]
        or original["endpoint_id"] != endpoint["endpoint_id"]
        or original["route_id"] != route["route_id"]
        or old_payload["data"]["route_digest"] != data["route_digest"]
        or edit["external_message_id"] != message_id
    ):
        return None
    return edit_digest(route, message_id, envelope["payload"]["text"])


def _result_text(payload, outcome):
    data = payload["data"]
    status, choice = outcome
    # Older Trial messages used a Russian status line even with English labels.
    russian = str(data.get("presentation_locale") or "ru").lower().startswith("ru")
    if status == "responded":
        label = data["trial_permission_buttons"].get(choice)
        if not label:
            return None
        prefix = "Выбрано" if russian else "Selected"
        result = f"✓ {prefix}: {label}"
    else:
        result = _CLOSED[status][0 if russian else 1]
    heading = (payload.get("text") or "").partition("\n")[0].strip()
    return f"{heading}\n{result}" if heading else result


def _record_check(service, original_id, outcome, now):
    from adaos.services.notifications.delivery import _enqueue, _row_record

    with service.store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        probe = con.execute("SELECT * FROM notification_message_updates WHERE original_intent_id=?",
                            (original_id,)).fetchone()
        if probe and (probe["update_intent_id"] or probe["check_after"] > now):
            return False
        copy = _delivered_copy(con, original_id) if outcome else None
        update_id = None
        if copy:
            original, payload, message_id = copy
            record = _row_record(con, original["notification_id"])
            endpoint = con.execute("SELECT * FROM notification_endpoints WHERE endpoint_id=?",
                                   (original["endpoint_id"],)).fetchone()
            route_row = con.execute("SELECT payload_json FROM conversation_reply_routes WHERE route_id=?",
                                    (original["route_id"],)).fetchone()
            route = json.loads(route_row[0]) if route_row else None
            text = _result_text(payload, outcome)
            if (text and endpoint and endpoint["route_id"] == original["route_id"]
                and _editable_binding(endpoint, route, record, payload["data"]["route_digest"], now)
                and original["content_revision"] == record["content_revision"]):
                update_id = _enqueue(service, con, record, endpoint, text=text, message_update={
                    "original_intent_id": original_id, "external_message_id": message_id,
                })
        con.execute(
            """INSERT INTO notification_message_updates VALUES (?,?,?)
               ON CONFLICT(original_intent_id) DO UPDATE SET
               check_after=excluded.check_after,update_intent_id=excluded.update_intent_id""",
            (original_id, now + _CHECK_SECONDS, update_id),
        )
        con.commit()
        return bool(update_id)


def reconcile_message_updates(service):
    """Find missed transitions and late receipts in bounded batches after restarts."""
    from adaos.services.notifications.delivery import _row_record
    from adaos.services.trial_permission_notifications import APPLICATION, CATEGORY, message_outcome

    now = service.clock()
    with service.store.connect(read_only=True) as con:
        candidates = con.execute(
            """SELECT i.intent_id, n.notification_id
                 FROM notification_records n
                 JOIN notification_outputs o ON o.notification_id=n.notification_id
                 JOIN conversation_output_intents i ON i.intent_id=o.intent_id
                 JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
                 LEFT JOIN notification_message_updates u ON u.original_intent_id=i.intent_id
                WHERE n.application_id=? AND n.category_id=? AND n.source_state='active' AND n.expires_at>?
                  AND n.content_revision=o.content_revision AND o.digest_window_id IS NULL AND i.status='delivered'
                  AND json_type(e.payload_json, '$.payload.data.trial_permission_buttons')='object'
                  AND u.update_intent_id IS NULL AND COALESCE(u.check_after,0)<=?
                ORDER BY COALESCE(u.check_after,0), i.intent_id LIMIT ?""",
            (APPLICATION, CATEGORY, now, now, _BATCH),
        ).fetchall()
        records = {row["notification_id"]: _row_record(con, row["notification_id"]) for row in candidates}
    outcomes = {}
    for notification_id, record in records.items():
        try:
            outcomes[notification_id] = message_outcome(record, service.ctx) if record else None
        except (ValueError, KeyError, OSError, RuntimeError):
            _LOG.warning("Could not read the interactive message outcome id=%s", notification_id, exc_info=True)
            outcomes[notification_id] = None
    return sum(_record_check(service, row["intent_id"], outcomes[row["notification_id"]], now)
               for row in candidates)
