"""Private device handoff over the shared output intents; client proof is explicit."""
from __future__ import annotations

import json
import time
import uuid

from adaos.domain.notifications import NotificationConflict, NotificationError
from adaos.services import durable_delivery
from adaos.services.notifications.store import NotificationStore


class DeviceAdapter:
    def send(self, envelope, route, attempt):
        if route["transport"] != "web" or not route["channel_context"].get("notification_device"):
            raise PermissionError("notification device endpoint is not admitted")
        return {"accepted": True, "accepted_state": "awaiting_endpoint"}


def pull(principal_ref: str, endpoint_id: str, session_ref: str, *, limit: int = 10) -> dict:
    if type(limit) is not int or not 1 <= limit <= 10:
        raise NotificationError("device pull limit must be 1..10")
    store = NotificationStore()
    from adaos.services.notifications.runtime import NotificationService
    service = NotificationService()
    now = time.time()
    with store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        endpoint = con.execute("SELECT * FROM notification_endpoints WHERE endpoint_id=? AND principal_ref=? AND status='active'",
                               (endpoint_id, principal_ref)).fetchone()
        if not endpoint:
            raise PermissionError("device endpoint is not owned by this user")
        route = json.loads(con.execute("SELECT payload_json FROM conversation_reply_routes WHERE route_id=?",
                                      (endpoint["route_id"],)).fetchone()[0])
        if route["destination_ref"].get("session_ref") != session_ref:
            raise PermissionError("device session does not match the admitted endpoint")
        con.execute("UPDATE notification_endpoints SET observed_at=? WHERE endpoint_id=? AND observed_at<?",
                    (now, endpoint_id, now - 15))
        con.execute("""UPDATE conversation_output_intents SET status='needs_review',last_error='device_ack_unknown'
            WHERE status='endpoint_leased' AND lease_until<? AND intent_id IN
            (SELECT intent_id FROM notification_outputs WHERE endpoint_id=? UNION ALL
             SELECT intent_id FROM conversation_speech_outputs WHERE endpoint_id=?)""", (now, endpoint_id, endpoint_id))
        rows = con.execute("""WITH device_intents AS (
            SELECT intent_id,content_revision,0 AS speech FROM notification_outputs WHERE endpoint_id=?
            UNION ALL SELECT intent_id,0,1 FROM conversation_speech_outputs WHERE endpoint_id=?
        ) SELECT i.*,o.content_revision,o.speech FROM device_intents o
          JOIN conversation_output_intents i ON o.intent_id=i.intent_id
          WHERE i.status='awaiting_endpoint' ORDER BY i.updated_at LIMIT ?""",
            (endpoint_id, endpoint_id, limit)).fetchall()
        result = []
        for item in rows:
            envelope = json.loads(con.execute("SELECT payload_json FROM conversation_response_outbox WHERE envelope_id=?",
                                             (item["envelope_id"],)).fetchone()[0])
            data = envelope["payload"]["data"]
            if item["speech"]:
                from adaos.services.conversation_routing import disclosure_permission
                speech_route = con.execute("SELECT payload_json FROM conversation_reply_routes WHERE route_id=?",
                                           (item["route_id"],)).fetchone()
                reason, due = (disclosure_permission(service.ctx, con, envelope, json.loads(speech_route[0]), now=now)
                               if speech_route else ("endpoint_unavailable", None))
                fields = {"kind": "speech"}
            else:
                from adaos.services.notifications.relay import authorize
                guard = data.get("relay_guard")
                proof = authorize(guard["intent_id"], guard["token"], now=now, connection=con) if guard else None
                reason = None if proof and proof["allowed"] else (proof or {}).get("reason", "source_unavailable")
                due = (proof or {}).get("next_eligible_at")
                fields = {}
                if reason is None:
                    record = service.get(principal_ref, data["notification_ref"], connection=con)
                    if record is None:
                        reason = "source_unavailable"
                    else:
                        fields = {key: record[key] for key in ("notification_id", "application_id", "category_id", "author_label", "subnet_ref")}
            if reason:
                if due:
                    continue
                con.execute("UPDATE conversation_output_intents SET status='suppressed',last_error=? WHERE intent_id=?",
                            (reason, item["intent_id"]))
                continue
            lease = uuid.uuid4().hex
            con.execute("UPDATE conversation_output_intents SET status='endpoint_leased',lease_token=?,lease_until=? WHERE intent_id=?",
                        (lease, now + 60, item["intent_id"]))
            result.append({"intent_id": item["intent_id"], "presentation_token": lease,
                           "text": envelope["payload"]["text"], "content_revision": item["content_revision"],
                           "expires_at": data["expires_at"], **fields})
        con.commit()
    return {"items": result}

def retire_expired_speech(service, *, limit=20):
    now = service.clock()
    with service.store.connect() as con:
        rows = con.execute("""SELECT i.intent_id,i.envelope_id,i.status FROM conversation_speech_outputs s
            JOIN conversation_output_intents i ON i.intent_id=s.intent_id
            JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
            WHERE i.status IN ('pending','retry_wait','awaiting_endpoint','endpoint_leased')
            AND json_extract(e.payload_json,'$.payload.data.expires_at')<=?
            ORDER BY i.updated_at LIMIT ?""", (now, limit)).fetchall()
        for row in rows:
            status = "needs_review" if row["status"] == "endpoint_leased" else "suppressed"
            result = con.execute("UPDATE conversation_output_intents SET status=?,last_error='speech_expired',updated_at=? "
                                 "WHERE intent_id=? AND status=?", (status, now, row["intent_id"], row["status"]))
            if result.rowcount:
                con.execute("UPDATE conversation_response_outbox SET payload_json=json_set(payload_json,'$.payload.text','') "
                            "WHERE envelope_id=?", (row["envelope_id"],))
        con.commit()
    return len(rows)


def speech_playback_allowed(principal_ref, endpoint_id, session_ref, *, intent_id, presentation_token):
    """An in-progress playback is authorized only for the exact current lease."""
    from adaos.services.conversation_routing import disclosure_permission

    store = NotificationStore()
    now = time.time()
    with store.connect(read_only=True) as con:
        row = con.execute("""SELECT o.payload_json AS envelope,r.payload_json AS route
            FROM conversation_speech_outputs s
            JOIN conversation_output_intents i ON i.intent_id=s.intent_id
            JOIN conversation_response_outbox o ON o.envelope_id=i.envelope_id
            JOIN conversation_reply_routes r ON r.route_id=i.route_id
            JOIN notification_endpoints e ON e.endpoint_id=s.endpoint_id
            JOIN conversation_reply_routes device ON device.route_id=e.route_id
            WHERE s.intent_id=? AND e.endpoint_id=? AND e.principal_ref=?
              AND json_extract(device.payload_json,'$.destination_ref.session_ref')=?
              AND i.status='endpoint_leased' AND i.lease_token=? AND i.lease_until>?""",
            (intent_id, endpoint_id, principal_ref, session_ref, presentation_token, now)).fetchone()
        if not row:
            return False
        reason, _ = disclosure_permission(store.ctx, con, json.loads(row["envelope"]), json.loads(row["route"]), now=now)
    return reason is None


def acknowledge(principal_ref, endpoint_id, session_ref, *, intent_id, presentation_token, evidence):
    if evidence not in {"presented", "system_accepted", "played", "permission_denied", "failed", "cancelled"}:
        raise NotificationError("unsupported device evidence")
    store = NotificationStore()
    with store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        item = con.execute("""SELECT i.*,e.principal_ref,r.payload_json AS route_json,s.intent_id IS NOT NULL AS speech
            FROM conversation_output_intents i
            LEFT JOIN notification_outputs o ON o.intent_id=i.intent_id
            LEFT JOIN conversation_speech_outputs s ON s.intent_id=i.intent_id
            JOIN notification_endpoints e ON e.endpoint_id=COALESCE(o.endpoint_id,s.endpoint_id)
            JOIN conversation_reply_routes r ON r.route_id=e.route_id
            WHERE i.intent_id=? AND e.endpoint_id=? AND e.principal_ref=?""",
            (intent_id, endpoint_id, principal_ref)).fetchone()
        if not item or json.loads(item["route_json"])["destination_ref"].get("session_ref") != session_ref:
            raise PermissionError("device presentation is not owned by this user/session")
        if (item["speech"] and evidence in {"presented", "system_accepted"}) or (not item["speech"] and evidence in {"played", "cancelled"}):
            raise NotificationError("device evidence does not match the presentation kind")
        if evidence == "system_accepted" and json.loads(item["route_json"])["channel_context"].get("notification_device") != "native":
            raise NotificationError("system acceptance is only supported by a native endpoint")
        if item["lease_token"] != presentation_token or item["status"] not in {"endpoint_leased", "delivered", "needs_review", "suppressed", "dead_letter"}:
            raise NotificationConflict("device presentation token is stale")
        if item["status"] == "delivered":
            return {"status": "played" if item["speech"] else "presented", "read": False}
        if item["status"] in {"suppressed", "dead_letter"}:
            return {"status": item["last_error"] or "failed", "read": False}
        if evidence == "system_accepted":
            attempt = con.execute("SELECT payload_json FROM conversation_delivery_attempts WHERE attempt_id=?", (item["attempt_id"],)).fetchone()
            value = json.loads(attempt[0])
            value["receipt"] = {"evidence": evidence, "endpoint_id": endpoint_id, "read": False, "visible": None}
            con.execute("UPDATE conversation_delivery_attempts SET payload_json=? WHERE attempt_id=?", (json.dumps(value), item["attempt_id"]))
            con.execute("UPDATE conversation_output_intents SET status='needs_review',last_error='system_presentation_unproven' WHERE intent_id=? AND lease_token=?",
                        (intent_id, presentation_token))
            con.commit()
            return {"status": "system_accepted", "read": False, "visible": None}
        delivered = evidence in {"presented", "played"}
        durable_delivery.complete_delivery(item["attempt_id"], delivered=delivered,
            receipt={"evidence": evidence, "endpoint_id": endpoint_id, "read": False}, error=evidence, connection=con)
        status = "delivered" if delivered else "suppressed" if evidence == "cancelled" else "dead_letter"
        con.execute("UPDATE conversation_output_intents SET status=?,last_error=? WHERE intent_id=? AND lease_token=?",
            (status, None if delivered else evidence, intent_id, presentation_token))
        con.commit()
    return {"status": evidence, "read": False}
