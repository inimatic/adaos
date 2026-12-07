"""Classify Root's pre-provider rejection of an exact notification card."""
import json

from adaos.domain.notifications import digest


_PRE_PROVIDER_REFUSALS = {
    "notification_suppressed:decision_changed",
    "notification_suppressed:permission_denied",
}


def guarded_card_status(con, receipt, *, transport, durable_attempt_id, message_count, sent_guard=None):
    """Keep ambiguous denials queryable. Only a proven, unsent original can be suppressed."""
    if receipt["delivered"] or receipt.get("error") not in _PRE_PROVIDER_REFUSALS:
        return None
    if (not durable_attempt_id or receipt["transport"] != transport or message_count != 1
            or receipt["external_message_ids"] or receipt.get("duplicate_suppressed", 0)):
        return "needs_review"
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='notification_outputs'").fetchone():
        return "needs_review"
    row = con.execute("""SELECT i.intent_id, o.relay_grant_digest, e.payload_json
          FROM conversation_output_intents i
          JOIN conversation_delivery_attempts a ON a.attempt_id=i.attempt_id AND a.envelope_id=i.envelope_id
              AND a.route_id=i.route_id
          JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
          JOIN notification_outputs o ON o.intent_id=i.intent_id AND o.digest_window_id IS NULL
          JOIN notification_records n ON n.notification_id=o.notification_id
          WHERE a.attempt_id=? AND i.transport_attempt_id=? AND a.transport=?
              AND n.application_id='adaos.pending-actions' AND n.category_id='trial.permissions'
          """, (durable_attempt_id, receipt["delivery_attempt_id"], transport)).fetchone()
    if not row:
        return "needs_review"
    data = json.loads(row[2])["payload"]["data"]
    guard = data.get("relay_guard") or {}
    if (data.get("message_update") or not data.get("trial_permission_buttons")
            or guard.get("schema") != "adaos.notifications.relay_guard.v1"
            or guard.get("intent_id") != row[0] or not guard.get("token") or digest(guard["token"]) != row[1]
            or transport == "max" and sent_guard != guard):
        return "needs_review"
    return "suppressed"
