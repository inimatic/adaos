from types import SimpleNamespace

import pytest

from adaos.services import conversation_delivery
from adaos.services.builder import trial_review_actions as reviews
from adaos.services.component_updates import ComponentUpdateService
from adaos.services.notifications import message_updates, relay
from test_notification_runtime import notification_runtime
from test_trial_review_message_updates import confirmed, current_edits, review_environment


@pytest.mark.parametrize("change", ["none", "endpoint expires shortly", "endpoint expired", "endpoint revoked", "copy replaced", "review changed"])
def test_slow_domain_check_issues_a_fresh_bounded_proof_for_the_same_copy(review_environment, monkeypatch, tmp_path, change):
    service, clock, active, source, _, principal = review_environment
    interaction = reviews._interaction("trial-review.freshness", principal, active, "ru")
    reviews._notify(service.ctx, active, interaction, principal, "ru")
    assert conversation_delivery.dispatch_once(transport="max", now=clock[0])
    with service.store.connect(read_only=True) as con:
        original = con.execute("SELECT intent_id FROM conversation_output_intents WHERE route_id='route:max'").fetchone()[0]
    confirmed(service, original, "max", ["mid.freshness"])
    source["verdict"] = "accept_result"
    clock[0] += 11
    assert message_updates.reconcile_message_updates(service) == 1
    edit = current_edits(service)["max"]
    guard = edit["payload"]["data"]["relay_guard"]
    endpoint = edit["payload"]["data"]["endpoint_id"]
    elapsed = 3.25
    journal = tmp_path / "review.json"
    monkeypatch.setattr(ComponentUpdateService, "state_path", property(lambda _: journal))
    if change.startswith("endpoint expir"):
        remaining = .4 if change == "endpoint expires shortly" else -.1
        with service.store.connect() as con:
            con.execute("UPDATE notification_endpoints SET expires_at=? WHERE endpoint_id=?",
                        (clock[0] + elapsed + remaining, endpoint))
            con.commit()
    original_authorize = message_updates.authorize_edit
    calls = []

    def slow_check(con, *args, **kwargs):
        result = original_authorize(con, *args, **kwargs)
        assert result
        calls.append(True)
        clock[0] += elapsed
        if change == "review changed":
            source["verdict"] = "revise"
            journal.write_text('{"verdict":"revise"}', encoding="utf-8")
        if change in {"endpoint revoked", "copy replaced"}:
            with service.store.connect() as writer:
                if change == "endpoint revoked":
                    writer.execute("UPDATE notification_endpoints SET status='revoked',revision=revision+1 WHERE endpoint_id=?", (endpoint,))
                else:
                    writer.execute("DELETE FROM notification_message_copy_edits WHERE original_intent_id=?", (original,))
                writer.commit()
        return result

    monkeypatch.setattr(message_updates, "authorize_edit", slow_check)
    monkeypatch.setattr(relay, "time", SimpleNamespace(time=lambda: clock[0]))
    proof = relay.authorize(guard["intent_id"], guard["token"])
    assert calls == [True]
    if change in {"none", "endpoint expires shortly"}:
        assert proof["allowed"] and len(proof["message_update_digest"]) == 64
        assert proof["valid_until"] - clock[0] == pytest.approx(1 if change == "none" else .4, abs=.0001)
    else:
        assert not proof["allowed"] and proof["valid_until"] <= clock[0]
        assert "message_update_digest" not in proof
        if change == "review changed":
            assert proof["reason"] == "trial_review_changed" and proof["next_eligible_at"] > clock[0]
