"""Independent raw-source activity authoring probes.

Unlike the reviewed-layout probes, these requests supply no widget IDs,
composition object, semantic candidate or renderer hints. The oracle is
declared separately before model execution and uses source-owned sample
facts; the model is free to choose identities and the admissible composition.
"""
from __future__ import annotations

from typing import Any

from adaos.services.builder_intent import capture_intent, compile_prototype_brief

from adaos.services.builder.activity_design_proposal import PROFILE, PROFILE_V1, PROFILE_V3, core_owns_candidate_layout
from adaos.services.builder.semantic_activity import activity_text_slots, moment_members


TASK_STATEMENTS = {
    "workshop": "\n".join((
        "Create an English and Russian local example workspace for volunteers preparing Riverside Seed Exchange. The goal is to know whether the room is ready before handoff.",
        "Three human moments have the labels Intake, Readiness, and Handoff. In the example Intake is completed and inspectable, Readiness is current and inspectable, Handoff is not started and unavailable. Intake shows a sample receipt for the received seed table.",
        "At Readiness, show inspectable sample checks with these exact English names: Seed inventory, Table signage, Handoff permission. Seed inventory is the current and eligible check with a packing receipt. Table signage is eligible but not current with a signage receipt. Handoff permission is neither current nor eligible and has no evidence. Initially inspect Seed inventory; inspecting another check never changes the current check.",
        "Packing is running while signage is completed. Show these as independent example observations, not one combined operation. Neither operation is really started here.",
        "Help the volunteer decide whether the results are ready for handoff. The external handoff decision is unavailable and unbound; no approval has been given.",
        "Keep an inline companion with two illustrative messages: a volunteer asks whether the seed exchange is ready; the assistant explains that packing is still running while signage is completed. Editing an unsent draft is local presentation state, not a new storage requirement.",
        "In Pro show diagnostics and a Preview placeholder with no selected version. The guidance about reviewing the event should use the already displayed event name as a contextual localized argument, separate from the reusable instruction.",
        "All of this is an observation-only fixture Prototype. No real owner commands, external effects, or destructive effects.",
    )),
    "builder": "\n".join((
        "Create an English and Russian example Builder workspace for Recipes and shopping, a family app to plan meals for a week and get one shopping list.",
        "The user should move through the five moments Idea, Prototype, Build, Try, Release. The agreed idea is inspectable; Prototype is current and inspectable; the subsequent moments are not started and unavailable.",
        "In Idea explain the audience and three intended outcomes: weekly menu, one updated shopping list, comfortable use on a phone. In Prototype let the person review illustrative meals and a sample shopping list. The exact meal names are Omelette with herbs, Rice with vegetables, Tomato salad; all three can be inspected, none is current, initially inspect Omelette with herbs. The data is a sample, not a computed list or a customer record.",
        "Explain the decision about the design near the result. It cannot be really accepted in this example. Build has not started. Try will be a separate private Beta on the user's desktop, not installed yet. Release later distinguishes private Stable, public Beta and public Stable; no edition is released.",
        "Keep an inline companion with two illustrative messages about the family menu and the sample design, and a local-only unsent draft. In Pro show diagnostics and a Preview placeholder with no selected version.",
        "The instruction to review the prototype uses the displayed project name as a localized argument. No actual application operations, external effects, destructive effects or owner commands; this is an observation-only fixture Prototype. Do not add storage or Automation for illustrative presentation data.",
    )),
    "pm": "\n".join((
        "Create an English and Russian local example product manager workspace for a conference interpretation service. The purpose is to bring independent work together for the first qualified user, not to claim revenue.",
        "There is one focus on reviewing independent results, not a linear journey. Builder is running; Site Studio is ready for review; Video marketing is optional and unbound. Show all three in an inspectable collection with these exact English names. Builder is current and eligible with multilingual workflow evidence; Site Studio is eligible but not current with offer and contact evidence; Video marketing is neither current nor eligible and has no evidence. Initially inspect Builder; inspecting Site Studio never changes which executor is current.",
        "Builder and Site Studio are independent parallel observations, respectively running and completed. Review them against their own evidence, not a combined operation. The external acceptance decision is unavailable and unbound; no claim of payment, acceptance or publication.",
        "Keep an inline companion with two illustrative messages about the first-user demo and independent executor work, and a local-only unsent draft. Use the existing displayed project name as a localized contextual argument in the review guidance. All data is illustrative.",
        "This is an observation-only fixture Prototype. No actual executor actions, external effects, destructive effects, owner commands, payments or publication. Do not add storage or Automation for sample presentation data.",
    )),
}
TASK_STATEMENTS["builder_content"] = TASK_STATEMENTS["builder"] + "\n" + (
    "For the completed Idea moment, present three separately labelled read-only values: the application name Recipes and shopping, "
    "the audience For myself and my family, and the benefit Plan meals and make one shopping list. "
    "Below them present the three first-result criteria as a numbered read-only summary, not an inspectable or editable collection. "
    "Use concise labels Application name, For whom, and Benefit. The first results are weekly meal planning, an updated shopping list, and comfortable phone use. "
    "These are illustrative intention and review values, not records of a running business or test verdicts."
)
TASK_STATEMENTS["builder_fields"] = TASK_STATEMENTS["builder_content"] + "\n" + (
    "The Idea facts card has the generic English heading Your idea, distinct from the application name. "
    "The contextual prototype-review instruction must interpolate the existing Application name displayed value "
    "from those labelled read-only facts, not repeat that value in the card heading or the instruction template. "
    "Use the stable identity of the displayed application-name value; no additional record or data source is needed."
)


def raw_activity_task(name: str, project_ref: str):
    intent = capture_intent(TASK_STATEMENTS[name], locale="en", project_ref=project_ref,
        source={"kind":"chat", "ref":"native-raw-activity-qualification"},
        authority={"runtime_scope":"prototype","external_effects":"denied","destructive_effects":"denied"})
    return intent, compile_prototype_brief(intent)


# These facts are not the admitted model's plan. The oracle is independent
# of the names of semantic owners and checks their observed meaning instead.
EXPECTATIONS = {
    "workshop": {"moments": ["Intake","Readiness","Handoff"], "current":"Readiness",
        "moment_states":[("completed",True),("ready",True),("not_started",False)],
        "records":{"Seed inventory":(True,True),"Table signage":(False,True),"Handoff permission":(False,False)},
        "initial":"Seed inventory","followup":"Table signage","operations":[("packing","running"),("signage","completed")],
        "unbound_decision":True,"preview":True,"contextual_name":"Riverside Seed Exchange"},
    "builder": {"moments":["Idea","Prototype","Build","Try","Release"], "current":"Prototype",
        "moment_states":[("completed",True),("ready",True),("not_started",False),("not_started",False),("not_started",False)],
        "records":{"Omelette with herbs":(False,True),"Rice with vegetables":(False,True),"Tomato salad":(False,True)},
        "initial":"Omelette with herbs","followup":"Rice with vegetables","operations":[],
        "unbound_decision":False,"preview":True,"contextual_name":"Recipes and shopping"},
    "pm": {"moments":None,"current":None,"moment_states":None,
        "records":{"Builder":(True,True),"Site Studio":(False,True),"Video marketing":(False,False)},
        "initial":"Builder","followup":"Site Studio","operations":[("builder","running"),("site studio","completed")],
        "unbound_decision":True,"preview":False,"contextual_name":"conference interpretation service"},
}
EXPECTATIONS["builder_content"] = {**EXPECTATIONS["builder"],"structured":True}
EXPECTATIONS["builder_fields"] = {**EXPECTATIONS["builder_content"],"field_copy":True}


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def english(text):
    return text["en"] if "en" in text else text["translations"]["en"]


def proposed_activity_oracle(name: str, result: dict[str, Any], brief: dict[str, Any]):
    expected = EXPECTATIONS[name]
    document = result["semantic_document"]
    context = brief["interface_context"]
    candidate = context["design_candidate"]
    require(context["authority"] == "admitted_prototype_design" and candidate["review_state"] == "proposal"
            and candidate["source_digest"] == brief["intent_digest"], "No source-bound activity proposal remains")
    require(document["layout"] == context["layout"], "Candidate changed Core-owned layout")
    require(not any(document.get(key) for key in ("resources","views","commands","relationships","capability_gaps","automation_requirements")),
            "Illustrative observation gained effect authority or Automation debt")
    activity = document["layout"]["activity"]
    owners = {"surface:"+row["id"]:row for row in document["capability_surfaces"]}
    planned = {"surface:"+row["id"]:row for row in candidate["surface_plan"]}
    require(set(owners) == set(planned), "Missing/extra planned surface")
    require(all(row["binding_mode"] == "fixture" for row in owners.values()), "Observation became a runtime binding")
    moments = activity["moments"]
    if expected["moments"]:
        require(activity["kind"] == "journey" and [english(row["label"]) for row in moments] == expected["moments"], "Human journey changed")
        observation = activity["observation"]
        states = {row["moment_ref"]:row for row in observation["states"]}
        # The request fixes reachability and current identity, not a specific
        # readiness status of that moment. Its review may be ready, working,
        # waiting or explicitly unknown. Do not assert completion or failure.
        for moment, (status, eligible) in zip(moments, expected["moment_states"]):
            state = states[moment["id"]]
            require(state["eligible"] is eligible and (state["status"] == status or
                status == "ready" and state["status"] in {"working","waiting","unknown"}), "Moment observation changed")
        selected = next(row for row in moments if english(row["label"]) == expected["current"])
        require(observation["current_ref"] == selected["id"] == observation["initial_inspected_ref"], "Current and inspected moments changed")
    else:
        require(activity["kind"] == "focus" and len(moments) == 1 and activity["observation"] is None, "Invented sequential PM journey")
        selected = moments[0]
    require(selected["purpose"], "Person has no focal heading")
    chat = owners[activity["companion_ref"]]
    require(chat["capability_ref"] == "ui.chat" and chat["region_role"] == "dialogue" and
            [row["sender"] for row in chat["fixture"]["messages"]] == ["user","assistant"], "Illustrative discussion changed")
    geometry = activity.get("geometry") or {}
    require(geometry.get("region_refs") == ["dialogue"], "No independently adjustable companion")
    collections = [row for row in owners.values() if row["capability_ref"] == "ui.list" and
                   {english(item["title"]) for item in row["fixture"]["items"]} == set(expected["records"])]
    require(len(collections) == 1, "Expected exact inspection collection missing or ambiguous")
    collection = collections[0]
    records = {english(row["title"]):row for row in collection["fixture"]["items"]}
    for title, (current, eligible) in expected["records"].items():
        row = records[title]
        require((row["current"],row["eligible"]) == (current,eligible) and bool(row["evidence"]) == eligible,
                "Inspection observation/evidence changed for " + title)
    # The source specifies distinct local checks and their evidence, not
    # external record addresses. Do not demand invented references. The
    # canonical item identity, title and evidence suffice for exact local
    # inspection; any actual illustrative references must be distinct.
    require(len({row["id"] for row in records.values()}) == len(records), "Exact local inspection identities are not distinct")
    references=[row["reference"] for row in records.values() if row["reference"] is not None]
    require(len(set(references)) == len(references), "Claimed inspection references are not distinct")
    require(collection["fixture"]["initial_selection_ref"] == records[expected["initial"]]["id"], "Initial inspection changed")
    groups={"group:"+row["id"]:[item["ref"] for item in row["members"]]
            for row in (document["layout"].get("workspace") or {}).get("groups",[])}
    focal = set(ref for _,refs in moment_members(selected) for ref in refs)
    focal |= set(ref for group in focal & groups.keys() for ref in groups[group])
    require("surface:"+collection["id"] in focal, "Collection is not part of the person's current work")
    operations = [row for row in owners.values() if row["capability_ref"] == "feedback.taskProgress"]
    operation_ids = []
    operation_observations = []
    for title, status in expected["operations"]:
        matching = [row for row in operations if title in english(row["title"]).casefold() and row["fixture"]["status"] == status]
        require(len(matching) == 1 and "surface:"+matching[0]["id"] in focal, "Independent focal operation missing: " + title)
        operation_ids.append(matching[0]["fixture"]["id"])
        operation_observations.append({"surface_id":matching[0]["id"],"id":matching[0]["fixture"]["id"],"status":status})
    require(len(set(operation_ids)) == len(operation_ids), "Merged independent operation identities")
    unbound = None
    if expected["unbound_decision"]:
        decision = selected["decision"]
        require(decision is not None, "No human decision near the result")
        refs = set(decision["surface_refs"])
        refs |= set(ref for group in refs & groups.keys() for ref in groups[group])
        unknown = [row for ref,row in owners.items() if ref in refs and row["capability_ref"] == "feedback.taskProgress"
            and row["fixture"]["status"] == "unknown" and row["fixture"]["progress"] is None and not row["fixture"]["stages"]]
        require(len(unknown) == 1 and unknown[0]["fixture"]["id"] not in operation_ids
                and any("unavailable" in english(value).casefold() for value in
                        (unknown[0]["fixture"]["label"],unknown[0]["fixture"]["message"] or {"en":""})),
                "External decision falsely bound or merged with real work")
        unbound = {"surface_id":unknown[0]["id"],"id":unknown[0]["fixture"]["id"],"status":"unknown"}
    previews = [ref for ref,row in owners.items() if row["capability_ref"] == "visual.workspacePreview"]
    if expected["preview"]:
        require(len(previews) == 1 and owners[previews[0]]["fixture"] == {"status":"not_selected"}
                and previews == geometry["viewport_refs"] and owners[previews[0]]["region_role"] == "inspector", "Pro Preview is not an exact unbound placeholder")
    else:
        require(not previews, "Unrequested Preview")
    named_parameter = None
    for moment_ref,path,slot in activity_text_slots(activity):
        for parameter in slot.get("parameters") or []:
            value = owners[parameter["surface_ref"]]
            selector=parameter["field"]
            if selector.startswith("fixture.fields.") and selector.endswith(".value"):
                field_id=selector[len("fixture.fields."):-len(".value")]
                matches=[row for row in value["fixture"]["fields"] if row["id"]==field_id]
                require(len(matches)==1,"A message parameter did not resolve its stable displayed value")
                value=matches[0]["value"]
            else:
                for field in selector.split("."):
                    value = value[field]
            en=value.get("en", "") if isinstance(value,dict) else value
            if expected["contextual_name"].casefold() in str(en).casefold():
                named_parameter={"moment_ref":moment_ref,"path":path,"parameter":parameter,"value":value}
    require(named_parameter, "Context-specific name was embedded in UI copy rather than an existing localized argument")
    information=None
    if expected.get("structured"):
        idea=moments[0]
        idea_refs=set(ref for _,refs in moment_members(idea) for ref in refs)
        idea_refs |= set(ref for group in idea_refs & groups.keys() for ref in groups[group])
        fields=[owners[ref] for ref in idea_refs if ref in owners and owners[ref]["capability_ref"]=="item.details"]
        summaries=[owners[ref] for ref in idea_refs if ref in owners and owners[ref]["capability_ref"]=="ui.list.summary"]
        require(len(fields)==len(summaries)==1,"Idea is not expressed through separate typed fields and read-only criteria")
        values={english(row["label"]):row["value"] for row in fields[0]["fixture"]["fields"]}
        required_values={"Application name":"Recipes and shopping","For whom":"For myself and my family","Benefit":"Plan meals and make one shopping list"}
        require(set(values)==set(required_values) and all((english(value) if isinstance(value,dict) else value)==required_values[key]
                for key,value in values.items()),"Exact labelled intention values changed")
        rows=summaries[0]["fixture"]["items"]
        require(summaries[0]["numbered"] is True and len(rows)==3 and not any(row["badge"] for row in rows),
                "The intended outcomes acquired a false verdict, selection, or count")
        captions=[english(row["title"]).casefold()+" "+english(row["subtitle"] or {"en":""}).casefold() for row in rows]
        require(any("meal" in text and ("week" in text or "weekly" in text) for text in captions)
                and any("shopping" in text for text in captions) and any("phone" in text for text in captions),"A first-result criterion disappeared")
        information={"moment":idea["id"],"fields":fields[0]["id"],"summary":summaries[0]["id"],
                     "values":fields[0]["fixture"]["fields"],"rows":rows}
        if expected.get("field_copy"):
            source=next(row for row in fields[0]["fixture"]["fields"] if english(row["label"])=="Application name")
            require(english(fields[0]["title"])=="Your idea"
                    and named_parameter["parameter"]["surface_ref"]=="surface:"+fields[0]["id"]
                    and named_parameter["parameter"]["field"]==f"fixture.fields.{source['id']}.value",
                    "Contextual instruction copied a label instead of referencing the exact displayed name value")
    return {"status":"passed","authoring_profile":PROFILE_V3 if expected.get("field_copy") else PROFILE if core_owns_candidate_layout(brief) else PROFILE_V1,"source_digest":candidate["source_digest"],
        "proposal_digest":candidate["proposal_digest"],"activity_kind":activity["kind"],"activity_id":activity["id"],
        "moments":[{"id":row["id"],"label":english(row["label"]),
                    **({"eligible":states[row["id"]]["eligible"],"status":states[row["id"]]["status"]} if expected["moments"] else {})}
                   for row in moments],"current_moment":selected["id"],
        "companion":chat["id"],"inspection":collection["id"],"initial":records[expected["initial"]]["id"],
        "followup":records[expected["followup"]]["id"],"records":records,
        "operations":operation_ids,"operation_observations":operation_observations,"unbound":unbound,
        "copy_witness":named_parameter,"preview":previews[0].split(":",1)[1] if previews else None,
        **({"information":information} if information else {}),
        "no_effects":True,"human_acceptance":False}
