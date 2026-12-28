"""Control: a long recipe/shopping discussion, then an exact plan and start."""
from types import SimpleNamespace
from copy import deepcopy

import pytest

from adaos.services.builder import discussion
from adaos.services.builder.dialogue import DialogueTools, inspect_reply
from adaos.services.builder.conversation_turn import turn_view
from adaos.services.builder.work_plans import BuilderWorkPlans, PlanRevisionConflict
from test_builder_work_plans import planning


RECIPE_REQUIREMENTS = [
    ("Recipe companion", "Let the author discuss, generate and edit a structured recipe."),
    ("Normalize quantities", "Equivalent units of one ingredient combine correctly in purchases."),
    ("Inventory checklist", "Unconfirmed quantities become purchase requirements."),
    ("Household settings", "Keep household size as a durable preference, not a weekly form field."),
    ("Calendar", "Choose a period, inspect past and planned dishes, add and delete a dish."),
    ("Contextual chat", "The calendar and recipes each expose an assistant with the current context."),
    ("Category management", "CRUD, ordering and reusable preferences for categories."),
    ("Household supplies", "Food and non-food supplies participate in stock and shopping."),
    ("Store order", "Group purchases by category/location without requiring a category filter."),
]


def _requirement(i, state="agreed", *, ref=None, source=None):
    title, criterion = RECIPE_REQUIREMENTS[i]
    return {"item_ref": ref, "state": state, "source_message_ids": [source or f"turn.{i}"],
            "title": title, "lane": "prototype" if i not in {1, 2} else "automation",
            "acceptance_criteria": [criterion]}


def test_long_discussion_retains_older_requirements_and_deferred_work(planning, monkeypatch):
    plans, _ = planning
    app_id = "app_recipes"
    actor = "user:owner"
    monkeypatch.setattr(BuilderWorkPlans, "_basis", lambda *_: {"ref": "implementation_basis:current", "digest": "current"})
    for i in range(9):
        current = plans.discussion_snapshot(app_id)
        updated = plans.record_discussion_turn(app_id, expected_revision=current["revision"], actor=actor,
            source_id=f"turn.{i}", source_packet={"complete": True, "messages": []},
            delta=[_requirement(i, "deferred" if i == 3 else "agreed")])
        # Exact replay does not create a second requirement.
        assert updated == plans.record_discussion_turn(app_id, expected_revision=current["revision"], actor=actor,
            source_id=f"turn.{i}", source_packet={"complete": True, "messages": []},
            delta=[_requirement(i, "deferred" if i == 3 else "agreed")])
    restarted = BuilderWorkPlans(plans.state_dir, plans.publisher_ref)
    current = restarted.discussion_snapshot(app_id)
    turn = {"application_id": app_id, "user_ref": actor, "source_message_id": "final",
            "discussion_context": {"complete": True, "messages": [
                {"id": f"turn.{i}", "text": criterion} for i, (_, criterion) in enumerate(RECIPE_REQUIREMENTS)]}}
    observed = discussion.model_observation(current, turn)
    assert observed["sources"]["messages"] == []  # Don't pay to send captured transcript repeatedly.
    tools = DialogueTools(turn_view({}, run={"discussion": observed}), {"available": True, "messages": []})
    read = tools.execute("read_builder_context", {"sections": ["discussion"]})["discussion"]
    assert read["items"] == current["items"]
    # Simulate the old model's last-turn-only proposal. The owner must not
    # replace eight independent agreed outcomes with this single requirement.
    result = {"proposals": [{"binding": {"command": "builder.change.plan"},
                              "requirements": [discussion.plan_requirements([current["items"][-1]])[0]],
                              "launch": True}]}
    prepared = discussion.prepare_result(restarted, turn, observed, result)
    review = restarted.review_discussion_plan(app_id, prepared["discussion_plan"])
    assert len(review["items"]) == 8
    assert review["items"][0]["source_message_ids"] == ["turn.0"]
    assert "Household settings" not in [row["title"] for row in review["items"]]
    assert len(prepared["proposals"][0]["requirements"]) == 8
    assert not restarted.repairs.list()
    # Approval freezes the exact scope, consuming it only once the Change exists.
    approved = restarted.reserve_discussion_plan(app_id, review, response_id="confirmed.1",
        actor=actor, target="scenario:recipes", change_id="CH-1", goal="Revise recipes", launch=True)
    assert restarted.reserve_discussion_plan(app_id, review, response_id="confirmed.1",
        actor=actor, target="scenario:recipes", change_id="CH-1", goal="Revise recipes", launch=True) == approved
    assert len(restarted.discussion_snapshot(app_id)["items"]) == 9
    restarted.record_discussion_dispatch(app_id, approved["iteration_id"], "change_recorded", receipt={"status": "succeeded"})
    remaining = restarted.discussion_snapshot(app_id)["items"]
    assert [r["title"] for r in remaining] == ["Household settings"]
    monkeypatch.setattr(restarted, "_conversation_status", lambda _: {"status": "in_progress", "phase": "prototype"})
    board = restarted.board(app_id)["tracks"]["development"]
    assert board["draft"]["discussion"]["items"] == remaining
    assert board["iterations"][0]["conversation"]["items"] == review["items"]
    assert board["iterations"][0]["available_actions"] == []
    assert restarted.conversation_tracks(app_id)[0]["iterations"][0]["conversation_change"] == "CH-1"


def test_stale_review_cannot_consume_another_draft_or_source(planning, monkeypatch):
    plans, _ = planning
    monkeypatch.setattr(plans, "_basis", lambda *_: {"ref": "implementation_basis:current", "digest": "current"})
    actor = "user:owner"
    app_id = "app_recipes"
    packet = {"complete": True, "messages": [{"id": "turn.0", "text": "Discuss recipe assistant"}]}
    initial = plans.record_discussion_turn(app_id, expected_revision=0, actor=actor, source_id="start",
        source_packet=packet, delta=[_requirement(0)])
    proposal = {"revision": initial["revision"], "max_tokens": 0,
        "digest": discussion.digest(initial["items"]), "item_refs": [initial["items"][0]["item_ref"]]}
    review = plans.review_discussion_plan(app_id, proposal)
    with pytest.raises(ValueError, match="verified author"):
        plans.record_discussion_turn(app_id, expected_revision=1, actor=actor, source_id="now",
            source_packet=packet, delta=[_requirement(3, source="some.other.topic")])
    assert plans.discussion_snapshot(app_id) == initial
    amendment = _requirement(0, "deferred", ref=initial["items"][0]["item_ref"], source="now")
    changed = plans.record_discussion_turn(app_id, expected_revision=1, actor=actor, source_id="now",
        source_packet=packet, delta=[amendment])
    assert changed["items"][0]["source_message_ids"] == ["turn.0", "now"]
    with pytest.raises(PlanRevisionConflict):
        plans.reserve_discussion_plan(app_id, review, response_id="late", actor=actor,
            target="scenario:recipes", change_id="CH-late", goal="Old plan", launch=True)
    assert plans.discussion_snapshot(app_id) == changed


def test_qualified_tickets_are_reviewed_with_the_next_change(planning, monkeypatch):
    from adaos.services.builder.ticket_iteration import execution_items
    from test_builder_work_plans import command

    plans, ticket_ids = planning
    app_id = "app_recipes"
    monkeypatch.setattr(BuilderWorkPlans, "_basis", lambda *_: {"ref": "implementation_basis:current", "digest": "current"})
    ticket = plans.tickets.get_ticket(ticket_ids[0])
    assert ticket["status"] in {"accepted", "ready_for_builder"}
    draft = plans.record_discussion_turn(app_id, expected_revision=0, actor="user:owner", source_id="turn.0",
        source_packet={"complete": True, "messages": []}, delta=[_requirement(0)])
    reference = {"revision": draft["revision"], "max_tokens": 0, "digest": discussion.digest(draft["items"]),
                 "item_refs": [draft["items"][0]["item_ref"]]}
    review = plans.review_discussion_plan(app_id, reference)
    assert {item["item_ref"] for item in review["ticket_items"]} == set(ticket_ids)
    assert len(execution_items(review)) == 3
    assert plans.board(app_id)["tracks"]["development"]["include_dev_tickets"] is True
    assert not plans.repairs.list()
    command(plans, "configure_ticket_work", draft["revision"], {"enabled": False})
    assert plans.board(app_id)["tracks"]["development"]["include_dev_tickets"] is False
    with pytest.raises(PlanRevisionConflict):
        plans.review_discussion_plan(app_id, review)
    next_review = plans.review_discussion_plan(app_id, {**reference, "revision": draft["revision"] + 1})
    assert execution_items(next_review) == draft["items"]


def test_historical_import_never_substitutes_an_already_reviewed_item():
    original = discussion.apply_delta(discussion.empty(), [_requirement(0)],
        source_id="turn.0", authorized_sources={"turn.0"})
    bad = {**_requirement(0, source="historical"), "item_ref": original["items"][0]["item_ref"],
           "acceptance_criteria": ["Replace the originally agreed checks"]}
    with pytest.raises(ValueError, match="current turn"):
        discussion.apply_delta(original, [bad], source_id="now", authorized_sources={"historical", "now"})
    assert original["items"][0]["acceptance_criteria"] == [RECIPE_REQUIREMENTS[0][1]]
