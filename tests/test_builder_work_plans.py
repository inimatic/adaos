from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from jsonschema import validate

from adaos.services.builder.work_plans import BuilderWorkPlans, PlanRevisionConflict
from adaos.services.root_mcp.applications_plane import contracts
from test_development_report_service import DIGEST_A, DIGEST_B, _application, _release
from test_development_tickets import _FakeBuilderAutomation, _bounded_demo_ticket


@pytest.fixture
def planning(tmp_path):
    plans = BuilderWorkPlans(tmp_path, "subnet:publisher")
    plans.public_pointer = lambda project_id, channel: SimpleNamespace(
        release_digest=plans.applications.get_channels("app_recipes")["channels"].get(channel))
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


@pytest.mark.parametrize("prepared", [False, True])
def test_planning_application_pages_share_board_ownership_and_only_return_picker_fields(planning, monkeypatch, prepared):
    from dataclasses import replace

    plans, _ = planning
    original = plans.applications.get_application("app_recipes")
    for application_id, publisher in (("app_pasta", original.publisher_ref), ("app_foreign", "subnet:other")):
        plans.applications.save_application(replace(original, application_id=application_id, legacy_project_id=application_id,
                                                    slug=application_id, publisher_ref=publisher,
                                                    visibility="private",
                                                    publisher={**original.publisher, "publisher_ref": publisher}),
                                            expected_revision=0)
    if prepared:
        plans.applications._navigation_projection().rebuild(plans.applications)
        monkeypatch.setattr(plans.applications, "list_applications", lambda: pytest.fail("scanned unrelated definitions"))
    contract = next(item for item in contracts() if item.id == "applications.development.list_planning_applications")
    first = plans.list_applications(limit=1, require_addressed=prepared)
    second = plans.list_applications(offset=1, limit=1, require_addressed=prepared)
    validate(first, contract.output_schema["properties"]["result"])
    validate(second, contract.output_schema["properties"]["result"])
    assert first["page"]["has_more"] and not second["page"]["has_more"]
    items = [page["applications"][0]["application"] for page in (first, second)]
    assert [item["application_id"] for item in items] == ["app_recipes", "app_pasta"]
    assert [app.application_id for app in plans.publisher_applications()] == [item["application_id"] for item in items]
    assert all(set(item) == {"application_id", "legacy_project_id", "display"} for item in items)
    assert plans.list_applications(offset=2)["applications"] == []
    assert plans.list_applications(offset=1 << 64)["applications"] == []


def test_planning_page_fences_both_publishers_during_native_ownership_change(planning, monkeypatch):
    from dataclasses import replace

    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    plans, _ = planning
    store = plans.applications
    navigation = store._navigation_projection()
    with pytest.raises(NavigationProjectionUnavailable, match="registry_profile_unprepared"):
        plans.list_applications(require_addressed=True)
    navigation.rebuild(store)
    original = store.get_application("app_recipes")
    moved = replace(original, revision=2, publisher_ref="subnet:other",
                    publisher={**original.publisher, "publisher_ref": "subnet:other"})
    other = BuilderWorkPlans(plans.state_dir, "subnet:other")
    unrelated = BuilderWorkPlans(plans.state_dir, "subnet:unrelated")
    pending = []
    with monkeypatch.context() as patched:
        patched.setattr(type(navigation), "finish_definition", lambda self, *commit: pending.append(commit))
        store.save_application(moved, expected_revision=1)
    assert store.get_application(moved.application_id) == moved
    assert unrelated.list_applications(require_addressed=True)["applications"] == []
    for affected in (plans, other):
        with pytest.raises(NavigationProjectionUnavailable, match="publisher_catalog_projection_pending"):
            affected.list_applications(require_addressed=True)
        with pytest.raises(NavigationProjectionUnavailable, match="publisher_catalog_projection_pending"):
            affected.publisher_applications()
    navigation.finish_definition(*pending[0])
    assert plans.list_applications(require_addressed=True)["applications"] == []
    assert other.list_applications(require_addressed=True)["applications"][0]["application"]["application_id"] == moved.application_id

    navigation._begin(moved.application_id, "definition")
    with pytest.raises(NavigationProjectionUnavailable, match="publisher_catalog_projection_pending"):
        unrelated.list_applications(require_addressed=True)
    retry = navigation.begin_definition(moved.application_id, moved)
    with pytest.raises(NavigationProjectionUnavailable, match="publisher_catalog_projection_pending"):
        unrelated.list_applications(require_addressed=True)
    navigation.finish_definition(retry, moved)
    assert unrelated.list_applications(require_addressed=True)["applications"] == []


def test_planning_page_rechecks_order_after_reading_native_definitions(planning, monkeypatch):
    from dataclasses import replace

    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    plans, _ = planning
    store = plans.applications
    store._navigation_projection().rebuild(store)
    get_application = store.get_application
    original = get_application("app_recipes")
    writer = type(store)(store.state_dir)

    def create_newer_application(application_id):
        value = get_application(application_id)
        newer = replace(original, application_id="app_zest", legacy_project_id="zest", slug="zest")
        writer.save_application(newer, expected_revision=0)
        return value

    with monkeypatch.context() as patched:
        patched.setattr(store, "get_application", create_newer_application)
        # A concurrent publisher addition sorts ahead of the page, while the
        # native definition already read above remains unchanged.
        with pytest.raises(NavigationProjectionUnavailable, match="publisher_definition_page_changed"):
            plans.list_applications(limit=1, require_addressed=True)
    current = plans.list_applications(limit=1, require_addressed=True)
    assert current["page"]["has_more"]
    assert current["applications"][0]["application"]["application_id"] == "app_zest"


def test_publisher_can_bind_draft_revision_and_add_receipt_to_webui(planning):
    plans, ids = planning
    schemas = {contract.id: contract.output_schema["properties"]["result"] for contract in contracts()}
    board = plans.board("app_recipes")
    validate(board, schemas["applications.development.work_plan"])
    revision = board["tracks"]["development"]["revision"]
    receipt = command(plans, "add", revision, {"ticket_id": ids[0], "outcome": "Verify first scenario"})
    validate(receipt, schemas["applications.development.change_work_plan"])
    assert receipt["revision"] == revision + 1 and receipt["iteration_id"] is None
    assert not plans.repairs.list()


def test_board_signal_follows_durable_change_and_contains_no_ticket_data(planning, monkeypatch):
    from adaos.services.builder import work_plan_events

    plans, ids = planning
    observed = []
    def observe(event):
        board = plans.board("app_recipes")
        observed.append((event.type, event.payload, board["tracks"]["development"]["revision"]))

    monkeypatch.setattr(work_plan_events, "get_ctx", lambda: SimpleNamespace(bus=SimpleNamespace(publish=observe)))
    monkeypatch.setattr(work_plan_events, "current_authority_state_dir", lambda: plans.state_dir)
    data = {"ticket_id": ids[0], "outcome": "Check the reviewed import"}
    command(plans, "add", 0, data)
    command(plans, "add", 0, data)
    assert observed == [("builder.work_plan.changed", {}, 1)]


def test_hub_relays_detached_worker_updates_and_coalesces_repeated_wakeups(tmp_path, monkeypatch):
    from adaos.services.builder import work_plan_events as events

    delivered = []
    worker = SimpleNamespace(bus=SimpleNamespace(publish=lambda _: None))
    hub = SimpleNamespace(publish=delivered.append)
    monkeypatch.setattr(events, "get_ctx", lambda: worker)
    monkeypatch.setattr(events, "current_authority_state_dir", lambda: tmp_path)
    assert events.relay_work_plan_change(tmp_path, hub, None) is None
    monkeypatch.setattr(events, "os", SimpleNamespace(getpid=lambda: 101))
    events.notify_work_plan_changed(tmp_path)
    events.notify_work_plan_changed(tmp_path)
    monkeypatch.setattr(events, "os", SimpleNamespace(getpid=lambda: 202))
    token = events.relay_work_plan_change(tmp_path, hub, None)
    assert token and events.relay_work_plan_change(tmp_path, hub, token) == token
    assert [(event.type, event.payload) for event in delivered] == [(events.WORK_PLAN_CHANGED, {})]
    monkeypatch.setattr(events, "get_ctx", lambda: SimpleNamespace(bus=hub))
    events.notify_work_plan_changed(tmp_path)
    assert events.relay_work_plan_change(tmp_path, hub, token) != token
    assert len(delivered) == 2


def test_review_findings_enter_one_draft_atomically_without_approving_work(planning):
    plans, _ = planning
    subject = {"source_webspace_id": "desktop", "preview_webspace_id": "desktop-dev", "scenario_id": "recipes",
               "revision": "002", "stage": "prototype", "ui_digest": "sha256:" + "a" * 64}

    def finding(summary, edition):
        signal = plans.tickets.capture_signal(kind="feedback_note", summary=summary,
            owner_scope={"type": "workspace", "id": "desktop-dev"}, origin_scope={"type": "ui"},
            target_scope={"type": "project", "id": "recipes", "project_id": "recipes"},
            metadata={"reviewed_alpha": edition},
            evidence_refs=[{"type": "builder_alpha_preview", "id": "preview-1", **edition}])["signal"]
        return plans.tickets.ensure_ticket_for_signal(signal, kind="feedback", status="captured")["ticket"]["ticket_id"]

    first, second = finding("Wide layout", subject), finding("Keyboard navigation", subject)
    other = finding("Other desktop", {**subject, "source_webspace_id": "dev1", "preview_webspace_id": "dev1-dev"})
    board = plans.board("app_recipes")["tracks"]["development"]
    ref = next(row["reviewed_alpha"]["id"] for row in board["cards"] if row["id"] == first)
    def data(tickets):
        return {"review_ref": ref, "findings": [{"ticket_id": key, "outcome": "Check the reviewed behaviour"} for key in tickets]}
    with pytest.raises(ValueError, match="same reviewed Alpha"):
        command(plans, "add_review_findings", 0, data([first, other]))
    assert plans.board("app_recipes")["tracks"]["development"]["draft"]["cards"] == []
    with pytest.raises(ValueError, match="maintenance|Stable"):
        command(plans, "add_review_findings", 0, data([first, second]), track="maintenance")
    receipt = command(plans, "add_review_findings", 0, data([second, first]))
    assert command(plans, "add_review_findings", 0, data([second, first])) == receipt
    reloaded = BuilderWorkPlans(plans.state_dir, plans.publisher_ref, public_pointer=plans.public_pointer)
    next_board = reloaded.board("app_recipes")["tracks"]["development"]
    assert [row["ticket_id"] for row in next_board["draft"]["cards"]] == [second, first]
    assert next_board["revision"] == 1 and not next_board["iterations"] and not plans.repairs.list()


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


def test_conversation_reads_draft_and_queued_work_from_the_owner_without_dispatching(planning, monkeypatch):
    from adaos.services.builder.conversation_turn import turn_view
    from adaos.services.builder.dialogue import DialogueTools, READ
    plans, ids = planning
    command(plans, "configure", 0, {"max_tokens": 40000, "goal": "Check BERTH-72"})
    command(plans, "add", 1, {"ticket_id": ids[0], "outcome": "Check PIER-930"})
    assert plans.conversation_tracks("app_recipes")[0]["draft_cards"] == [
        {"ticket_id": ids[0], "outcome": "Check PIER-930"}]
    iteration = command(plans, "approve", 2, {})["iteration_id"]
    command(plans, "enqueue", 3, {"iteration_id": iteration})
    command(plans, "add", 4, {"ticket_id": ids[1], "outcome": "Check PIER-931"})
    before = plans.board("app_recipes")["tracks"]["development"]["iterations"][0]
    _, path = plans._scope("app_recipes", "development")
    plans._dispatch_status(path, before["packages"][0]["package_id"], "waiting", reason="review_current_trial",
                           change_id="CH-original", review={"version": "0.12.3"})
    monkeypatch.setattr(plans, "public_pointer", lambda *_: pytest.fail("Conversation should not contact the registry"))
    monkeypatch.setattr(type(plans.repairs), "list", lambda *_, **kw: pytest.fail("Conversation should not enumerate workers"))
    journals = plans.conversation_tracks("app_recipes")
    tools = DialogueTools(turn_view({}, run={"planning": journals}), {"available": True, "messages": []})
    assert "planning" not in tools.execute(READ["name"], {"sections": ["project"]})["process"]
    observed = tools.execute(READ["name"], {"sections": ["planning"]})["planning"]
    dev, stable = observed["tracks"]
    assert observed["available"] and stable["track"] == "maintenance" and stable["iteration_count"] == 0
    assert dev["draft_cards"][0]["ticket_id"] == ids[1]
    queued, = dev["iterations"]
    assert queued["iteration_id"] == iteration and queued["state"] == "queued" and not queued["autostart"]
    assert queued["packages"][0]["trial_version"] == "0.12.3" and queued["packages"][0]["reason"] == "review_current_trial"
    assert "task_id" not in queued["packages"][0]


@pytest.mark.parametrize("other", [None, "task", "session", "package"])
def test_board_reads_exact_worker_phase_without_writing_the_repair(planning, other):
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    plans, ids = planning
    command(plans, "configure", 0, {"max_tokens": 35000, "goal": "Check release"})
    command(plans, "add", 1, {"ticket_id": ids[0], "outcome": "Verify metrics"})
    iteration = command(plans, "approve", 2, {})["iteration_id"]
    command(plans, "enqueue", 3, {"iteration_id": iteration, "autostart": True})
    package = plans.board("app_recipes")["tracks"]["development"]["iterations"][0]["packages"][0]
    item = plans.repairs.list(package_id=package["package_id"])[0]
    link = {"session_id": "automation.skill.metrics", "task_id": "task.01", "status": "queued"}
    plans.repairs.link_automation(item["repair_id"], automation=link, actor="builder.work_plan")
    receipt = plans.repairs.list(package_id=package["package_id"])
    worker = {**link, "links": {"builder_package_id": package["package_id"]}, "status": "tests_running",
              "phase": "verification", "updated_at": "2026-12-06T11:00:00Z"}
    if other == "package":
        worker["links"]["builder_package_id"] = "different.package"
    elif other:
        worker[other + "_id"] = "different.id"
    path = plans.state_dir / "builder/automation" / (".".join(package["target"]) + ".json")
    atomic_write_json(path, {"object_type": package["target"][0], "object_id": package["target"][1],
                            "session_id": worker["session_id"], "current_task_id": worker["task_id"],
                            "status": worker["status"], "links": worker["links"], "updated_at": worker["updated_at"]})
    track = plans.board("app_recipes")["tracks"]["development"]
    card = next(row for row in track["cards"] if row["id"] == ids[0])
    assert card["lane"] == ("queued" if other else "in_verification")
    if not other:
        assert card["work"]["worker"] == {key: worker[key] for key in ("task_id", "status", "phase", "updated_at")}
        assert card["work"]["updated_at"] == worker["updated_at"]
    else:
        assert "worker" not in card["work"]
    assert plans.repairs.list(package_id=package["package_id"]) == receipt


def test_only_new_linked_worker_phases_wake_subscribed_boards(tmp_path, monkeypatch):
    from adaos.services.builder import work_plan_events
    from adaos.services.builder.automation import BuilderAutomationService

    changes = []
    monkeypatch.setattr(work_plan_events, "notify_work_plan_changed", changes.append)
    monkeypatch.setattr(BuilderAutomationService, "_publish_lifecycle_notification", lambda *_a, **_kw: None)
    worker = BuilderAutomationService(tmp_path, tmp_path, tmp_path, tmp_path)
    session = {"current_task_id": "task.1", "status": "tests_running", "links": {"builder_package_id": "package.1"}}
    worker._notify_execution_state_change(session, {**session, "status": "in_progress"})
    worker._notify_execution_state_change(session, session.copy())
    worker._notify_execution_state_change({**session, "links": {}}, None)
    assert changes == [tmp_path]
    ready = {**session, "status": "commit_ready"}
    checkpoint = {**ready, "progress": {"task_id": "task.1", "stage": "forge_checkpoint"}}
    trial = {**ready, "progress": {"task_id": "task.1", "stage": "trial_projection"}}
    worker._notify_execution_state_change(trial, checkpoint)
    worker._notify_execution_state_change({**trial, "progress": {**trial["progress"], "heartbeat": 9}}, trial)
    assert changes == [tmp_path, tmp_path]


def test_failed_plan_exposes_a_model_free_rerun_only_for_a_pure_packaged_test_timeout(tmp_path):
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from adaos.services.builder.automation import observe_planned_task

    link = {"session_id": "automation.skill.a", "task_id": "task.01"}
    session = {"object_type": "skill", "object_id": "a", "session_id": link["session_id"],
               "current_task_id": link["task_id"], "links": {"builder_package_id": "p"}, "status": "failed",
               "last_failure": {"stage": "deterministic_validation"}}
    atomic_write_json(tmp_path / "builder/automation/skill.a.json", session)
    observe = lambda: observe_planned_task(tmp_path, ("skill", "a"), "p", link)
    assert "validation_timeout_seconds" not in observe()
    report_path = tmp_path / "skill_factory/local_runs/task.01/output/test_report.json"
    report = {"ok": False, "checks": [{"ok": False, "path": "tests", "kind": "pytest.packaged",
               "status": "timeout", "timeout_seconds": 60}], "errors": ["tests: packaged pytest timed out after 60 seconds"]}
    atomic_write_json(report_path, report)
    assert observe()["validation_timeout_seconds"] == 60
    report["errors"].append("an independent schema check failed")
    atomic_write_json(report_path, report)
    assert "validation_timeout_seconds" not in observe()


def test_board_follows_only_recorded_model_free_descendants_of_the_linked_task(tmp_path):
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from adaos.services.builder.automation import BuilderAutomationService, observe_planned_task

    service = BuilderAutomationService(tmp_path, tmp_path, tmp_path, tmp_path)
    link = {"session_id": "automation.skill.a", "task_id": "first"}
    row = {"mode": "validate_preserved_candidate", "model_policy": "forbid"}
    session = {"session_id": link["session_id"], "object_type": "skill", "object_id": "a",
               "current_task_id": "third", "status": "tests_running", "links": {"builder_package_id": "p"},
               "continuation_history": [{**row, "source_task_id": "first", "resumed_by_task_id": "second"},
                                        {**row, "source_task_id": "second", "resumed_by_task_id": "third"}]}
    path = tmp_path / "builder/automation/skill.a.json"
    atomic_write_json(path, session)
    observed = observe_planned_task(tmp_path, ["skill", "a"], "p", link)
    assert observed["task_id"] == "third" and observed["model_free_recheck"] is True
    session.update(status="commit_ready", progress={"task_id": "third", "stage": "trial_projection"})
    atomic_write_json(path, session)
    assert observe_planned_task(tmp_path, ["skill", "a"], "p", link)["result_stage"] == "trial_projection"
    session["progress"]["task_id"] = "second"
    atomic_write_json(path, session)
    assert "result_stage" not in observe_planned_task(tmp_path, ["skill", "a"], "p", link)
    assert observe_planned_task(tmp_path, ["skill", "a"], "different", link) is None
    session["continuation_history"][-1]["model_policy"] = "allow"
    atomic_write_json(path, session)
    assert observe_planned_task(tmp_path, ["skill", "a"], "p", link) is None


def test_board_identifies_the_replaced_job_of_a_package_revalidated_from_another_source(tmp_path):
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from adaos.services.builder.automation import BuilderAutomationService, observe_planned_task

    service = BuilderAutomationService(tmp_path, tmp_path, tmp_path, tmp_path)
    link = {"session_id": "automation.skill.a", "task_id": "first"}
    links = {"builder_repair_id": "repair.a", "builder_package_id": "p"}
    point = {"mode": "validate_preserved_candidate", "model_policy": "forbid", "source_task_id": "retained",
             "resumed_by_task_id": "next", "replaced_task_id": "first", "builder_package_id": "p"}
    session = {"session_id": link["session_id"], "object_type": "skill", "object_id": "a",
               "current_task_id": "next", "task_history": ["retained", "first", "next"],
               "links": links, "status": "tests_running", "continuation_history": [point]}
    path = tmp_path / "builder/automation/skill.a.json"

    def observe():
        atomic_write_json(path, session)
        return observe_planned_task(tmp_path, ("skill", "a"), "p", link)

    assert observe()["task_id"] == "next"
    point["builder_package_id"] = "previous.package"
    assert observe() is None
    del point["builder_package_id"], point["replaced_task_id"]
    assert observe() is None

    def assignment(task_id, **changes):
        data = {"task_id": task_id, "target": {"type": "skill", "id": "a"},
                "realize_request": {"links": {**links, "automation_session_id": link["session_id"]}}}
        atomic_write_json(tmp_path / "skill_factory/local_runs" / task_id / "input/assignment.json", {**data, **changes})

    assignment("first")
    assignment("next")
    assert observe()["model_free_recheck"] is True
    for different in ({"builder_repair_id": "repair.other"}, {"automation_session_id": "other"}, {"builder_package_id": "q"}):
        assignment("first", realize_request={"links": {**links, "automation_session_id": link["session_id"], **different}})
        assert observe() is None
    assignment("first")
    assignment("next", target={"type": "scenario", "id": "a"})
    assert observe() is None
    assignment("next")
    session["task_history"] = ["retained", "next"]
    assert observe() is None
    session["task_history"].insert(1, "first")
    point["model_policy"] = "allow"
    assert observe() is None


def test_board_exposes_only_the_owner_decision_for_this_worker_and_preserves_verification(tmp_path, monkeypatch):
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from adaos.services.builder.automation import BuilderAutomationService, observe_planned_task
    from adaos.services.builder.repair import automation_work_status
    from adaos.services.development_tickets import DevelopmentTicketService

    service = BuilderAutomationService(tmp_path, tmp_path, tmp_path, tmp_path)
    link = {"session_id": "automation.skill.a", "task_id": "task.1"}
    session = {"session_id": link["session_id"], "object_type": "skill", "object_id": "a", "webspace_id": "desktop",
               "current_task_id": link["task_id"], "status": "failed", "links": {"builder_package_id": "p"},
               "completion_readiness": {"publication_gate_failure": {"requires_user_decision": True, "ticket_id": "dticket.owner"}}}
    ticket = {"ticket_id": "dticket.owner", "target_scope": {"type": "skill", "id": "a"},
              "status": "waiting_for_user", "source": "builder_publication_gate", "metadata": {
                  "requires_user_decision": True, "decision_kind": "trial_permission", "task_id": "task.1",
                  "package_digest": DIGEST_A, "webspace_id": "desktop", "session_id": link["session_id"]}}
    monkeypatch.setattr(DevelopmentTicketService, "get_ticket", lambda _, ticket_id: ticket)
    atomic_write_json(tmp_path / "builder/automation/skill.a.json", session)
    observed = observe_planned_task(tmp_path, ["skill", "a"], "p", link)
    assert (observed["permission_ticket_id"], observed["phase"], automation_work_status(observed)) == (
        "dticket.owner", "trial_permission", "validating")
    ticket["metadata"]["task_id"] = "other-task"
    assert observe_planned_task(tmp_path, ["skill", "a"], "p", link)["status"] == "failed"
    ticket["metadata"]["task_id"] = "task.1"
    ticket["metadata"]["publication_permission_decision"] = {
        "task_id": "task.1", "package_digest": DIGEST_A, "webspace_id": "desktop", "approved": True}
    assert "permission_ticket_id" not in observe_planned_task(tmp_path, ["skill", "a"], "p", link)


def test_active_preserved_validation_keeps_the_approved_lane_until_review(planning, monkeypatch):
    plans, ids = planning
    command(plans, "configure", 0, {"max_tokens": 35000, "goal": "Check release"})
    command(plans, "add", 1, {"ticket_id": ids[0], "outcome": "Verify metrics"})
    iteration = command(plans, "approve", 2, {})["iteration_id"]
    command(plans, "enqueue", 3, {"iteration_id": iteration})
    row = plans.board("app_recipes")["tracks"]["development"]["iterations"][0]
    package = row["packages"][0]
    repair = plans.repairs.list(package_id=package["package_id"])[0]
    plans.repairs.link_automation(repair["repair_id"], actor="builder.work_plan",
        automation={"session_id": "automation.skill.a", "task_id": "t1", "status": "failed", "terminal": True, "busy": False})
    assert not plans._active(row)
    monkeypatch.setattr(plans, "_package_worker", lambda *_: {"status": "tests_running", "model_free_recheck": True})
    assert plans._active(row)
    command(plans, "add", 4, {"ticket_id": ids[1], "outcome": "Review the next change"})
    with pytest.raises(ValueError, match="already has an approved iteration"):
        command(plans, "approve", 5, {})


def test_verified_core_action_resumes_only_the_same_task_and_approved_iteration(planning, monkeypatch):
    from adaos.services import agent_context, trial_permission_actions
    from adaos.services.builder.automation import BuilderAutomationService
    from adaos.services.development_tickets import CORE_CAPABILITY_PENDING_ACTION_KIND, DevelopmentTicketService
    plans, ids = planning
    command(plans, "add", 0, {"ticket_id": ids[0], "outcome": "Keep metric history"})
    command(plans, "configure", 1, {"goal": "Update metrics", "max_tokens": 50000})
    row = command(plans, "approve", 2, {})
    command(plans, "enqueue", 3, {"iteration_id": row["iteration_id"], "autostart": True})
    item = plans.board("app_recipes")["tracks"]["development"]["iterations"][0]["packages"][0]
    package_id = item["package_id"]
    continuation = {"package_id": package_id, "task_id": "original"}
    session = {"links": {"builder_package_id": package_id}, "status": "waiting_for_core", "current_task_id": "original"}
    automation = SimpleNamespace(get_session=lambda *_: session)
    monkeypatch.setattr(BuilderAutomationService, "from_context", lambda: automation)
    scoped_ticket = plans.tickets.get_ticket(ids[0])
    notice = {"id": "pa.core", "kind": CORE_CAPABILITY_PENDING_ACTION_KIND, "core_ticket_id": "core",
              "webspace_id": "desktop", "continuation": continuation, "verified_at": "revision"}
    ticket = {**scoped_ticket, "pending_action_refs": [notice], "status": "ready_for_builder",
              "metadata": {**scoped_ticket["metadata"], "core_capability": {
                  "core_ticket_id": "core", "stage": "verified", "updated_at": "revision"}}}
    get_ticket = DevelopmentTicketService.get_ticket
    monkeypatch.setattr(DevelopmentTicketService, "get_ticket",
                        lambda service, key: ticket if service is plans.tickets else get_ticket(service, key))
    monkeypatch.setattr(DevelopmentTicketService, "_core_repair_continuation", staticmethod(lambda _: continuation))
    monkeypatch.setattr(agent_context, "get_ctx", lambda: None)
    monkeypatch.setattr(trial_permission_actions, "owner_ref", lambda _: "user:owner")
    calls = []
    def start(self, pid, **kwargs):
        assert kwargs["_queued_iteration"] == row["iteration_id"] and kwargs["automation_service"] is automation
        calls.append(pid)
        session.update(status="queued", current_task_id="successor")
        return {"ok": True, "started": True}
    monkeypatch.setattr(DevelopmentTicketService, "start_autonomous_package", start)
    def reply():
        return plans.tickets.handle_core_capability_response(ids[0], "core", "pa.core", "start_autonomous_repair",
                                                            {"verified": True, "actor": "user:owner"})
    assert reply()["started"]
    assert reply()["status"] == "continuation_no_longer_current" and calls == [package_id]


def test_approved_repair_retains_previous_prototype_and_recovers_its_own_plan(planning, monkeypatch):
    from adaos.domain.application import ApplicationInstallation
    from adaos.services.builder.automation import BuilderAutomationService

    plans, ids = planning
    app = "app_recipes"
    plans.applications.save_installation(ApplicationInstallation(
        installation_id="install.recipes", application_id=app, installed_release_digest=DIGEST_A,
        component_refs=({"component_ref": "skill:demo_metrics_skill", "lifecycle": "bound", "package_digest": DIGEST_B},),
        data_policy="retain", status="active", revision=1), expected_revision=0)
    command(plans, "add", 0, {"ticket_id": ids[0], "outcome": "Keep metric history"})
    command(plans, "configure", 1, {"goal": "Update the metric reader", "max_tokens": 50000})
    row = command(plans, "approve", 2, {})
    command(plans, "enqueue", 3, {"iteration_id": row["iteration_id"], "autostart": True})
    package = plans.board(app)["tracks"]["development"]["iterations"][0]["packages"][0]
    head = {"change_set_id": "previous", "change_set_status": "superseded", "workflow_generation": 30,
            "prototype_revision": "012", "prototype_accepted": False, "prototype_acceptance_required": True}
    automation = _FakeBuilderAutomation()
    automation.current_workflow_head = lambda **_: dict(head)
    assert plans.dispatch_next(app, "development", automation)["reason"] == "review_current_prototype"
    assert not automation.calls
    head["prototype_acceptance_required"] = False

    def transition(kind, identity, action, *, actor, reason, expected_generation, metadata):
        assert (kind, identity, action, expected_generation) == ("skill", "demo_metrics_skill", "plan_change_set", 30)
        assert metadata["source_message_ids"] == [package["package_id"]]
        assert metadata["issues"][0]["issue_id"] == ids[0]
        assert metadata["input_refs"][0].startswith("implementation_basis:")
        assert metadata["supersedes_change_set_id"] == "previous"
        head.update(change_set_id=metadata["change_set_id"], state="automation_ready", change_set_status="planned",
                    source_message_ids=metadata["source_message_ids"])
        raise TimeoutError("Core restarted after saving the approved Change")

    positive = SimpleNamespace(_workflow=lambda: SimpleNamespace(state_dir=plans.state_dir, transition=transition))
    automation.prepare_installed_iteration = lambda **kw: BuilderAutomationService.prepare_installed_iteration(positive, **kw)
    with pytest.raises(TimeoutError, match="restarted"):
        plans.dispatch_next(app, "development", automation)
    assert not automation.calls
    assert plans.dispatch_next(app, "development", automation)["status"] == "acknowledged"
    assert plans.dispatch_next(app, "development", automation)["status"] == "acknowledged"
    assert len(automation.calls) == 1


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
    identity = {"candidate_id":"recipes-1", "release_digest":DIGEST_A, "package_digest":DIGEST_B}
    head.update(change_set_status="trial", review_trial=identity)
    trial = {"status":"trial", "version":"1.0.1", "candidate_id":"recipes-1", "release_digest":DIGEST_A, "candidate_digest":DIGEST_B}
    activation = {"status":"active", "candidate_ref":identity.copy(), "runtime_binding":{
        "kind":"isolated_trial_workspace", "authority":"immutable_candidate", "path":"trials/recipes-1"}}
    ready = {"mode":"immutable_candidate_trial_workspace", "ok":True, "webspace_id":"desktop", "trial":trial, "activation":activation}
    with monkeypatch.context() as patched:
        session = {"status":"completed", "change_set_id":"unrelated", "links":{"development_ticket_id":ids[1]},
                   "completion_readiness":{"aprobation":ready}, "current_task_id":"task.ready", "project_ref":"project:recipes",
                   "object_type":"skill", "object_id":"demo_metrics_skill"}
        patched.setattr(automation, "status", lambda **_: {"session":session})
        wait = plans.dispatch_next("app_recipes", "development", automation)
        assert wait["reason"] == "review_current_trial" and wait["status"] == "waiting"
        assert wait["review"] == {**identity, "version":"1.0.1", "webspace_id":"desktop", "ticket_id":ids[1]}
        legacy = {"target_scope":{"component_ref":"skill:demo_metrics_skill"},
                  "evidence_refs":[{"type":"skill_factory_task","id":"task.ready"}]}
        with monkeypatch.context() as legacy_ticket:
            legacy_ticket.setattr(type(plans.tickets), "get_ticket", lambda *args: legacy)
            legacy_ticket.setattr(type(plans.tickets), "planning_scope_for_ticket", lambda *_, **_opts: {"project_id":None})
            app, _ = plans._scope("app_recipes", "development")
            assert plans._current_trial_review(app, head, session)["ticket_id"] == ids[1]
            legacy["evidence_refs"][0]["id"] = "task.superseded"
            assert "ticket_id" not in plans._current_trial_review(app, head, session)
        trial["status"] = "accepted"
        assert plans.dispatch_next("app_recipes", "development", automation)["reason"] == "current_builder_change"
        trial["status"] = "trial"
        activation["candidate_ref"]["release_digest"] = DIGEST_B
        assert "review" not in plans.dispatch_next("app_recipes", "development", automation)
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
    assert automation.calls[0]["confirmed_technical_application_id"] == "recipes"
    row = next(item for item in plans.board("app_recipes")["tracks"]["development"]["cards"] if item["id"] == ids[0])
    assert row["dispatch"]["status"] == "acknowledged"
    assert row["allowed_destinations"] == []


def test_conversational_trial_allows_one_addressed_successor_plan_without_starting_it(planning, monkeypatch):
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from adaos.services.component_updates import ComponentUpdateService

    plans, ids = planning
    _, path = plans._scope("app_recipes", "development")
    state = plans._read(path)
    ref = {"candidate_id": "candidate-17", "release_digest": DIGEST_A, "package_digest": DIGEST_B}
    review = {"notice_id": "cupdate.17", "application_id": "app_recipes", "change_set_id": "ch-17",
              "candidate_ref": ref, "reviewer_ref": "publisher",
              "workflow_component": ["skill", "demo_metrics_skill"],
              "source_component": ["skill", "demo_metrics_skill"],
              "target": {"webspace_id": "desk"}, "version": "0.12.3"}
    previous = {"iteration_id": "iteration.predecessor", "state": "queued", "goal": "Original plan",
                "approved_revision": 0, "approved_by": "publisher", "approved_at": "2026-12-10T00:00:00Z",
                "max_tokens": 10000, "packages": [], "basis": {},
                "conversation": {"target": "skill:demo_metrics_skill", "change_id": "ch-17",
                                 "dispatch": {"status": "dispatched"}}}
    state["iterations"] = [previous]
    atomic_write_json(path, state)
    observed = {"status": "trial", "candidate_id": ref["candidate_id"]}
    monkeypatch.setattr(plans, "_conversation_status", lambda _: observed)
    monkeypatch.setattr(ComponentUpdateService, "trial_review_for_candidate", lambda *_: review)
    monkeypatch.setattr(ComponentUpdateService, "trial_review", lambda *_: review)
    command(plans, "configure", 0, {"max_tokens": 35000, "goal": "Correct Trial defects"})
    command(plans, "add", 1, {"ticket_id": ids[0], "outcome": "Check submitted values"})
    approval = command(plans, "approve", 2, {})
    iteration = approval["iteration_id"]
    draft = plans._read(path)["iterations"][-1]
    assert draft["review_predecessor"]["iteration_id"] == previous["iteration_id"]
    assert draft["review_predecessor"]["subject"] == {
        "notice_id": review["notice_id"], "candidate_id": ref["candidate_id"], "package_digest": DIGEST_B,
    }
    assert draft["reviewed_trial_repair"] == draft["review_predecessor"]
    command(plans, "enqueue", 3, {"iteration_id": iteration, "autostart": True})
    automation = _FakeBuilderAutomation()
    automation.current_workflow_head = lambda **_: {"change_set_id": "ch-17", "change_set_status": "trial"}
    monkeypatch.setattr(plans, "_current_trial_review", lambda *_: {**ref, "notice_id": review["notice_id"],
                                                                  "version": review["version"], "webspace_id": "desk"})
    waiting = plans.dispatch_next("app_recipes", "development", automation)
    assert waiting["status"] == "waiting" and waiting["reason"] == "review_current_trial"
    assert automation.calls == []
    # Another iteration cannot be approved while the one exact successor is queued.
    command(plans, "configure", 4, {"max_tokens": 35000, "goal": "Another plan"})
    command(plans, "add", 5, {"ticket_id": ids[1], "outcome": "Check another issue"})
    with pytest.raises(ValueError, match="already has an approved iteration"):
        command(plans, "approve", 6, {})
    replacement = {**review, "notice_id": "cupdate.18",
                   "candidate_ref": {**ref, "candidate_id": "candidate-18"}}
    monkeypatch.setattr(ComponentUpdateService, "trial_review", lambda *_: replacement)
    with pytest.raises(PlanRevisionConflict, match="predecessor Trial changed"):
        plans.request_trial_changes(
            "app_recipes", "development", iteration_id=iteration,
            notice_id=replacement["notice_id"], candidate_id="candidate-18",
            package_digest=DIGEST_B, expected_revision=6, actor="publisher",
        )
    # If the first Trial was disposed by a different path, do not dispatch this
    # candidate-bound plan against a silently changed basis.
    automation.current_workflow_head = lambda **_: {"change_set_id": "new-change", "change_set_status": "published"}
    monkeypatch.setattr(plans, "_current_trial_review", lambda *_: None)
    blocked = plans.dispatch_next("app_recipes", "development", automation)
    assert blocked["status"] == "input_required" and blocked["reason"] == "review_changed_iteration_inputs"
    assert automation.calls == []


def test_recorded_trial_rework_intent_is_retained_only_for_the_same_reviewed_scope(planning):
    plans, ids = planning
    basis = {"ref": "basis.successor", "digest": DIGEST_B}
    origin = {"subject": {"candidate_id": "reviewed"}, "change_id": "previous", "release_digest": DIGEST_A}
    previous = {"review_predecessor": origin, "trial_rework": {
        "status": "recorded", "successor_basis": basis, "ticket_ids": ids,
    }}
    assert plans._recorded_trial_repair([previous], ids, basis) == origin
    assert plans._recorded_trial_repair([previous], ids[:1], basis) is None
    assert plans._recorded_trial_repair([previous], ids, {"ref": "other", "digest": DIGEST_B}) is None


def test_trial_rework_freezes_the_owner_plan_and_recovers_lost_ack(planning, monkeypatch):
    from adaos.services.component_updates import ComponentUpdateService
    plans, ids = planning
    command(plans, "configure", 0, {"max_tokens": 35000, "goal": "Check release"})
    command(plans, "add", 1, {"ticket_id": ids[0], "outcome": "Check recovery"})
    iteration = command(plans, "approve", 2, {})["iteration_id"]
    command(plans, "enqueue", 3, {"iteration_id": iteration, "autostart": True})
    package = plans.board("app_recipes")["tracks"]["development"]["iterations"][0]["packages"][0]
    ref = {"candidate_id": "candidate-17", "release_digest": DIGEST_A, "package_digest": DIGEST_B}
    nid = "cupdate.17"
    _, path = plans._scope("app_recipes", "development")
    plans._dispatch_status(path, package["package_id"], "waiting", reason="review_current_trial",
                           change_id="ch-17", review={**ref, "notice_id": nid})
    monkeypatch.setattr(ComponentUpdateService, "trial_review", lambda *_: {
        "application_id": "app_recipes", "change_set_id": "ch-17", "candidate_ref": ref})
    writes = []
    def handoff(**kw):
        assert kw["successor_package_id"] == package["package_id"] and kw["candidate_id"] == ref["candidate_id"]
        assert ids[0] in kw["reason"] and "Check recovery" in kw["reason"]
        if not writes:
            writes.append(kw)
            raise TimeoutError("lost handoff acknowledgement")
        assert writes == [kw]
    automation = SimpleNamespace(handoff_reviewed_trial=handoff)
    args = dict(application_id="app_recipes", track="development", iteration_id=iteration, notice_id=nid,
                candidate_id=ref["candidate_id"], package_digest=DIGEST_B, expected_revision=4,
                actor="publisher")
    with pytest.raises(PlanRevisionConflict):
        plans.request_trial_changes(**{**args, "expected_revision": 1})
    with pytest.raises(ValueError, match="no longer awaiting"):
        plans.request_trial_changes(**{**args, "candidate_id": "another-candidate"})
    requested = plans.request_trial_changes(**args)
    assert requested["status"] == "requested" and not writes
    assert plans.request_trial_changes(**args) == requested
    retry = plans.dispatch_next("app_recipes", "development", automation)
    assert retry["status"] == "requested" and retry["error_type"] == "TimeoutError"
    saved = plans.board("app_recipes")["tracks"]["development"]
    assert saved["iterations"][0]["trial_rework"]["status"] == "requested"
    assert saved["iterations"][0]["packages"][0]["dispatch"]["reason"] == "trial_handoff_retry"
    assert "return_to_draft" not in saved["iterations"][0]["available_actions"]
    with pytest.raises(ValueError, match="being recorded"):
        command(plans, "return_to_draft", saved["revision"], {"iteration_id": iteration})
    recovered = BuilderWorkPlans(plans.state_dir, plans.publisher_ref, public_pointer=plans.public_pointer)
    receipt = recovered.dispatch_next("app_recipes", "development", automation)
    assert receipt["status"] == "recorded" and receipt["ticket_ids"] == [ids[0]]
    assert recovered.request_trial_changes(**args) == receipt
    assert recovered.board("app_recipes")["tracks"]["development"]["iterations"][0]["state"] == "queued"


def test_manual_rework_keeps_autostart_off_and_reports_a_changed_head_after_drain(planning, monkeypatch):
    from contextlib import nullcontext
    from adaos.services.builder import work_plans
    from adaos.services.component_updates import ComponentUpdateService

    plans, ids = planning
    command(plans, "configure", 0, {"max_tokens": 35000, "goal": "Check release"})
    command(plans, "add", 1, {"ticket_id": ids[0], "outcome": "Check recovery"})
    iteration = command(plans, "approve", 2, {})["iteration_id"]
    command(plans, "enqueue", 3, {"iteration_id": iteration, "autostart": False})
    row = plans.board("app_recipes")["tracks"]["development"]["iterations"][0]
    source = {"application_id": "app_recipes", "change_set_id": "reviewed",
              "candidate_ref": {"candidate_id": "candidate-17", "package_digest": DIGEST_B, "release_digest": DIGEST_A},
              "source_component": ["skill", "unrelated"]}
    monkeypatch.setattr(ComponentUpdateService, "trial_review", lambda *_: source)
    def stale(**_):
        raise work_plans.TrialDecisionConflict("The reviewed change was superseded")
    automation = SimpleNamespace(handoff_reviewed_trial=stale)
    args = dict(application_id="app_recipes", track="development", iteration_id=iteration, notice_id="cupdate.17",
                candidate_id="candidate-17", package_digest=DIGEST_B, expected_revision=4, actor="publisher")
    with pytest.raises(ValueError, match="does not follow"):
        plans.request_trial_changes(**args)
    source["source_component"] = row["packages"][0]["target"]
    with monkeypatch.context() as during_drain:
        during_drain.setattr(work_plans, "admit_runtime_work", lambda *_: nullcontext(False))
        assert plans.request_trial_changes(**args)["status"] == "requested"
    plans.dispatch_pending(automation)
    saved = plans.board("app_recipes")["tracks"]["development"]["iterations"][0]
    assert saved["trial_rework"]["status"] == "needs_review"
    assert not saved.get("autostart")
    assert "return_to_draft" in saved["available_actions"]


def test_checkpoint_trial_uses_approved_component_iteration_and_its_own_verdict(planning, monkeypatch):
    from adaos.services.component_updates import ComponentUpdateService

    plans, ids = planning
    command(plans, "configure", 0, {"max_tokens": 35000, "goal": "Check release"})
    command(plans, "add", 1, {"ticket_id": ids[0], "outcome": "Check recovery"})
    iteration = command(plans, "approve", 2, {})["iteration_id"]
    command(plans, "enqueue", 3, {"iteration_id": iteration, "autostart": False})
    package = plans.board("app_recipes")["tracks"]["development"]["iterations"][0]["packages"][0]
    source = {"application_id": "app_recipes", "change_set_id": "frozen", "source_operation_id": "source.17",
              "candidate_ref": {"candidate_id": "candidate-17", "package_digest": DIGEST_B, "release_digest": DIGEST_A},
              "source_component": ["scenario", "primary"], "rework_targets": ["skill:unrelated"]}
    monkeypatch.setattr(ComponentUpdateService, "trial_review", lambda *_: source)
    receipts = []
    monkeypatch.setattr(ComponentUpdateService, "request_checkpoint_rework", lambda _, subject, **values: receipts.append((subject, values)))
    args = dict(application_id="app_recipes", track="development", iteration_id=iteration, notice_id="cupdate.17",
                candidate_id="candidate-17", package_digest=DIGEST_B, expected_revision=4, actor="publisher")
    with pytest.raises(ValueError, match="does not follow"):
        plans.request_trial_changes(**args)
    source["rework_targets"] = [":".join(package["target"])]
    assert plans.request_trial_changes(**args)["status"] == "requested"
    plans.dispatch_pending(SimpleNamespace(handoff_reviewed_trial=lambda **_: pytest.fail("unexpected mutable writer")))
    receipt = plans.request_trial_changes(**args)
    assert receipt["status"] == "recorded" and receipt["ticket_ids"] == [ids[0]]
    assert receipts == [({"notice_id": "cupdate.17", "candidate_id": "candidate-17", "package_digest": DIGEST_B},
                        {"operation_id": "source.17", "change_id": "frozen", "actor": "publisher",
                         "iteration_id": iteration, "package_id": package["package_id"]})]


def test_workflow_trial_routes_the_plan_to_its_canonical_change(planning, monkeypatch):
    from adaos.services.component_updates import ComponentUpdateService

    plans, ids = planning
    command(plans, "configure", 0, {"max_tokens": 35000, "goal": "Check release"})
    command(plans, "add", 1, {"ticket_id": ids[0], "outcome": "Check recovery"})
    iteration = command(plans, "approve", 2, {})["iteration_id"]
    command(plans, "enqueue", 3, {"iteration_id": iteration, "autostart": False})
    package = plans.board("app_recipes")["tracks"]["development"]["iterations"][0]["packages"][0]
    source = {"application_id": "app_recipes", "change_set_id": "approved", "source_operation_id": "op.1",
              "candidate_ref": {"candidate_id": "c1", "package_digest": DIGEST_B, "release_digest": DIGEST_A},
              "source_component": ["scenario", "primary"], "workflow_component": ["scenario", "primary"],
              "reviewer_ref": "publisher", "rework_targets": [":".join(package["target"])]}
    monkeypatch.setattr(ComponentUpdateService, "trial_review", lambda *_: source)
    monkeypatch.setattr(ComponentUpdateService, "request_checkpoint_rework", lambda *_, **__: pytest.fail("wrong decision owner"))
    calls = []
    args = dict(application_id="app_recipes", track="development", iteration_id=iteration, notice_id="cupdate.1",
                candidate_id="c1", package_digest=DIGEST_B, expected_revision=4, actor="publisher")
    with pytest.raises(ValueError, match="addressed to its publisher"):
        plans.request_trial_changes(**dict(args, actor="other"))
    receipt = plans.request_trial_changes(**args)
    assert receipt["workflow_component"] == ["scenario", "primary"]
    plans.dispatch_pending(SimpleNamespace(handoff_reviewed_trial=lambda **kw: calls.append(kw)))
    assert plans.request_trial_changes(**args)["status"] == "recorded"
    assert len(calls) == 1 and calls[0]["object_type"] == "scenario" and calls[0]["object_id"] == "primary"
    assert calls[0]["change_id"] == "approved" and calls[0]["candidate_id"] == "c1"


@pytest.mark.parametrize("worker_receipt", [True, False])
def test_only_the_reviewed_rejected_change_releases_its_writer(worker_receipt):
    from adaos.services.builder.automation import BuilderAutomationService
    calls = []
    trial = {"candidate_id": "c", "candidate_digest": DIGEST_B, "status": "trial"}
    session = {"change_set_id": "reviewed", "completion_readiness": {"aprobation": {"trial": trial}} if worker_receipt else {}}
    head = {"change_set_id": "reviewed", "change_set_status": "trial", "workflow_generation": 8}
    if not worker_receipt:
        head["review_trial"] = {"candidate_id": "c", "package_digest": DIGEST_B}
    def decide(**kw):
        assert kw["expected_candidate_id"] == "c" and kw["expected_candidate_digest"] == DIGEST_B
        trial.update(status="rejected", decision="revise")
        session["completion_readiness"] = {"aprobation": {"trial": trial}}
        head.update(change_set_status="changes_requested", workflow_generation=9)
        calls.append("verdict")
    def transition(*args, **kw):
        assert args[2] == "supersede_change" and kw["expected_generation"] == 9
        assert kw["metadata"]["successor_package_id"] == "next-package"
        head.update(change_set_status="superseded", workflow_generation=10)
        calls.append("handoff")
    automation = SimpleNamespace(get_session=lambda *_: session, current_workflow_head=lambda **_: head,
        decide_aprobation=decide, _workflow=lambda: SimpleNamespace(transition=transition))
    args = dict(object_type="skill", object_id="worker", candidate_id="c", package_digest=DIGEST_B,
                change_id="reviewed", actor="user:test", iteration_id="i", successor_package_id="next-package", reason="approved plan")
    with pytest.raises(ValueError):
        BuilderAutomationService.handoff_reviewed_trial(automation, **{**args, "change_id": "unrelated"})
    for attempt in range(2):
        BuilderAutomationService.handoff_reviewed_trial(automation, **args)
    assert calls == ["verdict", "handoff"]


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


def test_confirmed_worker_failure_can_enter_a_new_plan_with_its_validation_ticket(planning):
    from adaos.services.builder.automation import BuilderAutomationService

    plans, ids = planning
    app = "app_recipes"
    goal = {"max_tokens": 45000, "goal": "Check release"}
    card = {"ticket_id": ids[0], "outcome": "Verify metrics"}
    command(plans, "configure", 0, goal)
    command(plans, "add", 1, card)
    approval = command(plans, "approve", 2, {})
    command(plans, "enqueue", 3, {"iteration_id": approval["iteration_id"], "autostart": True})
    item = plans.repairs.list()[0]
    link = {"session_id": "automation.recipes", "task_id": "task.original", "change_set_id": "change.original",
            "status": "failed", "busy": False}
    plans.repairs.link_automation(item["repair_id"], automation=link, actor="builder")
    with pytest.raises(ValueError, match="active iteration"):
        command(plans, "add", 4, card)
    plans.repairs.link_automation(item["repair_id"], automation={**link, "terminal": True}, actor="builder")
    track = plans.board(app)["tracks"]["development"]
    failed = next(row for row in track["cards"] if row["id"] == ids[0])
    assert failed["lane"] == "backlog"
    assert failed["allowed_destinations"] == ["planned"]
    assert plans.dispatch_next(app, "development", _FakeBuilderAutomation()) is None
    command(plans, "add", 4, card)
    command(plans, "add", 5, {"ticket_id": ids[1], "outcome": "Refresh the independently checked fixture"})
    command(plans, "configure", 6, goal)
    next_approval = command(plans, "approve", 7, {})
    assert next_approval["iteration_id"] != approval["iteration_id"]
    old, new = plans.board(app)["tracks"]["development"]["iterations"]
    assert old["packages"][0]["work_items"][0]["work_status"] == "failed"
    assert [row["ticket_id"] for row in new["packages"][0]["cards"]] == ids

    command(plans, "enqueue", 8, {"iteration_id": next_approval["iteration_id"], "autostart": True})
    successor_id = plans.board(app)["tracks"]["development"]["iterations"][1]["packages"][0]["package_id"]
    head = {"change_set_id": "change.unrelated", "change_set_status": "blocked", "workflow_generation": 12}
    session = {"status": "failed", "session_id": link["session_id"], "current_task_id": link["task_id"],
               "change_set_id": link["change_set_id"], "links": {"builder_package_id": item["package_id"],
               "builder_repair_id": item["repair_id"], "development_ticket_id": ids[0]}}
    worker = {**link, "busy": False, "terminal": True}
    automation = _FakeBuilderAutomation()
    automation.status = lambda **_: {"session": session, "automation": worker}
    automation.current_workflow_head = lambda **_: dict(head)
    transitions = []

    def transition(kind, project, action, *, actor, reason, metadata, expected_generation):
        assert action == "supersede_change" and expected_generation == head["workflow_generation"]
        assert metadata["previous_package_id"] == item["package_id"]
        assert metadata["successor_package_id"] == successor_id
        transitions.append(action)
        head["change_set_status"] = "superseded"
        return {"ok": True}

    automation._workflow = lambda: SimpleNamespace(transition=transition)
    automation.supersede_failed_planned_package = BuilderAutomationService.supersede_failed_planned_package.__get__(automation)
    assert plans.dispatch_next(app, "development", automation)["reason"] == "current_builder_change"
    head["change_set_id"] = link["change_set_id"]
    worker["busy"] = True
    assert plans.dispatch_next(app, "development", automation)["reason"] == "current_builder_change"
    assert not transitions and not automation.calls
    worker["busy"] = False
    assert plans.dispatch_next(app, "development", automation)["reason"] == "previous_attempt_superseded"
    assert plans.dispatch_next(app, "development", automation)["status"] == "acknowledged"
    assert plans.dispatch_next(app, "development", automation)["status"] == "acknowledged"
    assert len(automation.calls) == len(transitions) == 1
    assert automation.calls[0]["links"]["development_ticket_ids"] == ids


def test_changed_basis_can_return_unstarted_work_for_a_new_approval(planning, monkeypatch):
    plans, ids = planning
    app = "app_recipes"
    goal = {"max_tokens": 45000, "goal": "Check release"}
    card = {"ticket_id": ids[0], "outcome": "Verify metrics"}
    command(plans, "configure", 0, goal)
    command(plans, "add", 1, card)
    approval = command(plans, "approve", 2, {})
    queued = {"iteration_id": approval["iteration_id"], "autostart": True}
    command(plans, "enqueue", 3, queued)
    next_card = {"ticket_id": ids[1], "outcome": "Check another edition"}
    command(plans, "add", 4, next_card)
    release = _release("1.4.2", DIGEST_A)
    plans.applications.put_release(release)
    plans.applications.set_channel(app, "stable", release.release_digest, expected_release_digest=None)
    automation = _FakeBuilderAutomation()
    automation.current_workflow_head = lambda **_: {}
    waiting = plans.dispatch_next(app, "development", automation)
    assert waiting["next_action"] == "return_to_draft"
    retire = plans.repairs.retire_unstarted_iteration

    def interrupt(*args, **kwargs):
        retire(*args, **kwargs)
        raise InterruptedError("lost return acknowledgement")

    with monkeypatch.context() as patched:
        patched.setattr(type(plans.repairs), "retire_unstarted_iteration", lambda self, *a, **kw: interrupt(*a, **kw))
        with pytest.raises(InterruptedError):
            command(plans, "return_to_draft", 5, queued)
    with pytest.raises(ValueError, match="active iteration"):
        command(plans, "add", 5, card)
    receipt = command(plans, "return_to_draft", 5, queued)
    assert command(plans, "return_to_draft", 5, queued) == receipt
    board = plans.board(app)["tracks"]["development"]
    assert board["draft"] == {**goal, "cards": [card, next_card]}
    assert board["iterations"][0]["state"] == "withdrawn"
    assert plans.dispatch_next(app, "development", automation) is None
    approved_again = command(plans, "approve", 6, {"ticket_ids": [ids[0]]})
    assert approved_again["iteration_id"] != queued["iteration_id"]
    assert automation.calls == []


def test_return_to_draft_preserves_a_worker_with_an_uncertain_acknowledgement(planning, monkeypatch):
    plans, ids = planning
    command(plans, "configure", 0, {"max_tokens": 45000, "goal": "Check release"})
    command(plans, "add", 1, {"ticket_id": ids[0], "outcome": "Verify metrics"})
    approval = command(plans, "approve", 2, {})
    queued = {"iteration_id": approval["iteration_id"], "autostart": True}
    command(plans, "enqueue", 3, queued)
    automation = _FakeBuilderAutomation()
    automation.current_workflow_head = lambda **_: {}

    def lost(*args, **kwargs):
        raise TimeoutError("worker acknowledgement lost")

    monkeypatch.setattr(type(plans.tickets), "start_autonomous_package", lost)
    assert plans.dispatch_next("app_recipes", "development", automation)["status"] == "reconciling"
    with pytest.raises(ValueError, match="Reconcile its original operation"):
        command(plans, "return_to_draft", 4, queued)
    assert plans.repairs.list()[0]["work_status"] == "planned"


def test_stable_repair_and_beta_check_have_independent_ticket_evidence(tmp_path, monkeypatch):
    from dataclasses import replace
    from adaos.domain.application_access import ApplicationVerificationReport, VerificationCheck
    from adaos.services.applications.access_management import ApplicationAccessManagementService
    from adaos.services.artifact_pipeline.candidates import CandidateStore
    from test_application_distribution import _accepted_candidate, _service

    distribution, _, releases, packages, remote, admission = _service(tmp_path)
    plans = BuilderWorkPlans(tmp_path / "state", "subnet:publisher", public_pointer=remote.get_channel)
    candidates = CandidateStore(plans.state_dir / "artifact_pipeline" / "candidates")
    distribution.candidates = candidates

    def candidate(version, base=None):
        return _accepted_candidate(tmp_path, version=version, base=base, candidates=candidates,
                                   releases=releases, packages=packages, admission=admission)

    stable, base = candidate("1.4.2")
    distribution.publish_trial("app_recipes", stable.candidate_id, publisher_ref=plans.publisher_ref, mode="link_only")
    distribution.promote_stable("app_recipes", stable.candidate_id, publisher_ref=plans.publisher_ref, expected_stable_digest=None)
    development, beta = candidate("1.5.0", base)
    distribution.publish_trial("app_recipes", development.candidate_id, publisher_ref=plans.publisher_ref, mode="prerelease")
    # The publisher can qualify its private patch while customers still use 1.4.2.
    fix, plan = candidate("1.4.3", base)
    fixed_release = replace(plans.applications.get_release("app_recipes", stable.release_digest),
                            project_release=plan.release, accepted_candidate_id=fix.candidate_id)
    plans.applications.put_release(fixed_release)
    plans.applications.set_channel("app_recipes", "stable", fix.release_digest, expected_release_digest=stable.release_digest)
    proof = {"type": "reproduction", "id": "recipe.import", "release_digest": stable.release_digest, "check_id": "recipe.import.empty"}
    release_link = {"type": "release", "id": "release.reference", "release_digest": stable.release_digest}
    example = _bounded_demo_ticket(plans.tickets, project_id="recipes", summary="Compare imports", target_files=["skills/demo_metrics_skill/webui.json"],
                                   acceptance="Import an empty recipe on the exact candidate")
    signal = plans.tickets.capture_signal(kind="runtime_failure", summary="Supported release fails to import", source="client_feedback",
        target_scope=example["target_scope"], severity="critical", evidence_refs=[release_link, proof], metadata=example["metadata"])["signal"]
    ticket = plans.tickets.ensure_ticket_for_signal(signal, kind="runtime_failure", status="ready_for_builder", metadata=example["metadata"])["ticket"]
    tid = ticket["ticket_id"]
    backlog = plans.board("app_recipes")["tracks"]["maintenance"]["cards"]
    assert [(card["id"], card["allowed_destinations"], card["maintenance_candidate"]) for card in backlog] == [
        (tid, ["planned"], {"release_digest": stable.release_digest, "reproduction_refs": [proof["id"]]})
    ]
    command(plans, "configure", 0, {"max_tokens": 45000, "goal": "Fix import on supported Stable"}, track="maintenance")
    command(plans, "add", 1, {"ticket_id": tid, "outcome": "Import empty recipe", "release_digest": stable.release_digest,
                               "reproduction_ref": proof["id"]}, track="maintenance")
    current_ticket = plans.tickets.get_ticket(tid)
    for changed in (
        {**current_ticket, "severity": "warning"},
        {**current_ticket, "evidence_refs": [release_link]},
        {**current_ticket, "evidence_refs": [{**proof, "check_id": "recipe.import.other"}]},
        {**current_ticket, "evidence_refs": [proof, {**proof, "check_id": "recipe.import.other"}]},
    ):
        with monkeypatch.context() as patch:
            patch.setattr(type(plans.tickets), "get_ticket", lambda self, ticket_id: changed if ticket_id == tid else None)
            with pytest.raises(ValueError, match="Review critical impact and reproduction"):
                command(plans, "approve", 2, {}, track="maintenance")
        assert not plans.tickets.get_ticket(tid).get("release_obligations")
    command(plans, "approve", 2, {}, track="maintenance")
    waiting = plans.board("app_recipes")["tracks"]["maintenance"]["iterations"][0]
    assert waiting["available_actions"] == ["withdraw"]
    assert waiting["waiting_reason"] == "maintenance_writer_required"
    report_owner = ApplicationAccessManagementService(distribution.applications)
    remote.put_release(plan, {})
    remote.set_channel(plan, "stable", expected_release_digest=stable.release_digest)

    def verify(track, version, revision, check_id):
        release = plans.applications.get_release("app_recipes", version.release_digest)
        report = ApplicationVerificationReport(application_id="app_recipes", release_digest=version.release_digest,
            source_commit=version.source_ref.revision, permission_profile_digest=release.permission_profile.digest,
            observed_capabilities_digest=DIGEST_A, release_scope="publication",
            checks=(VerificationCheck(check_id, "hard_gate", "passed", evidence="test-receipt:recipe-suite"),)).seal()
        report_owner.save_verification_report(report)
        return command(plans, "verify_obligation", revision, {"ticket_id": tid, "release_digest": version.release_digest,
            "expected_ticket_revision": plans.tickets.get_ticket(tid)["revision"], "report_digest": report.report_digest}, track=track)

    with pytest.raises(ValueError, match="exact acceptance check"):
        verify("maintenance", fix, 3, "some.other.case")
    verify("maintenance", fix, 3, proof["check_id"])
    updated = plans.tickets.get_ticket(tid)["release_obligations"]
    assert updated["maintenance"]["evidence"]["version"] == "1.4.3"
    assert updated["development"]["status"] == "verification_required"
    with pytest.raises(ValueError, match="development"):
        plans.tickets.record_resolution(tid, actor="publisher", evidence_refs=[proof])
    assert remote.get_channel("recipes", "prerelease").release_digest == beta.release.release_digest
    verify("development", development, 0, proof["check_id"])
    assert plans.tickets.get_ticket(tid)["release_obligations"]["development"]["evidence"]["version"] == "1.5.0"
    comparison = plans.compare_editions("app_recipes", fix.release_digest, development.release_digest, [proof["check_id"]])
    schema = next(c.output_schema["properties"]["result"] for c in contracts() if c.id == "applications.development.compare_editions")
    validate(comparison, schema)
    assert comparison["common_ancestor"]["release_digest"] == stable.release_digest
    assert comparison["common_ancestor"]["checks"][proof["check_id"]]["result"] == "not_observed"
    for role, expected in (("left", fix), ("right", development)):
        assert comparison[role]["source_ref"] == expected.source_ref.to_dict()
        assert comparison[role]["parent_release_digest"] == stable.release_digest
        assert comparison[role]["checks"][proof["check_id"]]["result"] == "passed"
    evidence = updated["maintenance"]["evidence"]
    original = report_owner.read_verification_report("app_recipes", fix.release_digest, "publication", evidence["report_digest"])
    newer = replace(original, created_at="2099-12-01T10:00:00Z", report_digest=None,
                    checks=(VerificationCheck("other.case", "hard_gate", "passed", evidence="receipt:other"),)).seal()
    report_owner.save_verification_report(newer)
    left = plans.compare_editions("app_recipes", fix.release_digest, development.release_digest, [proof["check_id"], "other.case"])["left"]
    assert left["checks"][proof["check_id"]]["report_digest"] == original.report_digest
    assert left["checks"]["other.case"]["report_digest"] == newer.report_digest
    failure = replace(newer, created_at="2099-12-01T12:00:00+02:00", report_digest=None,
                      checks=(VerificationCheck("other.case", "hard_gate", "failed", evidence="receipt:repeat"),)).seal()
    report_owner.save_verification_report(failure)
    check = plans.compare_editions("app_recipes", fix.release_digest, development.release_digest, ["other.case"])["left"]["checks"]["other.case"]
    assert check["result"] == "inconclusive" and check["reason"] == "conflicting_reports"
    assert {row["result"]: row["report_digest"] for row in check["observations"]} == {
        "failed": failure.report_digest, "passed": newer.report_digest,
    }
    with pytest.raises(ValueError, match="publisher"):
        BuilderWorkPlans(plans.state_dir, "subnet:other").compare_editions(
            "app_recipes", fix.release_digest, development.release_digest, [proof["check_id"]])
