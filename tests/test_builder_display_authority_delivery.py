"""Display copy is freely authored unless the frozen source owns its literal."""
from __future__ import annotations

import copy
import json

import pytest
from jsonschema import Draft202012Validator

from adaos.services.builder.generation_profiles import profile_metadata
from adaos.services.builder.interpretation_delivery import (
    DISPLAY_AUTHORITY_TYPED_NAME, QUOTE_TYPED_NAME, decode_proposal, request_packet,
)
from adaos.services.builder.task_interpretation import TaskInterpretationRejected, admit_interpretation
from test_builder_semantic_ui_constraints import proposal


MODE = "typed_display_authority"
KINDS = {"view_title", "field_label", "field_order"}


def wire(value):
    payload = copy.deepcopy(value)
    for requirement in payload["requirements"]:
        requirement.update(reaffirms=[], source_clause=requirement["clause_ids"][0],
                           statement_text=requirement.pop("statement"))
    return payload


def typed_kinds(packet):
    root = packet["wire_schema"]["$defs"]["constraint"]
    return {kind for branch in root.get("anyOf", [root]) for kind in branch["properties"]["kind"]["enum"]}


def project(text, *, retained=None):
    intent, task, value = proposal(text)
    return intent, task, value, request_packet(task, previous_brief=retained, output_mode=MODE)


@pytest.mark.parametrize(("statement", "binding"), [
    ("Add an instruments directory with fields model and asset_id.", set()),
    ('Покажи раздел для приборов. Запись R1: label "Поверка".', set()),
    ('Add a directory titled "Instruments".', {"view_title"}),
    ('Do not set the title of the existing table to "Instruments".', set()),
    ('Please do not add a directory titled "Instruments".', set()),
    ('Добавь таблицу с названием «Приборы».', {"view_title"}),
    ("Show columns in this order: asset_id, model.", {"field_order"}),
    ("Покажи поля в следующем порядке: asset_id, model.", {"field_order"}),
    ('Rename the field model to "Instrument model".', {"field_label"}),
    ('Set the caption for the model field to "Instrument model".', {"field_label"}),
    ('Do not rename field model to "Instrument model".', set()),
    ('Don’t label field model as "Instrument model".', set()),
    ('We should not rename field model to "Instrument model".', set()),
    ('Пожалуйста, не меняй подпись поля model на «Модель».', set()),
    ('Label field model as "Instrument model" only if confirmed.', set()),
    ('For example, show a directory named Instruments.', set()),
    ('E.g. show a directory named Instruments.', set()),
    ('Use any field order. For example, show columns in this order: asset_id, model.', set()),
    ('If approved, keep the existing table "Instruments".', set()),
    ("Record R1: note 'Show columns in this order: asset_id, model.'", set()),
])
def test_typed_authoring_offers_only_source_proved_categories_not_inferred_copy(statement, binding):
    _intent, task, _value, packet = project(statement)
    before = request_packet(task, output_mode="typed")
    assert before["wire_name"] == QUOTE_TYPED_NAME
    assert packet["wire_name"] == DISPLAY_AUTHORITY_TYPED_NAME
    assert typed_kinds(packet) & KINDS == binding
    assert typed_kinds(packet) - KINDS == typed_kinds(before) - KINDS
    assert typed_kinds(before) & KINDS == KINDS
    evidence = json.loads(packet["messages"][-1]["content"])["interpretation_request"]
    assert evidence["source_owned_display_constraint_kinds"] == sorted(binding)
    Draft202012Validator.check_schema(packet["wire_schema"])


def test_prior_copy_is_not_redeclared_unless_frozen_authority_and_a_matching_request_exist():
    intent, task, prior = proposal('Add a table titled "Queue".')
    row = {"kind": "view_title", "subject": "Queue", "values": ["Queue"], "clause_ids": ["clause:001"]}
    prior["constraints"] = [row]
    _, brief = admit_interpretation(task, prior, intent)
    assert "view_title" in typed_kinds(project('Keep the existing table "Queue".', retained=brief)[3])
    assert "view_title" not in typed_kinds(project('Keep the existing table "Queue".')[3])
    for text in ('Keep the existing table "Other".', 'Add a Queue directory.', 'Do not keep the existing table "Queue".',
                 'Please don’t keep the existing table "Queue".',
                 'If approved, keep the existing table "Queue".'):
        assert "view_title" not in typed_kinds(project(text, retained=brief)[3])


def test_valid_reversible_copy_does_not_change_facts_operations_or_requirements():
    intent, task, value, packet = project("Add a Teams directory.")
    value["design_freedom"] = ["Choose a useful, localized caption for the collection."]
    payload = wire(value)
    Draft202012Validator(packet["wire_schema"]).validate(payload)
    record = {"options": {"text": {"format": {"name": packet["wire_name"]}}}, "task_spec": task,
              "result": {"output_text": json.dumps(payload)}}
    old = copy.deepcopy(record)
    accepted, brief = admit_interpretation(task, decode_proposal(record), intent)
    assert record == old and accepted["interpretation_status"] == "admitted"
    assert brief["operations"] == [] and brief["task_contract"]["facts"] == []
    assert not any(row["kind"] in KINDS for row in brief["task_contract"]["constraints"])

    wrong = copy.deepcopy(payload)
    wrong["constraints"] = [{"kind": "view_title", "subject": "Teams directory",
                             "values": ["Teams directory"], "clause_ids": ["clause:001"]}]
    assert Draft202012Validator(request_packet(task, output_mode="typed")["wire_schema"]).is_valid(wrong)
    assert not Draft202012Validator(packet["wire_schema"]).is_valid(wrong)
    record["result"]["output_text"] = json.dumps(wrong)
    with pytest.raises(TaskInterpretationRejected) as refused:
        admit_interpretation(task, decode_proposal(record), intent)
    assert any(row["code"] == "task.constraint_authority_unproved" for row in refused.value.findings)


def test_wire_category_is_not_authority_to_guess_the_literal_or_an_unrelated_clause():
    intent, task, value, packet = project('Add a table titled "Queue".')
    value["constraints"] = [{"kind": "view_title", "subject": "Queue", "values": ["Different"], "clause_ids": ["clause:001"]}]
    payload = wire(value)
    Draft202012Validator(packet["wire_schema"]).validate(payload)
    with pytest.raises(TaskInterpretationRejected) as refused:
        admit_interpretation(task, value, intent)
    assert any(row["code"] == "task.constraint_authority_unproved" for row in refused.value.findings)


def test_negative_caption_never_materializes_as_an_exact_display_obligation():
    intent, task, value, packet = project('Do not rename field model to "Instrument model".')
    _, brief = admit_interpretation(task, value, intent)
    assert brief["task_contract"]["requirements"]
    assert not any(item["kind"] in KINDS for item in brief["task_contract"]["constraints"])
    assert not brief["task_contract"]["facts"] and not brief["operations"]
    value["constraints"] = [{"kind": "field_label", "subject": "model", "values": ["Instrument model"],
                             "clause_ids": ["clause:001"]}]
    assert not Draft202012Validator(packet["wire_schema"]).is_valid(wire(value))
    with pytest.raises(TaskInterpretationRejected) as refused:
        admit_interpretation(task, value, intent)
    assert any(row["code"] == "task.constraint_authority_unproved" for row in refused.value.findings)


def test_positive_caption_after_negative_sentence_cannot_lend_authority_backwards():
    from adaos.services.builder.semantic_ui_constraints import source_targets
    text = 'Do not rename field model to "Instruments". Label field owner as "Owner. Not model".'
    intent, task, value, packet = project(text)
    [legitimate] = source_targets(text)
    assert legitimate["subject"] == "owner" and legitimate["values"] == ["Owner. Not model"]
    value["constraints"] = [legitimate]
    Draft202012Validator(packet["wire_schema"]).validate(wire(value))
    _, brief = admit_interpretation(task, value, intent)
    assert {tuple(row["values"]) for row in brief["task_contract"]["constraints"] if row["kind"] == "field_label"} == {
        ("Owner. Not model",)
    }
    value["constraints"].append({**legitimate, "subject": "model", "values": ["Instruments"]})
    with pytest.raises(TaskInterpretationRejected) as refused:
        admit_interpretation(task, value, intent)
    assert any(row["code"] == "task.constraint_authority_unproved" for row in refused.value.findings)


@pytest.mark.parametrize(("statement", "title"), (
    ("Add a directory named Instruments.", "Instruments"),
    ("Add a directory named Work.Queue.", "Work.Queue"),
    ('Add a directory named "Work.Queue.".', "Work.Queue."),
))
def test_explicit_title_distinguishes_sentence_punctuation_from_quoted_caption(statement, title):
    from adaos.services.builder.interpretation_boundary import display_directive_evidence
    intent, task, value, packet = project(statement)
    [row] = display_directive_evidence(statement)
    assert row["values"] == [title]
    value["constraints"] = [row]
    Draft202012Validator(packet["wire_schema"]).validate(wire(value))
    _, brief = admit_interpretation(task, value, intent)
    assert any(item["kind"] == "view_title" and item["values"] == [title] for item in brief["task_contract"]["constraints"])


def test_explanatory_copy_and_locale_remain_separate_from_title_authority():
    intent, task, value, packet = project('Show a notice "Sample data only".')
    row = {"kind": "visible_text", "subject": "", "values": ["Sample data only"], "clause_ids": ["clause:001"]}
    value["constraints"] = [row]
    Draft202012Validator(packet["wire_schema"]).validate(wire(value))
    _, brief = admit_interpretation(task, value, intent)
    assert any(item["kind"] == "visible_text" and item["values"] == row["values"]
               for item in brief["task_contract"]["constraints"])
    _, _, _, bilingual = project("Use Russian and English.")
    locale_branch = next(branch for branch in bilingual["wire_schema"]["$defs"]["constraint"]["anyOf"]
                         if branch["properties"]["kind"]["enum"] == ["locale"])
    assert set(locale_branch["properties"]["values"]["items"]["enum"]) == {"Russian", "English"}
    assert typed_kinds(bilingual) & KINDS == set()


def test_normal_two_stage_preparation_retains_the_exact_selected_wire_and_does_not_repeat_the_job(tmp_path, monkeypatch):
    from test_builder_task_interpretation import prepared
    from test_builder_task_pipeline import Provider, invocation

    class ClosedDisplayProvider(Provider):
        def wait(self, job_id, **_options):
            self.observations.append(job_id)
            settings = self.submissions[-1][1]["text"]["format"]
            assert settings["strict"] is True and settings["name"] == DISPLAY_AUTHORITY_TYPED_NAME
            payload = wire(self.proposal)
            Draft202012Validator(settings["schema"]).validate(payload)
            return {"job_id": job_id, "status": "succeeded", "output_text": json.dumps(payload)}

    monkeypatch.setenv("ADAOS_BUILDER_INTERPRETATION_OUTPUT_MODE", MODE)
    provider = ClosedDisplayProvider(prepared()[2])
    accepted = invocation(tmp_path, provider)
    assert accepted["task_spec"]["interpretation_status"] == "admitted"
    assert accepted["generation_plan"]["route"] == "two_stage"
    assert invocation(tmp_path, provider) == accepted
    assert len(provider.submissions) == 1 and provider.observations == ["same-job"]


def test_dev_profile_selects_new_wire_without_changing_other_profiles():
    selected = profile_metadata("s2-inline-activity-observation-v5-display-authority")
    historical = profile_metadata("s2-inline-activity-observation-v5")
    assert selected.pop("builder_interpretation_output_mode") == MODE
    assert historical.pop("builder_interpretation_output_mode") == "typed"
    assert selected.pop("builder_generation_profile") != historical.pop("builder_generation_profile")
    assert selected == historical and profile_metadata(None) == {}
