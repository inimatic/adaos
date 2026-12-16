"""Independent raw-source activity authoring probes.

Unlike the reviewed-layout probes, these requests supply no widget IDs,
composition object, semantic candidate or renderer hints. The oracle is
declared separately before model execution and uses source-owned sample
facts; the model is free to choose identities and the admissible composition.
"""
from __future__ import annotations

from typing import Any

from adaos.services.builder_intent import capture_intent, compile_prototype_brief

from adaos.services.builder.activity_design_proposal import PROFILE, PROFILE_V1, PROFILE_V3, PROFILE_V4, PROFILE_RESOURCE, PROFILE_RESOURCE_V2, PROFILE_AUTO, core_owns_candidate_layout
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
TASK_STATEMENTS["builder_advice"] = TASK_STATEMENTS["builder_fields"] + "\n" + (
    "In Prototype keep the essential instruction that this is a Prototype on test data visible. "
    "Separately offer a supplemental tip that the person can revisit the Idea for the existing application name without changing current work. "
    "Use the existing displayed Application name value as a named localized argument in the tip, not repeated literal data. "
    "Do not put the essential test-data instruction in the tip, and give no optional advice for unavailable future moments."
)
TASK_STATEMENTS["loan_returns"] = "\n".join((
    "Create an English and Russian local Prototype for equipment returns. Volunteers need to review one loan and record its return.",
    "Show a collection of loans with title, borrower and status.",
    "Selecting a loan shows its details. Initially select L1. Selecting another loan is not a return.",
    "Loan L1: title Tripod, borrower Maya, status out.",
    "Loan L2: title Projector, borrower Leo, status out.",
    "Loan L3: title Microphone, borrower Alex, status returned.",
    'Provide a "Mark returned" command that changes status from out to returned for the selected loan only; preserve its title and borrower and every field of the other loans.',
    "A returned loan cannot be marked again. Verify that the changed status appears in the collection and the selected details.",
    "Keep an inline companion with two illustrative messages: a volunteer asks about a loan return and the assistant explains reviewing the loan before recording its return. An unsent draft is local presentation state, not a business record.",
    "This is an executable local Prototype on test records only. No external calls or destructive effects; no deletion.",
))
TASK_STATEMENTS["loan_returns_context"] = TASK_STATEMENTS["loan_returns"] + "\n" + "\n".join((
    "Use a localized review heading in the selected loan's Details. Compose a reusable message template with the selected record's existing title as a named display parameter. Keep the generic view label separate. Do not repeat any sample equipment name in the template or add a record field or second data source for this caption. When selection changes, the heading follows the exact selected title.",
    "Keep the return command inline next to the selected details. Display a Russian translation of the English source command name Mark returned. Preserve the exact original English label and the same field transition and existing precondition.",
))
TASK_STATEMENTS["independent_directories"] = "\n".join((
    "Create a compact English and Russian local reference directory for a community music centre. It has two independently browsable catalogs, Instruments and Rooms, in separate named sections. A user can open either catalog independently; there is no shared decision, guided sequence or conversation.",
    "Show Instruments with name and family.",
    "Instrument I1: name Piano, family Keyboard.",
    "Instrument I2: name Cello, family Strings.",
    "Show Rooms with label and seats.",
    "Room R1: label Cedar, seats 12.",
    "Room R2: label Willow, seats 8.",
    "Both are independent read-only collections. All example records are supplied above. No edit, record mutation, external call, destructive effect or Automation is requested.",
))


def expected_automatic_branch(name):
    if name == "independent_directories":
        return "ordinary"
    return "resource" if name in {"loan_returns", "loan_returns_context"} else "observation"


def raw_activity_task(name: str, project_ref: str):
    intent = capture_intent(TASK_STATEMENTS[name], locale="en", project_ref=project_ref,
        source={"kind":"chat", "ref":"native-raw-activity-qualification"},
        authority={"runtime_scope":"prototype","external_effects":"denied","destructive_effects":"denied"})
    return intent, compile_prototype_brief(intent)


def advisory_interpretation_oracle(brief):
    """Independent first-stage witness, not a generated candidate/owner effect."""
    context=brief["interface_context"];design=context["design_candidate"]
    activity=context["layout"]["activity"]
    require(context["authority"]=="admitted_prototype_design" and design["source_digest"]==brief["intent_digest"],
            "No exact source-bound advisory design")
    require(activity["kind"]=="journey" and all("advice" in row for row in activity["moments"]),"No explicit advisory moment grammar")
    current=next(row for row in activity["moments"] if row["id"]==activity["observation"]["current_ref"])
    require(english(current["label"])=="Prototype","Advice displaced the source current moment")
    require(current.get("guidance") and "test data" in english(current["guidance"]).casefold().replace("-"," "),
            "Essential test-data instruction was lost or moved")
    advice=current["advice"]
    require(advice and advice.get("kind")=="message" and "test data" not in english(advice).casefold()
            and "idea" in english(advice).casefold() and "recipes and shopping" not in english(advice).casefold(),
            "Advice is not a distinct contextual message about revisiting Idea")
    from adaos.services.builder.semantic_activity import field_value_identity
    origins={"surface:"+row["id"]:row for row in design["surface_plan"]}
    parameters=advice["parameters"]
    require(len(parameters)==1 and field_value_identity(parameters[0]["field"]) is not None
            and origins[parameters[0]["surface_ref"]]["capability_ref"]=="item.details",
            "Advice did not reserve the exact existing displayed field value")
    unavailable={row["moment_ref"] for row in activity["observation"]["states"] if not row["eligible"]}
    require(all(row["advice"] is None for row in activity["moments"] if row["id"] in unavailable),"An unavailable moment gained advice")
    require(not brief["task_contract"]["facts"] and not brief["task_contract"]["transitions"] and not brief["operations"],
            "Supplemental advice added business facts or effects")
    return {"status":"passed","authoring_profile":PROFILE_V4,"source_digest":design["source_digest"],
            "proposal_digest":design["proposal_digest"],"current_moment":current["id"],"guidance":current["guidance"],
            "advice":advice,"parameter_owner":origins[parameters[0]["surface_ref"]],"unavailable":sorted(unavailable),
            "candidate_submitted":False,"human_acceptance":False,"production_publication":False}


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


def retained_compiler_payload(previous, current):
    """Compare exact artifacts/semantic receipts across an additive catalog.

    Capability validation is independently re-run against the current catalog.
    A new unrelated renderer port may change only that catalog's identity,
    not a finding, semantic family, retained source or any compiled artifact.
    Never rewrite either retained result to pretend they used one catalog.
    """
    catalog_digests=[]
    stripped=[]
    for result in (previous,current):
        validation=dict(result["validation"])
        catalog=validation.pop("catalog_digest",None)
        require(validation.get("ok") is True and isinstance(catalog,str) and catalog.startswith("sha256:")
                and len(catalog)==71,"Retained source lacks exact capability validation")
        catalog_digests.append(catalog)
        stripped.append({**result,"validation":validation})
    require(stripped[0]==stripped[1],"Retained primary no longer recompiles to the exact authored payload and findings")
    return {"authored_payload_exact":True,"validation_findings_exact":True,
            "previous_catalog_digest":catalog_digests[0],"current_catalog_digest":catalog_digests[1]}


def english(text):
    return text["en"] if "en" in text else text["translations"]["en"]


def resource_activity_oracle(result, brief, *, contextual=False):
    """Independent task oracle; identities/layout choices come from the model.

    This verifies source-owned record tuples and the one local transition,
    not just the existence of an editor or claimed requirement bindings.
    Browser execution of the transition is a separate gate.
    """
    document = result["semantic_document"]
    context = brief["interface_context"]
    candidate = context["design_candidate"]
    require(context["authority"] == "admitted_prototype_design" and candidate["review_state"] == "proposal"
            and candidate["source_digest"] == brief["intent_digest"] and "view_plan" in candidate,
            "No exact source-bound resource proposal")
    require(document["layout"] == context["layout"] and not context.get("functional_only"), "Resource activity lost the planned layout")
    activity = document["layout"]["activity"]
    require(activity["kind"] == "focus" and len(activity["moments"]) == 1 and activity["observation"] is None,
            "The return desk gained an invented process/history")
    require(len(document["resources"]) == 1 and len(document["commands"]) == 1
            and not any(document.get(key) for key in ("relationships", "capability_gaps", "automation_requirements")),
            "Unrequested owner/effect/Automation added to the return task")
    [resource] = document["resources"]
    [command] = document["commands"]
    expected = {"L1": {"title":"Tripod", "borrower":"Maya", "status":"out"},
                "L2": {"title":"Projector", "borrower":"Leo", "status":"out"},
                "L3": {"title":"Microphone", "borrower":"Alex", "status":"returned"}}
    require(len(resource["records"]) == len(expected), "Wrong exact record set")
    field_refs = {}
    for field in ("title", "borrower", "status"):
        values = sorted(row[field] for row in expected.values())
        matches = [item["id"] for item in resource["fields"] if
                   sorted(str(row.get(item["id"])) for row in resource["records"]) == values]
        require(len(matches) == 1, "Source record field missing/ambiguous: " + field)
        field_refs[field] = matches[0]
    records = {}
    for identity, values in expected.items():
        matches = [row for row in resource["records"] if all(row.get(field_refs[field]) == value for field, value in values.items())]
        require(len(matches) == 1, "Fixture subject association changed: " + identity)
        records[identity] = matches[0]
    require(command["kind"] == "transition" and english(command["label"]) == "Mark returned"
            and command["fixed_values"] == {field_refs["status"]: "returned"} and command["input_field_refs"] == [],
            "Command does not preserve exact requested local transition")
    require(resource.get("read_only_when") == {"field_ref": field_refs["status"], "operator": "not_equals", "value": "out"},
            "Repeat return is not enforced on the stored record")
    views = {row["id"]: row for row in document["views"]}
    collection = [row for row in views.values() if row["role"] == "collection" and row["resource_ref"] == resource["id"]]
    details = [row for row in views.values() if row["role"] == "details" and row["resource_ref"] == resource["id"]]
    require(len(collection) == len(details) == 1 and command["view_ref"] in views, "Exact collection/details/editor realization missing")
    collection, details, editor = collection[0], details[0], views[command["view_ref"]]
    require(editor["role"] == "editor" and editor["resource_ref"] == resource["id"] and editor.get("surface") in {"inline", "modal"},
            "Transition uses a different semantic owner")
    require(all(set(field_refs.values()) <= set(view["field_refs"]) for view in (collection, details)), "Requested source facts are not visible")
    require((collection.get("selection") or {}).get("mode") == "single" and
            (collection.get("selection") or {}).get("row_activation") in {"select", "open_details"}
            and collection.get("initial_selection_id") == records["L1"]["id"], "Initial/selected loan inspection changed")
    groups = {"group:" + row["id"]: [item["ref"] for item in row["members"]]
              for row in (document["layout"].get("workspace") or {}).get("groups", [])}
    focus = set(ref for _, refs in moment_members(activity["moments"][0]) for ref in refs)
    focus |= {ref for group in focus & groups.keys() for ref in groups[group]}
    require({"view:"+collection["id"], "view:"+details["id"]} <= focus, "The real collection/details are not focal work")
    if editor["surface"] == "inline":
        require("view:"+editor["id"] in focus, "Inline decision is outside the current work")
    owners = {"surface:"+row["id"]: row for row in document["capability_surfaces"]}
    chat = owners[activity["companion_ref"]]
    require(chat["capability_ref"] == "ui.chat" and chat["binding_mode"] == "fixture" and chat["region_role"] == "dialogue"
            and [row["sender"] for row in chat["fixture"]["messages"]] == ["user", "assistant"], "Companion is not the requested independent history")
    require(activity.get("geometry", {}).get("region_refs") == ["dialogue"], "Missing adjustable companion")
    require(result["task_acceptance"]["static_status"] == "passed" and len(result["prototype_resources"]) == 1,
            "Ordinary resource/TaskSpec acceptance missing")
    copy_witness = None
    if contextual:
        from adaos.services.builder.semantic_activity import message_placeholders_match
        message = details.get("record_title") or {}
        require(candidate.get("record_copy_mode") == "selected_record_v1" and message
                and message["key"] == f"view.{details['id']}.record_title"
                and len(message["parameters"]) == 1 and message["parameters"][0]["field_ref"] == field_refs["title"]
                and message_placeholders_match(message["translations"], message["parameters"]),
                "The review heading does not use its exact existing selected title value")
        require(all(token.casefold() not in text.casefold() for token in ("Tripod","Projector","Microphone")
                    for text in (*message["translations"].values(),english(details["title"]))),
                "The contextual template or generic title duplicated a sample record value")
        require(editor["surface"] == "inline" and command["label"].get("ru") != command["label"].get("en")
                and any("а" <= ch.casefold() <= "я" for ch in command["label"].get("ru", "")),
                "The explicit inline command did not retain independent Russian presentation copy")
        copy_witness={"view_id":details["id"],**message}
    # The provider resource type and command ID are retained for the browser
    # to observe real local records, not to call a synthetic mutation route.
    return {"status":"passed", "authoring_profile":PROFILE_RESOURCE_V2 if contextual else PROFILE_RESOURCE, "source_digest":candidate["source_digest"],
            "proposal_digest":candidate["proposal_digest"], "activity_id":activity["id"], "activity_kind":"focus",
            "current_moment":activity["moments"][0]["id"], "companion":chat["id"],
            "collection":collection["id"], "details":details["id"], "editor":editor["id"], "editor_surface":editor["surface"],
            "resource_ref":resource["id"], "resource_type":result["prototype_resources"][0]["resource_type"],
            "command": command["id"], "command_label":command["label"], "exposure":command["exposure"],
            "fields":field_refs, "records":records, "no_external_effects":True, "human_acceptance":False,
            "actual_local_transition_observed":False,
            **({"record_copy_witness":copy_witness} if copy_witness else {})}


def _ordinary_directories_oracle(result, brief):
    """Two independent conventional record catalogs, no artificial activity."""
    doc = result["semantic_document"]
    require("interface_context" not in brief and not (doc.get("layout") or {}).get("activity"),
            "The independent catalogs acquired an artificial activity layout")
    require(len(doc["resources"]) == 2 and len(doc["views"]) == 2 and not any(doc.get(key) for key in
        ("commands", "relationships", "automation_requirements", "capability_gaps", "capability_surfaces")),
        "The ordinary catalogs changed owners or gained unrequested authority")
    expected = {"I1":{"name":"Piano","family":"Keyboard"},"I2":{"name":"Cello","family":"Strings"},
                "R1":{"label":"Cedar","seats":12},"R2":{"label":"Willow","seats":8}}
    collections = {}
    actual = {}
    sections = set()
    for resource in doc["resources"]:
        views = [view for view in doc["views"] if view["resource_ref"] == resource["id"]]
        require(len(views)==1 and views[0]["role"]=="collection" and views[0].get("selection_filter") is None,
                "An independent catalog gained a shared selection or non-collection owner")
        view=views[0]
        # Canonical records are flat (the earlier provider candidate has a
        # different wire shape). Preserve the exact admitted field/value pairs.
        records = {row["id"]: {key:value for key,value in row.items() if key!="id"} for row in resource["records"]}
        ids = frozenset(records)
        require(ids in {frozenset({"I1","I2"}),frozenset({"R1","R2"})}, "Exact independent record identities changed")
        source_fields=next(iter(expected[identity] for identity in ids))
        field_refs={row["id"] for row in resource["fields"]}
        require(len(field_refs)==len(source_fields) and all(not row["editable"] for row in resource["fields"]),
                "A read-only catalog gained record editability or extra fields")
        mapping={}
        for field in source_fields:
            matches=[ref for ref in field_refs if all(type(records[identity].get(ref)) is type(expected[identity][field]) and
                records[identity][ref]==expected[identity][field] for identity in ids)]
            require(len(matches)==1,"Source field value pairs changed: "+field)
            mapping[field]=matches[0]
        require(len(set(mapping.values()))==len(source_fields),"Distinct source fields were merged")
        for identity, values in records.items():
            require(set(values)==field_refs and field_refs <= set(view["field_refs"]), "Collection omits or adds an admitted record field")
            actual[identity] = values
        title="Instruments" if "I1" in ids else "Rooms"
        section=view.get("section") or {}
        require(english(view["title"])==title and section.get("id") and english(section["title"])==title
                and section["id"] not in sections,"Independent catalog sections changed")
        sections.add(section["id"])
        collections[resource["id"]] = {"view_id":view["id"],"records":sorted(ids),"title":view["title"],
            "section":section,"field_refs":mapping}
    require(set(actual)==set(expected) and len(brief["task_contract"]["facts"]) == 8
            and not brief["task_contract"]["transitions"], "Ordinary TaskSpec did not preserve its exact facts")
    return {"status":"passed","authoring_profile":"ordinary","collections":collections,"records":actual,
            "no_effects":True,"human_acceptance":False}


def proposed_activity_oracle(name: str, result: dict[str, Any], brief: dict[str, Any]):
    from adaos.services.builder.activity_design_proposal import validate_selection_receipt
    selection = validate_selection_receipt(brief)
    if selection is not None:
        require(selection["profile"] == PROFILE_AUTO and selection["kind"] == expected_automatic_branch(name),
                "First interpretation chose the wrong activity branch for this independent task")
    if name == "independent_directories":
        require(selection is not None, "Ordinary branch is a separate automatic-selection witness")
        verdict = _ordinary_directories_oracle(result, brief)
    else:
        verdict = _activity_oracle(name, result, brief)
    return ({**verdict, "authoring_profile":selection["selected_profile"] or "ordinary", "automatic_selection":selection}
            if selection is not None else verdict)


def _activity_oracle(name: str, result: dict[str, Any], brief: dict[str, Any]):
    if name in {"loan_returns", "loan_returns_context"}:
        return resource_activity_oracle(result, brief, contextual=name=="loan_returns_context")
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
