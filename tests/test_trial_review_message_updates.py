from dataclasses import replace
from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace

import pytest

from adaos.sdk import navigation
from adaos.services import conversation_delivery, durable_delivery, max_delivery, telegram_delivery
from adaos.services.builder import trial_review_actions as reviews, trial_reviews
from adaos.services.component_updates import ComponentUpdateService, _notice_id
from adaos.services.notifications.message_updates import reconcile_message_updates
from adaos.services.notifications.relay import authorize
from adaos.services.trial_permission_actions import owner_ref
from test_notification_delivery import configure
from test_notification_runtime import notification_runtime


def confirmed(service, intent, channel, ids):
    with service.store.connect(read_only=True) as con:
        attempt = con.execute("SELECT transport_attempt_id FROM conversation_output_intents WHERE intent_id=?", (intent,)).fetchone()[0]
        if channel == "max":
            key = con.execute("SELECT operation_key FROM max_outbound_attempts WHERE attempt_id=?", (attempt,)).fetchone()[0]
        else:
            key = telegram_delivery.get_attempt(attempt)["operation_key"]
    receipt = {"schema": f"adaos.{channel}.delivery_receipt.v1", "receipt_id": f"receipt:{attempt}",
               "delivery_attempt_id": attempt, "operation_key": key, "transport": channel,
               "delivered": True, "external_message_ids": ids, "error": None, "completed_at": durable_delivery._now()}
    if channel == "telegram":
        conversation_delivery.apply_receipt({**receipt, "duplicate_suppressed": 0})
    else:
        max_delivery.complete(receipt)


def current_edits(service):
    with service.store.connect(read_only=True) as con:
        rows = con.execute("""SELECT r.transport,c.update_intent_id FROM notification_message_copy_edits c
            JOIN conversation_output_intents i ON i.intent_id=c.original_intent_id
            JOIN conversation_reply_routes r ON r.route_id=i.route_id""").fetchall()
    return {row[0]: durable_delivery.get_envelope(row[1]) for row in rows}


@pytest.fixture
def review_environment(notification_runtime, monkeypatch):
    service, binding, _, clock = notification_runtime
    ctx = service.ctx
    clock[0] = time.time()
    principal = owner_ref(ctx)
    configure(service, replace(binding, principal_ref=principal))
    ref = {"candidate_id": "media-4", "package_digest": "sha256:" + "a" * 64, "release_digest": "sha256:" + "b" * 64}
    target = {"subnet_id": "A", "zone": "lo", "webspace_id": "desktop", "scenario_id": "player"}
    nid = _notice_id("scenario", "player", ref["candidate_id"])
    source = {"candidate_ref": ref, "target": target, "version": "1.4", "verdict": None, "change_set_id": "change.4",
              "changes": [], "ticket_ids": []}
    notice = {"notice_id": nid, "source_kind": "builder_local_trial", "component": {"type": "scenario", "id": "player"},
              "candidate": {"id": ref["candidate_id"], "digest": ref["package_digest"], "release_digest": ref["release_digest"]},
              "runtime_selection": {"application_id": "studio"}, "review_state": "pending", "webspace_id": "desktop",
              "status": "active", "title": "Studio"}
    active = {**source, "notice_id": nid, "application_id": "studio", "title": "Studio",
              "expires_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()}
    selected = SimpleNamespace(source="local_trial", release_digest=ref["release_digest"])
    store = trial_reviews.ApplicationStore
    monkeypatch.setattr(store, "get_application", lambda *_: SimpleNamespace(publisher_ref="subnet:A"))
    monkeypatch.setattr(store, "get_verified_release_projection", lambda *_: {"accepted_candidate_id": "media-4", "version": "1.4"})
    monkeypatch.setattr(store, "get_runtime_selection", lambda *_: selected)
    monkeypatch.setattr(store, "get_installation", lambda *_: SimpleNamespace(status="active", installed_release_digest=ref["release_digest"]))
    monkeypatch.setattr(ComponentUpdateService, "trial_review", lambda *_: None if source["verdict"] else active)
    monkeypatch.setattr(ComponentUpdateService, "_read", lambda _: {"notices": {nid: notice}, "review_sources": {"media-4": source}})
    monkeypatch.setattr(reviews, "NotificationService", lambda _: service)

    class Root:
        def request(self, method, path, **kwargs):
            if path.endswith("/capabilities"):
                return {"schema": "adaos.notifications.relay_capabilities.v1", "guard_version": 1,
                        "online_source_check": True, "personal_destinations_only": True, "authority_routing_version": 1,
                        "telegram_message_updates": True}
            return {"ok": True, "accepted": True, "guard_version": 1}

    monkeypatch.setattr(max_delivery, "root_client", Root)
    return service, clock, active, source, selected, principal


def test_settled_equal_review_render_avoids_writer_binding_hydration_but_new_outcome_rechecks(review_environment, monkeypatch):
    from adaos.services.notifications import delivery

    service, clock, active, source, selected, principal = review_environment
    interaction = reviews._interaction("trial-review.addressed", principal, active, "ru")
    reviews._notify(service.ctx, active, interaction, principal, "ru")
    for channel in ("max", "telegram"):
        assert conversation_delivery.dispatch_once(transport=channel, now=clock[0])
    with service.store.connect(read_only=True) as con:
        originals = dict(con.execute("""SELECT r.transport,i.intent_id FROM conversation_output_intents i
            JOIN conversation_reply_routes r ON r.route_id=i.route_id"""))
    mids = {"telegram": ["593"], "max": ["mid.fixture"]}
    for channel in ("max", "telegram"):
        confirmed(service, originals[channel], channel, mids[channel])
    source["verdict"] = "accept_result"
    clock[0] += 11
    assert reconcile_message_updates(service) == 2
    accepted = current_edits(service)
    for channel, envelope in accepted.items():
        assert conversation_delivery.dispatch_once(transport=channel, now=clock[0])
        confirmed(service, envelope["envelope_id"], channel, mids[channel])
    accepted = current_edits(service)
    from adaos.services.notifications import message_updates
    real_record = delivery._row_record
    reads = []
    def observe_record(con, notification_id):
        reads.append(con.in_transaction)
        return real_record(con, notification_id)
    monkeypatch.setattr(delivery, "_row_record", observe_record)
    clock[0] += 11
    assert reconcile_message_updates(service) == 0
    assert reads and not any(reads)  # one source observation, no effect binding under the writer
    assert current_edits(service) == accepted
    with service.store.connect(read_only=True) as con:
        rows = con.execute("SELECT check_after FROM notification_message_updates WHERE original_intent_id IN (?,?)",
                           tuple(originals.values())).fetchall()
        assert len(rows) == 2 and all(row[0] == clock[0] + message_updates._CHECK_SECONDS for row in rows)
    source["verdict"] = "revise"
    clock[0] += 11
    reads.clear()
    assert reconcile_message_updates(service) == 2
    assert any(reads)  # a genuinely changed render still enters full current binding/effect
    assert current_edits(service) != accepted


def test_no_outcome_atomically_updates_only_due_schedule(review_environment):
    from adaos.services.notifications.message_updates import _record_check, _CHECK_SECONDS

    service, clock, *_ = review_environment
    now = clock[0]
    with service.store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        con.executemany("INSERT INTO notification_message_updates VALUES(?,?,?)", [
            ("future", now + 50, None),
            ("registered", now - 10, "legacy.exact"),
            ("due", now - 20, None),
        ])
        for key in ("future", "registered", "due", "missing"):
            assert _record_check(service, con, key, None, now) == 0
        rows = {row[0]: tuple(row[1:]) for row in con.execute(
            "SELECT original_intent_id,check_after,update_intent_id FROM notification_message_updates")}
        con.commit()
    assert rows == {"future": (now + 50, None), "registered": (now - 10, "legacy.exact"),
                    "due": (now + _CHECK_SECONDS, None), "missing": (now + _CHECK_SECONDS, None)}


def test_review_edits_the_two_receipted_originals_through_acceptance_and_stable(review_environment):
    service, clock, active, source, selected, principal = review_environment
    ctx, nid = service.ctx, active["notice_id"]
    interaction = reviews._interaction("trial-review.test", principal, active, "ru")
    notification = reviews._notify(ctx, active, interaction, principal, "ru")
    # The previously shipped messages had no special review marker or stored locale.
    with service.store.connect() as con:
        con.execute("UPDATE notification_records SET record_json=json_remove(record_json,'$.producer_binding.authority.locale') WHERE notification_id=?", (notification,))
        con.commit()
    for channel in ("max", "telegram"):
        assert conversation_delivery.dispatch_once(transport=channel, now=clock[0])
    with service.store.connect(read_only=True) as con:
        originals = dict(con.execute("SELECT r.transport,i.intent_id FROM conversation_output_intents i JOIN conversation_reply_routes r ON r.route_id=i.route_id"))
    mids = {"telegram": ["492"], "max": ["mid.left"]}
    confirmed(service, originals["max"], "max", mids["max"])
    assert reconcile_message_updates(service) == 0
    source["verdict"] = "accept_result"
    clock[0] += 11
    assert reconcile_message_updates(service) == 1
    confirmed(service, originals["telegram"], "telegram", mids["telegram"])
    assert reconcile_message_updates(service) == 1
    assert reconcile_message_updates(service) == 0
    accepted = current_edits(service)
    for channel, edit in accepted.items():
        lines = edit["payload"]["text"].splitlines()
        assert lines[:3] == ["Studio 1.4", "Вы приняли результат Trial.", "Посмотреть решение"]
        assert navigation.parse_url(lines[-1])["trial_review_id"] == nid
        data = edit["payload"]["data"]
        assert data["message_update"]["external_message_id"] == mids[channel][0]
        guard = data["relay_guard"]
        assert authorize(guard["intent_id"], guard["token"])["allowed"]
        assert conversation_delivery.dispatch_once(transport=channel, now=clock[0])
    confirmed(service, accepted["max"]["envelope_id"], "max", mids["max"])
    selected.source = "stable_installation"
    clock[0] += 11
    assert reconcile_message_updates(service) == 1
    assert current_edits(service)["telegram"]["envelope_id"] == accepted["telegram"]["envelope_id"]
    confirmed(service, accepted["telegram"]["envelope_id"], "telegram", mids["telegram"])
    clock[0] += 11
    assert reconcile_message_updates(service) == 1
    stable = current_edits(service)
    for channel, envelope in stable.items():
        text = envelope["payload"]["text"]
        assert "Stable" in text and "trial_review_id" not in text
        assert navigation.parse_url(text.splitlines()[-1])["expected_scenario_id"] == "player"
        assert conversation_delivery.dispatch_once(transport=channel, now=clock[0])
        confirmed(service, envelope["envelope_id"], channel, mids[channel])
    clock[0] += 11
    assert reconcile_message_updates(service) == 0
    source["verdict"] = "revise"
    clock[0] += 11
    assert reconcile_message_updates(service) == 2
    rework = current_edits(service)
    for envelope in rework.values():
        lines = envelope["payload"]["text"].splitlines()
        assert lines[:3] == ["Studio 1.4", "Trial возвращён на доработку.", "Посмотреть решение"]
        assert navigation.parse_url(lines[-1])["trial_review_id"] == nid
    source["verdict"] = "rolled_back"
    for channel, envelope in rework.items():
        guard = envelope["payload"]["data"]["relay_guard"]
        assert not authorize(guard["intent_id"], guard["token"])["allowed"]
        assert conversation_delivery.dispatch_once(transport=channel, now=clock[0])
    clock[0] += 11
    assert reconcile_message_updates(service) == 2
    for envelope in current_edits(service).values():
        assert "Выполнен откат" in envelope["payload"]["text"]


def test_split_review_updates_every_original_part_without_changing_the_other_endpoint(review_environment):
    service, clock, active, source, _, principal = review_environment
    # This satisfies the 3000-character notification limit and spans two UTF-16 MAX messages.
    active["changes"] = ["🎧" * 950, "🎵" * 950]
    interaction = reviews._interaction("trial-review.split", principal, active, "en")
    reviews._notify(service.ctx, active, interaction, principal, "en")
    assert conversation_delivery.dispatch_once(transport="max", now=clock[0])
    with service.store.connect(read_only=True) as con:
        original = con.execute("SELECT intent_id FROM conversation_output_intents WHERE route_id='route:max'").fetchone()[0]
    confirmed(service, original, "max", ["mid.heading", "mid.link"])
    source["verdict"] = "revise"
    assert reconcile_message_updates(service) == 2
    with service.store.connect(read_only=True) as con:
        rows = con.execute("SELECT update_intent_id FROM notification_message_copy_edits WHERE original_intent_id=?", (original,)).fetchall()
    edits = [durable_delivery.get_envelope(row[0])["payload"] for row in rows]
    assert {e["data"]["message_update"]["external_message_id"] for e in edits} == {"mid.heading", "mid.link"}
    assert all("The Trial was returned for changes." in e["text"] for e in edits)
    assert reconcile_message_updates(service) == 0
