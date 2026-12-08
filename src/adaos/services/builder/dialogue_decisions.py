"""Handle an exact Builder choice in the Router callback that owns it."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import logging

from adaos.services import conversation_interactions as interactions
from adaos.services.builder.dialogue_ingress import router_topic_context
from adaos.services.conversation_links import BUILDER_CHANNEL_ID, BUILDER_OWNER


def _owner_caller(user_ref):
    from adaos.domain.personalization_access import ScopeRef, SubjectRef
    from adaos.services.policy.caller import verified_caller
    return verified_caller(SubjectRef("user", user_ref.removeprefix("user:")), ScopeRef("skill", "builder_skill"))


def _choice_still_offered(decision, action, original):
    from adaos.sdk import development_tickets
    from adaos.sdk.developer import compositions
    from adaos.services.builder.dialogue_ingress import intake_frame, turn_portfolio
    from adaos.services.builder.workflow import BuilderWorkflowService

    definitions = development_tickets._publisher_plans("applications.develop").publisher_applications()
    workspace, thread = decision["source_webspace_id"], decision["thread_id"]
    target = action["target_ref"]
    ref = f"{target['kind']}:{target['id']}"
    if decision.get("scope") == "projectless":
        projects, _, _, _ = turn_portfolio(definitions, original)
        frame = intake_frame(workspace, thread, projects, "en")
    elif decision.get("scope") == "application" and decision.get("project_ref"):
        component = decision["project_ref"]
        project = compositions.project_for_component(component)
        if (not project or project.get("primary_ref") != component
                or not any(app.legacy_project_id == project["id"] for app in definitions)):
            return False
        if action["command"] == "start_automation" and project["id"] != decision.get("confirmed_technical_application_id"):
            return False
        kind, _, identity = component.partition(":")
        frame = BuilderWorkflowService.from_context().interaction_frame(kind, identity)
        from .conversation_turn import chat_action_available
        if not chat_action_available(action["value"], frame["status"].get("prototype_review")):
            return False
        if any(frame["context"].get(key) != decision.get(key) for key in
               ("change_ref", "candidate_id", "prototype_revision", "prototype_review_ref")):
            return False
        if action["value"] in {"builder.clarification.answer", "builder.clarification.resume", "builder.implementation.iterate"}:
            from . import dialogue_clarification
            record = dialogue_clarification.current(component, decision["change_ref"], decision["user_ref"])
            if record:
                frame = {**frame, "actions": [dialogue_clarification.offered(record, frame["generation"], "en")]}
        if action["value"] in {"builder.project.create", "builder.project.select"}:
            _, addressed, _, _ = turn_portfolio(definitions, original)
            targets = [row for row in addressed if row["project_ref"] != "project:" + project["id"]]
            portfolio = intake_frame(workspace, thread, targets, "en")
            frame = {**frame, "actions": portfolio["actions"]}
    else:
        return False
    return (frame["generation"] == decision.get("frame_generation") and
            any(row["command"] == action["value"] and row["target_ref"] == ref and row["risk"] == action["risk"]
                for row in frame["actions"]))


def read_confirmed_action(response_id):
    from adaos.services.agent_context import get_ctx
    from adaos.services.policy.invocation import current_invocation

    unavailable = {"status": "unavailable", "reason": "verified_builder_callback_required"}
    invocation = current_invocation() or {}
    if (not response_id or invocation.get("interaction_response_id") != response_id
            or getattr(get_ctx().skill_ctx.get(), "name", None) != BUILDER_OWNER.removeprefix("skill:")):
        return unavailable
    with router_topic_context(response_id=response_id):
        return _read_decision(response_id, invocation, unavailable)


def _read_decision(response_id, invocation, unavailable):
    from adaos.sdk import access, workflow
    from adaos.services import conversation_store
    from adaos.services.builder.workflow import BuilderWorkflowError
    from adaos.sdk.developer.compositions import ProjectOwnershipAmbiguous
    from adaos.services.workflow_execution import admitted_interaction_action, WorkflowExecutionError

    response = interactions.get_response(response_id)
    if not response:
        return unavailable
    record = conversation_store.get_interaction(response["interaction_id"]) or {}
    metadata = record.get("metadata") or {}
    decision = metadata.get("decision_context") or {}
    if (record.get("owner") != BUILDER_OWNER or metadata.get("domain") != "builder"
            or not metadata.get("proposal_digest") or metadata.get("latest_response_id") != response_id
            or not decision or decision.get("source_webspace_id") != invocation.get("webspace_id")
            or decision.get("thread_id") != record.get("thread_id")
            or interactions.interaction_semantic_digest(record) != metadata.get("semantic_digest")):
        return unavailable
    consumed = response.get("consumed_command") or {}
    action_id = consumed.get("action_id")
    selected = next((row for row in record["actions"] if row["action_id"] == action_id), {})
    if (selected.get("principal_scope") != [response["actor_id"]]
            or not (response.get("assurance_receipt") or {}).get("admitted")):
        return unavailable
    actor = response["actor_id"]
    if actor.startswith(("transport:telegram:", "transport:max:")):
        from adaos.services.notifications.endpoints import EndpointService
        _, transport, sender = actor.split(":", 2)
        route = decision.get("principal_route") or {}
        if (str(route.get("user_id")) != sender or not decision.get("user_ref")
                or EndpointService().personal_dialog_principal(transport, route) != decision["user_ref"]):
            return unavailable
    elif actor != decision.get("user_ref"):
        return unavailable
    user = decision["user_ref"]
    if not user.startswith("user:") or not user[5:]:
        return unavailable
    try:
        with _owner_caller(user):
            access.require("workspace.read")
            access.require("applications.develop")
    except PermissionError:
        return {"status": "unavailable", "reason": "development_access_required"}
    outcome = workflow.get_interaction_outcome(response_id, actor_id=response["actor_id"])
    from .surface import normalize_builder_locale

    topic = {"actor_ref": response["actor_id"], "user_ref": user, "webspace_id": decision["source_webspace_id"],
             "conversation_id": record["conversation_id"], "thread_id": decision["thread_id"],
             "locale": normalize_builder_locale((record.get("locale_context") or {}).get("locale")),
             "focus_ref": decision["focus_ref"], "source_message_id": decision["source_message_id"], "response_id": response_id}
    if outcome["status"] != "pending":
        status = "handled" if outcome["terminal"] else "in_progress"
        if outcome["status"] == "dispatching":
            dispatch = interactions.get_dispatch(response_id=response_id)
            if (dispatch.get("lease_until") or 0) <= datetime.now(timezone.utc).timestamp():
                status = "reconciliation_required"
        return {**topic, "status": status, "outcome": outcome}
    try:
        action, _, _ = admitted_interaction_action(record, response)
        original = conversation_store.owned_user_turn(decision["source_message_id"], webspace_id=topic["webspace_id"],
                                                       channel_id=BUILDER_CHANNEL_ID, owner=BUILDER_OWNER)
        if (not original or original["conversation_id"] != topic["conversation_id"] or original["thread_id"] != topic["thread_id"]
                or not _choice_still_offered(decision, action, original)):
            return {**topic, "status": "unavailable", "reason": "choice_changed"}
    except PermissionError:
        return {**topic, "status": "unavailable", "reason": "development_access_required"}
    except (WorkflowExecutionError, BuilderWorkflowError, ProjectOwnershipAmbiguous, KeyError):
        return {**topic, "status": "unavailable", "reason": "choice_changed"}
    return {**topic, "status": "ready", "action_id": action_id, "operation": action["value"],
            "command": action["command"], "target_ref": action["target_ref"],
            "input_text": decision["proposal_inputs"].get(action_id),
            "project_title": (decision.get("proposal_titles") or {}).get(action_id),
            **{key: decision.get(key) for key in ("scope", "project_ref", "change_ref", "frame_generation",
                                                  "prototype_revision", "candidate_id")}}


def publisher_project_topic(project_ref):
    """Resolve the current primary component in the admitted publisher's Projects."""
    from adaos.sdk import development_tickets
    from adaos.sdk.developer import compositions

    kind, _, identity = project_ref.partition(":")
    if kind != "project" or not identity:
        raise ValueError("A canonical Builder project reference is required")
    owned = development_tickets._publisher_plans("applications.develop").publisher_applications()
    if sum(app.legacy_project_id == identity for app in owned) != 1:
        raise ValueError("The publisher no longer owns this project")
    project = compositions.get(identity)
    primary = [entry["ref"] for entry in project["components"]["owned"] if entry.get("role") == "primary"]
    if len(primary) != 1 or not primary[0].startswith(("scenario:", "skill:")):
        raise ValueError("The project has no addressable primary component")
    owner = compositions.project_for_component(primary[0])
    if not owner or owner.get("id") != identity or owner.get("primary_ref") != primary[0]:
        raise ValueError("The project topic no longer has the selected owner")
    return "prompt-project:" + primary[0]


def owned_project_topic(project_ref, user_ref):
    from adaos.sdk import access

    with _owner_caller(user_ref):
        access.require("workspace.read")
        return publisher_project_topic(project_ref)


def select_confirmed_project(response_id):
    """A chat project switch changes only this participant's topic; the receipt is its durable projection."""
    def select(choice):
        project_ref = "project:" + choice["target_ref"]["id"]
        return {"status": "succeeded", "receipt_ref": project_ref, "selected_project_ref": project_ref}
    return handle_confirmed_action(response_id, select, expected_operation="builder.project.select")


def reviewed_change_input(invocation, decision, action_id):
    """Unpack the author's signed brief and checks from their original interaction."""
    response_id = invocation["response_ref"]["id"]
    text = decision["proposal_inputs"][action_id]
    command = invocation["command"]["command_id"]
    source = decision["source_message_id"]
    token = hashlib.sha256(response_id.encode()).hexdigest()[:20]
    target = invocation["target_ref"]
    planned = command.startswith("plan_")
    if not planned and (target["kind"] != "change" or decision.get("change_ref") != "change:" + target["id"]):
        raise ValueError("The reviewed requirement belongs to another change")
    issues = (decision.get("proposal_requirements") or {}).get(action_id)
    if not issues:
        # A previous package may submit a single reviewed sentence. The whole
        # sentence must fit the owner's acceptance contract.
        if not text.strip() or len(text) > 500:
            raise ValueError("Observable acceptance checks are required for this change")
        lane = "prototype" if "prototype" in command else "automation"
        issues = [{"title": text[:240], "lane": lane, "acceptance_criteria": [text]}]
    change_id = "CH-" + token
    result = {"request": text, "change_id": change_id, "change_set_id": change_id if planned else target["id"],
              "source_message_ids": [source], "issues": [
                  {**issue, "issue_id": f"I-{token}-{index}", "source_message_ids": [source]}
                  for index, issue in enumerate(issues, 1)]}
    if command == "plan_automation_change":
        from adaos.sdk.developer import compositions
        from adaos.services.builder.release_basis import capture
        from adaos.services.runtime_paths import current_authority_state_dir
        project = compositions.project_for_component(decision["project_ref"])
        if not project or project.get("primary_ref") != decision["project_ref"]:
            raise ValueError("A direct implementation change requires an owned project")
        result["input_refs"] = [capture(current_authority_state_dir(), project["id"])["ref"]]
    return result


def invoke_confirmed_workflow(response_id):
    from adaos.sdk.builder import workflow
    from adaos.services import conversation_store

    choice = read_confirmed_action(response_id)
    if choice.get("status") != "ready":
        return choice
    if choice["scope"] != "application" or choice["command"] == choice["operation"]:
        return {"status": "unavailable", "reason": "application_handler_required"}

    def invoke(verified):
        if verified["operation"] in {"builder.clarification.answer", "builder.clarification.resume"}:
            from . import dialogue_clarification
            return dialogue_clarification.execute(verified)
        kind, _, identity = verified["project_ref"].partition(":")
        with router_topic_context(response_id=response_id):
            response = conversation_store.get_interaction_response(response_id)
        result = workflow.invoke_interaction_response(kind, identity, response, actor=verified["actor_ref"],
                                                      metadata={"webspace_id": verified["webspace_id"]})
        return result["decision_receipt"]

    return handle_confirmed_action(response_id, invoke, expected_operation=choice["operation"])


def handle_confirmed_action(response_id, apply, *, expected_operation=None):
    """Lease an admitted choice, then retain the executing owner's bounded receipt for repeat delivery."""
    from adaos.sdk import workflow
    from adaos.services import conversation_store
    from .semantic_request_scope import confirmed_decision

    choice = read_confirmed_action(response_id)
    if choice.get("reason") == "choice_changed":
        with router_topic_context(response_id=response_id):
            conversation_store.reject_interaction_dispatch_if_pending(response_id, reason_code="choice_changed",
                                                                      now_iso=datetime.now(timezone.utc).isoformat())
        return read_confirmed_action(response_id)
    if choice["status"] != "ready":
        return choice
    if expected_operation and choice["operation"] != expected_operation:
        return {"status": "unavailable", "reason": "another_confirmed_operation"}
    worker = "builder.dialogue:" + response_id
    try:
        with router_topic_context(response_id=response_id):
            dispatch = conversation_store.claim_interaction_dispatch(response_id, lease_owner=worker)
    except ValueError:
        observed = read_confirmed_action(response_id)
        if observed["status"] != "ready":
            return observed
        raise
    if not dispatch or dispatch["status"] != "dispatching":
        return read_confirmed_action(response_id)
    try:
        with _owner_caller(choice["user_ref"]), confirmed_decision(choice):
            receipt = apply(choice)
        status = receipt["status"]
        if status not in {"succeeded", "dispatched", "input_required", "rejected", "outcome_unknown"}:
            raise ValueError("A Builder action requires an observed owner result")
        key = {"succeeded": "receipt_ref", "dispatched": "attempt_id",
               "input_required": "reason_code", "rejected": "reason_code", "outcome_unknown": "reason_code"}[status]
        if not isinstance(receipt.get(key), str) or not 1 <= len(receipt[key].strip()) <= 240:
            raise ValueError("A Builder action requires a bounded owner reference or reason")
        outcome = {key: receipt[key], "operation": choice["operation"], "target_ref": choice["target_ref"]}
        question = receipt.get("message")
        if status == "input_required" and isinstance(question, str) and question.strip():
            outcome["requested_input"] = question.strip()[:1000]
        selected = receipt.get("selected_project_ref")
        if status == "succeeded" and selected is not None:
            if (choice["operation"] not in {"builder.project.create", "builder.project.select"}
                    or not isinstance(selected, str) or len(selected) > 180
                    or (choice["operation"] == "builder.project.select" and selected != "project:" + choice["target_ref"]["id"])):
                raise ValueError("The destination must match the admitted project decision")
            outcome.update(selected_project_ref=selected, destination_thread_id=owned_project_topic(selected, choice["user_ref"]))
        if isinstance(receipt.get("effect_assertion"), Mapping):
            outcome["effect_assertion"] = dict(receipt["effect_assertion"])
    except Exception as exc:
        # A domain write may already have committed. A second delivery must inspect its evidence.
        logging.getLogger("adaos.builder.conversation").warning(
            "Builder decision needs reconciliation response_id=%s error_type=%s", response_id, type(exc).__name__)
        status, outcome = "outcome_unknown", {"reason_code": "inspect_builder_owner_receipt",
                                               "operation": choice["operation"], "target_ref": choice["target_ref"]}
    from adaos.services.conversation_action_semantics import ActionSemanticsError
    with router_topic_context(response_id=response_id):
        try:
            conversation_store.complete_interaction_dispatch(dispatch["dispatch_id"], lease_owner=worker,
                                                              status=status, outcome=outcome)
        except ActionSemanticsError:
            # The owner may have changed state before returning an incomplete effect assertion.
            conversation_store.complete_interaction_dispatch(dispatch["dispatch_id"], lease_owner=worker, status="outcome_unknown",
                outcome={"reason_code": "inspect_builder_owner_receipt", "operation": choice["operation"],
                         "target_ref": choice["target_ref"]})
        durable = workflow.get_interaction_outcome(response_id, actor_id=choice["actor_ref"])
    return {**choice, "status": "handled" if durable["terminal"] else "in_progress", "outcome": durable}
