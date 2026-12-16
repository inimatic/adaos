from adaos.services.builder.activity_projection import project_builder_activity
from adaos.services.builder.process_stages import process_stages


def rows(**overrides):
    state = {"object_id": "sample", "prototype": {"head_revision": "003", "stable": True,
              "acceptance_required": True, "acceptance": {"revision": "003"}},
             "automation": {"source_prototype_revision": "003", "status": "completed", "head_task_id": "task-3"},
             "delivery": {"candidate_id": "candidate-3", "status": "prepared"},
             "workflow_description": {"state": "trial_review"}}
    state.update(overrides)
    return state


def test_current_step_is_independent_of_inspection():
    state = rows(interaction={"inspected_ref": "prototype:sample:003"})
    result = process_stages(state)
    assert [row["stage"] for row in result if row["current"]] == ["trial"]
    assert [row["stage"] for row in result if row["disabled"]] == ["stable"]


def test_older_revision_does_not_inherit_new_results():
    result = process_stages(rows(), revision="002")
    assert not any(row["current"] for row in result)
    assert [row["stage"] for row in result if not row["disabled"]] == ["change", "prototype"]
    assert not any(row["canOpenPlacement"] for row in result)


def test_unaccepted_revision_does_not_enable_automation():
    result = process_stages(rows(prototype={"head_revision": "003", "stable": False}, automation={}))
    assert next(row for row in result if row["stage"] == "automation")["disabled"] is True


def test_stale_acceptance_is_not_admission():
    result = process_stages(rows(prototype={"head_revision": "003", "stable": True, "acceptance_required": True,
                                           "acceptance": {"revision": "002"}}, automation={}))
    assert next(row for row in result if row["stage"] == "automation")["disabled"] is True


def direct_checkpoint():
    return rows(
        generation=7,
        change={"change_id": "change-3", "route": "automation_direct", "gate": "trial",
                "status": "checkpointed", "runs": [
                    {"run_id": "task-3", "change_id": "change-3", "activity": "automation_completed"},
                    {"run_id": "session-3", "change_id": "change-3", "activity": "automation_iteration_started"},
                ]},
        prototype={"head_revision": None, "status": "frozen", "stable": True},
        automation={"source_prototype_revision": None, "status": "completed", "head_task_id": "task-3"},
        delivery={"status": "checkpoint", "checkpoint_change_id": "session-3"},
        workflow_description={"state": "trial_ready"},
    )


def test_direct_checkpoint_without_prototype_is_current_verification_in_both_modes():
    state = direct_checkpoint()
    stages = {row["stage"]: row for row in process_stages(state)}
    assert stages["prototype"]["status"] == "not_required"
    assert stages["prototype"]["disabled"] and not stages["prototype"]["canPreview"]
    assert stages["automation"]["status"] == "completed" and stages["automation"]["canPreview"]
    assert stages["automation"]["id"] == "automation:sample:task-3"
    assert [stage for stage, row in stages.items() if row["current"]] == ["verification"]
    assert not stages["verification"]["disabled"]
    assert stages["trial"]["status"] == "checkpoint" and stages["trial"]["disabled"]
    assert stages["stable"]["disabled"]

    observation = project_builder_activity(state, subject_ref="scenario:sample")
    moments = observation["moments"]
    assert observation["current_ref"] == "try"
    assert moments["prototype"]["status_label_i18n"]["translations"]["ru"] == "Прототип не требуется"
    assert moments["prototype"]["disabled"] and not moments["prototype"]["completed"]
    assert moments["build"]["completed"]
    assert moments["try"]["status"] == "ready" and not moments["try"]["completed"]


def test_direct_change_does_not_inherit_results_from_a_preceding_change_or_revision():
    state = direct_checkpoint()
    state["change"].update(change_id="change-4", gate="automation", status="approved")
    state["workflow_description"]["state"] = "automation_ready"
    state["publication"] = {"status": "published", "current_version": "0.1.0"}
    stages = {row["stage"]: row for row in process_stages(state)}
    assert stages["automation"]["current"] and not stages["automation"]["disabled"]
    assert stages["automation"]["status"] == "not_started"
    assert all(stages[name]["disabled"] for name in ("verification", "trial", "stable"))
    assert project_builder_activity(state, subject_ref="scenario:sample")["moments"]["build"]["status"] == "ready"

    historical = process_stages(direct_checkpoint(), revision="002")
    assert not any(row["current"] or row["canOpenPlacement"] for row in historical)
    assert [row["stage"] for row in historical if not row["disabled"]] == ["change", "prototype"]


def test_direct_change_can_keep_a_design_and_only_show_its_own_checkpoint():
    state = direct_checkpoint()
    state["prototype"]["head_revision"] = "003"
    state["automation"]["source_prototype_revision"] = "003"
    state["delivery"]["checkpoint_change_id"] = "earlier-change"
    stages = {row["stage"]: row for row in process_stages(state)}
    assert stages["prototype"]["status"] == "not_required" and stages["prototype"]["canPreview"]
    assert stages["automation"]["status"] == "completed"
    assert stages["trial"]["status"] == "idle"

    state["delivery"] = {"status": "trial", "candidate_id": "candidate-3"}
    state["workflow_description"]["state"] = "trial_review"
    stages = {row["stage"]: row for row in process_stages(state)}
    assert stages["trial"]["current"] and stages["trial"]["canOpenPlacement"]
