"""Purpose-first placement is independent of the ordinary record/effect owner."""
import copy

import pytest
from jsonschema import Draft202012Validator

from adaos.services.builder.activity_design_proposal import (
    PROFILE_RESOURCE, PROFILE_RESOURCE_V2, PROFILE_V3, PROFILE_AUTO, PROPOSAL_SCHEMA, compile_design,
    planned_view_findings, proposal_contract,
)
from adaos.services.builder.task_interpretation import (
    TaskInterpretationRejected, admit_interpretation, interpretation_contract,
)
from adaos.services.builder.task_pipeline import admit_task_source
from adaos.services.builder.task_spec import compile_task_spec, seal
from adaos.services.builder.semantic_prototype import (
    SemanticPrototypeValidationError, compile_semantic_prototype_candidate,
    semantic_prototype_provider_contract,
)
from adaos.services.builder_intent import capture_intent, compile_prototype_brief
from adaos.services.ui_widget_inputs import flatten_widgets


RECORDS = [("L1", "Tripod", "Maya", "out"), ("L2", "Projector", "Leo", "out"),
           ("L3", "Microphone", "Alex", "returned")]


def tr(en, ru):
    return {"en": en, "ru": ru}


def prepared(*, chat=False, modal=False, record_copy=False):
    lines = ["Show a collection of loans with title, borrower and status.",
             "Selecting a loan shows its details.",
             *[f"Loan {identity}: title {title}, borrower {borrower}, status {status}."
               for identity, title, borrower, status in RECORDS],
             'Provide a "Mark returned" command that changes status from out to returned for the selected loan only; preserve every other field.',
             "No external calls."]
    if chat:
        lines.append("Show an illustrative companion discussion.")
    source = "\n".join(lines)
    intent = capture_intent(source, locale="en", project_ref="project:equipment-return",
                            authority={"external_effects": "denied", "destructive_effects": "denied"})
    seed = compile_prototype_brief(intent)
    task = admit_task_source(source, metadata={"prototype_intent": intent, "prototype_brief": seed,
                 "builder_activity_design_profile": PROFILE_RESOURCE_V2 if record_copy else PROFILE_RESOURCE})["task_spec"]
    def clause(index):
        return f"clause:{index:03d}"
    def requirement(identity, index, kind, operation, family):
        return {"id": identity, "clause_ids": [clause(index)], "statement": lines[index-1],
                "kind": kind, "operation": operation, "verification_family": family, "supersedes": []}
    roles = [["product"], ["product"], ["fact"], ["fact"], ["fact"], ["product"], ["policy"]]
    requirements = [requirement("list", 1, "behavior", "list", "runtime"),
                    requirement("inspect", 2, "behavior", "inspect", "runtime"),
                    requirement("return", 6, "behavior", "transition", "transition"),
                    requirement("local", 7, "policy", None, "policy")]
    if chat:
        roles.append(["product"])
        requirements.append(requirement("discussion", 8, "ui", None, "layout"))
    base = {"schema": "adaos.builder.task_interpretation.v1", "source_digest": intent["digest"],
            "clause_roles": [{"clause_id": clause(i), "roles": row} for i, row in enumerate(roles, 1)],
            "requirements": requirements,
            "facts": [{"clause_ids": [clause(index)], "subject": identity, "field": field, "source_field": field,
                       "value": value, "record_evidence": lines[index-1], "field_evidence": f"{field} {value}"}
                      for index, (identity, *values) in enumerate(RECORDS, 3)
                      for field, value in zip(("title", "borrower", "status"), values)],
            "transitions": [{"clause_ids": [clause(6)], "requirement_id": "return", "command_label": "Mark returned",
                             "field": "status", "from_value": "out", "to_value": "returned", "preserve_other_fields": True}],
            "constraints": [{"kind": "forbid_external", "clause_ids": [clause(7)], "subject": "", "values": []}],
            "questions": [], "design_freedom": []}
    plan = [{"id": owner, "role": role, "surface": surface, "source_clause_refs": [clause(index)], "purpose": purpose}
            for owner, role, surface, index, purpose in (
                ("loans", "collection", "inline", 1, "Find the loan"),
                ("loan-details", "details", "inline", 2, "Review the selected loan"),
                ("return-editor", "editor", "modal" if modal else "inline", 6, "Record only the requested transition"))]
    design = {"schema": PROPOSAL_SCHEMA, "activity": {"id": "returns", "kind": "focus",
        "goal": tr("Equipment returns", "Возврат оборудования"), "header_region_ref": "toolbar", "focus_region_ref": "result",
        "companion_ref": "surface:discussion" if chat else None, "observation": None,
        "moments": [{"id": "work", "label": tr("Return", "Возврат"), "caption": None,
                     "purpose": tr("Review a loan", "Проверьте выдачу"), "guidance": None,
                     "focal_refs": ["view:loans", "group:review"], "supporting_refs": [] if modal else ["view:return-editor"],
                     "decision": None}]},
        "surface_plan": ([{"id": "discussion", "capability_ref": "ui.chat", "region_role": "dialogue",
                           "source_clause_refs": [clause(8)], "purpose": "Discuss the result"}] if chat else []),
        "view_plan": plan, "groups": [{"id": "review", "title": tr("Selected loan", "Выбранная выдача"),
            "layout": "stack", "columns": None, "expanded": None, "member_refs": ["view:loan-details"]}],
        "audience": None, "outcome": None}
    return intent, seed, task, base, design


def admitted(*, chat=False, modal=False, record_copy=False):
    intent, _, task, base, design = prepared(chat=chat, modal=modal, record_copy=record_copy)
    return admit_interpretation(task, {**base, "activity_design": design}, intent)[1]


def candidate_for(brief):
    ctx = brief["interface_context"]["design_candidate"]
    def field(identity, en, ru, *, options=()):
        return {"id": identity, "label": tr(en, ru), "value_type": "choice" if options else "short_text",
                "required": True, "editable": bool(options), "visible_when": None, "help_text": None, "placeholder": None,
                "fulfills": [], "options": [{"value": value, "label": tr(value, label)} for value, label in options]}
    def view(plan):
        collection = plan["role"] == "collection"
        result = {"id": plan["id"], "resource_ref": "loan-records", "role": plan["role"], "surface": plan["surface"],
                "region_role": "result", "title": tr(plan["id"], plan["id"]), "fulfills": [], "section": None,
                "presentation": "table" if collection else None, "compact_presentation": "cards" if collection else None,
                "field_refs": ["title", "borrower", "status"], "filter": None, "query_controls": [], "empty_state": None,
                "media": None, "presentation_options": None, "field_display": [], "preview_actions": [],
                "scope_filters": [], "selection_filter": None, "initial_selection_id": "L1" if collection else None,
                "selection": {"mode": "single", "indicator": "row_accent", "row_activation": "select"} if collection else None,
                "activation_source_view_ref": None}
        if ctx.get("record_copy_mode") and plan["role"] == "details":
            result["record_title"] = {"translations":tr("Review: {equipment}","Проверьте: {equipment}"),
                                      "parameters":[{"name":"equipment","field_ref":"title"}]}
        return result
    task = brief["task_contract"]
    transition = task["transitions"][0]
    modal = ctx["view_plan"][-1]["surface"] == "modal"
    chat = ctx["surface_plan"]
    bindings = []
    for requirement in task["requirements"]:
        if requirement.get("operation") == "list":
            refs = [{"kind": "view", "id": "loans"}]
        elif requirement.get("operation") == "inspect":
            refs = [{"kind": "view", "id": "loans"}, {"kind": "view", "id": "loan-details"}]
        elif requirement.get("kind") == "ui":
            refs = [{"kind": "surface", "id": "discussion"}]
        else:
            continue
        bindings.append({"requirement_ref": requirement["id"], "semantic_refs": refs})
    return {"schema": "adaos.builder.semantic_prototype_candidate.v2", "document_id": "return-desk",
            "title": tr("Equipment returns", "Возврат оборудования"), "resources": [{"id": "loan-records",
                "item_semantics": "One row is one loan", "item_label": tr("Loan", "Выдача"), "fulfills": [],
                "read_only_when": None, "fields": [field("title", "Title", "Название"), field("borrower", "Borrower", "Получатель"),
                    field("status", "Status", "Статус", options=[("out", "Выдано"), ("returned", "Возвращено")])],
                "records": [{"id": identity, "values": values} for identity, *values in RECORDS]}],
            "relationships": [], "views": [view(row) for row in ctx["view_plan"]],
            "commands": [{"id": "mark-returned", "kind": "source_transition_context", "view_ref": "return-editor",
                "field_ref": "status", "transition_ref": transition["requirement_id"], "fulfills": [],
                **({"presentation_label":tr("Mark returned","Отметить возврат")} if ctx.get("record_copy_mode") else {}),
                "exposure": {"placement": "row_action" if modal else "editor_primary", "presentation": "button",
                             "collection_view_ref": "loans" if modal else None}}],
            "representative_states": [], "capability_surfaces": ([{"id": "discussion", "capability_ref": "ui.chat",
                "region_role": "dialogue", "title": tr("Discussion", "Диалог"), "binding_mode": "fixture",
                "binding_contract": "adaos.ui.workspace_conversation_fixture.v1", "fulfills": [],
                "fixture": {"conversation_id": "return-discussion", "agent_label": tr("Companion", "Помощник"), "messages": []},
                "proof": {"kind": "conversation_history", "message_count": 0}}] if chat else []),
            "requirement_bindings": bindings, "capability_gaps": [], "automation_requirements": []}


@pytest.mark.parametrize("chat,modal", [(False, False), (True, False), (True, True)])
def test_resource_focus_preserves_ordinary_task_facts_and_effects(chat, modal):
    intent, seed, task, base, design = prepared(chat=chat, modal=modal)
    _, plain = admit_interpretation(compile_task_spec(intent, seed), base, intent)
    _, brief = admit_interpretation(task, {**base,"activity_design":design}, intent)
    for key in ("requirements", "facts", "transitions", "constraints"):
        assert brief["task_contract"][key] == plain["task_contract"][key]
    ctx = brief["interface_context"]
    assert "functional_only" not in ctx and ctx["design_candidate"]["view_plan"] == design["view_plan"]
    assert ctx["layout"]["activity"]["kind"] == "focus"
    assert ctx["layout"]["workspace"]["groups"][0]["members"] == [{"ref":"view:loan-details","slot":"body"}]
    assert ctx.get("functional_surface_refs", []) == (["ui.chat"] if chat else [])
    candidate = candidate_for(brief)
    wire = semantic_prototype_provider_contract(version="v2", brief=brief)
    Draft202012Validator.check_schema(wire)
    Draft202012Validator(wire).validate(candidate)
    original = copy.deepcopy((brief, candidate))
    compiled = compile_semantic_prototype_candidate(candidate, brief=brief)
    assert (brief, candidate) == original
    doc = compiled["semantic_document"]
    assert doc["layout"] == ctx["layout"] and not planned_view_findings(doc, ctx)
    assert doc["commands"][0]["fixed_values"] == {"status": "returned"}
    assert doc["resources"][0]["read_only_when"] == {"field_ref": "status", "operator": "not_equals", "value": "out"}
    assert not doc["automation_requirements"] and not doc["capability_gaps"]
    assert compiled["task_acceptance"]["static_status"] == "passed"
    assert len(compiled["prototype_resources"]) == 1
    widgets = list(flatten_widgets(compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]["widgets"]))
    assert {"loans", "loan-details"} <= {row["id"] for row in widgets}
    assert ("return-editor" in {row["id"] for row in widgets}) != modal


def test_strict_resource_proposal_preserves_business_ports_and_only_one_focus():
    intent, seed, task, base, design = prepared()
    schema = interpretation_contract(task=task, provider=True)
    Draft202012Validator.check_schema(schema)
    assert schema["properties"]["facts"].get("maxItems") != 0
    assert schema["properties"]["transitions"].get("maxItems") != 0
    proposal={**base,"activity_design":design}
    for row in proposal["requirements"]:
        row["reaffirms"] = []
    Draft202012Validator(schema).validate(proposal)
    wrong = copy.deepcopy(design)
    wrong["activity"]["kind"] = "journey"
    assert not Draft202012Validator(proposal_contract(task)).is_valid(wrong)
    wrong = copy.deepcopy(design)
    wrong["view_plan"][0]["surface"] = "modal"
    assert not Draft202012Validator(proposal_contract(task)).is_valid(wrong)
    old = seal({**task,"activity_design_profile":PROFILE_V3})
    old_schema = interpretation_contract(task=old)
    assert old_schema["properties"]["facts"]["maxItems"] == 0
    assert "view_plan" not in proposal_contract(old)["properties"]


def test_automatic_resource_branch_preserves_exact_grounded_resource_contract_and_candidate():
    from adaos.services.builder_context import digest
    from adaos.services.builder.activity_design_proposal import validate_selection_receipt
    intent,seed,task,base,design=prepared(chat=True,record_copy=True)
    auto=seal({**task,"activity_design_profile":PROFILE_AUTO})
    _, explicit=admit_interpretation(task,{**base,"activity_design":design},intent)
    payload={"kind":"resource","proposal":design}
    admitted, brief=admit_interpretation(auto,{**base,"activity_design":payload},intent)
    assert brief["interface_context"]==explicit["interface_context"]
    receipt=validate_selection_receipt(brief)
    assert receipt == admitted["activity_design_selection"] == {"profile":PROFILE_AUTO,"kind":"resource",
        "selected_profile":PROFILE_RESOURCE_V2,"selection_digest":digest(payload),"design_proposal_digest":digest(design)}
    for key in ("requirements","facts","transitions","constraints"):
        assert brief["task_contract"][key] == explicit["task_contract"][key]
    candidate=candidate_for(brief)
    schema=semantic_prototype_provider_contract(version="v2",brief=brief)
    Draft202012Validator(schema).validate(candidate)
    assert schema==semantic_prototype_provider_contract(version="v2",brief=explicit)
    result=compile_semantic_prototype_candidate(candidate,brief=brief)
    expected=compile_semantic_prototype_candidate(candidate,brief=explicit)
    assert result["prototype_resources"] == expected["prototype_resources"]
    actual_ui, prior_ui = copy.deepcopy(result["webui"]), copy.deepcopy(expected["webui"])
    for ui, compiled, source_brief in ((actual_ui,result,brief),(prior_ui,expected,explicit)):
        provenance=ui["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"]
        assert provenance.pop("brief_ref")==source_brief["brief_id"]
        assert provenance.pop("semantic_digest")==compiled["semantic_digest"]
    assert actual_ui == prior_ui
    # A distinct retained presentation choice has its own Brief provenance,
    # not an identical semantic digest. All actual meaning/owners are equal.
    assert {k:v for k,v in result["semantic_document"].items() if k not in {"brief_ref","brief_digest"}} == {
        k:v for k,v in expected["semantic_document"].items() if k not in {"brief_ref","brief_digest"}}
    assert result["semantic_document"]["brief_digest"] == brief["digest"]
    assert result["semantic_digest"] != expected["semantic_digest"]
    wrong = copy.deepcopy(brief)
    wrong["task_contract"]["activity_design_selection"]["design_proposal_digest"] = "sha256:"+"a"*64
    with pytest.raises(SemanticPrototypeValidationError,match="exact retained automatic"):
        compile_semantic_prototype_candidate(candidate,brief=wrong)


def test_automatic_observation_cannot_drop_grounded_record_or_mutation_and_ordinary_keeps_them():
    intent,seed,task,base,design=prepared(chat=True)
    auto=seal({**task,"activity_design_profile":PROFILE_AUTO})
    observation=copy.deepcopy(design);observation.pop("view_plan");observation["groups"]=[]
    observation["surface_plan"].append({"id":"example","capability_ref":"static.markdown","region_role":"result",
        "source_clause_refs":["clause:001"],"purpose":"Sample observation"})
    observation["activity"]["moments"][0].update(focal_refs=["surface:example"],supporting_refs=[])
    proposed={**base,"activity_design":{"kind":"observation","proposal":observation}}
    Draft202012Validator(interpretation_contract(task=auto)).validate(proposed)
    with pytest.raises(TaskInterpretationRejected,match="cannot replace source record facts"):
        admit_interpretation(auto,proposed,intent)
    # Choosing ordinary does not waive a genuine operation or a record fact.
    _, plain=admit_interpretation(compile_task_spec(intent,seed),base,intent)
    _, ordinary=admit_interpretation(auto,{**base,"activity_design":{"kind":"ordinary","proposal":None}},intent)
    for field in ("facts","requirements","transitions","constraints"):
        assert ordinary["task_contract"][field]==plain["task_contract"][field]
    assert len(ordinary["task_contract"]["facts"])==9 and len(ordinary["task_contract"]["transitions"])==1
    assert "interface_context" not in ordinary
    assert "layout" in semantic_prototype_provider_contract(version="v2",brief=ordinary)["required"]


@pytest.mark.parametrize("fault", ["unknown-source", "duplicate-id", "unassigned", "modal-member", "no-collection", "no-editor"])
def test_invalid_resource_plan_refuses_before_candidate_work(fault):
    intent, _, task, base, design = prepared()
    if fault == "unknown-source": design["view_plan"][0]["source_clause_refs"] = ["clause:999"]
    elif fault == "duplicate-id": design["view_plan"].append(copy.deepcopy(design["view_plan"][0]))
    elif fault == "unassigned": design["activity"]["moments"][0]["supporting_refs"] = []
    elif fault == "modal-member": design["view_plan"][-1]["surface"] = "modal"
    elif fault == "no-collection": design["view_plan"][0]["role"] = "details"
    elif fault == "no-editor":
        design["view_plan"].pop(); design["activity"]["moments"][0]["supporting_refs"] = []
    with pytest.raises(TaskInterpretationRejected):
        admit_interpretation(task, {**base,"activity_design":design}, intent)


@pytest.mark.parametrize("fault", ["rename", "role", "region", "surface", "section", "missing", "duplicate", "extra", "constructor"])
def test_wire_and_exact_candidate_reject_view_plan_drift(fault):
    brief = admitted()
    candidate = candidate_for(brief)
    views = candidate["views"]
    if fault == "rename": views[0]["id"] = "other"
    elif fault == "role": views[0]["role"] = "details"
    elif fault == "region": views[0]["region_role"] = "dialogue"
    elif fault == "surface": views[-1]["surface"] = "modal"
    elif fault == "section": views[0]["section"] = {"id": "extra", "kind": "tab", "title": tr("Extra", "Ещё")}
    elif fault == "missing": views.pop()
    elif fault == "duplicate": views[-1] = copy.deepcopy(views[0])
    elif fault == "extra": views.append({**views[0],"id":"other"})
    elif fault == "constructor": candidate["commands"][0]["view_ref"] = "loans"
    with pytest.raises(SemanticPrototypeValidationError) as error:
        compile_semantic_prototype_candidate(candidate, brief=brief)
    assert error.value.findings[0]["code"] == ("semantic.activity_design_command_context_changed" if fault=="constructor"
                                               else "semantic.activity_design_view_plan_changed")


def test_presentation_plan_cannot_waive_exact_record_or_transition_checks():
    brief = admitted()
    candidate = candidate_for(brief)
    candidate["resources"][0]["records"][0]["values"][1] = "Different borrower"
    with pytest.raises(SemanticPrototypeValidationError) as error:
        compile_semantic_prototype_candidate(candidate, brief=brief)
    assert any(row["code"].startswith("task.fixture") for row in error.value.findings)
    candidate = candidate_for(brief)
    candidate["commands"] = []
    with pytest.raises(SemanticPrototypeValidationError):
        compile_semantic_prototype_candidate(candidate, brief=brief)


def test_selected_record_message_keeps_exact_data_query_effect_and_automation_handoff():
    from adaos.services.builder.semantic_graph_model import semantic_document_to_graph
    from adaos.services.builder.semantic_activity import accepted_presentation_copy_handoff
    brief = admitted(chat=True, record_copy=True)
    assert brief["interface_context"]["design_candidate"]["record_copy_mode"] == "selected_record_v1"
    candidate = candidate_for(brief)
    schema=semantic_prototype_provider_contract(version="v2",brief=brief)
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(candidate)
    assert not any("record_title" in branch["properties"] for branch in semantic_prototype_provider_contract(
        version="v2",brief=admitted(chat=True))["$defs"]["view"]["anyOf"])
    original=copy.deepcopy(candidate)
    result=compile_semantic_prototype_candidate(candidate,brief=brief)
    assert candidate==original
    doc=result["semantic_document"]
    view=next(row for row in doc["views"] if row["role"]=="details")
    assert view["record_title"]["key"]=="view.loan-details.record_title"
    assert view["record_title"]["parameters"]==[{"name":"equipment","field_ref":"title"}]
    assert doc["commands"][0]["label"]["ru"]=="Отметить возврат" and doc["commands"][0]["fixed_values"]=={"status":"returned"}
    baseline_brief=admitted(chat=True);baseline=compile_semantic_prototype_candidate(candidate_for(baseline_brief),brief=baseline_brief)
    def widget(compiled,identity):
        return next(row for row in flatten_widgets(compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]["widgets"]) if row["id"]==identity)
    actual=widget(result,"loan-details");before=widget(baseline,"loan-details")
    assert actual["dataSource"]==before["dataSource"] and actual["inputs"]==before["inputs"]
    spec=actual["title_i18n"]
    assert spec["translations"]==tr("Review: {equipment}","Проверьте: {equipment}")
    assert spec["dataParams"]=={"equipment":{"source":"record","path":"title","fallback":{"translations":tr("Not observed","Нет наблюдения")}}}
    assert result["prototype_resources"]==baseline["prototype_resources"]
    assert not doc["automation_requirements"]
    graph=semantic_document_to_graph(doc,brief=brief)
    assert any(edge["source"]=="view:loan-details" and edge["path"].endswith(".record_title.parameters[0].field_ref")
               for edge in graph["edges"])
    acceptance={"decision":"accepted","revision":"001","webui_digest":"sha256:"+"a"*64,
        "admitted_meaning":{"semantic_digest":result["semantic_digest"],"publication_ref":"prototype-publication:"+"b"*24},
        "automation_requirements":[]}
    handoff=accepted_presentation_copy_handoff(doc,acceptance)
    assert handoff["message_sources"]==[{"owner_ref":"view:loan-details","path":"$.views.@loan-details.record_title",
        "parameters":[{"name":"equipment","field_ref":"title","resource_ref":"loan-records","binding_mode":"record"}]}]
    assert handoff["automation_requirement_refs"]==[]


@pytest.mark.parametrize("fault", ["foreign","hidden","choice","duplicate","missing-placeholder","wrong-owner","no-selection","source-label"])
def test_contextual_title_and_command_translation_cannot_change_owner_or_source_authority(fault):
    brief=admitted(record_copy=True)
    candidate=candidate_for(brief)
    details=next(row for row in candidate["views"] if row["role"]=="details")
    message=details["record_title"]
    if fault=="foreign":message["parameters"][0]["field_ref"]="unknown"
    elif fault=="hidden":details["field_refs"].remove("title")
    elif fault=="choice":message["parameters"][0]["field_ref"]="status"
    elif fault=="duplicate":message["parameters"].append(copy.deepcopy(message["parameters"][0]))
    elif fault=="missing-placeholder":message["translations"]["ru"]="Проверьте запись"
    elif fault=="wrong-owner":candidate["views"][0]["record_title"]=details.pop("record_title")
    elif fault=="no-selection":
        candidate["views"][0]["selection"]={"mode":"none","indicator":"none","row_activation":"none"}
        candidate["views"][0]["initial_selection_id"]=None
    elif fault=="source-label":candidate["commands"][0]["presentation_label"]["en"]="Different operation"
    with pytest.raises(SemanticPrototypeValidationError) as error:
        compile_semantic_prototype_candidate(candidate,brief=brief)
    expected="semantic.construction_transition_presentation_label_conflict" if fault=="source-label" else "semantic.record_title_invalid"
    assert any(row["code"]==expected for row in error.value.findings)


def test_older_resource_wire_cannot_opt_into_record_copy_by_adding_a_property():
    brief=admitted()
    candidate=candidate_for(brief)
    candidate["views"][1]["record_title"]={"translations":tr("Review {name}","Проверьте {name}"),
        "parameters":[{"name":"name","field_ref":"title"}]}
    with pytest.raises(SemanticPrototypeValidationError) as error:
        compile_semantic_prototype_candidate(candidate,brief=brief)
    assert error.value.findings[0]["code"]=="semantic.record_copy_profile_not_admitted"


def test_record_copy_dependency_is_typed_read_only_inspector_evidence_and_survives_label_edit():
    import json
    from pathlib import Path
    from adaos.services.builder.semantic_graph import reduce_graph
    from adaos.services.builder.semantic_inspector import semantic_refs
    from adaos.services.builder.semantic_prototype import compile_semantic_prototype
    brief=admitted(record_copy=True)
    result=compile_semantic_prototype_candidate(candidate_for(brief),brief=brief)
    before=result["semantic_document"]
    field_ref="field:loan-records.title"
    refs={row["ref"]:row for row in semantic_refs(before)}
    source=refs[field_ref]
    assert source["presentation_dependents"]==[{"ref":"view:loan-details","path":"$.record_title.parameters[0].field_ref",
        "relation":"view.field"}]
    assert set(source["supported_writes"])=={"label.en","label.ru"}
    schema=json.loads((Path(__file__).resolve().parents[1]/"src/adaos/abi/builder.semantic_inspector.v1.schema.json").read_text("utf-8"))
    validator=Draft202012Validator({"$defs":schema["$defs"],"$ref":"#/$defs/node"})
    for row in refs.values():validator.validate(row)
    invalid=copy.deepcopy(source);invalid["presentation_dependents"][0]["path"]="$.resource_ref"
    assert not validator.is_valid(invalid)
    field=next(row for row in before["resources"][0]["fields"] if row["id"]=="title")
    changed=reduce_graph(before,[{"seq":1,"kind":"label.set","ref":field_ref,"locale":"en",
        "expected":field["label"]["en"],"text":"Equipment name"}],write_refs=[field_ref])
    expected=copy.deepcopy(before)
    next(row for row in expected["resources"][0]["fields"] if row["id"]=="title")["label"]["en"]="Equipment name"
    assert changed["semantic_document"]==expected
    assert reduce_graph(expected,changed["inverse_ops"],write_refs=[field_ref])["semantic_document"]==before
    compiled=compile_semantic_prototype(expected,brief=brief)
    def widget(value):
        return next(row for row in flatten_widgets(value["webui"]["ui"]["application"]["desktop"]["pageSchema"]["widgets"])
            if row["id"]=="loan-details")
    assert widget(compiled)["title_i18n"]==widget(result)["title_i18n"]
    assert widget(compiled)["dataSource"]==widget(result)["dataSource"]
    assert compiled["prototype_resources"]==result["prototype_resources"]
