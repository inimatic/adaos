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


def _delivered_copy(con, intent_id, *, result_review=False):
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
    if (data.get("message_update") or (not result_review and not data.get("trial_permission_buttons"))
        or not isinstance(ids, list) or not ids or proof.get("delivered") is not True
        or proof.get("transport") != row["transport"]
        or proof.get("delivery_attempt_id") != row["transport_attempt_id"]):
        return None
    if row["transport"] == "telegram":
        send = con.execute("SELECT payload_json FROM telegram_outbound_attempts WHERE attempt_id=?",
                           (row["transport_attempt_id"],)).fetchone()
        if not send or json.loads(send[0]).get("message_count") != len(ids):
            return None
    elif result_review:
        send = con.execute("SELECT request_json FROM max_outbound_attempts WHERE attempt_id=?",
                           (row["transport_attempt_id"],)).fetchone()
        if not send or len(json.loads(send[0]).get("messages") or []) != len(ids):
            return None
    if not all(isinstance(mid, str) and 0 < len(mid) <= 240 for mid in ids):
        return None
    if row["transport"] == "telegram":
        if not all(mid.isascii() and mid.isdigit() and 0 < int(mid) < 2**53 for mid in ids):
            return None
        ids = [str(int(mid)) for mid in ids]
    if len(set(ids)) != len(ids):
        return None
    return row, payload, ids if result_review else [ids[_BUTTON_PART[row["transport"]]]]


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


def authorize_edit(con, record, endpoint, route, envelope, ctx, *, now, review_sources=None):
    """Only the registered edit of this exact delivered copy may leave Core."""
    from adaos.services.trial_permission_actions import owner_ref

    data = envelope["payload"]["data"]
    edit = data["message_update"]
    from adaos.services.builder import trial_review_actions
    review = bool(trial_review_actions.notice_authority(record))
    registered = con.execute("""SELECT 1 FROM notification_message_copy_edits
        WHERE original_intent_id=? AND message_id_digest=? AND update_intent_id=?""",
        (edit["original_intent_id"], digest(edit["external_message_id"]), envelope["envelope_id"])).fetchone()
    if not registered and not review:
        # A previous Core can have an acknowledged decision edit still in flight.
        registered = con.execute("""SELECT 1 FROM notification_message_updates
            WHERE original_intent_id=? AND update_intent_id=?""",
            (edit["original_intent_id"], envelope["envelope_id"])).fetchone()
    copy = _delivered_copy(con, edit["original_intent_id"], result_review=review) if registered else None
    if (not copy or not _editable_binding(endpoint, route, record, data["route_digest"], now)
        or record["principal_ref"] != owner_ref(ctx)):
        return None
    original, old_payload, ids = copy
    message_id = edit["external_message_id"]
    if (
        original["notification_id"] != record["notification_id"]
        or original["content_revision"] != record["content_revision"]
        or original["endpoint_id"] != endpoint["endpoint_id"]
        or original["route_id"] != route["route_id"]
        or old_payload["data"]["route_digest"] != data["route_digest"]
        or message_id not in ids
    ):
        return None
    if review:
        try:
            if trial_review_actions.result_message(record, ctx, sources=review_sources) != envelope["payload"]["text"]:
                return None
        except (ValueError, KeyError, OSError, RuntimeError):
            _LOG.warning("Could not verify the current Trial message outcome id=%s", record["notification_id"], exc_info=True)
            return None
    return edit_digest(route, message_id, envelope["payload"]["text"])


def _result_text(payload, outcome):
    data = payload["data"]
    status, choice = outcome
    # Older Trial messages used a Russian status line even with English labels.
    russian = str(data.get("presentation_locale") or "ru").lower().startswith("ru")
    if status in {"processing", "responded"}:
        if choice not in {"approve", "refuse"} or not data["trial_permission_buttons"].get(choice):
            return None
        if status == "processing":
            result = "Принято в работу." if russian else "Accepted for processing."
        elif choice == "approve":
            result = "Разрешение для Trial выдано." if russian else "Permission for this Trial was granted."
        else:
            result = "В разрешении для Trial отказано." if russian else "Permission for this Trial was denied."
    else:
        result = _CLOSED[status][0 if russian else 1]
    heading = (payload.get("text") or "").partition("\n")[0].strip()
    return f"{heading}\n{result}" if heading else result


def _previous_copy_edit(con, original_id, message_id):
    return con.execute("""SELECT c.update_intent_id, i.status, json_extract(e.payload_json,'$.payload.text') AS text
        FROM notification_message_copy_edits c JOIN conversation_output_intents i ON i.intent_id=c.update_intent_id
        JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
        WHERE c.original_intent_id=? AND c.message_id_digest=?""", (original_id, digest(message_id))).fetchone()


def _copy_edit_needed(previous, text, phase):
    if previous:
        if phase == "processing":
            # The first confirmed choice is immutable. A delayed wake cannot
            # put an earlier acknowledgement on a copy that has moved on.
            return False
        # A late provider acknowledgement must settle before the following edit can reach this copy.
        if previous["status"] not in {"delivered", "suppressed", "dead_letter"}:
            return False
        if previous["status"] in {"delivered", "dead_letter"} and previous["text"] == text:
            return False
    return True


def _enqueue_copy_edit(service, con, record, endpoint, original_id, message_id, text, *, previous, phase=None):
    from adaos.services.notifications.delivery import _enqueue

    if not _copy_edit_needed(previous, text, phase):
        return 0
    message_key = digest(message_id)
    edit = {"original_intent_id": original_id, "external_message_id": message_id,
            "render_digest": digest(text), "previous_intent_id": previous["update_intent_id"] if previous else None}
    if phase:
        edit["phase"] = phase
    update_id = _enqueue(service, con, record, endpoint, text=text, message_update=edit)
    if not update_id:
        return 0
    con.execute("""INSERT INTO notification_message_copy_edits VALUES(?,?,?)
        ON CONFLICT(original_intent_id,message_id_digest) DO UPDATE SET update_intent_id=excluded.update_intent_id""",
        (original_id, message_key, update_id))
    return 1


def _record_check(service, con, original_id, outcome, now, *, review=False, immediate=False):
    from adaos.services.notifications.delivery import _row_record

    if not outcome:
        # There is no domain outcome to publish. Advance only the existing
        # durable schedule, atomically preserving any qualified future check
        # or legacy registered update. No redundant probe read or copy work.
        con.execute("""INSERT INTO notification_message_updates VALUES(?,?,NULL)
            ON CONFLICT(original_intent_id) DO UPDATE SET
              check_after=excluded.check_after, update_intent_id=NULL
            WHERE (notification_message_updates.update_intent_id IS NULL
                   OR notification_message_updates.update_intent_id='')
              AND (? OR notification_message_updates.check_after<=?)""",
            (original_id, now + _CHECK_SECONDS, bool(immediate), now))
        return 0
    probe = con.execute("SELECT * FROM notification_message_updates WHERE original_intent_id=?",
                        (original_id,)).fetchone()
    if probe and (probe["update_intent_id"] or not immediate and probe["check_after"] > now):
        return False
    copy = _delivered_copy(con, original_id, result_review=review)
    enqueued = 0
    if copy:
        original, payload, ids = copy
        text = outcome if review else _result_text(payload, outcome)
        phase = None if review else outcome[0]
        # Current delivered-copy identities and the previous edit receipts
        # are observed under this same existing writer transaction. An equal
        # settled render or an in-flight edit cannot enqueue any effect.
        # Only a prospective new edit needs recipient/endpoint/route
        # hydration; it still goes through the exact existing binding check.
        pending = []
        if text:
            for mid in ids:
                previous = _previous_copy_edit(con, original_id, mid)
                if _copy_edit_needed(previous, text, phase):
                    pending.append((mid, previous))
        if pending:
            record = _row_record(con, original["notification_id"])
            endpoint = con.execute("SELECT * FROM notification_endpoints WHERE endpoint_id=?",
                                   (original["endpoint_id"],)).fetchone()
            route_row = con.execute("SELECT payload_json FROM conversation_reply_routes WHERE route_id=?",
                                    (original["route_id"],)).fetchone()
            route = json.loads(route_row[0]) if route_row else None
            if (endpoint and endpoint["route_id"] == original["route_id"]
                    and _editable_binding(endpoint, route, record, payload["data"]["route_digest"], now)
                    and original["content_revision"] == record["content_revision"]):
                enqueued = sum(_enqueue_copy_edit(service, con, record, endpoint, original_id, mid, text,
                                                 previous=previous, phase=phase) for mid, previous in pending)
    con.execute(
        """INSERT INTO notification_message_updates VALUES (?,?,?)
           ON CONFLICT(original_intent_id) DO UPDATE SET
           check_after=excluded.check_after,update_intent_id=excluded.update_intent_id""",
        (original_id, now + _CHECK_SECONDS, None),
    )
    return enqueued


def permission_response_committed(ctx, *, action_id, principal, domain, choice, applied=False):
    """Queue edits of the delivered cards for this committed PA or permission decision."""
    from adaos.services.conversation_delivery import notify_delivery_ready
    from adaos.services.notifications.runtime import NotificationService
    from adaos.services.trial_permission_actions import owner_ref
    from adaos.services.trial_permission_notifications import APPLICATION, CATEGORY, notice_authority

    if not action_id or choice not in {"approve", "refuse"} or principal != owner_ref(ctx):
        return 0
    service = NotificationService(ctx)
    with service.store.connect() as con:
        rows = con.execute("""SELECT n.record_json, i.intent_id FROM notification_records n
            JOIN notification_outputs o ON o.notification_id=n.notification_id AND o.content_revision=n.content_revision
            JOIN conversation_output_intents i ON i.intent_id=o.intent_id AND i.status='delivered'
            JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
            WHERE n.application_id=? AND n.category_id=? AND n.source_id=? AND n.principal_ref=?
              AND o.digest_window_id IS NULL AND json_type(e.payload_json,'$.payload.data.trial_permission_buttons')='object'""",
            (APPLICATION, CATEGORY, action_id, principal)).fetchall()
        if not rows:
            return 0
        outcome = ("responded" if applied else "processing", choice)
        con.execute("BEGIN IMMEDIATE")
        count = 0
        for row in rows:
            authority = notice_authority(json.loads(row["record_json"]))
            if (authority and authority.get("action_id") == action_id
                    and all(domain.get(k) and authority.get(k) == domain[k] for k in ("ticket_id", "task_id", "package_digest"))):
                count += _record_check(service, con, row["intent_id"], outcome, service.clock(), immediate=True)
        con.commit()
    if count:
        notify_delivery_ready()
    return count


def original_or_edit_settled(con, attempt_id):
    """Give the next phase priority as soon as the previous delivery receipt commits."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='notification_message_updates'").fetchone():
        return False
    change = con.execute("""INSERT INTO notification_message_updates(original_intent_id,check_after)
         SELECT COALESCE(json_extract(e.payload_json,'$.payload.data.message_update.original_intent_id'),o.intent_id), -1
           FROM conversation_output_intents i JOIN notification_outputs o ON o.intent_id=i.intent_id
           JOIN notification_records n ON n.notification_id=o.notification_id
           JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
          WHERE i.attempt_id=? AND o.digest_window_id IS NULL AND n.application_id='adaos.pending-actions'
            AND n.category_id IN ('trial.permissions','builder.trial_review')
         ON CONFLICT(original_intent_id) DO UPDATE SET check_after=-1
            WHERE notification_message_updates.update_intent_id IS NULL""", (attempt_id,))
    return change.rowcount > 0


def reconcile_message_updates(service):
    """Find missed transitions and late receipts in bounded batches after restarts."""
    from adaos.services.notifications.delivery import _row_record
    from adaos.services.trial_permission_notifications import APPLICATION, CATEGORY, message_outcome
    from adaos.services.builder import trial_review_actions

    now = service.clock()
    with service.store.connect(read_only=True) as con:
        candidates = con.execute(
            """SELECT i.intent_id, n.notification_id, n.category_id
                 FROM notification_records n
                 JOIN notification_outputs o ON o.notification_id=n.notification_id
                 JOIN conversation_output_intents i ON i.intent_id=o.intent_id
                 JOIN conversation_reply_routes r ON r.route_id=i.route_id AND r.transport IN ('telegram','max')
                 JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
                 LEFT JOIN notification_message_updates u ON u.original_intent_id=i.intent_id
                WHERE n.application_id=? AND n.source_state='active' AND n.expires_at>?
                  AND ((n.category_id=? AND json_type(e.payload_json,'$.payload.data.trial_permission_buttons')='object')
                        OR n.category_id=?)
                  AND n.content_revision=o.content_revision AND o.digest_window_id IS NULL AND i.status='delivered'
                  AND json_type(e.payload_json, '$.payload.data.message_update') IS NULL
                  AND u.update_intent_id IS NULL AND COALESCE(u.check_after,0)<=?
                ORDER BY COALESCE(u.check_after,0), i.intent_id LIMIT ?""",
            (APPLICATION, now, CATEGORY, trial_review_actions.CATEGORY, now, _BATCH),
        ).fetchall()
        records = {nid: _row_record(con, nid) for nid in {row["notification_id"] for row in candidates}}
    outcomes = {}
    review_sources = None
    for notification_id, record in records.items():
        try:
            if record and record["category_id"] == trial_review_actions.CATEGORY:
                if review_sources is None:
                    review_sources = trial_review_actions.read_result_sources()
                outcomes[notification_id] = trial_review_actions.result_message(record, service.ctx, sources=review_sources)
            else:
                outcomes[notification_id] = message_outcome(record, service.ctx) if record else None
        except (ValueError, KeyError, OSError, RuntimeError):
            _LOG.warning("Could not read the interactive message outcome id=%s", notification_id, exc_info=True)
            outcomes[notification_id] = None
    if not candidates:
        return 0
    with service.store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        count = sum(_record_check(service, con, row["intent_id"], outcomes[row["notification_id"]], now,
                                  review=row["category_id"] == trial_review_actions.CATEGORY) for row in candidates)
        con.commit()
    if count:
        from adaos.services.conversation_delivery import notify_delivery_ready
        notify_delivery_ready()
    return count
