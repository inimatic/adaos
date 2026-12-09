from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
from types import SimpleNamespace

import pytest

from adaos.sdk import navigation
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.agent_context import get_ctx
from adaos.services.applications.development import ApplicationDevelopmentCoordinator
from adaos.services.applications.source_trial_review import completed_checkpoint
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.builder import trial_reviews, trial_review_actions
from adaos.services.builder.work_plans import TrialDecisionConflict
from adaos.services.component_updates import ComponentUpdateService
from adaos.services.trial_permission_actions import owner_ref


@pytest.fixture
def trial(tmp_path, monkeypatch):
    subnet = trial_review_actions.current_subnet_id(get_ctx())
    target = dict(subnet_id=None, zone=None, webspace_id="desk", scenario_id="player", space_kind="workspace")
    ref = dict(candidate_id="player-2", release_digest="sha256:" + "a" * 64, package_digest="sha256:" + "b" * 64)
    activation = dict(status="active", audience="owner", candidate_ref=ref, target=target, project_ref={"kind": "scenario"},
                      expires_at=(datetime.now(timezone.utc) + timedelta(days=5)).isoformat())
    checkpoint = dict(change_id="scan", operation_id="forge-scan", source_snapshot_digest="sha256:" + "c" * 64)
    candidate = dict(ref, project_id="music", version="1.2", source_ref={"revision": "d" * 40}, change_ids=["scan"])
    release = dict(project_id="music", release_digest=ref["release_digest"], version="1.2", composition_lock={
        "members": [{"ref": "skill:scanner", "lifecycle": "bound"}, {"ref": "skill:shared", "lifecycle": "shared"}]})
    custody = dict(project_id="music", change_id="scan", operation_id="forge-scan", snapshot_digest=checkpoint["source_snapshot_digest"],
                   commit=candidate["source_ref"]["revision"], state="remote_confirmed", subnet_id=subnet)
    selection = dict(source="local_trial", application_id="music", webspace_id="desk", release_digest=ref["release_digest"],
                     runtime_root_ref="trial:player-2")
    operation = dict(schema="adaos.application.development_operation.v1", action="create_trial", status="succeeded",
                     operation_id="appdevop.native", application_id="music", subnet_ref="subnet:" + subnet, created_at="2026-12-01",
                     intent={"source_checkpoint": checkpoint, "source_webspace_id": "desk-dev"}, result={
        "ok": True, "candidate": candidate, "release": release, "source_checkpoint": custody, "source_checkpoint_identity": dict(checkpoint),
        "source_validation": {"receipt_digest": "verified"}, "placement": {"ok": True, "runtime_selection": selection,
        "trial_activation": activation}})
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    atomic_write_json(coordinator._path(operation["operation_id"]), operation)
    monkeypatch.setattr(navigation, "runtime_scope", lambda: {"zone": "ru", "subnet_id": subnet})
    monkeypatch.setattr(trial_reviews.TrialActivationStore, "load", lambda *_: activation)
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_application", lambda *_: SimpleNamespace(publisher_ref="subnet:" + subnet))
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_runtime_selection", lambda *_: SimpleNamespace(**selection))
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_release", lambda *_: SimpleNamespace(accepted_candidate_id="player-2"))
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_verified_release_projection",
                        lambda *_: {"accepted_candidate_id": "player-2", "version": "1.2"})
    monkeypatch.setattr(trial_reviews.CandidateStore, "load", lambda *_: SimpleNamespace(**ref, status="trial"))
    service = ComponentUpdateService(tmp_path)
    payload = {"trial": {"candidate_id": ref["candidate_id"], "candidate_digest": ref["package_digest"], "version": "1.2",
               "release_digest": ref["release_digest"], "status": "trial"}, "source_kind": "builder_local_trial", "runtime_selection": selection}
    nid = service.record_aprobation(component_type="scenario", component_id="player", webspace_id="desk", aprobation=payload)["notice_id"]
    return SimpleNamespace(service=service, operation=operation, notice=nid, ref=ref, activation=activation,
                           subnet=subnet, selection=selection, payload=payload)


@pytest.mark.parametrize("decision", ["accept", "rework"])
def test_frozen_trial_owner_notification_survives_restart_and_binds_decision_to_original_candidate(trial, monkeypatch, decision):
    from adaos.services.builder.automation import BuilderAutomationService
    from adaos.services import conversation_store

    ctx = get_ctx()
    actor = owner_ref(ctx)
    service, nid = trial.service, trial.notice
    assert service.trial_review(nid) is None
    notifications = service.reconcile_trial_reviews(ctx, recover=True)
    assert len(notifications) == 1
    restored = ComponentUpdateService(service.state_dir)
    assert restored.reconcile_trial_reviews(ctx, recover=True) == notifications
    page = restored.trial_review_page(nid, actor=actor, subnet_id=trial.subnet)
    review = page["review"]
    assert review["candidate_ref"] == trial.ref
    assert review["target"] == {**trial.activation["target"], "zone": "ru", "subnet_id": trial.subnet}
    assert set(review["rework_targets"]) == {"project:music", "skill:scanner"}
    assert navigation.parse_url(trial_review_actions.review_url(review))["trial_review_id"] == nid
    assert restored.trial_review_page(nid, actor=actor, subnet_id="other") is None
    assert restored.trial_review_page(nid, actor="user:another", subnet_id=trial.subnet) is None
    # A changed activation on the same host cannot inherit this decision.
    trial.activation["target"] = {**trial.activation["target"], "webspace_id": "another"}
    assert restored.trial_review(nid) is None
    trial.activation["target"]["webspace_id"] = "desk"
    monkeypatch.setattr(BuilderAutomationService, "from_context", lambda: pytest.fail("unrelated mutable Builder session"))
    args = dict(candidate_id=trial.ref["candidate_id"], candidate_digest=trial.ref["package_digest"], webspace_id="desk", actor=actor)
    subject = {"notice_id": nid, "candidate_id": args["candidate_id"], "package_digest": args["candidate_digest"]}
    handoff = dict(operation_id="appdevop.native", change_id="scan", actor=actor, iteration_id="iteration.next", package_id="package.next")
    with pytest.raises(ValueError):
        restored.accept_review(nid, **dict(args, actor="another person"))
    with pytest.raises(TrialDecisionConflict):
        restored.request_checkpoint_rework(subject, **dict(handoff, operation_id="another"))
    if decision == "accept":
        receipt = restored.accept_review(nid, **args)
        assert receipt["status"] == "reviewed" and receipt["workspace_committed"] is False
        assert restored.accept_review(nid, **args) == receipt
        with pytest.raises(TrialDecisionConflict):
            restored.request_checkpoint_rework(subject, **handoff)
        verdict, expected = "accept_result", "reviewed"
    else:
        restored.request_checkpoint_rework(subject, **handoff)
        restored.request_checkpoint_rework(subject, **handoff)
        with pytest.raises(TrialDecisionConflict):
            restored.request_checkpoint_rework(subject, **dict(handoff, iteration_id="another"))
        with pytest.raises(ValueError):
            restored.accept_review(nid, **args)
        verdict, expected = "revise", "changes_requested"
    # A later local-placement refresh cannot put a completed decision back into the inbox.
    restored.record_aprobation(component_type="scenario", component_id="player", webspace_id="desk", aprobation=trial.payload)
    assert not restored.reconcile_trial_reviews(ctx, recover=True)
    page = restored.trial_review_page(nid, actor=actor, subnet_id=trial.subnet, include_outcome=True)
    assert page["review"] is None and page["outcome"]["state"] == expected
    assert restored.trial_review_page(nid, actor="user:another", subnet_id=trial.subnet, include_outcome=True) is None
    assert not page["notice"]["transition"]["requires_user_decision"]
    identity = "trial-review." + hashlib.sha256(f"{actor}|{nid}".encode()).hexdigest()[:36]
    assert conversation_store.get_interaction(identity)["metadata"]["domain_verdict"] == verdict
    assert trial.selection["source"] == "local_trial"


@pytest.mark.parametrize(("path", "value"), [
    (("status",), "applying"), (("result", "source_checkpoint_identity", "change_id"), "another"),
    (("result", "source_checkpoint", "commit"), "f" * 40), (("result", "source_checkpoint", "subnet_id"), "another"),
    (("result", "release", "release_digest"), "another"), (("result", "placement", "runtime_selection", "source"), "stable_installation"),
    (("result", "placement", "trial_activation", "candidate_ref", "candidate_id"), "another"),
    (("result", "placement", "trial_activation", "audience"), "public"),
])
def test_unqualified_operation_cannot_create_review(trial, path, value):
    operation = deepcopy(trial.operation)
    part = operation
    for key in path[:-1]:
        part = part[key]
    part[path[-1]] = value
    assert completed_checkpoint(operation) == {}


@pytest.fixture
def workflow_trial(trial):
    operation = trial.operation
    result = operation["result"]
    revision = "b" * 40
    change = {"change_id": "CH-1", "member_change_ids": ["CH-1", "check-1"],
              "issues": [{"issue_id": "dticket.one", "title": "Check recovery", "status": "resolved"},
                         {"issue_id": "other", "title": "Not completed", "status": "open"}]}
    basis = {"change": change, "delivery": {"status": "checkpoint", "checkpoint_ref": "scenario:player",
             "source_revision": revision, "checkpoint_change_id": "check-1"}}
    operation["intent"].pop("source_checkpoint")
    operation["intent"]["workflow_basis"] = basis
    source = {"project_id": "music", "source_kind": "scenario", "source_name": "player",
              "source_revision": revision, "change_ids": ["CH-1", "check-1"]}
    frozen = "trial-" + canonical_payload_digest({"project_id": "music", "change_ids": source["change_ids"]})[7:55]
    result["source_checkpoint"]["change_id"] = frozen
    result["candidate"]["change_ids"] = [frozen]
    result["candidate"]["validation_evidence"] = [{"source_custody": {key: result["source_checkpoint"][key]
        for key in ("operation_id", "snapshot_digest", "commit")}}]
    result.pop("source_checkpoint_identity")
    result.update(result.pop("placement"), automation_source_basis=source,
                  workflow={"change": {**change, "status": "trial"}, "delivery": {"status": "trial", **trial.ref}})
    coordinator = ApplicationDevelopmentCoordinator(trial.service.state_dir)
    atomic_write_json(coordinator._path(operation["operation_id"]), operation)
    return trial


@pytest.mark.parametrize(("path", "value"), [
    (("intent", "workflow_basis", "delivery", "source_revision"), "unrelated"),
    (("result", "automation_source_basis", "source_name"), "unrelated"),
    (("result", "source_checkpoint", "change_id"), "other"),
    (("result", "source_checkpoint", "snapshot_digest"), "different"),
    (("result", "workflow", "change", "change_id"), "previous"),
    (("result", "workflow", "delivery", "candidate_id"), "replacement"),
    (("result", "trial_activation", "candidate_ref", "package_digest"), "different"),
])
def test_automation_trial_must_prove_its_frozen_change_and_candidate(workflow_trial, path, value):
    operation = deepcopy(workflow_trial.operation)
    part = operation
    for key in path[:-1]:
        part = part[key]
    part[path[-1]] = value
    assert completed_checkpoint(operation) == {}


def test_automation_trial_reconciles_review_and_retains_canonical_decision_owner(workflow_trial, monkeypatch):
    from adaos.services.builder.automation import BuilderAutomationService

    trial = workflow_trial
    service, nid = trial.service, trial.notice
    ctx = get_ctx()
    actor = owner_ref(ctx)
    assert completed_checkpoint(trial.operation)["change_set_id"] == "CH-1"
    delivered = service.reconcile_trial_reviews(ctx, recover=True)
    assert len(delivered) == 1
    assert ComponentUpdateService(service.state_dir).reconcile_trial_reviews(ctx, recover=True) == delivered
    review = service.trial_review_page(nid, actor=actor, subnet_id=trial.subnet)["review"]
    assert review["source_operation_id"] == trial.operation["operation_id"]
    assert review["workflow_component"] == ["scenario", "player"]
    assert review["changes"] == ["Check recovery"] and review["ticket_ids"] == ["dticket.one"]
    assert service.trial_review_page(nid, actor="user:other", subnet_id=trial.subnet) is None
    args = dict(candidate_id=trial.ref["candidate_id"], candidate_digest=trial.ref["package_digest"], webspace_id="desk", actor=actor)
    with pytest.raises(TrialDecisionConflict):
        service.request_checkpoint_rework({"notice_id": nid, "candidate_id": args["candidate_id"], "package_digest": args["candidate_digest"]},
            operation_id=trial.operation["operation_id"], change_id="CH-1", actor=actor, iteration_id="i", package_id="p")
    calls = []
    receipt = {"ok": True, "status": "reviewed", "candidate_id": args["candidate_id"],
               "candidate_digest": args["candidate_digest"], "workspace_committed": False}
    def decide(**kw):
        calls.append(kw)
        return receipt
    monkeypatch.setattr(BuilderAutomationService, "from_context", lambda: SimpleNamespace(decide_aprobation=decide))
    assert service.accept_review(nid, **args) == receipt
    assert service.accept_review(nid, **args) == receipt
    assert calls == [dict(object_type="scenario", object_id="player", actor=actor, decision="accept_result",
        expected_candidate_id=args["candidate_id"], expected_candidate_digest=args["candidate_digest"])]
    assert trial.selection["source"] == "local_trial"


def test_chat_observes_current_permission_and_completed_trial_instead_of_stale_receipt(workflow_trial, monkeypatch):
    from adaos.sdk import access
    from adaos.services.builder.dialogue_trial import observe
    from adaos.services.builder.conversation_turn import TurnTools, turn_view
    from adaos.services.development_tickets import PUBLICATION_PERMISSION_PENDING_ACTION_KIND

    trial = workflow_trial
    actor = owner_ref(get_ctx())
    caller = {"kind": "user", "id": actor.removeprefix("user:")}
    monkeypatch.setattr(access, "caller", lambda: caller)
    coordinator = ApplicationDevelopmentCoordinator(trial.service.state_dir)
    operation = deepcopy(trial.operation)
    operation["actor_ref"] = actor
    operation["intent"]["verification_evidence"] = {"task_id": "worker-1"}
    completed = deepcopy(operation)
    operation.update(status="failed", stage="awaiting_permission", result={"ok": False,
        "development_ticket_id": "ticket.one", "recovery": {"action": "review_trial_permissions"},
        "error": {"code": "trial_permission_approval_required", "requirements": ["workspace.read"],
                  "review": {**trial.ref, "version": "1.2"}}})
    identity = operation["operation_id"]
    path = coordinator._path(identity)
    atomic_write_json(path, operation)
    ticket = {"ticket_id": "ticket.one", "source": "builder_publication_gate", "status": "waiting_for_user",
              "target_scope": {"type": "scenario", "id": "player"},
              "metadata": {"requires_user_decision": True, "decision_kind": "trial_permission", "task_id": identity,
                           "package_digest": trial.ref["package_digest"], "webspace_id": "desk",
                           "declared_permissions": ["workspace.read"]},
              "pending_action_refs": [{"id": "pa.one", "kind": PUBLICATION_PERMISSION_PENDING_ACTION_KIND,
                                       "status": "pending", "task_id": identity, "package_digest": trial.ref["package_digest"]}]}
    plans = SimpleNamespace(state_dir=trial.service.state_dir, tickets=SimpleNamespace(get_ticket=lambda _: ticket))
    app = SimpleNamespace(application_id="music", publisher_ref="subnet:" + trial.subnet)
    run = {"run_id": "worker-1", "checkpoint": "b" * 40}
    def read():
        return observe(plans, app, "scenario:player", "change:CH-1", run)
    row = read()
    assert row["status"] == "awaiting_permission" and row["pending_action_id"] == "pa.one"
    assert row["permissions"] == ["workspace.read"] and row["operation_id"] == identity
    # The durable facts survive the provider boundary, while older unknown
    # interaction history cannot become the current operation again.
    view = TurnTools(turn_view({}, run={"trial_operation": row, "recent_actions": [
        {"operation": "builder.trial.begin", "status": "outcome_unknown"}]})).view
    assert view["process"]["trial_operation"]["pending_action_id"] == "pa.one"
    ticket["pending_action_refs"][0]["status"] = "responded"
    assert read()["status"] == "awaiting_permission_projection" and "pending_action_id" not in read()
    operation.update(status="planned", stage="queued", result={}, source_trial_permission={"approved": True})
    atomic_write_json(path, operation)
    assert read()["status"] == "planned" and read()["permission_decision"] is True
    completed["source_trial_permission"] = {"approved": True}
    atomic_write_json(path, completed)
    assert read()["status"] == "succeeded" and read()["release_digest"] == trial.ref["release_digest"]
    newer = deepcopy(completed)
    newer.update(operation_id="other", created_at="2026-12-10")
    newer["intent"]["workflow_basis"]["delivery"]["source_revision"] = "newer"
    atomic_write_json(coordinator._path("other"), newer)
    assert read()["operation_id"] == identity
    run["checkpoint"] = "different"
    assert read() is None
    run["checkpoint"] = "b" * 40
    caller["id"] = "another-user"
    assert read() is None


def test_project_chat_observes_the_addressed_checkpoint_trial_without_a_current_change(trial, monkeypatch):
    from adaos.sdk import access
    from adaos.sdk.data import pending_actions
    from adaos.services.builder.dialogue_observation import observe
    from adaos.services.policy.caller import CallerAccessDenied

    ctx = get_ctx()
    actor = owner_ref(ctx)
    trial.service.reconcile_trial_reviews(ctx, recover=True)
    caller = {"kind": "user", "id": actor.removeprefix("user:")}
    monkeypatch.setattr(access, "caller", lambda: caller)
    interaction = "trial-review." + hashlib.sha256(f"{actor}|{trial.notice}".encode()).hexdigest()[:36]
    def visible(**kwargs):
        assert kwargs["owners"] == [trial_review_actions.OWNER]
        assert kwargs["conversation_id"] == "builder-review:" + trial.notice
        return {"items": [{"interaction_id": interaction, "generation": 2, "status": "awaiting_input", "prompt": "Review the Trial."}]}
    monkeypatch.setattr(pending_actions, "list_pending_interactions", visible)
    app = SimpleNamespace(application_id="music", legacy_project_id="music", display={"title": "Music"}, revision=1)
    frame = {"generation": 3, "context": {"project_ref": "scenario:player"}, "status": {"phase": "prototype"}}
    plans = SimpleNamespace(state_dir=trial.service.state_dir, publisher_applications=lambda: [app], conversation_tracks=lambda _: [])
    def read():
        return observe(plans, app, frame, "scenario", "player")
    result = read()
    assert result["view"]["reviews"] == [{"review_id": interaction, "generation": 2, "status": "awaiting_input",
        "prompt": trial.service.trial_review(trial.notice)["title"] + " 1.2\nReview the Trial.",
        "project_ref": "scenario:player", "version": "1.2", "webspace_id": "desk"}]
    assert result["view"]["process"]["phase"] == "prototype"
    assert navigation.parse_url(result["review_destinations"][interaction])["trial_review_id"] == trial.notice
    assert "https://" not in str(result["view"])
    caller["id"] = "different-owner"
    assert read()["view"]["reviews"] == []
    caller["id"] = actor.removeprefix("user:")
    app.application_id = "unrelated"
    assert read()["view"]["reviews"] == []
    app.application_id = "music"
    trial.selection["source"] = "stable_installation"
    assert read()["view"]["reviews"] == []
    trial.selection["source"] = "local_trial"
    def deny(**kwargs):
        raise CallerAccessDenied("denied")
    monkeypatch.setattr(pending_actions, "list_pending_interactions", deny)
    assert not read()["review_destinations"]
