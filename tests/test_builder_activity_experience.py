"""A human-facing projection must preserve exact source copy and owner facts."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from jsonschema import Draft202012Validator

from adaos.services.builder.activity_experience import project_automation_recovery_copy, project_builder_experience
from adaos.services.builder.task_spec import seal


def owner(**overrides):
    state = {"object_type": "scenario", "object_id": "loan-register", "generation": 4,
             "change": {"change_id": "CH-4", "request": "Make lending equipment simple.",
                        "status": "approved", "source_message_ids": ["m1", "m1", "m2"],
                        "request_addenda": ["Also show the return date."], "issues": [
                 {"issue_id": "lend", "title": "Lend a camera", "lane": "prototype", "status": "open",
                  "acceptance_criteria": ["Borrower is recorded", "Return date is visible"]},
                 {"issue_id": "storage", "title": "Keep the loan after restart", "lane": "automation",
                  "status": "in_progress", "acceptance_criteria": ["Return preserves history"]},
                 {"issue_id": "later", "title": "Exports", "lane": "automation", "status": "deferred",
                  "acceptance_criteria": ["Download a file"]},
                 {"issue_id": "platform", "title": "Core action admission", "lane": "automation", "owner": "core",
                  "status": "open", "acceptance_criteria": ["Observe platform status"]},
                 {"issue_id": "obsolete", "title": "Obsolete issue", "lane": "prototype", "status": "open",
                  "structural_status": "split", "acceptance_criteria": ["Obsolete"]},
             ]},
             "prototype": {"head_revision": "003", "stable": True, "acceptance_required": True,
                           "acceptance": {"revision": "003"}},
             "automation": {"source_prototype_revision": "003", "status": "completed", "head_task_id": "task-4"},
             "delivery": {"candidate_id": "candidate-4", "package_digest": "sha256:fixture", "status": "trial"},
             "publication": {}, "workflow_description": {"state": "trial_review"}}
    state.update(overrides)
    return state


def experience(state, **arguments):
    result = project_builder_experience(state, subject_ref="project:loan-register", title="Equipment loans", **arguments)
    schema = Path(__file__).resolve().parents[1] / "src/adaos/abi/builder.activity_experience.v1.schema.json"
    Draft202012Validator(json.loads(schema.read_text("utf-8"))).validate(result)
    return result


def test_person_can_read_result_criteria_and_declared_inputs_without_new_obligations():
    state = owner()
    before = copy.deepcopy(state)
    composition = {"components": {"dependencies": [{"ref": "skill:calendar"}]}}
    observed = experience(state, composition=composition)
    assert state == before
    assert observed["generation"] == 4 and observed["subject_ref"] == "project:loan-register"
    assert observed["idea"]["request"] == state["change"]["request"]
    assert observed["idea"]["audience_i18n"]["translations"]["en"] == "Not separately specified"
    assert [row["id"] for row in observed["first_result"]] == ["lend", "storage", "later"]
    assert observed["first_result"][0]["subtitle"] == "Borrower is recorded\nReturn date is visible"
    assert observed["first_result"][0]["status_label_i18n"]["translations"]["ru"] == "В плане"
    assert [row["id"] for row in observed["review_items"]] == ["lend", "storage"]
    assert all("status_label" not in row for row in observed["review_items"])
    materials = observed["materials"]
    assert materials["source_message_count"] == 2 and materials["clarification_count"] == 1
    assert materials["summary_i18n"]["dataParams"]["messages"] == {
        "source": "record", "path": "source_message_count", "fallback": 2}
    assert materials["declared_dependencies"][0]["status"] == "declared"
    assert observed["build_plan"][0]["revision"] == "003"
    assert observed["build_plan"][0]["status"] == "completed"


def test_exact_brief_only_and_unknown_proposals_do_not_become_agreed_audience():
    state = owner()
    state["prototype"].update(publication_ref="prototype-publication:fixture", preparation_ref="preparation:fixture")
    brief = seal({"actors": {"state": "known", "value": ["Volunteers", "Coordinators"], "evidence": ["source:1"]},
                  "outcome": {"state": "known", "value": "Know who holds each item", "evidence": ["source:2"]}},
                 id_key="brief_id", prefix="brief:")
    publication = {"publication_ref": state["prototype"]["publication_ref"], "preparation_ref": state["prototype"]["preparation_ref"],
                   "seed": {"project_ref": "scenario:loan-register", "revision": "003", "change_id": "CH-4"},
                   "brief": brief, "document": {"brief_ref": brief["brief_id"], "brief_digest": brief["digest"]}}
    idea = experience(state, publication=publication)["idea"]
    assert idea["audience"] == "Volunteers, Coordinators" and idea["brief_ref"] == brief["brief_id"]
    assert idea["outcome"] == "Know who holds each item"
    for key, stale in (("revision", "002"), ("change_id", "CH-3"), ("project_ref", "scenario:other")):
        wrong = copy.deepcopy(publication)
        wrong["seed"][key] = stale
        assert experience(state, publication=wrong)["idea"]["brief_ref"] is None
    corrupt = copy.deepcopy(publication)
    corrupt["brief"]["actors"]["value"] = ["Guess"]
    assert experience(state, publication=corrupt)["idea"]["brief_ref"] is None


def test_stale_candidate_and_portfolio_context_cannot_label_new_design_as_ready():
    state = owner(prototype={"head_revision": "004", "stable": False},
                  publication={"status": "published", "current_version": "1.0.0"},
                  workflow_description={"state": "prototype_editing"},
                  context_packet={"project": {"ref": "scenario:loan-register"}, "change": {"change_id": "CH-3"},
                                  "dependencies": ["skill:old"]})
    viewed = experience(state)
    assert viewed["trial"]["candidate_id"] is None
    assert viewed["release"]["version"] is None
    assert viewed["materials"]["declared_dependencies"] == []
    assert viewed["build_plan"][0]["status"] == "ready"
    assert "installation" not in viewed and "channels" not in viewed


def test_missing_scope_is_unavailable_not_a_default_idea():
    assert experience({}) == {"schema": "adaos.builder.activity_experience.v1", "subject_ref": "project:loan-register",
                              "generation": None, "state": "unavailable"}


def test_a_trial_version_comes_from_the_exact_recorded_release_not_the_working_design():
    state = owner(delivery={"candidate_id": "candidate-4", "package_digest": "sha256:fixture",
                            "release_digest": "sha256:release", "release": "loan-register@0.2.1",
                            "version": "0.1.12", "status": "trial"})
    assert experience(state)["trial"]["version"] == "0.2.1"
    state["delivery"].pop("release_digest")
    assert experience(state)["trial"]["version"] is None


def test_beta_preparation_requires_a_start_and_has_no_version_without_a_candidate():
    state = owner(delivery={"status": "checkpoint", "version": "0.1.12", "package_digest": "sha256:fixture"},
                  workflow_description={"state": "trial_ready"})
    trial = experience(state)["trial"]
    assert trial["version"] is None
    assert trial["status_label_i18n"]["translations"]["ru"] == "Можно подготовить Beta"

    state["delivery"]["status"] = "activating"
    trial = experience(state)["trial"]
    assert trial["version"] is None
    assert trial["status_label_i18n"]["translations"]["ru"] == "Готовится приватная Beta"


def test_accepted_prototype_criteria_do_not_appear_as_implementation_success():
    state=owner()
    state["change"]["issues"][0]["status"]="resolved"
    state["change"]["issues"][1]["status"]="resolved"
    state["automation"]["status"]="not_started"
    result=experience(state)
    rows={row['id']:row for row in result['implementation_items']}
    assert rows['lend']['status']=='resolved'
    assert rows['lend']['status_label_i18n']['translations']['ru']=='Закрыто в прототипе'
    assert rows['storage']['status_label']=='Issue closed'
    assert all('status_label' not in row for row in result['review_items'])


def test_basic_recovery_uses_observed_stage_without_projecting_technical_failures_or_offers():
    failure = {"status": "failed", "failure_stage": "deterministic_validation",
               "error": "private trace: model failed; run hidden command", "retryable": True}
    before = copy.deepcopy(failure)
    summary = project_automation_recovery_copy(failure)
    assert failure == before
    assert summary == {
        "recovery_summary": "Builder stopped at the checks for the new version.",
        "recovery_summary_i18n": {"translations": {
            "en": "Builder stopped at the checks for the new version.",
            "ru": "Builder остановился на проверках новой версии.",
        }},
    }
    assert "generating" in project_automation_recovery_copy({**failure, "failure_stage": "model_execution"})["recovery_summary"]
    for stage in (None, {}, "candidate_materialization", "packaged pytest timed out"):
        fallback = project_automation_recovery_copy({**failure, "failure_stage": stage})
        assert "preparing" in fallback["recovery_summary"]
    assert project_automation_recovery_copy({**failure, "status": "completed"}) == {}
    assert project_automation_recovery_copy({"status": "queued"}) == {}
