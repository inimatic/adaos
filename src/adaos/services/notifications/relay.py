"""Exact, fresh Core authorization at secondary queue and Root/provider boundaries.

The opaque check token permits only this check, exposes no notification content,
and grants no send by itself. Root must obtain fresh proof for every provider
operation. An offline Hub cannot authorize queued private disclosure.
"""
from __future__ import annotations

import hmac
import json
import time
from contextlib import nullcontext

from adaos.domain.notifications import digest
from adaos.services.notifications.runtime import NotificationService
from adaos.services.notifications.actions import one_shot_current
from adaos.services.notifications.policy import evaluate_output


def _proof(intent_id, record, current, reason=None, due=None, *, update_digest=None):
    return {"schema": "adaos.notifications.relay_authorization.v1", "intent_id": intent_id,
            "allowed": reason is None, "reason": reason or "authorized", "next_eligible_at": due,
            "valid_until": min(current + 1, record["expires_at"]) if reason is None else current,
            **({"message_update_digest": update_digest} if update_digest else {})}


def authorize(intent_id: str, token: str, *, now=None, connection=None) -> dict:
    from adaos.services.notifications.delivery import _row_record, live_application_authority
    current = time.time() if now is None else now
    service = NotificationService()
    with (nullcontext(connection) if connection is not None else service.store.connect()) as con:
        link = con.execute("SELECT * FROM notification_outputs WHERE intent_id=?", (intent_id,)).fetchone()
        if link is None:
            return _authorize_conversation(con, service.ctx, intent_id, token, current)
        if (not isinstance(token, str) or len(token) != 48
            or not hmac.compare_digest(link["relay_grant_digest"] or "", digest(token))):
            raise PermissionError("invalid notification relay check")
        item = con.execute("SELECT * FROM conversation_output_intents WHERE intent_id=?", (intent_id,)).fetchone()
        endpoint = con.execute("SELECT * FROM notification_endpoints WHERE endpoint_id=?", (link["endpoint_id"],)).fetchone()
        record = _row_record(con, link["notification_id"])
        reason, due = None, None
        if not item or item["status"] in {"suppressed", "dead_letter", "needs_review", "delivered"}:
            reason = ("notification_revision_superseded" if item and item["last_error"] == "notification_revision_superseded"
                      else "output_no_longer_dispatchable")
        elif not record or not endpoint:
            reason = "source_or_endpoint_missing"
        elif record["content_revision"] != link["content_revision"]:
            reason = "notification_revision_superseded"
        elif endpoint["revision"] != link["endpoint_revision"]:
            reason = "endpoint_revision_changed"
        if reason is None:
            raw = con.execute("SELECT payload_json FROM conversation_response_outbox WHERE envelope_id=?", (item["envelope_id"],)).fetchone()
            envelope = json.loads(raw[0]) if raw else None
            route_raw = con.execute("SELECT payload_json FROM conversation_reply_routes WHERE route_id=?", (endpoint["route_id"],)).fetchone()
            route = json.loads(route_raw[0]) if route_raw else None
            if (not envelope or envelope["status"] in {"cancelled", "superseded"} or not route or route["status"] != "active"
                or endpoint["binding_digest"] != envelope["payload"]["data"]["route_digest"]):
                reason = "binding_or_envelope_changed"
            else:
                from adaos.services import durable_delivery
                from datetime import datetime, timezone
                data = envelope["payload"]["data"]
                if data.get("message_update"):
                    from adaos.services.notifications.message_updates import authorize_edit
                    proof = authorize_edit(con, record, endpoint, route, envelope, service.ctx, now=current)
                    return _proof(intent_id, record, current, None if proof else "message_update_target_unavailable",
                                  update_digest=proof)
                if not live_application_authority(record, service.ctx):
                    return _proof(intent_id, record, current, "permission_denied")
                if durable_delivery._expired(route.get("expires_at"), now=datetime.fromtimestamp(current, timezone.utc).isoformat()):
                    reason = "route_expired"
                if data.get("one_shot") and not one_shot_current(con, record, data["one_shot"], now=current):
                    reason = "decision_changed"
                sources = data.get("members") or [
                    {"notification_id": record["notification_id"], "content_revision": record["content_revision"]}]
                caps = json.loads(endpoint["capabilities_json"])
                if caps.get("source_audience") != "personal":
                    reason = "shared_destination_not_admitted"
                for source in sources if reason is None else []:
                    notice = _row_record(con, source["notification_id"])
                    if (not notice or notice["content_revision"] != source["content_revision"]
                        or notice["principal_ref"] != record["principal_ref"] or notice["subnet_ref"] != record["subnet_ref"]
                        or not live_application_authority(notice, service.ctx)):
                        reason = "source_changed"
                        break
                    prefs = service.preferences.read(notice["principal_ref"], notice["subnet_ref"], connection=con)
                    plan = evaluate_output(notice, prefs, dict(endpoint), data, now=current)
                    if not plan["alert"] or endpoint["endpoint_id"] not in plan["endpoint_ids"]:
                        reason, due = plan["reason"], plan["next_eligible_at"]
                        break
                    levels = ("public", "private", "sensitive")
                    if levels.index(notice["sensitivity"]) > levels.index(caps.get("maximum_sensitivity", "public")):
                        reason = "endpoint_sensitivity_denied"
                        break
                if route["transport"] == "web" and caps.get("permission") != "granted":
                    reason = "device_permission_not_granted"
    return _proof(intent_id, record, current, reason, due)


def _authorize_conversation(con, ctx, intent_id, token, current):
    from adaos.services.conversation_routing import disclosure_permission

    row = con.execute("""SELECT i.status, e.payload_json AS envelope, r.payload_json AS route
        FROM conversation_output_intents i
        JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
        JOIN conversation_reply_routes r ON r.route_id=i.route_id WHERE i.intent_id=?""", (intent_id,)).fetchone()
    envelope = json.loads(row["envelope"]) if row else None
    data = envelope["payload"]["data"] if envelope else {}
    guard = data.get("relay_guard")
    if (not data.get("shared_route") or not guard or not isinstance(token, str) or len(token) != 48
            or not hmac.compare_digest(guard["token"], token)):
        raise PermissionError("invalid conversation relay check")
    if row["status"] not in {"leased", "queued_for_relay", "accepted_by_root", "reconciling"}:
        return _proof(intent_id, data, current, "output_no_longer_dispatchable")
    reason, due = disclosure_permission(ctx, con, envelope, json.loads(row["route"]), now=current)
    return _proof(intent_id, data, current, reason, due)


def authorize_attempt(durable_attempt_id: str) -> dict | None:
    """Local MAX secondary queue uses the exact same final disclosure check."""
    service = NotificationService()
    with service.store.connect() as con:
        row = con.execute("""SELECT e.payload_json FROM conversation_output_intents i
            JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id WHERE i.attempt_id=?""",
            (durable_attempt_id,)).fetchone()
    if not row:
        return None
    guard = json.loads(row[0])["payload"]["data"].get("relay_guard")
    return authorize(guard["intent_id"], guard["token"]) if guard else None


def require_root_guard(client, *, trial_permission_buttons: bool = False):
    """Versioned route is mandatory: an old Root must never ignore the guard."""
    from adaos.domain.notifications import NotificationUnavailable
    response = client.request("POST", "/v1/hub/communication/notifications/capabilities", json={}, timeout=5)
    if (response.get("schema") != "adaos.notifications.relay_capabilities.v1"
        or response.get("guard_version") != 1 or response.get("online_source_check") is not True
        or response.get("personal_destinations_only") is not True or response.get("authority_routing_version") != 1):
        raise NotificationUnavailable("Root notification disclosure guard/source-authority routing v1 is unavailable")
    if trial_permission_buttons and response.get("trial_permission_buttons") is not True:
        raise NotificationUnavailable("Root does not yet support guarded Trial permission buttons")
    return response
