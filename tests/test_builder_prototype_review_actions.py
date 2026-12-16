from copy import deepcopy
from types import SimpleNamespace

import pytest

from adaos.services import conversation_interactions, conversation_store
from adaos.services.agent_context import get_ctx
from adaos.services.builder import prototype_review_actions as actions
from adaos.services.builder.human_review import owner_observation, review_viewports
from adaos.services.builder.viewport_policy import workspace_design_viewports, workspace_review_policy
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.pending_action_projection import project_pending_action_from_store


@pytest.mark.parametrize("channel", ["web", "telegram", "max"])
def test_review_uses_one_exact_decision_with_optional_views(tmp_path, monkeypatch, channel):
    preview = {"preview_webspace_id": "desk-dev", "url": "https://example.test/preview",
               "evidence": {"operation_id": "preview-1"},
               "destination": {"expected_scenario_id": "recipes", "expected_revision": "001",
                               "expected_ui_digest": "sha256:" + "a" * 64, "preview_stage": "prototype"}}
    plan = {"digest": "sha256:" + "b" * 64, "project_ref": "scenario:recipes", "change_id": "change-1",
            "webui_digest": "sha256:" + "c" * 64, "viewport_policy": workspace_review_policy()}
    acceptance = None

    def require_acceptance(*_):
        if acceptance is None:
            raise BuilderWorkflowError("Awaiting design decision")
        return acceptance

    def accept(workflow, object_type, object_id, **kwargs):
        nonlocal acceptance
        assert acceptance is None
        assert (object_type, object_id) == ("scenario", "recipes")
        assert kwargs["reviewer"] == {"kind": "human", "id": principal} and kwargs["confirmed"] is True
        assert kwargs["owner_preview"] == owner_observation(preview)
        assert not kwargs["recorded_preview"]["complete"]
        assert list(kwargs["recorded_preview"]["viewports"]) == (["wide"] if channel == "web" else [])
        acceptance = {"acceptance_id": "accepted-1", "revision": "001", **{
            key: plan[key] for key in ("project_ref", "change_id", "webui_digest")}}
        return {"acceptance": acceptance}

    ctx = get_ctx()
    principal = actions.owner_ref(ctx)
    workflow = SimpleNamespace(state_dir=tmp_path, require_current_prototype_acceptance=require_acceptance)
    monkeypatch.setattr(actions, "BuilderWorkbenchService", lambda: None)
    monkeypatch.setattr(actions.BuilderWorkflowService, "from_context", lambda: workflow)
    monkeypatch.setattr(actions, "_require_access", lambda actor, source, target: None)
    monkeypatch.setattr(actions, "reviewable_preview", lambda *_: (preview, plan))
    monkeypatch.setattr(actions, "accept_reviewed_preview", accept)
    target = actions._target("desk", preview, plan)
    question = actions._present("builder-prototype-review:desk", principal, target, preview, "en")
    iid = question["interaction_id"]
    assert actions._present(question["conversation_id"], principal, target, preview, "en")["interaction_id"] == iid
    panel = project_pending_action_from_store(iid, principal={"kind": "user", "actor_id": principal})
    assert panel["choices"][0]["target_ref"]["prototype_preview_url"] == preview["url"]
    notifications = actions.NotificationService(ctx)
    for _ in range(2):
        actions._notify(notifications, question, actions.current_subnet_id(ctx), principal)
    with notifications.store.connect(read_only=True) as con:
        rows = list(con.execute("SELECT * FROM notification_records WHERE source_id=?", (iid,)))
    assert len(rows) == 1
    notice = notifications.store.record(rows[0])
    assert notice["decision_refs"] == [iid] and preview["url"] in notice["text"]
    transport = conversation_interactions.negotiate_presentation(
        question, conversation_interactions.standard_capability_profile(channel, locale="en"))
    token = transport["actions"][0]["token"]
    inputs = {"actor_id": principal, "idempotency_key": "user-click", "transport_verified": True}
    viewports = workspace_design_viewports()
    assert [row["id"] for row in viewports] == ["compact", "medium", "wide"]
    if channel == "web":
        assert not review_viewports(tmp_path, "desk", owner_observation(preview), plan, principal,
                                    width=viewports[2]["viewport_width_px"], height=680)["complete"]
    assert not review_viewports(tmp_path, "desk", owner_observation(preview), plan, "user:someone-else")["complete"]
    changed = deepcopy(preview)
    changed["destination"]["expected_revision"] = "002"
    monkeypatch.setattr(actions, "reviewable_preview", lambda *_: (changed, plan))
    with pytest.raises(ValueError, match="edition or its review changed"):
        conversation_interactions.submit_action_token(token, **inputs)
    assert not conversation_store.list_interaction_responses(iid)
    monkeypatch.setattr(actions, "reviewable_preview", lambda *_: (preview, plan))
    with pytest.raises(ValueError, match="approval button"):
        conversation_interactions.submit_action_token(token, **{**inputs, "transport_verified": False})
    approved = conversation_interactions.submit_action_token(token, **inputs)
    response_id = approved["response"]["response_id"]
    assert actions.execute_response(iid, response_id)["status"] == "succeeded"
    assert conversation_interactions.submit_action_token(token, **inputs)["duplicate"]
    assert actions.execute_response(iid, response_id)["outcome"]["acceptance_id"] == "accepted-1"
    assert conversation_store.get_interaction(iid)["status"] == "completed"
