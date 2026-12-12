from __future__ import annotations

import copy
import json
from contextlib import nullcontext
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.e2e.activity_experience_conformance import advisory_activity_reference
from adaos.services import conversation_store
from adaos.services.builder import attended_semantic_edit as handler
from adaos.services.builder.activity_advice_revision import derive_advice_revision, parse_advice_request, plan_advice_request
from adaos.services.builder.option_review import preserved_advice_placeholders
from adaos.services.builder.semantic_admission import PROPOSAL_SCHEMA, SemanticAdmissionService
from adaos.services.builder.semantic_graph import MOMENT_ADVICE_COPY, SemanticGraphService, _read, reduce_graph
from adaos.services.builder.semantic_proposer import SemanticProposer
from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
from adaos.services.builder.task_spec import seal
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.pending_action_review import validate_review
from adaos.services.resources.prototype import PrototypeResourceService
from test_builder_copy_refinement import choose, ledger_turn, review
from test_builder_immutable_semantic_edits import source_bytes
from test_builder_prototype_publications import prepare_for_workflow, workflow_target  # noqa: F401
from test_semantic_advice import widgets


ROOT = Path(__file__).resolve().parents[1]


def source(name, *, fixed=False):
    candidate, brief, proof = advisory_activity_reference(ROOT, name)
    if fixed:
        moment = next(row for row in candidate["layout"]["activity"]["moments"] if row["id"] == proof["moment"])
        moment["advice"] = {"en": "You can read the original notes.", "ru": "Можно прочитать исходные заметки."}
        brief = seal({**brief, "interface_context": {**brief["interface_context"], "layout": candidate["layout"]}},
                     id_key="brief_id", prefix="brief:")
    compiled = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref="project:advice-edit-" + name)
    return compiled, brief, proof


@pytest.mark.parametrize(("name", "fixed"), [("builder", False), ("pm", False), ("pm", True)])
def test_advice_edit_derives_only_one_locale_and_never_its_required_guidance_or_variables(name, fixed):
    before, brief, proof = source(name, fixed=fixed)
    document = before["semantic_document"]
    moment = next(row for row in document["layout"]["activity"]["moments"] if row["id"] == proof["moment"])
    old = moment["advice"]
    token = "" if fixed else " {" + old["parameters"][0]["name"] + "}"
    message = f"You can compare{token} before deciding."
    parsed = parse_advice_request(f'Set the tip for "{moment["label"]["en"]}" in English to "{message}"')
    planned = plan_advice_request(document, parsed)
    [operation] = planned["ops"]
    assert planned["write_refs"] == ["moment:" + proof["moment"]]
    dry = reduce_graph(document, [operation], write_refs=planned["write_refs"])
    assert dry["write_set"][0]["property"] == "advice.en"
    assert reduce_graph(dry["semantic_document"], dry["inverse_ops"], write_refs=planned["write_refs"])["semantic_document"] == document
    expected = copy.deepcopy(document)
    advice = next(row for row in expected["layout"]["activity"]["moments"] if row["id"] == proof["moment"])["advice"]
    (advice if fixed else advice["translations"])["en"] = message
    derived = derive_advice_revision(document, brief, operation, reduced=dry)
    assert derived.document == {**expected, "brief_ref": derived.brief["brief_id"], "brief_digest": derived.brief["digest"]}
    assert derived.brief == {**brief, "brief_id": derived.brief["brief_id"], "digest": derived.brief["digest"],
                            "interface_context": {**brief["interface_context"], "layout": expected["layout"]}}
    if token:
        assert plan_advice_request(document, {**parsed, "text": "No context."})["reason"] == "activity_advice_parameters"
    assert plan_advice_request(document, {**parsed, "text": "Invent an owner {new_port}."})["reason"] == "activity_advice_parameters"
    with pytest.raises(BuilderWorkflowError, match="precondition"):
        reduce_graph(document, [{**operation, "expected": "wrong source"}], write_refs=planned["write_refs"])
    without_slot = copy.deepcopy(document)
    next(row for row in without_slot["layout"]["activity"]["moments"] if row["id"] == proof["moment"])["advice"] = None
    assert plan_advice_request(without_slot, parsed)["reason"] == "activity_advice_unavailable"


def test_ordinary_signed_human_tip_edit_keeps_the_context_and_supports_exact_reviewed_undo(workflow_target, monkeypatch):
    from adaos.sdk import access

    before, brief, proof = source("pm")
    workflow, root, planned = workflow_target
    store, original = prepare_for_workflow(workflow, before["semantic_document"], brief=brief)
    assert workflow.commit_prepared_prototype("scenario", root.name, original["publication_ref"],
                                              expected_generation=planned["generation"])["committed"]
    actual = original["compiled"]["semantic_document"]
    moment = next(row for row in actual["layout"]["activity"]["moments"] if row["id"] == proof["moment"])
    parameter = moment["advice"]["parameters"][0]["name"]
    russian = f"Можно сверить {{{parameter}}}, прежде чем решить."
    instruction = f'Измени подсказку этапа «{moment["label"]["ru"]}» на русском: «{russian}».'
    project = "scenario:" + root.name
    focus = {"project_ref": project, "prototype_revision": original["seed"]["revision"]}
    turn = {"scope": "application", "status": "ready", "actor_ref": "user:author", "user_ref": "user:author",
            "project_ref": project, "thread_id": "prompt-project:" + project, "webspace_id": "desktop",
            "conversation_id": "native.advice.review", "ingress_route_id": "voice_chat", "locale": "ru"}
    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    monkeypatch.setattr(SemanticAdmissionService, "from_context", lambda: service)
    monkeypatch.setattr(access, "require", lambda permission: permission == "workspace.write")
    monkeypatch.setattr(handler, "router_topic_context", lambda **_: nullcontext())
    monkeypatch.setattr(SemanticProposer, "propose", lambda *_a, **_kw: pytest.fail("The author gave exact tip text"))
    files = source_bytes(root)
    process = workflow.lifecycle_state("scenario", root.name)
    resources = PrototypeResourceService(state_dir=workflow.state_dir)

    def records(publication):
        return {row["resource_ref"]: resources.snapshot(row["resource_type"])["records"]
                for row in publication["compiled"]["prototype_resources"]}

    original_records = records(original)
    bad = ledger_turn(turn, "m.advice.no.context", instruction.replace("{" + parameter + "}", "записи"))
    assert handler.maybe_review_native_edit(bad, focus)["reason"] == "activity_advice_parameters"
    assert workflow._committed_prototype_publication("scenario", root.name) == original
    author = ledger_turn(turn, "m.advice.exact", instruction)
    pending = review(handler.maybe_review_native_edit(author, focus))
    assert "Изменится только необязательная подсказка." in pending["prompt"]
    assert f"Если уточните текст, сохраните {{{parameter}}}." in pending["prompt"]
    assert "Наблюдение за операцией" not in pending["prompt"]  # no values read into the review
    address = {key: pending["metadata"][key] for key in ("project_ref", "admission_id", "option_set_id")}
    projected = service.read_option_review(**address)
    validate_review(projected)
    [choice] = projected["alternatives"]
    ref = "moment:" + proof["moment"]
    assert choice["facts"] == [{"kind": "localized_text", "subject_ref": ref, "property": "advice.ru", "language": "ru",
                                "before": moment["advice"]["translations"]["ru"], "after": russian}]
    _, path = service._location(project, address["admission_id"])
    frozen = _read(path)
    assert frozen["write_masks"] == [{"ref": ref, "properties": ["advice.ru"]}]
    request = frozen["option_set"]["requests"][choice["choice_id"]]
    assert request["ops"][0]["kind"] == MOMENT_ADVICE_COPY
    with pytest.raises(BuilderWorkflowError, match="does not match its Core-issued admission"):
        graph.apply(request)
    with pytest.raises(BuilderWorkflowError, match="exact trusted human decision"):
        service.apply_option_selection(**address, option_id=choice["choice_id"], response_id="untrusted",
                                       operation_digest=choice["effect_digest"])
    with pytest.raises(BuilderWorkflowError, match="human-reviewed supplemental locale"):
        service.begin(project_ref=project, instruction=instruction, source_message_id="m.forbidden",
                      write_refs=[ref], write_properties={ref: ["advice.ru"]}, operation_kinds=[MOMENT_ADVICE_COPY])
    assert workflow._committed_prototype_publication("scenario", root.name) == original

    confirmed = choose(service, pending, choice["choice_id"])
    assert confirmed["status"] == "succeeded"
    result = store.load(confirmed["outcome"]["publication_ref"])
    expected = derive_advice_revision(actual, original["brief"], request["ops"][0])
    assert result["document"] == expected.document and result["brief"] == expected.brief
    assert result["seed"]["previous_publication_ref"] == original["publication_ref"]
    assert int(result["seed"]["revision"]) == int(original["seed"]["revision"]) + 1
    old_inputs = widgets(original["compiled"])[proof["heading"]]["inputs"]
    inputs = widgets(result["compiled"])[proof["heading"]]["inputs"]
    assert inputs["description_i18n"] == old_inputs["description_i18n"]
    template = inputs["advice_i18n"]
    assert template["key"] == old_inputs["advice_i18n"]["key"]
    assert template["translations"] == {**old_inputs["advice_i18n"]["translations"], "ru": russian}
    assert template["dataParams"] == old_inputs["advice_i18n"]["dataParams"]
    assert result["compiled"]["locale_dictionaries"]["en"] == original["compiled"]["locale_dictionaries"]["en"]
    assert records(result) == original_records and source_bytes(root) == files
    inspected = graph.inspect(project_ref=project)
    assert inspected["status"] == "verified" and inspected["write_count"] == 1
    contract = json.loads((ROOT / "src/adaos/abi/builder.semantic_inspector.v1.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(contract).validate(inspected)
    assert inspected["transaction"]["design_revision"]["decision"]["response_id"] == confirmed["response_id"]
    assert inspected["write_set"][0]["property"] == "advice.ru"

    next_focus = {**focus, "prototype_revision": confirmed["outcome"]["revision"]}
    inverse = ledger_turn(turn, "m.advice.undo", "Undo the last semantic change")
    inverse_review = review(handler.maybe_review_native_edit(inverse, next_focus))
    inverse_action = next(action for action in inverse_review["actions"] if action["action_id"] != "refine")
    reversed_ = choose(service, inverse_review, inverse_action["action_id"])
    latest = store.load(reversed_["outcome"]["publication_ref"])
    assert int(latest["seed"]["revision"]) == int(result["seed"]["revision"]) + 1
    assert latest["seed"]["previous_publication_ref"] == result["publication_ref"]
    assert latest["document"] == actual and latest["brief"] == original["brief"]
    assert store.load(original["publication_ref"]) == original and records(latest) == original_records
    assert all(workflow.lifecycle_state("scenario", root.name)[key] == process[key] for key in ("delivery", "automation"))


@pytest.mark.parametrize("reply_kind", ["proposed", "missing_variable", "no_change"])
def test_closed_model_suggests_only_scoped_tip_text_and_cannot_approve_it(workflow_target, monkeypatch, reply_kind):
    from adaos.sdk import access
    from adaos.sdk.builder import conversation
    from adaos.services.builder.personal_prototype import PersonalPrototypeJobs

    before, brief, proof = source("pm")
    workflow, root, planned = workflow_target
    store, original = prepare_for_workflow(workflow, before["semantic_document"], brief=brief)
    workflow.commit_prepared_prototype("scenario", root.name, original["publication_ref"], expected_generation=planned["generation"])
    document = original["compiled"]["semantic_document"]
    moment = next(row for row in document["layout"]["activity"]["moments"] if row["id"] == proof["moment"])
    project = "scenario:" + root.name
    ref = "moment:" + proof["moment"]
    prior = moment["advice"]["translations"]["ru"]
    parameter = moment["advice"]["parameters"][0]["name"]
    request = f'Предложи короткую подсказку для этапа «{moment["label"]["ru"]}» на русском: проще и короче.'
    proposal = (f"Сверьте {{{parameter}}} перед выбором." if reply_kind == "proposed" else
                "Сверьте новый источник." if reply_kind == "missing_variable" else prior)
    answer = {"schema": PROPOSAL_SCHEMA, "status": "proposed", "message": "",
              "ops": [{"kind": MOMENT_ADVICE_COPY, "ref": ref, "locale": "ru", "text": proposal}]}
    calls = []

    def submit(self, **job):
        assert job["tools"] == [] and job["provider_max_attempts"] == 1
        assert job["ai_expected_binding"] == "closed-advice-model"
        assert "Never fill them in" in job["messages"][0]["content"]
        [contents] = [json.loads(row["content"]) for row in job["messages"] if row["role"] == "user"]
        limits = {"write_masks": [{"ref": ref, "properties": ["advice.ru"]}],
                  "max_ops": 1, "operation_kinds": [MOMENT_ADVICE_COPY]}
        assert contents == {"request": request, "context": {"ref": ref, "values": {"advice.ru": prior},
                                                             "template_parameters": [parameter]},
                            "admitted_scope": limits}
        grammar = Draft202012Validator(job["text"]["format"]["schema"])
        grammar.validate(answer)
        assert not grammar.is_valid({**answer, "ops": [{**answer["ops"][0], "locale": "en"}]})
        calls.append(job["request_id"])
        return {"job_id": "job.closed-tip-suggestion"}

    graph = SemanticGraphService(workflow)
    service = SemanticAdmissionService(graph)
    monkeypatch.setattr(SemanticAdmissionService, "from_context", lambda: service)
    monkeypatch.setattr(access, "require", lambda permission: permission == "workspace.write")
    monkeypatch.setattr(handler, "router_topic_context", lambda **_: nullcontext())
    monkeypatch.setattr(conversation, "_dialog_model", lambda *_: ("gpt-5", {
        "resource_ref": "ai-resource:personal-chatgpt", "binding_ref": "closed-advice-model",
        "subscription_output_policy": "provider_default",
    }, "user"))
    monkeypatch.setattr(PersonalPrototypeJobs, "submit", submit)
    monkeypatch.setattr(PersonalPrototypeJobs, "wait", lambda self, job_id, **_kw: {
        "job_id": job_id, "status": "completed", "output_text": json.dumps(answer, ensure_ascii=False)})

    focus = {"project_ref": project, "prototype_revision": original["seed"]["revision"]}
    turn = {"scope": "application", "status": "ready", "actor_ref": "user:author", "user_ref": "user:author",
            "project_ref": project, "thread_id": "prompt-project:" + project, "webspace_id": "desktop",
            "conversation_id": "native.advice.suggestion", "ingress_route_id": "voice_chat", "locale": "ru"}
    unknown = ledger_turn(turn, "m.tip.unknown", request.replace(moment["label"]["ru"], "Несуществующий этап"))
    assert handler.maybe_review_native_edit(unknown, focus)["reason"] == "activity_advice_exact_moment"
    assert not calls
    initial = ledger_turn(turn, "m.tip.model", request)
    outcome = handler.maybe_review_native_edit(initial, focus)
    assert len(calls) == 1 and outcome["model_calls"] == 1
    assert workflow._committed_prototype_publication("scenario", root.name) == original
    if reply_kind != "proposed":
        assert outcome["disposition"] == "input_required" and not outcome["effects"]
        assert not conversation_store.list_interactions(conversation_id=turn["conversation_id"])
        assert handler.maybe_review_native_edit(initial, focus)["disposition"] == "input_required"
        assert len(calls) == 1
        return
    assert outcome["disposition"] == "semantic_review_ready" and not outcome["response_envelope"]["actions"]
    pending = conversation_store.get_interaction(outcome["response_envelope"]["interaction"]["interaction_id"])
    review_keys = ("project_ref", "admission_id", "option_set_id")
    [original_choice] = service.read_option_review(**{key: pending["metadata"][key] for key in review_keys})["alternatives"]
    assert original_choice["facts"][0]["after"] == proposal and original_choice["facts"][0]["property"] == "advice.ru"
    assert choose(service, pending, "refine")["status"] == "cancelled"
    invalid = ledger_turn(turn, "m.tip.refinement.bad", "Уточнение: Посторонняя надпись")
    assert handler.maybe_review_native_edit(invalid, focus)["reason"] == "copy_refinement_parameters"
    better = f"Можно проверить {{{parameter}}} без приёмки."
    human = ledger_turn(turn, "m.tip.refinement.good", "Уточнение: " + better)
    next_review = review(handler.maybe_review_native_edit(human, focus))
    [choice] = service.read_option_review(**{key: next_review["metadata"][key] for key in review_keys})["alternatives"]
    assert choice["facts"] == [{**original_choice["facts"][0], "after": better}]
    assert workflow._committed_prototype_publication("scenario", root.name) == original and len(calls) == 1
    accepted = choose(service, next_review, choice["choice_id"])
    assert accepted["status"] == "succeeded"
    latest = store.load(accepted["outcome"]["publication_ref"])
    edited = next(row for row in latest["document"]["layout"]["activity"]["moments"] if row["id"] == moment["id"])
    assert edited["advice"] == {**moment["advice"], "translations": {**moment["advice"]["translations"], "ru": better}}
    assert {key: value for key, value in edited.items() if key != "advice"} == {
        key: value for key, value in moment.items() if key != "advice"}


def test_contextual_review_discloses_only_existing_placeholder_names_of_a_valid_tip_pair():
    fact = {"kind": "localized_text", "subject_ref": "moment:review", "property": "advice.ru", "language": "ru",
            "before": "Сверьте {work} и {ready_at}.", "after": "До {ready_at} проверьте {work} (ещё раз {work})."}
    assert preserved_advice_placeholders(fact) == ("{work}", "{ready_at}")
    for wrong in ({**fact, "property": "title.ru"}, {**fact, "property": "advice.en"},
                  {**fact, "subject_ref": "view:review"}, {**fact, "after": "Только {work}"},
                  {**fact, "after": "{work}, {ready_at}, {unknown}"},
                  {**fact, "after": "{work}, {ready_at}, {текст}"},
                  {**fact, "before": "Обычная подсказка", "after": "Другая подсказка"}):
        assert preserved_advice_placeholders(wrong) == ()
