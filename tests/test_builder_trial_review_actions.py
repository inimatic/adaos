from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from adaos.services import conversation_interactions, conversation_store
from adaos.services.agent_context import get_ctx
from adaos.services.builder import trial_reviews, trial_review_actions
from adaos.services.component_updates import ComponentUpdateService, _notice_id
from adaos.services.pending_action_projection import project_pending_action_from_store
from adaos.services.trial_permission_actions import owner_ref


@pytest.mark.parametrize(("verdict", "retired"), [("revise", True), ("accept_result", False), ("accept_result", True)])
def test_review_survives_skill_scenario_projection_restart_and_external_verdict(tmp_path, monkeypatch, verdict, retired):
    ctx = get_ctx()
    principal = owner_ref(ctx)
    dest = {"scenario_id": "player", "webspace_id": "desk", "zone": "lo", "subnet_id": trial_review_actions.current_subnet_id(ctx)}
    ref = {"candidate_id": "candidate-hifi", "package_digest": "sha256:" + "a" * 64, "release_digest": "sha256:" + "b" * 64}
    expires = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    activation = {"status": "active", "audience": "owner", "candidate_ref": ref, "target": dest, "expires_at": expires}
    trial = {"status": "trial", "version": "1.1", "candidate_id": ref["candidate_id"],
             "candidate_digest": ref["package_digest"], "release_digest": ref["release_digest"]}
    ready = {"ok": True, "mode": "immutable_candidate_trial_workspace", "trial": trial, "activation": activation,
             "changelog": {"changes": ["Resume a scan from its checkpoint"]}}
    session = {"status": "completed", "change_set_id": "change-1", "object_type": "skill",
               "object_id": "player_agent", "last_result_summary": {"changed_path_count": 2, "tests": "passed"}}
    selection = SimpleNamespace(source="local_trial", release_digest=ref["release_digest"], runtime_root_ref="trial:player")
    release = SimpleNamespace(accepted_candidate_id=ref["candidate_id"])
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_application",
                        lambda *_: SimpleNamespace(publisher_ref="subnet:" + dest["subnet_id"]))
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_runtime_selection", lambda *_: selection)
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_release", lambda *_: release)
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_verified_release_projection", lambda *_: {
        "accepted_candidate_id": release.accepted_candidate_id, "version": trial["version"]})
    monkeypatch.setattr(trial_reviews.CandidateStore, "load", lambda *_: SimpleNamespace(**ref, status="accepted"))
    monkeypatch.setattr(trial_reviews.TrialActivationStore, "load", lambda *_: activation)
    service = ComponentUpdateService(tmp_path)
    def write_skill():
        return service.record_aprobation(component_type="skill", component_id="player_agent", webspace_id="desk",
            aprobation=ready, ticket_ids=["dticket.review"], builder_session=session)
    write_skill()
    service.record_aprobation(component_type="scenario", component_id="player", webspace_id="desk", aprobation={
        "trial": trial, "source_kind": "builder_local_trial", "runtime_selection": {
            "application_id": "player", "source": "local_trial", "runtime_root_ref": selection.runtime_root_ref}})
    nid = _notice_id("scenario", "player", ref["candidate_id"])
    assert service.trial_review(nid)["ticket_ids"] == ["dticket.review"]
    before_open = service.state_path.read_bytes()
    page = service.trial_review_page(nid, actor=principal, subnet_id=dest["subnet_id"], include_outcome=True)
    assert page["review"]["candidate_ref"] == ref and "outcome" not in page
    assert page["notice"]["notice_id"] == nid and page["notice"]["ticket_ids"] == ["dticket.review"]
    assert page["notice"]["viewer_state"] == {} and service.state_path.read_bytes() == before_open
    assert service.trial_review_page(nid, actor=principal, subnet_id="foreign", include_outcome=True) is None
    first = service.reconcile_trial_reviews(ctx)
    assert len(first) == 1
    restarted = ComponentUpdateService(tmp_path)
    assert restarted.reconcile_trial_reviews(ctx) == first
    result = trial_review_actions.NotificationService(ctx).store
    with result.connect(read_only=True) as con:
        rows = list(con.execute("SELECT * FROM notification_records WHERE source_id=?", (nid,)))
        assert len(rows) == 1
        notice = result.record(rows[0])
    assert notice["principal_ref"] == principal
    assert "dticket.review" in notice["text"] and "trial_review_id=" + nid in notice["text"]
    identity, = notice["decision_refs"]
    participant = {"kind": "user", "actor_id": principal}
    view = project_pending_action_from_store(identity, principal=participant)
    assert view["status"] == "awaiting_decision" and all(c["target_ref"]["notice_id"] == nid for c in view["choices"])
    assert {c["id"] for c in view["choices"]} == {"open_trial", "plan_changes"}
    with pytest.raises(ValueError, match="Open the reviewed result"):
        conversation_interactions.submit_response(identity, actor_id=principal, expected_generation=0,
            idempotency_key="open", action_token=view["choices"][0]["action_token"])
    assert service.trial_review(nid) and restarted.reconcile_trial_reviews(ctx) == first
    activation["candidate_ref"] = {**ref, "release_digest": "sha256:" + "c"*64}
    assert service.trial_review(nid) is None
    if retired:
        assert restarted.reconcile_trial_reviews(ctx) == []
        assert conversation_store.get_interaction(identity)["status"] == "superseded"
    activation["candidate_ref"] = deepcopy(ref)
    if verdict == "accept_result":
        from adaos.services.builder.automation import BuilderAutomationService
        args = dict(candidate_id=ref["candidate_id"], candidate_digest=ref["package_digest"], webspace_id="desk", actor=principal)
        with pytest.raises(ValueError):
            restarted.accept_review(nid, **{**args, "webspace_id": "other"})
        with pytest.raises(ValueError):
            restarted.accept_review(nid, **{**args, "candidate_digest": "sha256:" + "d"*64})
        calls = []
        def accept_result(**command):
            calls.append(command)
            assert command == dict(object_type="skill", object_id="player_agent", decision="accept_result",
                                   actor=principal, expected_candidate_id=ref["candidate_id"],
                                   expected_candidate_digest=ref["package_digest"])
            if not retired:
                activation["status"] = "inactive"
                assert restarted.reconcile_trial_reviews(ctx) == []
                assert conversation_store.get_interaction(identity)["status"] == "awaiting_input"
                activation["status"] = "active"
            trial.update(status="reviewed", decision="accept_result")
            write_skill()
            raise RuntimeError("response lost after persisting review")
        monkeypatch.setattr(BuilderAutomationService, "from_context", lambda: SimpleNamespace(decide_aprobation=accept_result))
        with pytest.raises(RuntimeError, match="response lost"):
            restarted.accept_review(nid, **args)
        receipt = ComponentUpdateService(tmp_path).accept_review(nid, **args)
        assert receipt["status"] == "reviewed" and not receipt["workspace_committed"]
        assert restarted.accept_review(nid, **args) == receipt and len(calls) == 1
        assert restarted.reconcile_trial_reviews(ctx) == []
        resolved = conversation_store.get_interaction(identity)
        assert resolved["status"] == "completed" and resolved["metadata"]["domain_verdict"] == "accept_result"
        assert restarted.reconcile_trial_reviews(ctx) == []
        assert conversation_store.get_interaction(identity)["generation"] == resolved["generation"]
        assert conversation_store.list_interaction_responses(identity) == []
        assert restarted.trial_review(nid) is None
        assert restarted.trial_review_page(nid, actor=principal, subnet_id=dest["subnet_id"]) is None
        page = restarted.trial_review_page(nid, actor=principal, subnet_id=dest["subnet_id"], include_outcome=True)
        assert page["review"] is None and not page["notice"]["transition"]["requires_user_decision"]
        assert page["outcome"]["state"] == "reviewed" and page["outcome"]["candidate_ref"] == ref
        assert "stable_destination" not in page["outcome"]

        selection.source = "stable_installation"
        installed = SimpleNamespace(status="active", installed_release_digest="another-release")
        monkeypatch.setattr(trial_reviews.ApplicationStore, "get_installation", lambda *_: installed)
        def result():
            return restarted.trial_review_page(nid, actor=principal, subnet_id=dest["subnet_id"], include_outcome=True)["outcome"]
        assert result()["state"] == "reviewed"
        installed.installed_release_digest = ref["release_digest"]
        stable = result()
        assert stable["state"] == "stable" and stable["target"] == dest
        assert stable["stable_destination"]["expected_scenario_id"] == "player"
        assert stable["stable_destination"]["webspace_id"] == "desk" and "trial_review_id" not in stable["stable_destination"]
        installed.status = "degraded"
        assert "stable_destination" not in result()
        installed.status = "active"
        selection.release_digest = "new-selection"
        assert "stable_destination" not in result()
        def removed_release(*_):
            raise FileNotFoundError
        monkeypatch.setattr(trial_reviews.ApplicationStore, "get_verified_release_projection", removed_release)
        assert result()["state"] == "reviewed" and "stable_destination" not in result()
        retained = restarted._read()
        source = retained["review_sources"][ref["candidate_id"]]
        source["review_intent"]["candidate_digest"] = "sha256:" + "e" * 64
        assert trial_reviews.review_outcome(tmp_path, retained["notices"][nid], source, subnet_id=dest["subnet_id"]) is None
        return
    trial.update(status="rejected", decision="revise")
    write_skill()
    assert restarted.reconcile_trial_reviews(ctx) == []
    assert conversation_store.get_interaction(identity)["metadata"]["domain_verdict"] == "revise"
    assert restarted.trial_review(nid) is None
    outcome = restarted.trial_review_page(nid, actor=principal, subnet_id=dest["subnet_id"], include_outcome=True)["outcome"]
    assert outcome["state"] == "changes_requested" and "stable_destination" not in outcome
    trial.update(status="trial", decision=None)
    write_skill()
    assert restarted.reconcile_trial_reviews(ctx) == []
