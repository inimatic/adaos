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
from datetime import datetime

from adaos.domain.notifications import digest
from adaos.services.notifications.runtime import NotificationService
from adaos.services.notifications.actions import one_shot_current
from adaos.services.notifications.policy import evaluate_output


def _proof(intent_id, record, current, reason=None, due=None, *, update_digest=None):
    return {"schema": "adaos.notifications.relay_authorization.v1", "intent_id": intent_id,
            "allowed": reason is None, "reason": reason or "authorized", "next_eligible_at": due,
            "valid_until": min(current + 1, record["expires_at"]) if reason is None else current,
            **({"message_update_digest": update_digest} if update_digest else {})}


def defer_source_check(intent_id, current):
    # Keep a transient refusal visible past the Root-to-Hub transport deadline.
    return _proof(intent_id, {}, current, "source_check_pending", current + 8)


def _edit_proof(con, ctx, record, endpoint, route, envelope, token, *, current, clock):
    from adaos.services.builder.trial_review_actions import checked_result_sources, result_sources_changed
    from adaos.services.notifications.message_updates import authorize_edit

    intent_id = envelope["envelope_id"]
    sources, revisions = checked_result_sources(record)
    proof = authorize_edit(con, record, endpoint, route, envelope, ctx, now=current, review_sources=sources)
    if not proof:
        issued = clock()
        if result_sources_changed(revisions):
            return _proof(intent_id, record, issued, "trial_review_changed", issued + 1)
        return _proof(intent_id, record, issued, "message_update_target_unavailable")
    # The domain check can involve disk I/O. Recheck the mutable delivery binding
    # and its absolute deadlines before issuing one second of provider authority.
    edit = envelope["payload"]["data"]["message_update"]
    bound = con.execute("""SELECT n.expires_at AS notice_expiry, p.expires_at AS endpoint_expiry, r.payload_json AS route
        FROM notification_outputs o
        JOIN notification_records n ON n.notification_id=o.notification_id
        JOIN notification_endpoints p ON p.endpoint_id=o.endpoint_id
        JOIN conversation_output_intents i ON i.intent_id=o.intent_id
        JOIN conversation_reply_routes r ON r.route_id=i.route_id
        JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
        WHERE o.intent_id=? AND o.relay_grant_digest=? AND n.source_state='active' AND n.content_revision=o.content_revision
          AND p.status='active' AND p.revision=o.endpoint_revision AND p.binding_digest=?
          AND p.principal_ref=n.principal_ref AND p.subnet_ref=n.subnet_ref AND p.route_id=i.route_id
          AND i.status NOT IN ('suppressed','dead_letter','needs_review','delivered')
          AND json_extract(e.payload_json,'$.status') NOT IN ('cancelled','superseded')
          AND json_extract(e.payload_json,'$.payload.text')=?
          AND (EXISTS(SELECT 1 FROM notification_message_copy_edits c WHERE c.original_intent_id=?
                AND c.message_id_digest=? AND c.update_intent_id=o.intent_id)
            OR EXISTS(SELECT 1 FROM notification_message_updates u WHERE u.original_intent_id=? AND u.update_intent_id=o.intent_id))""",
        (intent_id, digest(token), endpoint["binding_digest"], envelope["payload"]["text"],
         edit["original_intent_id"], digest(edit["external_message_id"]), edit["original_intent_id"])).fetchone()
    changed = result_sources_changed(revisions)
    issued = clock()
    if changed:
        return _proof(intent_id, record, issued, "trial_review_changed", issued + 1)
    if not bound or json.loads(bound["route"]) != route:
        return _proof(intent_id, record, issued, "message_update_target_unavailable")
    deadlines = [bound["notice_expiry"], envelope["payload"]["data"]["expires_at"]]
    if bound["endpoint_expiry"] is not None:
        deadlines.append(bound["endpoint_expiry"])
    if route.get("expires_at"):
        deadlines.append(datetime.fromisoformat(route["expires_at"].replace("Z", "+00:00")).timestamp())
    deadline = min(deadlines)
    if deadline <= issued:
        return _proof(intent_id, record, issued, "message_update_target_unavailable")
    return _proof(intent_id, {"expires_at": deadline}, issued, update_digest=proof)


def _initial_domain_window(notices, primary, ctx, clock, trials):
    """Keep external grants within one second, or capture their exact revision."""
    from adaos.services import trial_permission_notifications as permissions
    from adaos.services.builder.trial_review_actions import _file_revision
    from adaos.services.development_tickets import DevelopmentTicketService
    from adaos.services.notifications.delivery import initial_delivery_block, live_application_authority

    def blocked(notice):
        if notice["notification_id"] == primary["notification_id"]:
            return initial_delivery_block(notice, ctx)
        return None if live_application_authority(notice, ctx) else "source_changed"

    unchecked = []
    for notice in notices.values():
        authority = permissions.notice_authority(notice)
        if authority and authority.get("webspace_id"):
            path = DevelopmentTicketService().state_path
            trials.append((authority, path, _file_revision(path)))
        started = clock()
        reason = blocked(notice)
        if reason:
            return reason, None
        if not authority or not authority.get("webspace_id"):
            unchecked.append((notice, started))

    # Other producers can consult mutable grants outside this database. Anchor
    # their allowance at the start of the actual check. If more time has been
    # spent checking than remains for dispatch, take one current reading.
    deadline = float("inf")
    for notice, started in unchecked:
        if clock() - started >= 0.5:
            started = clock()
            reason = blocked(notice)
            if reason:
                return reason, None
        deadline = min(deadline, started + 1)
    return None, deadline


def _pending_trial_window(trials, clock):
    from adaos.services.builder.trial_review_actions import _file_revision
    from adaos.services.development_tickets import PUBLICATION_PERMISSION_PENDING_ACTION_KIND
    from adaos.services.pending_actions import list_pending_actions

    deadline = float("inf")
    for authority, path, revision in trials:
        # A desktop can record the answer before the ticket worker receives it.
        webspace = authority.get("webspace_id")
        started = clock()
        action = list_pending_actions(webspace_id=webspace)["by_id"].get(authority["action_id"])
        domain = (action or {}).get("domain_ref") or {}
        if (not action or action.get("id") != authority["action_id"] or action.get("kind") != PUBLICATION_PERMISSION_PENDING_ACTION_KIND
                or any(domain.get(k) != authority.get(k) for k in ("ticket_id", "task_id", "package_digest"))):
            return "source_check_pending", None
        if action.get("status") in {"responded", "expired", "cancelled"}:
            return "decision_changed", None
        if action.get("status") not in {"pending", "postponed"} or _file_revision(path) != revision:
            return "source_check_pending", None
        expires = min((value for value in (authority.get("expires_at"), action.get("expires_at")) if value is not None), default=float("inf"))
        if expires <= clock():
            return "expired", None
        deadline = min(deadline, started + 1, expires)
    return None, deadline


def _initial_proof(con, service, record, endpoint, route, envelope, token, clock):
    from adaos.services.notifications.delivery import _row_record

    intent_id, data = envelope["envelope_id"], envelope["payload"]["data"]
    def deny(reason, due=None):
        current = clock()
        if reason == "source_check_pending":
            return defer_source_check(intent_id, current)
        return _proof(intent_id, record, current, reason, due)

    members = data.get("members") or [{"notification_id": record["notification_id"], "content_revision": record["content_revision"]}]
    member_ids = {member["notification_id"] for member in members}
    notices = {record["notification_id"]: record}
    for member in members:
        key = member["notification_id"]
        notice = notices.get(key) or _row_record(con, key)
        if (not notice or notice["content_revision"] != member["content_revision"]
                or notice["principal_ref"] != record["principal_ref"] or notice["subnet_ref"] != record["subnet_ref"]):
            return deny("source_changed")
        notices[key] = notice

    trials = []
    reason, deadline = _initial_domain_window(notices, record, service.ctx, clock, trials)
    if reason:
        return deny(reason)
    # Limit the SQLite generation fence to the short final read. Unrelated
    # database writes during the preceding domain I/O do not invalidate it.
    generation = con.execute("PRAGMA data_version").fetchone()[0]
    bound = con.execute("""SELECT p.*, r.payload_json AS route, e.payload_json AS envelope
        FROM notification_outputs o JOIN notification_endpoints p ON p.endpoint_id=o.endpoint_id
        JOIN conversation_output_intents i ON i.intent_id=o.intent_id
        JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
        JOIN conversation_reply_routes r ON r.route_id=i.route_id
        WHERE o.intent_id=? AND o.notification_id=? AND o.content_revision=? AND o.relay_grant_digest=?
          AND p.revision=o.endpoint_revision AND p.route_id=i.route_id AND p.status='active'
          AND p.principal_ref=? AND p.subnet_ref=? AND i.status NOT IN ('suppressed','dead_letter','needs_review','delivered')""",
        (intent_id, record["notification_id"], record["content_revision"], digest(token), record["principal_ref"], record["subnet_ref"])).fetchone()
    if (not bound or bound["endpoint_id"] != endpoint["endpoint_id"] or bound["revision"] != endpoint["revision"]
            or bound["binding_digest"] != data["route_digest"] or json.loads(bound["route"]) != route
            or json.loads(bound["envelope"]) != envelope):
        return deny("binding_or_envelope_changed")
    current = clock()
    guard = data.get("relay_guard") or {}
    deadlines = [data["expires_at"], record["expires_at"]]
    if guard.get("expires_at") is not None:
        deadlines.append(guard["expires_at"])
    if bound["expires_at"] is not None:
        deadlines.append(bound["expires_at"])
    if route.get("expires_at"):
        expires = datetime.fromisoformat(route["expires_at"].replace("Z", "+00:00")).timestamp()
        if expires <= current:
            return deny("route_expired")
        deadlines.append(expires)
    caps = json.loads(bound["capabilities_json"])
    if caps.get("source_audience") != "personal":
        return deny("shared_destination_not_admitted")
    if route["transport"] == "web" and caps.get("permission") != "granted":
        return deny("device_permission_not_granted")
    one_shot = data.get("one_shot")
    if one_shot:
        if not one_shot_current(con, record, one_shot, now=current):
            return deny("decision_changed")
        if one_shot["generation"] is not None:
            expiry = con.execute("SELECT json_extract(payload_json,'$.expires_at') FROM conversation_interactions WHERE interaction_id=?",
                                 (one_shot["decision_ref"],)).fetchone()
            if expiry and expiry[0]:
                deadlines.append(datetime.fromisoformat(expiry[0].replace("Z", "+00:00")).timestamp())
    prefs = service.preferences.read(record["principal_ref"], record["subnet_ref"], connection=con)
    levels = ("public", "private", "sensitive")
    for old in notices.values():
        notice = _row_record(con, old["notification_id"])
        if not notice or notice != old:
            return deny("source_check_pending")
        deadlines.append(notice["expires_at"])
        if notice["notification_id"] in member_ids:
            plan = evaluate_output(notice, prefs, dict(bound), data, now=current)
            if not plan["alert"] or endpoint["endpoint_id"] not in plan["endpoint_ids"]:
                return deny(plan["reason"], plan["next_eligible_at"])
            if plan.get("profile_expires_at") is not None:
                deadlines.append(plan["profile_expires_at"])
            if prefs["quiet_hours"].get("enabled") and not plan.get("quiet_exception"):
                # Quiet-hours boundaries are expressed in local whole minutes.
                deadlines.append((int(current) // 60 + 1) * 60)
            if levels.index(notice["sensitivity"]) > levels.index(caps.get("maximum_sensitivity", "public")):
                return deny("endpoint_sensitivity_denied")
    if trials:
        reason, trial_deadline = _pending_trial_window(trials, clock)
        if reason:
            return deny(reason)
        deadline = min(deadline, trial_deadline)
    if con.execute("PRAGMA data_version").fetchone()[0] != generation:
        return deny("source_check_pending")
    issued = clock()
    if min(deadlines) <= issued:
        return deny("expired")
    deadline = min(deadline, current + 1)
    if deadline <= issued:
        return deny("source_check_pending")
    return _proof(intent_id, {"expires_at": min(deadline, *deadlines)}, issued)


def authorize(intent_id: str, token: str, *, now=None, connection=None) -> dict:
    from adaos.services.notifications.delivery import _row_record
    clock = time.time if now is None else lambda: now
    current = clock()
    service = NotificationService()
    with (nullcontext(connection) if connection is not None else service.store.connect(read_only=True)) as con:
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
                data = envelope["payload"]["data"]
                if data.get("message_update"):
                    return _edit_proof(con, service.ctx, record, endpoint, route, envelope, token, current=current, clock=clock)
                return _initial_proof(con, service, record, endpoint, route, envelope, token, clock)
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
