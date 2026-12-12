"""Opt-in, source-bound activity design during ordinary TaskSpec interpretation.

The model chooses the person's goal, moments and roles of the existing
fixture capabilities or ordinary resource views. Core owns the responsive projection, identity/geometry
bounds and strict candidate admission. This is a *prototype design proposal*,
not human approval, a runtime binding, or a new requirement inventory.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from adaos.services.builder_context import digest


PROFILE_V1 = "activity-observation-v1"
PROFILE = "activity-observation-v2"
PROFILE_V3 = "activity-observation-v3"
PROFILE_V4 = "activity-observation-v4"
PROFILE_V5 = "activity-observation-v5"
PROFILE_RESOURCE = "activity-resource-focus-v1"
PROFILE_RESOURCE_V2 = "activity-resource-focus-v2"
PROFILE_AUTO = "activity-auto-v1"
RESOURCE_PROFILES = frozenset({PROFILE_RESOURCE, PROFILE_RESOURCE_V2})
OBSERVATION_ONLY_PROFILES = frozenset({PROFILE, PROFILE_V3, PROFILE_V4, PROFILE_V5})
FIELD_VALUE_PROFILES = frozenset({PROFILE_V3,PROFILE_V4,PROFILE_V5,*RESOURCE_PROFILES})
CORE_LAYOUT_PROFILES = OBSERVATION_ONLY_PROFILES | RESOURCE_PROFILES
PRIMARY_ONLY_PROFILES = CORE_LAYOUT_PROFILES | {PROFILE_AUTO}
PROFILES = frozenset({PROFILE_V1, *PRIMARY_ONLY_PROFILES})
PROPOSAL_SCHEMA = "adaos.builder.activity_design_proposal.v1"
CANDIDATE_SCHEMA = "adaos.builder.activity_design_candidate.v1"
CORE_LAYOUT_MODE = "core_owned_v1"
AUTO_PROFILES = {"observation": PROFILE_V3, "resource": PROFILE_RESOURCE_V2, "ordinary": None}


def _definitions():
    return json.loads((Path(__file__).resolve().parents[2] / "abi/builder.prototype_brief.v1.schema.json").read_text("utf-8"))["$defs"]


def proposal_contract(task: Mapping[str, Any], *, provider: bool = False) -> dict[str, Any]:
    """Reuse the actual Activity grammar, not another prose/layout checklist."""
    if task.get("activity_design_profile") == PROFILE_AUTO:
        return _automatic_proposal_contract(task, provider=provider)
    from .semantic_activity import activity_definition_shapes
    definitions = _definitions()
    profile = task.get("activity_design_profile")
    resource_focus = profile in RESOURCE_PROFILES
    defs = activity_definition_shapes(definitions, geometry=False,
        deferred_content=profile in OBSERVATION_ONLY_PROFILES,
        field_values=profile in FIELD_VALUE_PROFILES, advice=profile in {PROFILE_V4, PROFILE_V5})
    # Core, not the model, chooses the navigation-only lowering marker.
    defs["activityExperience"]["properties"].pop("deferred_content",None)
    # Canonical JSON Schema permits an enum/const without an explicit type.
    # The strict-output provider does not. Preserve the same string domain
    # while projecting these reused definitions into its typed grammar.
    def typed_strings(node):
        if isinstance(node, dict):
            if "type" not in node and (("const" in node and isinstance(node["const"], str))
                    or (node.get("enum") and all(isinstance(value, str) for value in node["enum"]))):
                node["type"] = "string"
            for value in node.values():
                typed_strings(value)
        elif isinstance(node, list):
            for value in node:
                typed_strings(value)
    typed_strings(defs)
    activity = defs["activityExperience"]["properties"]
    activity["header_region_ref"] = {"type": "string", "const": "toolbar"}
    activity["focus_region_ref"] = {"type": "string", "const": "result"}
    if profile in CORE_LAYOUT_PROFILES:
        # An independent focus does not acquire a synthetic journey merely
        # because several owners are observed. The wire grammar itself now
        # discriminates the two forms, not just post-generation validation.
        focus = copy.deepcopy(defs["activityExperience"])
        focus["properties"]["kind"] = {"type":"string","const":"focus"}
        focus["properties"]["moments"].update(minItems=1,maxItems=1)
        focus["properties"]["observation"] = {"type":"null"}
        journey = copy.deepcopy(defs["activityExperience"])
        journey["properties"]["kind"] = {"type":"string","const":"journey"}
        journey["properties"]["moments"]["minItems"] = 2
        journey["properties"]["observation"] = {"$ref":"#/$defs/activityFixtureObservation"}
        defs["activityExperience"] = focus if resource_focus else {"anyOf":[focus,journey]}
    # Both locales are required in this bilingual authoring lane. The ordinary
    # retained single-locale Activity profiles keep their original contract.
    text = defs["activityText"]["anyOf"]
    for branch in (text[0], text[1]["properties"]["translations"]):
        branch.pop("anyOf", None)
        branch["required"] = ["en", "ru"]
    defs["activityDesignSurface"] = copy.deepcopy(definitions["activityDesignSurface"])
    if profile == PROFILE_V1:
        defs["activityDesignSurface"]["properties"]["capability_ref"]["enum"]=[
            ref for ref in defs["activityDesignSurface"]["properties"]["capability_ref"]["enum"]
            if ref not in {"item.details","ui.list.summary"}]
    clause_ids = [row["id"] for row in task["clauses"]]
    defs["activityDesignSurface"]["properties"]["source_clause_refs"]["items"]["enum"] = clause_ids
    if resource_focus:
        # The first resource-backed proposal describes view roles and placement,
        # not fields, resource schemas, stored literals or effects. Those belong
        # to ordinary TaskSpec/candidate admission, exactly as without layout.
        view = copy.deepcopy(definitions["activityDesignView"])
        view.pop("allOf")
        view["properties"]["source_clause_refs"]["items"]["enum"] = clause_ids
        branches = []
        for roles, surfaces in ((["collection", "details"], ["inline"]), (["editor"], ["inline", "modal"])):
            branch = copy.deepcopy(view)
            branch["properties"].update(role={"type": "string", "enum": roles},
                                        surface={"type": "string", "enum": surfaces})
            branches.append(branch)
        defs["activityDesignView"] = {"anyOf": branches}
    defs["activityDesignQuote"] = {"type": "object", "additionalProperties": False,
        "required": ["clause_id", "quote"], "properties": {
        "clause_id": {"type": "string", "enum": clause_ids},
        "quote": {"type": "string", "minLength": 1, "maxLength": 500,
                  "description": "An exact, unique, unchanged excerpt from that source clause; no inferred audience or outcome."}}}
    defs["activityDesignGroup"] = {"type": "object", "additionalProperties": False,
        "required": ["id", "title", "layout", "columns", "expanded", "surface_ids"], "properties": {
            "id": {"$ref": "#/$defs/activityId"},
            "title": {"type": "object", "additionalProperties": False, "required": ["en", "ru"],
                      "properties": {locale: {"type": "string", "minLength": 1, "maxLength": 160} for locale in ("en", "ru")}},
            "layout": {"type": "string", "enum": ["stack", "grid", "disclosure", "section"]},
            "columns": {"type": ["integer", "null"], "minimum": 1, "maximum": 3},
            "expanded": {"type": ["boolean", "null"]},
            "surface_ids": {"type": "array", "minItems": 1, "maxItems": 8, "uniqueItems": True,
                            "items": {"$ref": "#/$defs/activityId"}}}}
    if resource_focus:
        group = defs["activityDesignGroup"]
        group["required"].remove("surface_ids")
        group["required"].append("member_refs")
        group["properties"]["member_refs"] = group["properties"].pop("surface_ids")
        group["properties"]["member_refs"]["items"] = {
            "type": "string", "pattern": "^(surface|view):[a-z][a-z0-9_-]{0,63}$"}
    if profile in FIELD_VALUE_PROFILES:
        # Encode the existing UI composition invariants on the strict
        # authoring wire. A stack cannot accidentally declare grid columns,
        # nor can a grid acquire a disclosure state by free-text guessing.
        group=defs["activityDesignGroup"]
        branches=[]
        shapes = [(["stack","section"],{"type":"null"},{"type":"null"}),
                  (["grid"],{"type":"integer","minimum":1,"maximum":3},{"type":"null"}),
                  (["disclosure"],{"type":"null"},{"type":"boolean"})]
        if profile == PROFILE_V5:
            shapes[:1] = [(["stack","row"],{"type":"null"},{"type":"null"}),
                          (["section"],{"type":"null"},{"type":"null"})]
        for layouts, columns, expanded in shapes:
            branch=copy.deepcopy(group)
            branch["properties"].update(layout={"type":"string","enum":layouts},columns=columns,expanded=expanded)
            if profile == PROFILE_V5:
                title = branch["properties"]["title"]
                for value in title["properties"].values():
                    value["pattern"] = r"\S"
                if layouts[0] in {"stack", "row", "grid"}:
                    branch["properties"]["title"] = {"anyOf": [title, {"type": "null"}]}
            branches.append(branch)
        defs["activityDesignGroup"]={"anyOf":branches}
    contract = {"type": "object", "additionalProperties": False, "$defs": defs,
        "description": "Separate reversible presentation proposal for the same source. No new product requirements, effects, owner decisions or data ports.",
        "required": ["schema", "activity", "surface_plan", "groups", "audience", "outcome"], "properties": {
            "schema": {"type": "string", "const": PROPOSAL_SCHEMA},
            "activity": {"$ref": "#/$defs/activityExperience"},
            "surface_plan": {"type": "array", "minItems": 1, "maxItems": 24,
                             "items": {"$ref": "#/$defs/activityDesignSurface"}},
            "groups": {"type": "array", "maxItems": 8, "items": {"$ref": "#/$defs/activityDesignGroup"}},
            "audience": {"anyOf": [{"$ref": "#/$defs/activityDesignQuote"}, {"type": "null"}]},
            "outcome": {"anyOf": [{"$ref": "#/$defs/activityDesignQuote"}, {"type": "null"}]}}}
    if resource_focus:
        contract["required"].append("view_plan")
        contract["properties"]["view_plan"] = {"type": "array", "minItems": 1, "maxItems": 8,
                                               "items": {"$ref": "#/$defs/activityDesignView"}}
        contract["properties"]["surface_plan"]["minItems"] = 0
    return contract


def _automatic_proposal_contract(task, *, provider=False):
    """Discriminate the exact existing grammars on the same first-stage wire."""
    definitions, variants = {}, []
    branches = {kind:proposal_contract({**task,"activity_design_profile":profile},provider=provider)
                for kind,profile in AUTO_PROFILES.items() if profile is not None}
    observation = branches["observation"]["$defs"]
    resource = branches["resource"]["$defs"]
    common = {name for name in observation.keys() & resource.keys() if observation[name] == resource[name]}
    def dependencies(value):
        if isinstance(value, Mapping):
            reference = value.get("$ref")
            if isinstance(reference,str) and reference.startswith("#/$defs/"):
                yield reference.removeprefix("#/$defs/")
            for child in value.values():yield from dependencies(child)
        elif isinstance(value,list):
            for child in value:yield from dependencies(child)
    # Share genuinely identical closed definitions, not a larger duplicated
    # grammar. A shared definition must depend only on other shared ones.
    while True:
        closed = {name for name in common if set(dependencies(observation[name])) <= common}
        if closed == common:break
        common = closed
    for kind, profile in AUTO_PROFILES.items():
        if profile is None:
            proposal = {"type": "null"}
        else:
            # Keep historic profile definitions unchanged. Namespace the
            # variant-dependent definitions so their branch rules cannot
            # cross over; omit unused definitions from the automatic wire.
            proposal = branches[kind]
            available = proposal.pop("$defs")
            def project(value):
                if isinstance(value, dict):
                    reference = value.get("$ref")
                    if isinstance(reference, str) and reference.startswith("#/$defs/"):
                        name = reference.removeprefix("#/$defs/")
                        identity = f"auto_shared_{name}" if name in common else f"{kind}_{name}"
                        value["$ref"] = "#/$defs/" + identity
                        if identity not in definitions:
                            definitions[identity] = available[name]
                            project(definitions[identity])
                    for child in value.values():
                        project(child)
                elif isinstance(value, list):
                    for child in value:
                        project(child)
            project(proposal)
        variants.append({"type": "object", "additionalProperties": False,
            "required": ["kind", "proposal"], "properties": {
                "kind": {"type": "string", "const": kind}, "proposal": proposal}})
    return {"description": "Choose exactly one presentation profile in the same grounded interpretation. No additional requirements or effects.",
            "anyOf": variants, "$defs": definitions}


def project_interpretation_contract(contract: dict[str, Any], task: Mapping[str, Any], *, provider=False) -> None:
    if task.get("activity_design_profile") not in PROFILES:
        return
    design = proposal_contract(task, provider=provider)
    definitions = design.pop("$defs")
    if set(definitions).intersection(contract["$defs"]):
        raise ValueError("Activity design grammar collides with interpretation grammar")
    contract["$defs"].update(definitions)
    contract["properties"]["activity_design"] = design
    contract["required"].append("activity_design")
    if task.get("activity_design_profile") in OBSERVATION_ONLY_PROFILES:
        # This explicitly selected lane has no business resource records or
        # writes. Its observation values remain source-linked UI/information
        # requirements and fixture ports, not persisted record attributes.
        # The ordinary lexical record/effect gates are still applied, so an
        # actual record-attribute or transition request cannot be discarded.
        contract["properties"]["facts"]["maxItems"]=0
        contract["properties"]["transitions"]["maxItems"]=0


def design_guidance(profile=PROFILE) -> dict[str, Any]:
    if profile == PROFILE_AUTO:
        return {"profile": PROFILE_AUTO,
            "role": "Select the experience in the same ordinary source interpretation, before choosing widgets. The person need not configure a profile per task.",
            "selection": "Return activity_design={kind,proposal}. Choose observation for a meaningful read-only human goal/decision or inspectable ordered journey using illustrative observations, with no business record facts or source-required writes. Choose resource for a meaningful single focal task over existing source-grounded records or effects; use ordinary resource views with no invented data. Choose ordinary with proposal=null for a conventional UI, independent work without a shared focal task, or a topology outside these bounded activity profiles. Do not force an artificial activity around every task. Never reinterpret a source record/effect as a fixture to obtain the observation branch.",
            "ordinary": "Keep all ordinary requirements, facts, transitions, constraints and questions. Core will use the normal semantic candidate contract and no activity layout override. This is not a way to drop an unsupported requirement or recover from a rejected activity proposal.",
            "observation": design_guidance(PROFILE_V3),
            "resource": design_guidance(PROFILE_RESOURCE_V2)}
    guidance = {
        "profile": profile,
        "role": "Design for the person's outcome, not a catalogue of tools. This approved authoring mode requests a reversible, fixture-only activity proposal alongside the separately grounded source interpretation.",
        "meaning": "Use journey only for an explicit ordered human process with distinct inspectable moments and supplied illustrative stage facts. Use focus for one decision with parallel independent observations; do not invent a linear process. The proposal is not human acceptance. Status/eligibility/current/inspected facts are illustrative, never installation, permission or live approval.",
        "surfaces": {"ui.chat": "Persistent project companion in dialogue, local unsent draft only.",
                     "ui.list": "Exact collection inspection with fixture evidence, independent current and selected identity; no record edits.",
                     **({"item.details":"Typed labelled read-only fields about the person's outcome or evidence. Use scalar or localized values; null is unobserved. No editor or selection.",
                         "ui.list.summary":"Read-only ordered criteria/plan/result rows with optional numbering and inert badge, where no independent selection is needed. Do not add an inspection cursor."} if profile in CORE_LAYOUT_PROFILES else {}),
                     "feedback.taskProgress": "Independent observed operation or explicitly unbound decision; no command.",
                     "static.markdown": "Read-only explanation or summary. Source parameters are existing fixture values, not new data stores.",
                     "visual.metricTile": "An observed source value, not inferred business success.",
                     "visual.workspacePreview": "An unbound Preview placeholder only; no invented runtime destination."},
        "composition": "Use header_region_ref=toolbar and focus_region_ref=result. Declare each surface exactly once. A single chat companion, if requested, belongs in dialogue; diagnostics may be inspector-only. Every result surface belongs to exactly one moment focal/support/decision role, directly or inside one result group. A group reference is group:<id>; other refs are surface:<id>. Do not repeat a grouped surface in a moment. Never add a resource view, command or other authority. Core chooses viewport bounds, adaptive modes and user-controlled geometry." + (
            " An eligible moment always needs focal work. An explicitly unavailable future moment may have empty focal_refs and supporting_refs and decision=null; Core will retain its essential navigation observation without inventing a hidden result." if profile in CORE_LAYOUT_PROFILES else "") + (
            " Only grid groups declare columns (1–3); only disclosure groups declare expanded; for stack/row/section both are null."
            if profile == PROFILE_V5 else
            " Only grid groups declare columns (1–3); only disclosure groups declare expanded; for stack/section both are null." if profile in {PROFILE_V3,PROFILE_V4} else ""),
        "copy": "For fixed instructions return bilingual en/ru. For context-dependent display text use kind=message, bilingual translations with {name} placeholders, and parameters referencing already planned surface data (title; static.markdown fixture.text; visual.metricTile fixture.label or fixture.value). Separate reusable instructions from data and never turn a sample phrase into a requirement. Keep contextual values out of fixed language where practical." + (
            " For a value displayed in item.details, reserve the stable field ID and reference field=fixture.fields.<id>.value (for example fixture.fields.application_name.value). The subsequent candidate must supply that exact field, not duplicate its value in a card's title or a message template. This selector is allowed only on the planned read-only field stack; no array indices, arbitrary expressions, or new external data ports. Null is explicitly unobserved." if profile in FIELD_VALUE_PROFILES else ""),
        "source": "Each planned surface cites one or more exact source clause IDs, with a short purpose. Audience/outcome may be null; if explicit, use an exact source quote. Do not move presentation choices into requirements/facts/operations. An explicit locale-qualified display_label_lists entry is literal presentation evidence: retain the exact list in a UI/collection requirement and cite it from one planned collection, never invent record fields from its words. Describe requested observation/inspection as information/UI as appropriate; do not invent a persisted business state or mutation merely because a preview includes a local cursor/draft. Distinct required source behaviors and verification remain in the ordinary grounded interpretation." + (
            " In this observation-only profile facts and transitions are empty. Retain current/eligible/status/evidence observations in exact source-linked information/UI/data_state requirements and the planned read-only fixture port; never encode them as business resource fields with invented boolean literals. If actual records or mutations are required, this profile is insufficient." if profile in CORE_LAYOUT_PROFILES else ""),
    }
    if profile in {PROFILE_V4, PROFILE_V5}:
        guidance["composition"] += (
            " Groups are optional. For a structural stack, row or grid without a visible heading, use title=null explicitly; "
            "don't invent a heading or use empty translations. A named group, section or disclosure requires a useful "
            "nonempty title in en and ru. Use a section/disclosure for content the person needs to identify, not just for positioning."
            if profile == PROFILE_V5 else
            " Groups are optional; reference surfaces directly if there is no useful shared title. "
            "Every declared group has a meaningful nonempty title in both en and ru. Never emit empty title strings.")
        guidance["advice"] = ("Every moment declares advice (null when no supplemental tip is useful). Keep the essential purpose, ordinary guidance, "
            "required conditions, result, status and decision consequences visible as before. Advice is purely optional helpful copy, "
            "fixed bilingual or the same typed contextual message referencing existing planned values; no new data/effect/requirement. "
            "Core and the renderer may disclose advice based on actual group capacity. Never put required behavior only in advice. "
            "A navigation-only unavailable moment has advice=null.")
    if profile == PROFILE_V5:
        guidance["required_notice"] = (
            "An explicit, standalone, unscoped visible_text notice must appear literally in the initial moment's essential guidance "
            "in the required display language (the one requested language, otherwise the source language). "
            "In localized messages keep that literal outside any variable. Keep any explicitly named display scope; "
            "do not use an empty subject to discard it. "
            "Do not hide required copy in advice, step captions or another moment. Optional examples give you "
            "design freedom, not a new notice requirement. Core verifies the source-to-guidance proof before the candidate call."
        )
    if profile in RESOURCE_PROFILES:
        guidance.update(
            role="Design the person's actual focal work alongside ordinary grounded requirements, record facts and effects. These are reversible presentation choices, not approved business logic or human acceptance.",
            meaning="This bounded mode uses one independent focus, exactly one moment and observation=null. The collection of records is real interactive local Prototype data, not an observation-only fixture list. Independent history over mutable records is not available in this profile.",
            composition="Use header_region_ref=toolbar and focus_region_ref=result. Plan at least one ordinary collection in view_plan; use details for reading the selected record and editor only for a source-required interaction. Every view has a stable id, role, inline or modal surface, source_clause_refs and purpose. Collection/details are inline; an editor can be inline or explicit modal. All inline views and result fixture surfaces belong to exactly one moment role, directly or in a group; use view:<id>, surface:<id>, or group:<id>. A group declares member_refs (view: or surface:). Only grid declares columns; only disclosure declares expanded; otherwise both null. Modal editor is a command context, not a moment/group member. A single optional chat belongs in dialogue. Core owns responsive geometry and layout. Plan no additional view IDs in the subsequent candidate. Use surface_plan=[] when no independent fixture information/companion is requested.",
            source="Keep the exact ordinary requirements/facts/transitions/constraints, including stated record literals, preconditions and postconditions. The view plan reserves presentation roles only; it does not add or change storage, record fields, accepted operations, permissions or Automation. Use ordinary resources/views for actual records, not separate illustrative item copies. Only independent read-only observations use surface_plan and existing typed fixture ports. Every plan row cites exact source clause IDs; audience/outcome may be null or exact quotes. The next candidate must realize all and only those planned views and use explicit planned editor contexts for source transitions (no new derived view). Do not invent record states, effects, or external binding from a display choice.")
        if profile == PROFILE_RESOURCE_V2:
            guidance["copy"] += (" In this profile a planned inline Details view can later provide record_title: a localized template "
                "with uniquely named parameters from the same selected record's already visible short-text fields. "
                "Keep the generic view title separate; no duplicated sample value, extra fixture/storage field or read. "
                "Do not refer to record values from another view, an arbitrary path or a title of a fixture copy. "
                "The source command identity remains exact; its other-locale display label may be translated separately.")
    return guidance


def _region(identity, role, priority, scroll, minimum=None, preferred=None, maximum=None, grow=0, compact="stack"):
    return {"id": identity, "role": role, "priority": priority, "scroll": scroll,
            "wide": "pane", "compact": compact, "min_px": minimum, "preferred_px": preferred, "max_px": maximum, "grow": grow}


def _surface_plan_refs(context):
    from .semantic_activity import activity_text_slots, moment_members, field_value_identity
    candidate = context["design_candidate"]
    rows = candidate["surface_plan"]
    surfaces = {"surface:" + row["id"]: row for row in rows}
    if len(surfaces) != len(rows):
        raise ValueError("Activity design surface identities must be distinct")
    caps = {row["capability_ref"] for row in rows}
    if caps != set(context["capability_refs"]) or caps != set(context.get("functional_surface_refs") or []):
        raise ValueError("Activity design capability projection differs from its declared surfaces")
    activity = context["layout"].get("activity")
    if not activity or activity["header_region_ref"] != "toolbar" or activity["focus_region_ref"] != "result":
        raise ValueError("Activity design needs its exact goal and primary result")
    chats = {ref for ref, row in surfaces.items() if row["capability_ref"] == "ui.chat"}
    dialogue = {ref for ref, row in surfaces.items() if row["region_role"] == "dialogue"}
    if chats != dialogue or len(chats) > 1 or (next(iter(chats), None) != activity["companion_ref"]):
        raise ValueError("The single optional dialogue companion must be an exact planned chat")
    result_refs = {ref for ref, row in surfaces.items() if row["region_role"] == "result"}
    if "view_plan" in candidate:
        view_rows = candidate["view_plan"]
        views = {"view:" + row["id"]: row for row in view_rows}
        if len(views) != len(view_rows):
            raise ValueError("Activity design view identities must be distinct")
        if not any(row["role"] == "collection" for row in view_rows):
            raise ValueError("Resource-backed activity requires at least one planned collection")
        # An editor with its own modal command context is not a second inline
        # focal owner. Exact opener/command reachability is checked by ordinary
        # resource admission when the candidate fills those ports.
        result_refs.update(ref for ref, row in views.items() if row["surface"] == "inline")
    groups = (context["layout"].get("workspace") or {}).get("groups") or []
    group_ids, grouped = set(), set()
    for group in groups:
        identity = "group:" + group["id"]
        members = [entry["ref"] for entry in group["members"]]
        if identity in group_ids or group["region_ref"] != "result" or not members or len(set(members)) != len(members) or not set(members) <= result_refs or grouped.intersection(members):
            raise ValueError("Activity design group must own unique result members")
        group_ids.add(identity)
        grouped.update(members)
    assigned = [ref for moment in activity["moments"] for _, part in moment_members(moment) for ref in part]
    expected = (result_refs - grouped) | group_ids
    if len(set(assigned)) != len(assigned) or set(assigned) != expected:
        raise ValueError("Every planned result owner needs exactly one activity moment role")
    for _, _, text in activity_text_slots(activity):
        for parameter in text.get("parameters") or ():
            surface = surfaces.get(parameter["surface_ref"])
            if surface is None:
                raise ValueError("Activity message references an unplanned surface")
            allowed = {"title"}
            if surface["capability_ref"] == "static.markdown": allowed.add("fixture.text")
            if surface["capability_ref"] == "visual.metricTile": allowed.update(("fixture.label", "fixture.value"))
            if (parameter["field"] not in allowed and not (surface["capability_ref"]=="item.details"
                    and field_value_identity(parameter["field"]) is not None)):
                raise ValueError("Activity message parameter is not a planned scalar port")
    expected_geometry = {"region_refs": ["dialogue"] if chats else [], "viewport_refs": [
        ref for ref, row in surfaces.items() if row["capability_ref"] == "visual.workspacePreview"]}
    actual_geometry = activity.get("geometry")
    if any(expected_geometry.values()) and actual_geometry != expected_geometry:
        raise ValueError("Activity design lost the Core-owned adjustable geometry projection")
    if not any(expected_geometry.values()) and actual_geometry is not None:
        raise ValueError("Activity design has geometry without an existing adjustable target")
    literals = candidate.get("display_literals") or []
    if len({row["source_ref"] for row in literals}) != len(literals):
        raise ValueError("Activity display literals need distinct source identities")
    for literal in literals:
        surface = surfaces.get(literal["surface_ref"]) or {}
        if (surface.get("capability_ref") not in {"ui.list","ui.list.summary"} or surface.get("region_role") != "result"
                or literal["clause_id"] not in surface.get("source_clause_refs", [])):
            raise ValueError("Activity display literals require their exact planned collection owner")


def _display_literals(statement, source_digest, surface_plan):
    from .source_literals import source_literal_inventory
    result = []
    for row in source_literal_inventory(statement,source_digest).get("display_label_lists") or ():
        matching = [surface for surface in surface_plan if surface["capability_ref"] in {"ui.list","ui.list.summary"}
                    and surface["region_role"] == "result" and row["clause_id"] in surface["source_clause_refs"]]
        if len(matching) != 1:
            raise ValueError("Explicit sample display names need one unambiguous planned inspection collection")
        result.append({"source_ref":row["id"],"clause_id":row["clause_id"], "locale":row["locale"],
                       "values":row["values"], "surface_ref":"surface:"+matching[0]["id"]})
    return result


def validate_design_source(context, intent):
    candidate=context["design_candidate"]
    if (candidate["source_digest"] != intent["digest"]
            or (candidate.get("display_literals") or []) != _display_literals(
                intent["statement"],intent["digest"],candidate["surface_plan"])):
        raise ValueError("Activity design proposal belongs to a different source or display evidence")
    from .activity_required_notice import verify_required_guidance
    verify_required_guidance(context, intent)
    if "view_plan" in candidate:
        from .task_spec import source_clauses
        clauses = {row["id"] for row in source_clauses(intent["statement"])}
        if any(not set(row["source_clause_refs"]) <= clauses for row in (*candidate["view_plan"], *candidate["surface_plan"])):
            raise ValueError("Activity view/surface plan requires its exact source clause identities")


def validate_admitted_context(context):
    candidate = context["design_candidate"]
    if candidate["proposal_ref"] != "activity-design:" + candidate["proposal_digest"][7:31]:
        raise ValueError("Activity design proposal identity does not match its digest")
    if context.get("surface") != "workspace" or context.get("initial_selection") is not None:
        raise ValueError("Proposed activity design requires a workspace without a presumed record selection")
    if "view_plan" in candidate:
        activity = context["layout"].get("activity") or {}
        if (context.get("functional_only") or candidate.get("candidate_layout_mode") != CORE_LAYOUT_MODE
                or activity.get("kind") != "focus" or activity.get("observation") is not None):
            raise ValueError("Resource-backed activity requires the Core-owned single focus profile")
    elif not context.get("functional_only"):
        raise ValueError("Observation-only activity design requires a fixture observation workspace")
    # Proposal copy is not a second source of accepted requirements.
    if context.get("acceptance"):
        raise ValueError("Activity proposal cannot manufacture acceptance criteria")
    _surface_plan_refs(context)


def resolve_design_selection(task, proposal, contract, *, mutation):
    """Select a presentation branch only after ordinary source admission.

    A failed branch is a refusal, not permission to retry a weaker grammar.
    The typed receipt is presentation provenance; it does not add facts.
    """
    profile = task["activity_design_profile"]
    selection = None
    if profile == PROFILE_AUTO:
        from .source_literals import literal_inventory
        authority = task["authority"]
        if (contract.get("previous_digest") or task.get("reviewed_interface_context")
                or authority.get("runtime_scope") != "prototype"
                or authority.get("external_effects") == "allowed" or authority.get("destructive_effects") == "allowed"):
            raise ValueError("Automatic activity selection requires fresh Prototype source without retained design or external/destructive authority")
        kind = proposal["kind"]
        selected_profile = AUTO_PROFILES[kind]
        inner = proposal["proposal"]
        grounded_records = bool(contract["facts"] or literal_inventory(task)["atoms"])
        grounded_effects = bool(mutation or contract["transitions"])
        if kind == "observation" and (grounded_records or grounded_effects):
            raise ValueError("Observation design cannot replace source record facts, record literals or required effects")
        if kind == "resource" and not (grounded_records or grounded_effects):
            raise ValueError("A resource-backed focus needs grounded records or a requested operation, not display-only information")
        selection = {"profile":PROFILE_AUTO, "kind":kind, "selected_profile":selected_profile,
                     "selection_digest":digest(proposal), "design_proposal_digest":digest(inner) if inner is not None else None}
        if kind == "ordinary":
            return None, {}, selection
        task = {**task, "activity_design_profile":selected_profile}
        proposal, profile = inner, selected_profile
    if mutation and profile not in RESOURCE_PROFILES:
        raise ValueError("Observation authoring cannot replace a requested mutation or unspecified operation")
    context, knowledge = compile_design(task, proposal)
    if profile == PROFILE_V5:
        from .activity_required_notice import plan_required_guidance
        if guidance := plan_required_guidance(context, contract):
            context["design_candidate"]["required_guidance"] = guidance
    if mutation and not any(row["role"] == "editor" for row in context["design_candidate"].get("view_plan", [])):
        raise ValueError("A source-required resource operation needs its exact planned editor context")
    return context, knowledge, selection


def validate_selection_receipt(brief):
    """Check retained branch/context coherence, not model-provided authority."""
    contract = (brief or {}).get("task_contract") or {}
    selection = contract.get("activity_design_selection")
    if selection is None:
        return None
    if not isinstance(selection, Mapping):
        raise ValueError("Automatic activity selection receipt has invalid shape")
    kind = selection.get("kind")
    if (selection.get("profile") != PROFILE_AUTO or kind not in AUTO_PROFILES
            or selection.get("selected_profile") != AUTO_PROFILES[kind]):
        raise ValueError("Automatic activity selection receipt has incompatible branch identity")
    context = (brief or {}).get("interface_context")
    if kind == "ordinary":
        if context is not None or selection.get("design_proposal_digest") is not None:
            raise ValueError("Ordinary composition cannot acquire a separate admitted activity design")
    else:
        design = (context or {}).get("design_candidate") or {}
        resource = kind == "resource"
        if ((context or {}).get("authority") != "admitted_prototype_design"
                or design.get("source_digest") != contract["source"]["digest"]
                or design.get("proposal_digest") != selection.get("design_proposal_digest")
                or design.get("candidate_layout_mode") != CORE_LAYOUT_MODE
                or ("view_plan" in design) != resource
                or (design.get("record_copy_mode") == "selected_record_v1") != resource):
            raise ValueError("Automatic activity selection receipt and admitted design disagree")
    return selection


def compile_design(task: Mapping[str, Any], proposal: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Admit structure and evidence, then deterministically select the layout."""
    Draft202012Validator(proposal_contract(task)).validate(proposal)
    if task.get("activity_design_profile") not in PROFILES - {PROFILE_AUTO} or task.get("reviewed_interface_context"):
        raise ValueError("Fresh activity design requires its explicit authoring profile")
    authority = task.get("authority", {})
    if (authority.get("runtime_scope") != "prototype" or authority.get("external_effects") == "allowed"
            or authority.get("destructive_effects") == "allowed"):
        raise ValueError("Activity design is restricted to the Prototype scope")
    # The model's quote must remain the exact user's value. No actor inference
    # is promoted to application knowledge by a successful composition.
    text_by_ref = {row["id"]: row["text"] for row in task["clauses"]}
    knowledge = {}
    for field, target in (("audience", "actors"), ("outcome", "outcome")):
        if row := proposal.get(field):
            source = text_by_ref.get(row["clause_id"], "")
            quote = row["quote"]
            if not quote.strip() or source.count(quote) != 1:
                raise ValueError("Activity knowledge must use an exact unique source quote")
            knowledge[target] = {"state": "known", "value": quote, "evidence": [task["source"]["intent_ref"] + "/" + row["clause_id"]], "confidence": 1.0}
    rows = copy.deepcopy(proposal["surface_plan"])
    resource_focus = task["activity_design_profile"] in RESOURCE_PROFILES
    view_rows = copy.deepcopy(proposal["view_plan"]) if resource_focus else []
    display_literals = _display_literals(task["source"]["statement"],task["source"]["digest"],rows)
    activity = copy.deepcopy(proposal["activity"])
    if task["activity_design_profile"] in OBSERVATION_ONLY_PROFILES and any(not moment["focal_refs"] for moment in activity["moments"]):
        activity["deferred_content"]="navigation_only"
    companion = any(row["region_role"] == "dialogue" for row in rows)
    inspector = any(row["region_role"] == "inspector" for row in rows)
    regions = [_region("toolbar", "toolbar", 85, "none"), _region("result", "main", 100, "region", 300, 760, grow=1)]
    if companion:
        regions.append(_region("dialogue", "detail", 60, "region", 280, 360, 680))
    if inspector:
        regions.append(_region("inspector", "inspector", 45, "region", 240, 300, compact="sheet"))
    default_regions = [row["id"] for row in regions if row["id"] != "inspector"]
    mode = None
    if inspector:
        mode = {"region_ref": "toolbar", "initial_mode": "basic", "modes": [
            {"id": "basic", "label": {"en": "Basic", "ru": "Основной"}, "region_refs": default_regions},
            {"id": "pro", "label": {"en": "Pro", "ru": "Pro"}, "region_refs": [row["id"] for row in regions]}]}
    peers = {"id": "activity-work", "default_region_ref": "result", "members": [
        {"region_ref": "result", "label": {"en": "Your work", "ru": "Ваша работа"}},
        {"region_ref": "dialogue", "label": {"en": "Discussion", "ru": "Диалог"}}]} if companion else None
    groups = [{"id": row["id"], "region_ref": "result", "title": copy.deepcopy(row["title"]), "layout": row["layout"],
               "gap": "md", "columns": row["columns"], "expanded": row["expanded"],
               "members": [{"ref":ref, "slot":"body"} for ref in (row["member_refs"] if resource_focus
                           else ["surface:" + ref for ref in row["surface_ids"]])]} for row in proposal["groups"]]
    geometry = {"region_refs": ["dialogue"] if companion else [], "viewport_refs": [
        "surface:" + row["id"] for row in rows if row["capability_ref"] == "visual.workspacePreview"]}
    if any(geometry.values()): activity["geometry"] = geometry
    proposal_digest = digest(proposal)
    capabilities = sorted({row["capability_ref"] for row in rows})
    context = {"schema": "adaos.builder.interface_context.v1", "authority": "admitted_prototype_design", "surface": "workspace",
        "viewports": [{"id":"wide", "viewport_width_px":1440, "shell_reserved_px":0,"page_gutter_px":16,"usable_width_px":1408,"region_gap_px":8},
                      {"id":"compact","viewport_width_px":390,"shell_reserved_px":0,"page_gutter_px":12,"usable_width_px":366,"region_gap_px":6}],
        "layout": {"pattern":"workbench", "density":"comfortable", "content_width":"fluid", "scroll":"regions", "regions":regions,
                   **({"workspace":{"mode_switcher":mode,"groups":groups,"compact_peers":peers}} if mode or groups or peers else {}),
                   "activity":activity},
        "initial_selection":None,"capability_refs":capabilities,"acceptance":[],
        **({"functional_only":True} if not resource_focus else {}),
        **({"functional_surface_refs":capabilities} if capabilities else {}),
        "design_candidate": {"schema": CANDIDATE_SCHEMA,"source_digest":task["source"]["digest"],"proposal_digest":proposal_digest,
                             "proposal_ref":"activity-design:"+proposal_digest[7:31],"review_state":"proposal","surface_plan":rows,
                             **({"view_plan":view_rows} if resource_focus else {}),
                             **({"record_copy_mode":"selected_record_v1"} if task["activity_design_profile"] == PROFILE_RESOURCE_V2 else {}),
                             **({"candidate_layout_mode":CORE_LAYOUT_MODE} if task["activity_design_profile"] in CORE_LAYOUT_PROFILES else {}),
                             **({"display_literals":display_literals} if display_literals else {})}}
    from adaos.services.builder_intent import _validated_interface_context
    return _validated_interface_context(context), knowledge


def core_owns_candidate_layout(brief):
    context=(brief or {}).get("interface_context") or {}
    return (context.get("authority")=="admitted_prototype_design"
            and (context.get("design_candidate") or {}).get("candidate_layout_mode")==CORE_LAYOUT_MODE)


def project_candidate_layout_contract(contract, brief):
    """The second model fills semantic ports; it does not recopy Core layout."""
    if not core_owns_candidate_layout(brief):
        return
    context = brief["interface_context"]
    plan = context["design_candidate"].get("view_plan")
    if plan is not None:
        _project_resource_candidate_contract(contract, context)
    contract["properties"].pop("layout")
    contract["required"].remove("layout")
    available=contract.pop("$defs")
    reachable=set()
    def visit(node):
        if isinstance(node,Mapping):
            ref=node.get("$ref")
            if isinstance(ref,str) and ref.startswith("#/$defs/"):
                key=ref.removeprefix("#/$defs/")
                if key not in reachable:
                    reachable.add(key)
                    visit(available[key])
            for value in node.values(): visit(value)
        elif isinstance(node,list):
            for value in node: visit(value)
    visit(contract)
    contract["$defs"]={key:value for key,value in available.items() if key in reachable}


def _project_resource_candidate_contract(contract, context):
    """Close the fresh resource wire over already planned view identities.

    Do not constrain record values or invent commands from the presentation
    plan. Keep all ordinary source/coverage/command schemas and checks.
    """
    plan = context["design_candidate"]["view_plan"]
    definitions = contract["$defs"]
    original = definitions["view"]
    restricted = []
    for variant in original.get("anyOf", [original]):
        properties = variant["properties"]
        roles = properties["role"]["enum"]
        surfaces = properties["surface"]["enum"]
        for role in roles:
            for surface in surfaces:
                ids = [row["id"] for row in plan if row["role"] == role and row["surface"] == surface]
                if not ids:
                    continue
                branch = copy.deepcopy(variant)
                branch["properties"].update(id={"type": "string", "enum": ids},
                    role={"type": "string", "enum": [role]}, surface={"type": "string", "enum": [surface]},
                    region_role={"type": "string", "enum": ["result"]}, section={"type": "null"})
                restricted.append(branch)
    definitions["view"] = {"anyOf": restricted}
    contract["properties"]["views"].update(minItems=len(plan), maxItems=len(plan))
    count = len(context["design_candidate"]["surface_plan"])
    contract["properties"]["capability_surfaces"].update(minItems=count, maxItems=count)
    editors = [row["id"] for row in plan if row["role"] == "editor"]
    if editors:
        for key in ("command", "sourceTransitionCommand"):
            if key in definitions:
                definitions[key]["properties"]["view_ref"] = {"type": "string", "enum": editors}
    else:
        # No unplanned technical editor may be introduced by a constructor.
        # Independent TaskSpec coverage will refuse an omitted required effect.
        contract["properties"]["commands"]["maxItems"] = 0


def planned_view_findings(document, context, *, wire=False):
    plan = (context.get("design_candidate") or {}).get("view_plan")
    if context.get("authority") != "admitted_prototype_design" or plan is None:
        return []
    expected = {(row["id"], row["role"], row["surface"], "result") for row in plan}
    rows = document.get("views")
    def signature(row):
        return (row.get("id"), row.get("role"), row.get("surface", None if wire else "inline"), row.get("region_role"))
    # This pre-normalization guard also prevents normalization or a technical
    # constructor from making an unplanned view look like a declared port.
    exact = isinstance(rows, list) and len(rows) == len(plan) and all(
        isinstance(row, Mapping) and row.get("section") is None
        and all(isinstance(part, str) for part in signature(row)) for row in rows)
    if not exact or {signature(row) for row in rows} != expected:
        return [{"code": "semantic.activity_design_view_plan_changed", "path": "$.views",
                 "detail": "Candidate must preserve every exact planned resource view identity, role and inline/modal placement in the result region", "semantic_refs": []}]
    editors = {row["id"] for row in plan if row["role"] == "editor"}
    commands = document.get("commands")
    for command in commands if isinstance(commands, list) else ():
        if isinstance(command, Mapping) and command.get("view_ref") not in editors:
            return [{"code": "semantic.activity_design_command_context_changed", "path": "$.commands",
                     "detail": "Commands must use an exact planned editor context; no unplanned derived view", "semantic_refs": []}]
    return []


def bind_candidate_layout(candidate, brief):
    """Attach the exact admitted compiler-owned field, never a model value."""
    from .semantic_prototype import SemanticPrototypeValidationError
    try:
        selection = validate_selection_receipt(brief)
    except (ValueError, KeyError, TypeError) as error:
        raise SemanticPrototypeValidationError([{"code":"semantic.activity_selection_conflict","path":"$.layout",
            "detail":"Candidate requires the exact retained automatic activity branch"}]) from error
    layout = candidate.get("layout")
    if selection and selection["kind"] == "ordinary" and isinstance(layout, Mapping) and layout.get("activity") is not None:
        raise SemanticPrototypeValidationError([{"code":"semantic.activity_selection_conflict","path":"$.layout.activity",
            "detail":"The ordinary branch has no admitted activity design to introduce on the second wire"}])
    if not core_owns_candidate_layout(brief):
        return candidate, []
    from .task_spec import verify_identity
    try:
        verify_identity(brief,id_key="brief_id",prefix="brief:")
        validate_design_source(brief["interface_context"],brief["task_contract"]["source"])
    except (ValueError,KeyError,TypeError) as error:
        raise SemanticPrototypeValidationError([{"code":"semantic.activity_layout_source_conflict","path":"$.layout",
            "detail":"Core-owned layout requires its exact admitted source identity"}]) from error
    if ("layout" in candidate or candidate.get("schema")!="adaos.builder.semantic_prototype_candidate.v2"
            or "preserve_baseline" in candidate):
        raise SemanticPrototypeValidationError([{"code":"semantic.activity_layout_wire_authority_conflict",
            "path":"$.layout","detail":"This admitted activity profile binds layout in Core; the model candidate must omit it"}])
    if findings := planned_view_findings(candidate, brief["interface_context"], wire=True):
        raise SemanticPrototypeValidationError(findings)
    layout=copy.deepcopy(brief["interface_context"]["layout"])
    return {**candidate,"layout":layout}, [{"kind":"core_owned_activity_layout","from":"omitted_on_provider_wire",
        "to":digest(layout),"target":"$.layout"}]


def planned_surface_findings(document, context):
    """The model may fill existing fixture ports, never change the plan's owners."""
    if context.get("authority") != "admitted_prototype_design":
        return []
    expected = {row["id"]: (row["capability_ref"], row["region_role"], "fixture") for row in context["design_candidate"]["surface_plan"]}
    actual = {row["id"]: (row["capability_ref"], row["region_role"], row.get("binding_mode")) for row in document.get("capability_surfaces") or ()}
    if expected != actual:
        return [{"code":"semantic.activity_design_surface_plan_changed","path":"$.capability_surfaces",
                 "detail":"Candidate must preserve the exact source-bound activity proposal surface IDs, capability families and roles", "semantic_refs":[]}]
    surfaces={"surface:"+row["id"]:row for row in document["capability_surfaces"]}
    findings=[]
    for literal in context["design_candidate"].get("display_literals") or ():
        items=surfaces[literal["surface_ref"]]["fixture"]["items"]
        observed=[item["title"].get(literal["locale"]) for item in items]
        if len(observed)!=len(literal["values"]) or set(observed)!=set(literal["values"]):
            findings.append({"code":"semantic.activity_display_literals_changed","path":"$.capability_surfaces",
                "detail":"The exact source-owned fixture display names differ from the declared collection values",
                "semantic_refs":[literal["surface_ref"]],"source_ref":literal["source_ref"]})
    return findings
