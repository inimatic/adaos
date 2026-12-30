"""Owner-backed journey facts never substitute an owner result or decision."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.e2e.builder_activity_adoption import BUILDER_ACTIVITY_DESIGN
from adaos.services.builder.activity_projection import project_builder_activity, validate_activity_observation
from adaos.services.builder.semantic_activity import compile_bound_activity_navigation
from adaos.services.ui_widget_inputs import widget_input_findings


def owner(**overrides):
    state = {"object_id": "sample", "generation": 7,
             "change": {"change_id": "change-3", "request": "Plan meals", "status": "approved"},
             "prototype": {"head_revision": "003", "stable": True, "acceptance_required": True,
                           "acceptance": {"revision": "003"}},
             "automation": {"source_prototype_revision": "003", "status": "completed", "head_task_id": "task-3"},
             "delivery": {"candidate_id": "candidate-3", "status": "trial"},
             "publication": {}, "workflow_description": {"state": "trial_review"}}
    state.update(overrides)
    return state


def test_current_trial_and_completion_are_explicit_owner_facts():
    source = owner()
    before = copy.deepcopy(source)
    observation = project_builder_activity(source, subject_ref="project:sample")
    assert source == before
    assert observation["current_ref"] == "try"
    assert observation["generation"] == 7
    assert [key for key, row in observation["moments"].items() if row["completed"]] == ["idea", "prototype", "build"]
    assert observation["moments"]["try"]["status"] == "ready"
    assert observation["moments"]["release"]["disabled"] is True
    assert "Beta prepared" in observation["moments"]["try"]["status_label"]
    validate_activity_observation(observation)


def test_proto_head_is_not_acceptance_and_an_earlier_trial_does_not_transfer():
    state = owner(change={"change_id": "new", "request": "New design", "status": "in_progress"},
                  prototype={"head_revision": "004", "stable": False, "acceptance_required": True,
                             "acceptance": {"revision": "003"}},
                  workflow_description={"state": "prototype_editing"})
    observation = project_builder_activity(state, subject_ref="project:sample")
    data = observation["moments"]
    assert observation["current_ref"] == "prototype"
    assert data["idea"]["status"] == "ready" and data["idea"]["completed"] is False
    assert data["prototype"]["status"] == "ready" and data["prototype"]["completed"] is False
    assert all(data[key]["disabled"] and not data[key]["completed"] for key in ("build", "try", "release"))


def test_failure_and_clarification_are_not_successful_completion():
    state = owner(automation={"source_prototype_revision": "003", "status": "failed", "head_task_id": "task-3"},
                  delivery={}, workflow_description={"state": "automation_failed"})
    observation = project_builder_activity(state, subject_ref="project:sample")
    assert observation["current_ref"] == "build"
    assert observation["moments"]["build"]["status"] == "failed"
    assert not observation["moments"]["build"]["completed"]
    state["automation"]["status"] = "working"
    observation = project_builder_activity(state, subject_ref="project:sample", clarification_pending=True)
    assert observation["moments"]["build"]["status"] == "waiting"


def test_approved_change_without_run_is_ready_to_start_automation():
    state = owner(automation={}, delivery={}, workflow_description={"state": "automation_ready"})
    state["prototype"]["acceptance"]["change_id"] = "change-3"
    observation = project_builder_activity(state, subject_ref="project:sample")
    assert observation["current_ref"] == "build"
    assert observation["moments"]["prototype"]["completed"]
    assert observation["moments"]["build"]["status"] == "ready"
    assert not observation["moments"]["build"]["completed"]

    state["prototype"]["acceptance"]["change_id"] = "change-2"
    assert project_builder_activity(state, subject_ref="project:sample")["moments"]["build"]["status"] == "not_started"


def test_exact_agreement_survives_implementation_failure_without_inventing_a_new_acceptance():
    state=owner(change={"change_id":"change-3","request":"Plan meals","status":"blocked","gate":"automation"},
        automation={"source_prototype_revision":"003","status":"failed","head_task_id":"task-3"},delivery={},
        workflow_description={"state":"automation_failed"})
    state["prototype"]["acceptance"]["change_id"]="change-3"
    result=project_builder_activity(state,subject_ref="project:sample")
    assert result["moments"]["idea"]["completed"] and result["moments"]["prototype"]["completed"]
    assert result["moments"]["build"]["status"]=="failed"
    for invalid in ("different-change","different-revision"):
        wrong=copy.deepcopy(state)
        if invalid=="different-change":wrong["prototype"]["acceptance"]["change_id"]="change-2"
        else:wrong["prototype"]["head_revision"]="004"
        assert not project_builder_activity(wrong,subject_ref="project:sample")["moments"]["idea"]["completed"]


def test_missing_owner_generation_cannot_assert_current_or_availability():
    observation = project_builder_activity({}, subject_ref="project:sample")
    assert observation["state"] == "unavailable" and observation["current_ref"] is None
    assert all(row["disabled"] and not row["current"] for row in observation["moments"].values())
    observation["moments"]["idea"]["current"] = True
    with pytest.raises(ValueError):
        validate_activity_observation(observation)


def test_frozen_publication_status_does_not_identify_a_channel_or_desktop():
    observation = project_builder_activity(owner(delivery={"candidate_id": "candidate-3", "status": "accepted"},
        publication={"status": "published", "current_version": "0.1.0"},
        workflow_description={"state": "published"}), subject_ref="project:sample")
    assert observation["current_ref"] == "release"
    assert observation["moments"]["release"]["completed"]
    assert observation["moments"]["release"]["status_label"] == "Release recorded"
    assert "public" not in observation["moments"]["release"]["status_label"].lower()


def test_bound_navigation_is_ordinary_webui_with_exact_scope_and_local_cursor():
    r = compile_bound_activity_navigation(BUILDER_ACTIVITY_DESIGN, identifier="journey", region="toolbar",
        owner_state="workbench.activity", inspected_key="inspected", subject_key="workbench.project_ref",
        generation_key="generation",
        scope_bindings={"workbench.object_type": "selectedKind", "workbench.object_id": "selectedId"})
    nav = r["navigation"]
    schema = json.loads((Path(__file__).resolve().parents[1] / "src/adaos/abi/webui.v1.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator({"$ref": "#/$defs/widgetConfig", "$defs": schema["$defs"]}).validate(nav)
    assert not widget_input_findings({"widgets": [nav]})
    assert "$state.workbench.activity.subject_ref === $state.workbench.project_ref" in r["authority_guard"]
    assert "$state.workbench.object_type === $state.selectedKind" in r["decision_guards"]["prototype"]
    assert "$state.workbench.object_id === $state.selectedId" in r["decision_guards"]["prototype"]
    assert "$state.workbench.activity.generation === $state.generation" in r["authority_guard"]
    assert "$state.workbench.activity.current_ref === 'prototype'" in r["decision_guards"]["prototype"]
    assert nav["actions"] == [{"id": "inspect", "on": "select", "type": "updateState", "params": {"inspected": "$event.id"}}]
    assert r["return_action"]["params"] == {"inspected": None}
    assert nav["dataSource"]["kind"] == "static" and not nav["dataSource"].get("literal")
    assert nav["inputs"]["defaultCurrent"] is True
