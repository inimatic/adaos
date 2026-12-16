"""An essential source disclosure is not a view caption or an optional hint."""
from __future__ import annotations

import copy
import json

import pytest
from jsonschema import Draft202012Validator

from adaos.e2e.activity_experience_conformance import tr
from adaos.e2e.activity_required_notice_conformance import GUIDANCE, HELP, activity_message, notice_candidate, notice_input
from adaos.services.builder.activity_design_proposal import PROFILE_V4, PROFILE_V5
from adaos.services.builder.interpretation_delivery import request_packet
from adaos.services.builder.semantic_prototype import SemanticPrototypeValidationError, compile_semantic_prototype_candidate
from adaos.services.builder.semantic_prototype import semantic_prototype_provider_contract
from adaos.services.builder.source_obligations import inventory
from adaos.services.builder.task_acceptance import task_acceptance_receipt
from adaos.services.builder.task_interpretation import TaskInterpretationRejected, admit_interpretation
from adaos.services.builder.task_pipeline import prepare_generation_request
from adaos.services.builder.task_spec import seal
from test_builder_display_authority_delivery import MODE, wire
from test_builder_task_pipeline import Provider
from test_semantic_advice import widgets


def activity_notice_source(*, locale="en", location="guidance", optional=False, profile=PROFILE_V5):
    intent, task, proposal, literal, clause = notice_input("project:seed-exchange", locale=locale, optional=optional, profile=profile)
    design = proposal["activity_design"]
    activity = design["activity"]
    primary = activity["moments"][0]
    if location != "guidance":
        primary["guidance"]["translations"][locale] = HELP[locale]
    if location in {"caption", "advice", "purpose"}:
        primary[location] = activity_message(GUIDANCE)
    if location == "wrong_locale":
        primary["guidance"]["translations"]["en" if locale == "ru" else "ru"] = literal + " {event}."
    if location == "split_by_parameter":
        first, rest = literal.split(" ", 1)
        primary["guidance"]["translations"][locale] = first + " {event} " + rest + "."
    if location == "touch_parameter":
        primary["guidance"]["translations"][locale] = literal + "{event}"
    if location == "parameter":
        primary["guidance"]["translations"][locale] = "{event}"
    if location in {"other", "disabled"}:
        other = {**copy.deepcopy(primary), "id": "later", "label": tr("Later", "Позже"), "caption": None}
        activity["kind"] = "journey"
        if location == "disabled":
            other.update(focal_refs=[], advice=None, guidance=activity_message(GUIDANCE))
            selected = "review"
        else:
            primary["guidance"] = activity_message(GUIDANCE)
            other["focal_refs"] = ["surface:alternate-summary"]
            design["surface_plan"].append({**design["surface_plan"][0], "id": "alternate-summary"})
            selected = "later"
        activity["moments"].append(other)
        activity["observation"] = {"binding_mode": "fixture", "current_ref": "review", "initial_inspected_ref": selected,
            "states": [{"moment_ref": identity, "status": status, "eligible": status != "not_started",
                "status_label": tr("Current", "Текущий") if identity == "review" else tr("Later", "Позже")}
                for identity, status in (("review", "ready"), ("later", "not_started" if location == "disabled" else "ready"))]}
    return intent, task, proposal, literal, clause


@pytest.mark.parametrize("locale", ["en", "ru"])
@pytest.mark.parametrize("requirement_mode", ["explicit", "total"])
def test_source_owned_notice_can_render_as_required_guidance_without_a_view_or_port(locale, requirement_mode):
    intent, task, proposal, literal, clause = activity_notice_source(locale=locale)
    packet = request_packet(task, output_mode=MODE)
    Draft202012Validator(packet["wire_schema"]).validate(wire(proposal))
    _admitted, brief = admit_interpretation(task, proposal, intent)
    [source] = [row for row in inventory(intent["statement"], intent["digest"])["atoms"] if row["kind"] == "visible_text"]
    assert brief["interface_context"]["design_candidate"]["required_guidance"] == [
        {"source_ref": source["source_expectation_ref"], "locale": locale, "moment_ref": "moment:review"}]
    assert not brief["operations"]
    candidate = notice_candidate(brief, clause, requirement_mode=requirement_mode)
    grammar = semantic_prototype_provider_contract(version="v2", brief=brief, requirement_mode=requirement_mode)
    Draft202012Validator(grammar).validate(candidate)
    result = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref=intent["scope"]["project_ref"])
    receipt = result["task_acceptance"]
    assert receipt["static_status"] == "passed" and receipt["status"] == "runtime_acceptance_pending"
    document = result["semantic_document"]
    assert not document["views"] and not document["resources"] and not result["automation_requirements"]
    notice_req = next(row["id"] for row in brief["task_contract"]["requirements"] if row["kind"] == "ui" and literal in row["statement"])
    assert any("activity-readiness-review-heading" in path for path in result["requirement_runtime_map"][notice_req])
    heading = widgets(result)["activity-readiness-review-heading"]
    assert heading["inputs"]["description_i18n"]["translations"] == GUIDANCE
    assert heading["inputs"]["advice_i18n"]["translations"] == HELP
    assert heading["inputs"]["description_i18n"]["dataParams"] == heading["inputs"]["advice_i18n"]["dataParams"]
    assert "{event}" in heading["inputs"]["description_i18n"]["translations"][locale]


@pytest.mark.parametrize("location", ["caption", "advice", "purpose", "wrong_locale", "split_by_parameter", "touch_parameter",
                                     "other", "disabled", "parameter"])
def test_required_notice_cannot_be_displaced_to_an_optional_or_unproved_slot(location):
    intent, task, proposal, _, _ = activity_notice_source(location=location)
    with pytest.raises(TaskInterpretationRejected) as refused:
        admit_interpretation(task, proposal, intent)
    assert refused.value.findings[0]["code"] == "task.activity_design_rejected"
    assert "initial moment's essential guidance" in refused.value.findings[0]["detail"]


@pytest.mark.parametrize("locale,statement", [
    ("en", 'In the release discussion, show a notice "Examples are not live".'),
    ("en", 'Show a notice "Examples are not live" beside the final decision.'),
    ("ru", 'На этапе проверки покажи пояснение «Данные приведены для примера».'),
    ("ru", 'Покажи пояснение «Данные приведены для примера» в истории.'),
])
def test_model_cannot_erase_an_explicit_source_scope_to_claim_initial_guidance(locale, statement):
    intent, task, proposal, _, _ = notice_input("project:seed-exchange", locale=locale, notice_statement=statement)
    with pytest.raises(TaskInterpretationRejected) as refused:
        admit_interpretation(task, proposal, intent)
    assert refused.value.findings[0]["code"] == "task.activity_design_rejected"
    assert "cannot discard the display scope" in refused.value.findings[0]["detail"]


def test_illustrative_source_and_earlier_profile_never_acquire_the_new_proof():
    for settings in ({"optional": True, "location": "advice"}, {"profile": PROFILE_V4, "location": "advice"}):
        intent, task, proposal, _, _ = activity_notice_source(**settings)
        _, brief = admit_interpretation(task, proposal, intent)
        assert "required_guidance" not in brief["interface_context"]["design_candidate"]
        if settings.get("optional"):
            assert not brief["task_contract"]["constraints"]


def test_required_guidance_rechecks_the_frozen_source_and_candidate_not_the_proof_label():
    intent, task, proposal, literal, clause = activity_notice_source()
    _, brief = admit_interpretation(task, proposal, intent)
    candidate = notice_candidate(brief, clause, surface_title=tr(literal, literal))
    result = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref=intent["scope"]["project_ref"])
    corrupted = copy.deepcopy(brief)
    proof = corrupted["interface_context"]["design_candidate"]["required_guidance"][0]
    proof["source_ref"] = "source-obligation:" + "a" * 24
    corrupted = seal(corrupted, id_key="brief_id", prefix="brief:")
    with pytest.raises(SemanticPrototypeValidationError, match="requires its exact admitted source identity"):
        compile_semantic_prototype_candidate(candidate, brief=corrupted)
    drift = copy.deepcopy(result["semantic_document"])
    moment = drift["layout"]["activity"]["moments"][0]
    moment["guidance"], moment["advice"] = moment["advice"], moment["guidance"]
    failure = task_acceptance_receipt(drift, brief)
    assert [row["code"] for row in failure["findings"]] == ["task.disclosure_text_missing"]


def test_required_notice_coverage_cannot_claim_an_unrelated_surface_for_the_exact_clause():
    intent, task, proposal, literal, clause = activity_notice_source()
    _, brief = admit_interpretation(task, proposal, intent)
    candidate = notice_candidate(brief, clause, surface_title=tr(literal, literal))
    [binding] = [row for row in candidate["requirement_bindings"] if row["semantic_refs"] == [{"kind": "moment", "id": "review"}]]
    binding["semantic_refs"] = [{"kind": "surface", "id": "readiness-summary"}]
    with pytest.raises(SemanticPrototypeValidationError) as refused:
        compile_semantic_prototype_candidate(candidate, brief=brief, project_ref=task["scope"]["project_ref"])
    [finding] = refused.value.findings
    assert finding["code"] == "task.required_guidance_binding_mismatch" and finding["source_clause_ids"] == [clause]


def test_closed_authoring_advances_to_the_candidate_only_with_essential_copy(tmp_path, monkeypatch):
    class ClosedProvider(Provider):
        def wait(self, job_id, **_options):
            self.observations.append(job_id)
            settings = self.submissions[-1][1]["text"]["format"]
            payload = wire(self.proposal)
            Draft202012Validator(settings["schema"]).validate(payload)
            return {"job_id": job_id, "status": "succeeded", "output_text": json.dumps(payload)}

    monkeypatch.setenv("ADAOS_BUILDER_INTERPRETATION_OUTPUT_MODE", MODE)
    for location in ("guidance", "advice"):
        intent, task, proposal, _, clause = activity_notice_source(location=location)
        provider = ClosedProvider(proposal)
        request = {"output_mode": "semantic_v2", "prototype_brief": {}, "base_request": {},
                   "dynamic_request": {"instruction": intent["statement"], "scenario_id": "seed-exchange"}}
        metadata = {"builder_task_pipeline": "1", "builder_ai_resource_ref": "ai-resource:personal-chatgpt",
                    "prototype_intent": intent, "builder_activity_design_profile": PROFILE_V5}

        def run():
            return prepare_generation_request(request, metadata=metadata, model="closed-readiness-notice",
                reasoning={"effort": "low"}, provider=provider, journal_dir=tmp_path / location)

        if location == "advice":
            with pytest.raises(TaskInterpretationRejected, match="initial moment's essential guidance"):
                run()
            assert not list((tmp_path / location).glob("generation-plan-*.json"))
        else:
            prepared_request = run()
            assert run() == prepared_request
            brief = prepared_request["prototype_brief"]
            candidate = notice_candidate(brief, clause)
            assert "in the initial activity body's essential guidance" in prepared_request["user_prompt"]
            Draft202012Validator(prepared_request["provider_output_schema"]).validate(candidate)
            result = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref=task["scope"]["project_ref"])
            assert result["task_acceptance"]["static_status"] == "passed"
        assert len(provider.submissions) == 1 and provider.observations == ["same-job"]
