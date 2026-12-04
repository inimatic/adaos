from concurrent.futures import ThreadPoolExecutor

import pytest

from adaos.services.builder.work_plans import BuilderWorkPlans, PlanRevisionConflict
from test_development_report_service import DIGEST_A, _application, _release
from test_development_tickets import _FakeBuilderAutomation, _bounded_demo_ticket


@pytest.fixture
def planning(tmp_path):
    plans = BuilderWorkPlans(tmp_path, "subnet:publisher")
    app = _application()
    plans.applications.save_application(app, expected_revision=0)
    tickets = [
        _bounded_demo_ticket(plans.tickets, project_id=app.legacy_project_id, summary=f"Measure {item}", target_files=["skills/demo_metrics_skill/webui.json"],
                             acceptance=f"Measure {item} on the selected release.")
        for item in ("one", "two")
    ]
    return plans, [row["ticket_id"] for row in tickets]


def command(plans, action, revision, data, *, key=None, track="development"):
    return plans.command("app_recipes", track, action=action, data=data, actor="publisher",
                         expected_revision=revision, idempotency_key=key or f"{action}.{revision}")


def test_draft_reorder_freeze_and_recover_package_without_duplicate_work(planning, tmp_path, monkeypatch):
    plans, ids = planning
    before = [plans.tickets.get_ticket(key) for key in ids]
    command(plans, "configure", 0, {"goal": "Measure release", "max_tokens": 40000})
    for i, key in enumerate(ids):
        command(plans, "add", i + 1, {"ticket_id": key, "outcome": f"Verify scenario {i}"})
    move = {"ticket_id": ids[1], "before_ticket_id": ids[0]}
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: command(plans, "move", 3, move), range(2)))
    assert results[0] == results[1]
    with pytest.raises(PlanRevisionConflict):
        command(plans, "remove", 3, {"ticket_id": ids[0]})
    board = plans.board("app_recipes")["tracks"]
    assert [row["ticket_id"] for row in board["development"]["draft"]["cards"]] == ids[::-1]
    assert board["maintenance"]["revision"] == 0
    approved = command(plans, "approve", 4, {})
    assert plans.repairs.list() == []
    assert [plans.tickets.get_ticket(key) for key in ids] == before
    data = {"iteration_id": approved["iteration_id"]}
    original = type(plans.tickets).plan_builder_package
    def interrupted(service, *args, **kwargs):
        original(service, *args, **kwargs)
        raise InterruptedError("lost Builder acknowledgement")
    with monkeypatch.context() as patched:
        patched.setattr(type(plans.tickets), "plan_builder_package", interrupted)
        with pytest.raises(InterruptedError):
            command(plans, "enqueue", 5, data)
    restarted = BuilderWorkPlans(tmp_path, "subnet:publisher")
    receipt = command(restarted, "enqueue", 5, data)
    assert command(restarted, "enqueue", 5, data) == receipt
    assert len(plans.repairs.list()) == 1
    package = plans.repairs.list()[0]["context"]["package"]
    assert package["ticket_ids"] == ids[::-1]
    assert package["execution_budget"]["max_tokens"] == 40000
    assert set(package["work_plan"]["outcomes"].values()) <= set(package["repair_hints"]["acceptance_checks"])
    assert plans.board("app_recipes")["tracks"]["development"]["iterations"][0]["packages"][0]["work_items"][0]["work_status"] == "planned"


def test_publisher_and_supported_stable_admission(planning, tmp_path):
    plans, ids = planning
    with pytest.raises(ValueError, match="publisher"):
        BuilderWorkPlans(tmp_path, "subnet:guest").board("app_recipes")
    release = _release("1.4.2", DIGEST_A)
    plans.applications.put_release(release)
    plans.applications.set_channel("app_recipes", "stable", release.release_digest, expected_release_digest=None)
    data = {"ticket_id": ids[0], "outcome": "Check the imported image", "release_digest": release.release_digest,
            "reproduction_ref": "case.1"}
    with pytest.raises(ValueError, match="critical impact"):
        command(plans, "add", 0, data, track="maintenance")
    assert plans.board("app_recipes")["tracks"]["maintenance"]["draft"]["cards"] == []


def test_autostart_waits_for_existing_change_and_recovers_worker_acknowledgement(planning, monkeypatch):
    plans, ids = planning
    command(plans, "configure", 0, {"max_tokens": 35000, "goal": "Check release"})
    command(plans, "add", 1, {"ticket_id": ids[0], "outcome": "Verify metrics"})
    approval = command(plans, "approve", 2, {})
    command(plans, "enqueue", 3, {"iteration_id": approval["iteration_id"], "autostart": True})
    automation = _FakeBuilderAutomation()
    head = {"change_set_id": "unrelated", "change_set_status": "changes_requested"}
    automation.current_workflow_head = lambda **_: head
    status = plans.dispatch_next("app_recipes", "development", automation)
    assert status["reason"] == "current_builder_change"
    assert automation.calls == []
    head.clear()
    start = type(plans.tickets).start_autonomous_package
    def lose_ack(service, *args, **kwargs):
        start(service, *args, **kwargs)
        raise TimeoutError("lost launch response")
    with monkeypatch.context() as patched:
        patched.setattr(type(plans.tickets), "start_autonomous_package", lose_ack)
        assert plans.dispatch_next("app_recipes", "development", automation)["status"] == "reconciling"
    assert plans.dispatch_next("app_recipes", "development", automation)["status"] == "acknowledged"
    assert len(automation.calls) == 1
    row = next(item for item in plans.board("app_recipes")["tracks"]["development"]["cards"] if item["id"] == ids[0])
    assert row["dispatch"]["status"] == "acknowledged"
    assert row["allowed_destinations"] == []


def test_queue_reviewed_subset_and_keep_other_cards_in_next_draft(planning):
    plans, ids = planning
    command(plans, "configure", 0, {"max_tokens": 45000, "goal": "Check editions"})
    for index, key in enumerate(ids, 1):
        command(plans, "add", index, {"ticket_id": key, "outcome": f"Verify case {index}"})
    for selection in ([ids[0], ids[0]], ["missing"]):
        with pytest.raises(ValueError, match="distinct tickets"):
            command(plans, "approve", 3, {"ticket_ids": selection})
    approval = command(plans, "approve", 3, {"ticket_ids": [ids[0]]})
    command(plans, "enqueue", 4, {"iteration_id": approval["iteration_id"], "autostart": True})
    track = plans.board("app_recipes")["tracks"]["development"]
    assert [card["ticket_id"] for card in track["draft"]["cards"]] == [ids[1]]
    package = track["iterations"][0]["packages"][0]
    assert package["max_tokens"] == 45000
    assert package["work_items"][0]["work_status"] == "planned"
    with pytest.raises(ValueError, match="from the work plan"):
        plans.tickets.start_autonomous_package(package["package_id"], actor="publisher", repair_service=plans.repairs)
