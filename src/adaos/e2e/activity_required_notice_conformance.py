"""Independent seed-exchange workbench for essential/optional copy qualification.

No provider, install, acceptance or platform publication is performed here.
"""
from __future__ import annotations

import copy

from adaos.e2e.activity_experience_conformance import summary, tr
from adaos.services.builder.activity_design_proposal import PROFILE_V5, PROPOSAL_SCHEMA
from adaos.services.builder.prototype_context import prototype_model_requirement_inventory
from adaos.services.builder.semantic_prototype import semantic_prototype_provider_contract
from adaos.services.builder.task_interpretation import admit_interpretation
from adaos.services.builder.task_pipeline import admit_task_source
from adaos.services.builder_intent import capture_intent, compile_prototype_brief


OBLIGATIONS = tr("Examples are not live", "Данные приведены для примера")
HELP = tr("You can return to {event} later.", "Можно вернуться к {event} позже.")
GUIDANCE = tr(OBLIGATIONS["en"] + ". Compare {event}.", OBLIGATIONS["ru"] + ". Сверьте {event}.")


def activity_message(words):
    return {"kind": "message", "translations": copy.deepcopy(words), "parameters": [
        {"name": "event", "surface_ref": "surface:readiness-summary", "field": "title"}]}


def notice_input(project_ref, *, locale="en", optional=False, profile=PROFILE_V5, notice_statement=None, source_ref=None):
    literal = OBLIGATIONS[locale]
    phrase = notice_statement or (f'Покажи пояснение «{literal}».' if locale == "ru" else f'Show a notice "{literal}".')
    if optional:
        phrase = ("Например, " if locale == "ru" else "For example, ") + phrase[0].lower() + phrase[1:]
    statement = ("A readiness overview helps seed exchange volunteers.\n"
                 "An illustrative conversation and a sample readiness summary.\n"
                 "No external effects.\n" + phrase)
    intent = capture_intent(statement, locale=locale, project_ref=project_ref,
                            authority={"external_effects": "denied", "destructive_effects": "denied"},
                            **({"source": {"kind": "chat", "ref": source_ref}} if source_ref else {}))
    task = admit_task_source(statement, metadata={"prototype_intent": intent,
        "prototype_brief": compile_prototype_brief(intent), "builder_activity_design_profile": profile})["task_spec"]
    rules = [("information", "runtime", "product"), ("ui", "layout", "product"), ("policy", "policy", "policy"),
             ("ui", "layout", "design" if optional else "product")]
    roles, requirements = [], []
    for (kind, family, role), row in zip(rules, task["clauses"], strict=True):
        roles.append({"clause_id": row["id"], "roles": [role]})
        if role != "design":
            requirements.append({"id": "r" + row["id"].split(":")[-1], "clause_ids": [row["id"]],
                "statement": row["text"].strip(), "kind": kind, "operation": None,
                "verification_family": family, "supersedes": []})
    clause = task["clauses"][-1]["id"]
    proposal = {"schema": "adaos.builder.task_interpretation.v1", "source_digest": intent["digest"],
        "clause_roles": roles, "requirements": requirements, "facts": [], "transitions": [], "questions": [],
        "design_freedom": [phrase] if optional else [], "constraints": [] if optional else [
            {"kind": "visible_text", "subject": "", "values": [literal], "clause_ids": [clause]}]}
    design = {"schema": PROPOSAL_SCHEMA,
        "activity": {"id": "readiness", "kind": "focus", "goal": activity_message(tr("Review {event}", "Проверьте {event}")),
            "header_region_ref": "toolbar", "focus_region_ref": "result", "companion_ref": "surface:discussion",
            "moments": [{"id": "review", "label": tr("Readiness", "Готовность"), "caption": None,
                "purpose": tr("Check the result", "Проверьте результат"), "guidance": activity_message(GUIDANCE),
                "advice": activity_message(HELP), "focal_refs": ["surface:readiness-summary"], "supporting_refs": [], "decision": None}],
            "observation": None},
        "surface_plan": [{"id": "readiness-summary", "capability_ref": "static.markdown", "region_role": "result",
                          "source_clause_refs": ["clause:001", "clause:002"], "purpose": "Show observed readiness"},
                         {"id": "discussion", "capability_ref": "ui.chat", "region_role": "dialogue",
                          "source_clause_refs": ["clause:002"], "purpose": "Retain illustrative discussion"}],
        "groups": [], "audience": {"clause_id": "clause:001", "quote": "seed exchange volunteers"},
        "outcome": {"clause_id": "clause:001", "quote": "A readiness overview"}}
    return intent, task, {**proposal, "activity_design": design}, literal, clause


def notice_candidate(brief, clause, *, requirement_mode="explicit", surface_title=None):
    chat = {"id": "discussion", "capability_ref": "ui.chat", "region_role": "dialogue", "title": tr("Discussion", "Диалог"),
        "binding_mode": "fixture", "binding_contract": "adaos.ui.workspace_conversation_fixture.v1",
        "fixture": {"conversation_id": "sample-discussion", "agent_label": tr("Companion", "Помощник"), "messages": []},
        "proof": {"kind": "conversation_history", "message_count": 0}, "fulfills": []}
    main = summary("readiness-summary", surface_title or tr("Readiness register", "Список готовности"),
                   tr("Illustrative readiness", "Пример готовности"))
    main["fulfills"] = []
    candidate = {"schema": "adaos.builder.semantic_prototype_candidate.v2", "document_id": "readiness",
        "title": tr("Seed exchange", "Обмен семенами"), "resources": [], "views": [], "relationships": [],
        "capability_surfaces": [main, chat], "commands": [], "representative_states": [], "requirement_bindings": [],
        "capability_gaps": [], "automation_requirements": []}
    notice_requirements = {row["id"] for row in brief["task_contract"]["requirements"] if clause in row["clause_ids"]}
    targets = {row["id"]: ({"kind": "moment", "id": "review"} if row["id"] in notice_requirements
        else {"kind": "surface", "id": "readiness-summary"}) for row in prototype_model_requirement_inventory(brief)}
    if requirement_mode == "total":
        candidate["coverage_map"] = {key: {"status": "bound", "first_target": value, "additional_targets": []}
                                     for key, value in targets.items()}
    else:
        candidate["requirement_bindings"] = [{"requirement_ref": key, "semantic_refs": [value]}
                                              for key, value in targets.items()]
    return candidate


def required_notice_reference(project_ref):
    from jsonschema import Draft202012Validator
    from adaos.services.builder.interpretation_delivery import request_packet

    intent, task, proposal, _, clause = notice_input(project_ref)
    wire = copy.deepcopy(proposal)
    for row in wire["requirements"]:
        row.update(reaffirms=[], source_clause=row["clause_ids"][0], statement_text=row.pop("statement"))
    Draft202012Validator(request_packet(task, output_mode="typed_display_authority")["wire_schema"]).validate(wire)
    _, brief = admit_interpretation(task, proposal, intent)
    candidate = notice_candidate(brief, clause, requirement_mode="total")
    Draft202012Validator(semantic_prototype_provider_contract(version="v2", brief=brief, requirement_mode="total")).validate(candidate)
    moment = proposal["activity_design"]["activity"]["moments"][0]
    literal_values = candidate["capability_surfaces"][0]["title"]
    [binding] = brief["interface_context"]["design_candidate"]["required_guidance"]
    proof = {"case": "required_notice", "activity_id": "readiness", "moment": "review", "heading": "activity-readiness-review-heading",
        "companion_region": "dialogue", "companion": "discussion", "expected": {locale: {
            "purpose": moment["purpose"][locale], "guidance": GUIDANCE[locale].replace("{event}", literal_values[locale]),
            "advice": HELP[locale].replace("{event}", literal_values[locale])} for locale in ("en", "ru")},
        "required_notice": {"source_to_moment": binding, "fixture_data": literal_values, "expected_literal": OBLIGATIONS},
        "synthetic_reviewed_reference": True, "native_model_called": False, "human_acceptance": False, "external_effects": False}
    return candidate, brief, proof
