"""Private source activity, exact delivery explanations and scoped preferences."""
from __future__ import annotations

import json

from adaos.domain.notifications import NotificationConflict, NotificationError
from adaos.services.notifications.actions import decision_refs
from adaos.services.notifications.audiences import source_access
from adaos.services.notifications.policy import effective_choice, explain


_DAYS = 7
_EVENT_LIMIT = 500
_DELIVERY_LIMIT = 500

_ELIGIBILITY = {
    "current_user": ("This event belongs to your activity", "Событие связано с вашей работой"),
    "authorized_assignees": ("You are an eligible assignee", "Вы назначены ответственным"),
    "shared_audience": ("You are a participant at the source", "Вы участник в источнике события"),
    "unknown": ("Recipient evidence is unavailable", "Причина выбора получателя недоступна"),
}


def _category(con, record):
    row = con.execute("SELECT catalog_json FROM notification_catalogs WHERE catalog_key=?",
                      (record.get("catalog_key"),)).fetchone()
    return json.loads(row[0])["categories"].get(record["category_id"], {}) if row else {}


def _scope(record):
    return {key: record[key] for key in ("subnet_ref", "application_id", "category_id")} | {
        "purpose": "pending_action" if decision_refs(record) else "notification",
    }


def recent_sources(service, principal, subnet):
    """Summarize bounded admission and delivery facts without exposing message content."""
    now = service.clock()
    start = now - _DAYS * 86400
    grouped, records = {}, {}
    with service.store.connect(read_only=True) as con:
        prefs = service.preferences.read(principal, subnet, connection=con)
        rows = con.execute("""SELECT n.*, i.created_at AS observed_at
            FROM notification_intents i JOIN notification_records n
              ON n.notification_id=i.notification_id AND n.principal_ref=i.principal_ref
            WHERE i.principal_ref=? AND n.subnet_ref=? AND i.created_at>=?
            AND json_extract(i.receipt_json,'$.status') IN ('committed','suppressed')
            AND json_extract(n.record_json,'$.test_only')=0
            ORDER BY i.created_at DESC,i.intent_id DESC LIMIT ?""",
            (principal, subnet, start, _EVENT_LIMIT + 1)).fetchall()
        for row in rows[:_EVENT_LIMIT]:
            record = records.get(row["notification_id"])
            if record is None:
                record = service.store.record(row)
                if not source_access(con, record):
                    continue
                records[row["notification_id"]] = record
            scope = _scope(record)
            key = (scope["application_id"], scope["category_id"], scope["purpose"])
            if key not in grouped:
                category = _category(con, record)
                decision = record["decision"]
                reason = decision.get("reason", "unknown")
                grouped[key] = {
                    "scope": scope, "author_label": record["author_label"],
                    "title_key": category.get("title_key"), "purpose_key": category.get("purpose_key"),
                    "last_observed_at": row["observed_at"], "events_observed": 0,
                    "effective": effective_choice(scope, prefs, now=now), "outcomes": {},
                    "latest_decision": {"reason": reason, "explanation": explain(reason),
                                        "next_eligible_at": decision.get("next_eligible_at")},
                }
            grouped[key]["events_observed"] += 1

        # A known admitted catalog can explain an empty category without guessing
        # which other Applications or shared sources are visible to this user.
        for record in {r["catalog_key"]: r for r in records.values() if r.get("catalog_key")}.values():
            row = con.execute("SELECT catalog_json FROM notification_catalogs WHERE catalog_key=?",
                              (record["catalog_key"],)).fetchone()
            if not row:
                continue
            for category_id, category in json.loads(row[0])["categories"].items():
                key = (record["application_id"], category_id, "notification")
                if (any((*key[:2], kind) in grouped for kind in ("notification", "pending_action"))
                        or category["recipient_policy"] != "current_user" or len(grouped) >= _EVENT_LIMIT):
                    continue
                scope = {"subnet_ref": subnet, "purpose": "notification",
                         "application_id": key[0], "category_id": key[1]}
                grouped[key] = {
                    "scope": scope, "author_label": record["author_label"],
                    "title_key": category.get("title_key"), "purpose_key": category.get("purpose_key"),
                    "last_observed_at": None, "events_observed": 0,
                    "effective": effective_choice(scope, prefs, now=now), "outcomes": {},
                }

        outcomes = _deliveries(con, records, since=start, limit=_DELIVERY_LIMIT + 1)
        seen = set()
        for row in outcomes[:_DELIVERY_LIMIT]:
            record = records[row["notification_id"]]
            scope = _scope(record)
            key = (scope["application_id"], scope["category_id"], scope["purpose"])
            identity = (key, row["intent_id"])
            if identity in seen:
                continue
            seen.add(identity)
            endpoint = grouped[key]["outcomes"].setdefault(row["endpoint_id"], {})
            endpoint[row["status"]] = endpoint.get(row["status"], 0) + 1
    return {"items": list(grouped.values()), "observed_since": start, "observed_until": now,
            "sample_limited": len(rows) > _EVENT_LIMIT or len(outcomes) > _DELIVERY_LIMIT,
            "policy_revision": prefs["revision"]}


def _deliveries(con, records, *, since, limit):
    if not records:
        return []
    marks = ",".join("?" for _ in records)
    return con.execute(f"""SELECT m.notification_id,m.content_revision,i.intent_id,i.status,
            i.updated_at,o.endpoint_id,o.policy_revision,o.digest_window_id,
            json_extract(e.payload_json,'$.payload.data.policy_snapshot') AS policy_snapshot
        FROM notification_output_members m
        JOIN notification_outputs o ON o.intent_id=m.intent_id
        JOIN conversation_output_intents i ON i.intent_id=o.intent_id
        JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
        LEFT JOIN notification_message_updates u ON u.update_intent_id=i.intent_id
        WHERE m.notification_id IN ({marks}) AND i.updated_at>=? AND u.update_intent_id IS NULL
        ORDER BY i.updated_at DESC,i.intent_id DESC LIMIT ?""", (*records, since, limit)).fetchall()


def explain_record(service, principal, subnet, notification_id):
    with service.store.connect(read_only=True) as con:
        record = service.get(principal, notification_id, connection=con)
        if not record or record["subnet_ref"] != subnet or record.get("admission_muted"):
            return None
        category = _category(con, record)
        eligibility = category.get("recipient_policy", "unknown")
        en, ru = _ELIGIBILITY.get(eligibility, _ELIGIBILITY["unknown"])
        prefs = service.preferences.read(principal, subnet, connection=con)
        current, _ = service.evaluate_delivery(con, record, prefs)
        outputs = _deliveries(con, [notification_id], since=0, limit=51)
    deliveries = []
    for row in outputs[:50]:
        item = dict(row)
        item["policy_snapshot"] = json.loads(item["policy_snapshot"]) if item["policy_snapshot"] else None
        if item["policy_snapshot"] and item["policy_snapshot"].get("reason"):
            item["explanation"] = explain(item["policy_snapshot"]["reason"])
        deliveries.append(item)
    return {
        "scope": _scope(record),
        "eligibility": {"reason": eligibility, "en": en, "ru": ru},
        "source_revision": record["source_revision"], "catalog_digest": record["catalog_digest"],
        "recorded_decision": record["decision"], "current_decision": current,
        "deliveries": deliveries, "sample_limited": len(outputs) > 50,
    }


def rule_view(service, principal, subnet, scope, *, preferences=None):
    prefs = preferences or service.preferences.read(principal, subnet)
    rule = next((item["choice"] for item in prefs["rules"] if {"subnet_ref": subnet, **item["scope"]} == scope), None)
    inherited = {**prefs, "rules": [item for item in prefs["rules"] if {"subnet_ref": subnet, **item["scope"]} != scope]}
    now = service.clock()
    effective = effective_choice(scope, prefs, now=now)
    return {"scope": scope, "policy_revision": prefs["revision"], "rule": rule,
            "effective": effective,
            "inherited": effective_choice(scope, inherited, now=now)}


def set_rule(service, principal, subnet, scope, choice, *, expected_revision, preview=False):
    if not scope or scope.get("subnet_ref") != subnet:
        raise NotificationError("rule scope needs the current subnet")
    prefs = service.preferences.read(principal, subnet)
    if prefs["revision"] != expected_revision:
        raise NotificationConflict("interaction policy revision changed")
    rules = [item for item in prefs["rules"] if {"subnet_ref": subnet, **item["scope"]} != scope]
    if choice is not None:
        rules.append({"scope": scope, "choice": choice})
    settings = {**prefs, "rules": rules}
    if choice is None and scope.get("conversation_id") and not scope.get("thread_id"):
        # A reset deliberately opts out of any older per-chat route selection.
        settings["inherited_conversations"] = list(dict.fromkeys([
            *prefs.get("inherited_conversations", []), scope["conversation_id"],
        ]))
    if preview:
        settings = service.validate_preferences(principal, subnet, settings)
        view = rule_view(service, principal, subnet, scope, preferences=settings)
        now = service.clock()
        sample = {**scope, "principal_ref": principal, "source_state": "active", "expires_at": now + 86400}
        with service.store.connect(read_only=True) as con:
            view["preview"], _ = service.evaluate_delivery(con, sample, settings, now=now, admission=True)
        return view
    settings = service.write_preferences(principal, subnet, settings, expected_revision=expected_revision)
    return rule_view(service, principal, subnet, scope, preferences=settings)
