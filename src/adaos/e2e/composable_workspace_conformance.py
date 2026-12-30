"""Admit the retained model-free workspace task through ordinary generation input.

These are visible reference tasks, not held-out or provider-generated tasks.
Their user statement and exact reviewed interface context stay independent of
the final adapter's selected family facts. No inference is submitted here.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Mapping


def workspace_generation_inputs(
    brief: Mapping[str, Any], *, transport: str, model: str = "fixture-model-not-submitted",
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    from adaos.sdk.builder import prototype
    from adaos.services.builder.generation_plan import compile_generation_plan
    from adaos.services.builder.task_interpretation import admit_interpretation
    from adaos.services.builder_context import digest

    intent, task, proposal = _reference_task(brief)
    task, accepted = admit_interpretation(task, proposal, intent)
    if accepted.get("interface_context") != brief.get("interface_context"):
        raise ValueError("Ordinary interpretation lost the reviewed interface design")
    context = prototype.model_context(accepted, compact=True)
    schema = prototype.semantic_provider_contract(version="v2", brief=accepted)
    plan = compile_generation_plan(task, model=model, transport=transport,
        model_context_digest=digest(context), output_schema_digest=digest(schema))
    messages = [
        {"role": "system", "content": "Prototype stage authority."},
        {"role": "user", "content": json.dumps({"stable_builder_context": {
            "semantic_invariants": prototype.semantic_generation_guidance()}}, ensure_ascii=False)},
        {"role": "user", "content": json.dumps({"builder_request": {
            "instruction": intent["statement"], "task_spec_ref": task["task_spec_id"],
            "generation_plan_ref": plan["generation_plan_id"], "prototype_brief": context}}, ensure_ascii=False)},
    ]
    return plan, messages, {"format": {"type": "json_schema", "strict": True, "schema": schema}}, context


def _reference_task(brief: Mapping[str, Any]):
    from adaos.services.builder.task_spec import compile_task_spec
    from adaos.services.builder_intent import capture_intent

    intent = capture_intent(brief["problem"]["value"])
    task = compile_task_spec(intent, brief)
    # Both retained specimens have one source clause; the reviewed interface
    # design is a separate, sealed input, not an extracted literal fixture.
    clause_ids = [row["id"] for row in task["clauses"]]
    if len(clause_ids) != 1:
        raise ValueError("This retained conformance interpretation requires one reference clause")
    proposal = {
        "schema": "adaos.builder.task_interpretation.v1", "source_digest": intent["digest"],
        "clause_roles": [{"clause_id": identity, "roles": ["product"]} for identity in clause_ids],
        "requirements": [{"id": "workspace", "clause_ids": clause_ids, "statement": intent["statement"],
                          "kind": "ui", "operation": None, "verification_family": "layout", "supersedes": []}],
        "facts": [], "transitions": [], "constraints": [], "questions": [], "design_freedom": [],
    }
    return intent, task, proposal


class _ReferenceInterpretationTransport:
    """Only one declared fixture interpretation; never a candidate/model call."""

    def __init__(self, proposal):
        self.proposal = proposal
        self.submissions = 0
        self.wire_output = None

    def submit(self, messages, **options):
        from jsonschema import Draft202012Validator

        format = options["text"]["format"]
        if self.submissions or not format["name"].endswith("clause_quotes_v3"):
            raise ValueError("Reference transport accepts only the native typed interpretation stage")
        self.submissions += 1
        wire = copy.deepcopy(self.proposal)
        for requirement in wire["requirements"]:
            requirement["source_clause"] = requirement["clause_ids"][0]
            requirement["reaffirms"] = []
            requirement["statement_text"] = requirement.pop("statement")
        Draft202012Validator(format["schema"]).validate(wire)
        self.wire_output = wire
        return {"job_id": "fixture:workspace-interpretation", "status": "queued"}

    def wait(self, job_id, **options):
        if job_id != "fixture:workspace-interpretation" or self.wire_output is None:
            raise ValueError("Unknown reference interpretation job")
        return {"job_id": job_id, "status": "succeeded", "output_text": json.dumps(self.wire_output),
                "telemetry": {"provider_calls": 0, "usage": {}}, "scope": "fixture transport only"}


def native_workspace_generation_inputs(
    brief: Mapping[str, Any], *, journal_dir: Path, transport: str = "root",
    model: str = "fixture-model-not-submitted", native_builder: Any = None,
) -> tuple[dict[str, Any], list[dict[str, str]], dict[str, Any], int]:
    """Prepare the ordinary native TaskSpec pipeline without provider inference.

    When the exact registry source module is supplied, its own system/stable
    prompt and final message assembly are used. The preparation and retained
    generation plan always belong to the ordinary Core pipeline. Return the
    count of fixture interpretation submissions, not billed/model calls.
    """
    from adaos.sdk.builder import prototype
    from adaos.services.builder.task_pipeline import prepare_generation_request
    from adaos.services.builder_context import canonical

    intent, _task, proposal = _reference_task(brief)
    if transport not in {"root", "personal"}:
        raise ValueError("Unsupported reference transport")
    dynamic = {"scenario_id": "cw-reference", "title": "Composable workspace conformance",
               "instruction": intent["statement"], "context_policy": {"mode": "replace",
               "accepted_brief": "authoritative", "prior_semantic_baseline": "omitted"}}
    stable = (native_builder._semantic_prototype_stable_context(version="v2") if native_builder else
              {"semantic_invariants": prototype.semantic_generation_guidance()})
    system = (native_builder._builder_llm_system_prompt(output_mode="semantic_v2", prompt_profile={"id": "fixture"})
              if native_builder else "Prototype stage authority. Use the sealed Brief and selected component facts.")
    request = {"output_mode": "semantic_v2", "base_request": {**stable, **dynamic},
               "dynamic_request": dynamic, "system_prompt": system,
               "stable_user_prompt": canonical({"stable_builder_context": stable}),
               "capability_user_prompt": canonical({"semantic_capability_context": {}}),
               "user_prompt": canonical({"builder_request": dynamic}),
               "task_source": {"intent": intent, "brief": copy.deepcopy(dict(brief))}}
    metadata = {"builder_task_pipeline": True, "builder_interpretation_output_mode": "typed",
                "builder_context_strategy": "full", "builder_context_retrieval": "inline"}
    if transport == "personal":
        metadata["builder_ai_resource_ref"] = "ai-resource:personal-chatgpt"
    provider = _ReferenceInterpretationTransport(proposal)
    prepared = prepare_generation_request(request, metadata=metadata, model=model, reasoning=None,
                                         provider=provider, journal_dir=journal_dir)
    if prepared["prototype_brief"].get("interface_context") != brief["interface_context"]:
        raise ValueError("Ordinary native preparation lost the reviewed interface composition")
    if native_builder:
        messages, _purposes = native_builder._builder_llm_messages(prepared, prepared["user_prompt"])
    else:
        messages = [{"role": role, "content": prepared[key]} for role, key in (
            ("system", "system_prompt"), ("user", "stable_user_prompt"),
            ("user", "capability_user_prompt"), ("user", "user_prompt"))]
    text = {"verbosity": "low", "format": {"type": "json_schema", "name": "adaos_builder_semantic_prototype_candidate",
                       "strict": True, "schema": prepared["provider_output_schema"]}}
    return prepared, messages, text, provider.submissions


def native_reference_candidate(candidate: Mapping[str, Any], prepared: Mapping[str, Any]) -> dict[str, Any]:
    """Project the *retained fixture* to the actual admitted task ID/locales.

    This is deterministic test preparation, not model-generated output or a
    repair path. Keep the complete reference composition and data identity.
    """
    from adaos.services.builder.prototype_context import prototype_model_requirement_inventory
    from jsonschema import Draft202012Validator

    inventory = prototype_model_requirement_inventory(prepared["prototype_brief"])
    if len(inventory) != 1 or len(candidate["requirement_bindings"]) != 1:
        raise ValueError("Reference fixture needs one exact UI requirement")
    locales = prepared["output_locales"]

    def project(value):
        if isinstance(value, list):
            return [project(row) for row in value]
        if isinstance(value, dict):
            # The two fixed reference sources use exact en/ru localized text
            # slots. No workload data or unrelated user document is rewritten.
            if set(value) == {"en", "ru"} and all(isinstance(row, str) for row in value.values()):
                return {locale: value[locale] for locale in locales}
            return {key: project(row) for key, row in value.items()}
        return value

    projected = project(dict(candidate))
    projected["requirement_bindings"][0]["requirement_ref"] = inventory[0]["id"]
    # The native strict grammar requires owner-local fulfillment slots even
    # when the reference uses an explicit root proof. Empty local slots do not
    # duplicate or change that proof.
    for surface in projected["capability_surfaces"]:
        surface["fulfills"] = []
    provider_schema = prepared["provider_output_schema"]
    region_schema = provider_schema.get("$defs", {}).get("layoutRegion", {})
    if "placement" in region_schema.get("required", []):
        for region in projected["layout"].get("regions", []):
            region.setdefault("placement", None)
    Draft202012Validator(provider_schema).validate(projected)
    return projected


def workspace_preview_reference(candidate: Mapping[str, Any], brief: Mapping[str, Any], name: str):
    """Extend the visible reference with an explicitly unavailable Preview slot.

    A new reviewed fixture design is sealed; the older reference remains exact.
    No owner address, live URL, materialization or acceptance is invented.
    """
    from adaos.services.builder_intent import capture_intent, compile_prototype_brief
    result=copy.deepcopy(candidate)
    interface=copy.deepcopy(brief["interface_context"])
    identity=f"{name}-preview-slot"
    result["capability_surfaces"].append({"id":identity,"capability_ref":"visual.workspacePreview","region_role":"result",
        "title":{"en":"Application Preview","ru":"Предпросмотр приложения"},
        "binding_mode":"fixture","binding_contract":"adaos.ui.workspace_preview.v1","min_height_px":380,
        "fixture":{"status":"not_selected"},"proof":{"kind":"preview_availability","status":"not_selected"}})
    group=next(row for row in result["layout"]["workspace"]["groups"] if row["region_ref"]=="result")
    group["members"].append({"ref":"surface:"+identity,"slot":"body"})
    result["requirement_bindings"][0]["semantic_refs"].append({"kind":"surface","id":identity})
    interface["layout"]=copy.deepcopy(result["layout"])
    interface["functional_surface_refs"].append("visual.workspacePreview")
    interface["capability_refs"].append("visual.workspacePreview")
    reviewed=compile_prototype_brief(capture_intent(brief["problem"]["value"]),interface_context=interface)
    return result,reviewed


def workspace_analytics_reference(candidate: Mapping[str, Any], brief: Mapping[str, Any]):
    """Qualify nested owner surfaces and independent typed analytics in one workspace."""
    from adaos.services.builder_intent import capture_intent, compile_prototype_brief

    result = copy.deepcopy(candidate)
    interface = copy.deepcopy(brief["interface_context"])
    tile = next(surface for surface in result["capability_surfaces"] if surface["capability_ref"] == "visual.metricTile")
    tile_ref = f"surface:{tile['id']}"
    groups = result["layout"]["workspace"]["groups"]
    parent = next(group for group in groups if any(member["ref"] == tile_ref for member in group["members"]))
    region = parent["region_ref"]
    chart_id = "example-trend"
    result["capability_surfaces"].append({
        "id": chart_id, "capability_ref": "visual.metricChart", "region_role": region,
        "title": {"en": "Sample trend", "ru": "Пример динамики"},
        "binding_mode": "fixture", "binding_contract": "adaos.ui.workspace_chart_fixture.v1",
        "fixture": {"label": {"en": "Measurements", "ru": "Измерения"},
                    "points": [{"x": "01", "y": 8}, {"x": "02", "y": None}, {"x": "03", "y": 12}]},
        "proof": {"kind": "metric_series", "point_count": 3, "observed_count": 2},
    })
    frame = {"region_ref": region, "layout": "section", "gap": "sm", "columns": None, "expanded": None}
    work = {**frame, "id": "owner-work", "title": {"en": "Executor work", "ru": "Работа исполнителей"},
            "members": [member for member in parent["members"] if member["ref"] != tile_ref]}
    analytics = {**frame, "id": "analytics", "title": {"en": "Analytics", "ru": "Аналитика"},
                 "members": [{"ref": tile_ref, "slot": "body"}, {"ref": f"surface:{chart_id}", "slot": "body"}]}
    parent["members"] = [{"ref": "group:owner-work", "slot": "body"}, {"ref": "group:analytics", "slot": "body"}]
    groups.extend([work, analytics])
    result["requirement_bindings"][0]["semantic_refs"].append({"kind": "surface", "id": chart_id})
    interface["layout"] = copy.deepcopy(result["layout"])
    interface["functional_surface_refs"].append("visual.metricChart")
    interface["capability_refs"].append("visual.metricChart")
    reviewed = compile_prototype_brief(capture_intent(brief["problem"]["value"]), interface_context=interface)
    return result, reviewed


def workspace_result_review_reference(candidate: Mapping[str, Any], brief: Mapping[str, Any]):
    """Review an exact application and two separately identified editions of site material."""
    from adaos.services.builder_intent import capture_intent, compile_prototype_brief
    from adaos.services.ui_component_contracts import load_workspace_component_contract

    result = copy.deepcopy(candidate)
    interface = copy.deepcopy(brief["interface_context"])
    mappings = load_workspace_component_contract("1.12.0")["surface_mappings"]
    surfaces = {surface["id"]: surface for surface in result["capability_surfaces"]}
    viewer, decision = surfaces["executors"], surfaces["pm-next"]
    region = viewer["region_role"]
    original_rows = {row["id"]: row for row in viewer["fixture"]["items"]}
    stage = "site-edition-current"
    prior = "site-edition-prior"
    editions = []
    for identity, revision in ((stage, "02"), (prior, "01")):
        title = {"en": f"Landing page edition {revision}", "ru": f"Редакция {revision} страницы продаж"}
        offer = ({"en": "Live captions in each guest's language. Request a pilot for one event.",
                  "ru": "Субтитры на языке каждого гостя. Запросите пилот для одного мероприятия."} if revision == "02"
                 else {"en": "Live translation for your conference.", "ru": "Синхронный перевод для вашей конференции."})
        edition = {
            "id": identity, "capability_ref": "item.details", "region_role": region, "title": title, "binding_mode": "fixture",
            "binding_contract": mappings["item.details"]["binding_contract"],
            "fixture": {"fields": [
                {"id": "reference", "label": {"en": "Edition reference", "ru": "Ссылка на редакцию"},
                 "value": "site:landing/rev-12" if revision == "02" else "site:landing/rev-11"},
                {"id": "material", "label": {"en": "Landing page copy", "ru": "Текст страницы"}, "value": offer},
                {"id": "feedback", "label": {"en": "Feedback on edition 01", "ru": "Замечание к редакции 01"},
                 "value": {"en": "Make the request for a pilot visible.", "ru": "Сделайте заявку на пилот заметной."}},
            ]},
            "proof": {"kind": "field_stack", "field_count": 3},
        }
        editions.append(edition)

    def row(identity, origin, revision, result_ref, *, decision_ref=None, status=None):
        source = original_rows[origin]
        return {key: copy.deepcopy(source[key]) for key in ("title", "eligible", "current")} | {
            "id": identity, "revision": revision, "status": status or source["status"],
            "result_ref": result_ref, "decision_ref": decision_ref,
        }

    rows = [
        row("executor-site", "executor-site", "02", "surface:" + stage, decision_ref="surface:pm-next"),
        row("executor-site-prior", "executor-site", "01", "surface:" + prior,
            status={"en": "Changes requested", "ru": "Возвращена с замечанием"}),
        row("executor-app", "executor-app", "002", "surface:pm-preview-slot"),
        row("executor-video", "executor-video", "—", None, status={"en": "Optional", "ru": "Необязательно"}),
    ]
    viewer.pop("details_title")
    viewer.update(capability_ref="visual.resultViewer",
        title={"en": "Work results", "ru": "Результаты работы"},
        binding_contract=mappings["visual.resultViewer"]["binding_contract"],
        fixture={"initial_selection_ref": "executor-site", "items": rows},
        proof={"kind": "inspection_selection", "selected_ref": "executor-site", "item_count": len(rows)})
    decision.update(capability_ref="feedback.nextDecision", region_role=region,
        title={"en": "Next required decision", "ru": "Следующее требуемое решение"},
        binding_contract=mappings["feedback.nextDecision"]["binding_contract"],
        fixture={"status": "input_required", "question": {"en": "Accept the second edition for the rehearsal?",
                                                          "ru": "Принять вторую редакцию для репетиции?"}},
        proof={"kind": "operation_observation", "status": "input_required"})
    result["capability_surfaces"].extend(editions)
    layout = result["layout"]
    layout["regions"] = [row for row in layout["regions"] if row["id"] != "commands"]
    for mode in layout["workspace"]["mode_switcher"]["modes"]:
        mode["region_refs"].remove("commands")
    for group in layout["workspace"]["groups"]:
        group["members"] = [member for member in group["members"] if member["ref"] != "surface:pm-preview-slot"]
    result["requirement_bindings"][0]["semantic_refs"].extend({"kind": "surface", "id": row["id"]} for row in editions)
    interface["layout"] = copy.deepcopy(layout)
    for key in ("capability_refs", "functional_surface_refs"):
        interface[key].remove("ui.list")
        interface[key].extend(("visual.resultViewer", "feedback.nextDecision", "item.details"))
    return result, compile_prototype_brief(capture_intent(brief["problem"]["value"]), interface_context=interface)
