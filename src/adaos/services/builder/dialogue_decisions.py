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


def _initialize_prototype_canvas(project_ref, change_ref, actor):
    from adaos.sdk.core.authoring import _authoring_context
    from .prototype_history import PrototypeHistoryService
    from .workflow import BuilderWorkflowService

    kind, _, identity = (project_ref or "").partition(":")
    if kind != "scenario" or not (change_ref or "").startswith("change:"):
        return None
    with _authoring_context("builder.dialogue.initialize_prototype_canvas", effect="primary"):
        return PrototypeHistoryService(BuilderWorkflowService.from_context()).initialize_canvas(
            identity, change_id=change_ref.removeprefix("change:"), actor=actor)


def _choice_still_offered(decision, action, original):
    from adaos.sdk import development_tickets
    from adaos.sdk.developer import compositions
    from adaos.services.builder.dialogue_ingress import intake_frame, turn_portfolio
    from adaos.services.builder.workflow import BuilderWorkflowService

    plans = development_tickets._publisher_plans("applications.develop")
    definitions = plans.publisher_applications()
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
        if decision.get("retained_recovery"):
            from .dialogue_observation import current_retained_recovery
            if (action.get("command") != decision["retained_recovery"].get("command")
                    or current_retained_recovery(kind, identity, decision["change_ref"]) != decision["retained_recovery"]):
                return False
        if action["value"] in {"builder.clarification.answer", "builder.clarification.resume", "builder.implementation.iterate"}:
            from . import dialogue_clarification
            record = dialogue_clarification.current(component, decision["change_ref"], decision["user_ref"])
            if record:
                frame = {**frame, "actions": [dialogue_clarification.offered(record, frame["generation"], "en")]}
        if action["value"] == "builder.change.replan":
            from . import discussion_recovery

            signed = decision.get("replan") or {}
            app = next((a for a in definitions if a.application_id == signed.get("application_id")
                        and a.legacy_project_id == project["id"]), None)
            if not app:
                return False
            _, record = discussion_recovery.observe(plans, app, component, decision["change_ref"])
            if record != signed or not action.get("confirmation_required"):
                return False
            frame = {**frame, "actions": [discussion_recovery.offered(record, frame["generation"], "en")]}
        if action["value"] in {"builder.project.create", "builder.project.select"}:
            _, addressed, _, _ = turn_portfolio(definitions, original)
            targets = [row for row in addressed if row["project_ref"] != "project:" + project["id"]]
            portfolio = intake_frame(workspace, thread, targets, "en")
            frame = {**frame, "actions": portfolio["actions"]}
    else:
        return False
    operation, risk = action["value"], action["risk"]
    if operation == "builder.change.plan_and_start":
        if not decision.get("discussion_plan") or risk != "isolated_write" or not action.get("confirmation_required"):
            return False
        operation, risk = "builder.change.plan", "local_reversible"
    if decision.get("discussion_plan"):
        review = decision["discussion_plan"]
        if decision.get("scope") != "application" or operation != "builder.change.plan" or not any(
            app.application_id == decision.get("application_id") and app.legacy_project_id == project["id"] for app in definitions
        ):
            return False
        if plans.review_discussion_plan(decision["application_id"], review) != review:
            return False
    return (frame["generation"] == decision.get("frame_generation") and
            any(row["command"] == operation and row["target_ref"] == ref and row["risk"] == risk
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
    except (WorkflowExecutionError, BuilderWorkflowError, ProjectOwnershipAmbiguous, KeyError, ValueError):
        return {**topic, "status": "unavailable", "reason": "choice_changed"}
    return {**topic, "status": "ready", "action_id": action_id, "operation": action["value"],
            "command": action["command"], "target_ref": action["target_ref"],
            "input_text": decision["proposal_inputs"].get(action_id),
            "project_title": (decision.get("proposal_titles") or {}).get(action_id),
            **({"discussion_plan": decision["discussion_plan"], "application_id": decision["application_id"]}
               if decision.get("discussion_plan") else {}),
            **({"replan": decision["replan"]} if decision.get("replan") else {}),
            **({"retained_recovery": decision["retained_recovery"]} if decision.get("retained_recovery") else {}),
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
    review = decision.get("discussion_plan") if planned else None
    sources = [[source] for _ in issues]
    if review:
        from .discussion import plan_requirements
        from .ticket_iteration import execution_items

        if issues != plan_requirements(execution_items(review)):
            raise ValueError("The signed scope no longer matches the approved discussion")
        sources = [list(dict.fromkeys([*item["source_message_ids"], source])) for item in review["items"]]
        sources.extend([source] for _ in review.get("ticket_items", ()))
    result = {"request": text, "change_id": change_id, "change_set_id": change_id if planned else target["id"],
              "source_message_ids": list(dict.fromkeys([ref for refs in sources for ref in refs])),
              "issues": [{**issue, "issue_id": f"I-{token}-{index}", "source_message_ids": refs}
                         for index, (issue, refs) in enumerate(zip(issues, sources, strict=True), 1)]}
    if review:
        result["input_refs"] = [review["basis"]["ref"]]
        if command == "plan_prototype_change":
            result["prototype_acceptance_required"] = True
    elif command == "plan_automation_change":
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
        if verified["operation"] == "builder.change.replan":
            from . import discussion_recovery
            return discussion_recovery.execute(verified)
        kind, _, identity = verified["project_ref"].partition(":")
        with router_topic_context(response_id=response_id):
            response = conversation_store.get_interaction_response(response_id)
        if verified.get("discussion_plan"):
            return _apply_discussion_plan(verified, response)
        result = workflow.invoke_interaction_response(kind, identity, response, actor=verified["actor_ref"],
                                                      metadata={"webspace_id": verified["webspace_id"],
                                                                **({"expected_retained_recovery": verified["retained_recovery"]}
                                                                   if verified.get("retained_recovery") else {})})
        return result["decision_receipt"]

    return handle_confirmed_action(response_id, invoke, expected_operation=choice["operation"])


def _apply_discussion_plan(choice, response):
    from adaos.sdk import development_tickets
    from adaos.sdk.builder import workflow
    from adaos.sdk.core.authoring import development_context
    from .work_plans import PlanRevisionConflict

    review = choice["discussion_plan"]
    launch = choice["operation"] == "builder.change.plan_and_start"
    change_id = "CH-" + hashlib.sha256(choice["response_id"].encode()).hexdigest()[:20]
    # The plan and Change are publisher state. Enter that authority only for
    # the owner operations; first-stage execution below must still use the
    # exact admitted Builder package and its model connection.
    with development_context("builder.discussion.admit_plan"):
        plans = development_tickets._publisher_plans("applications.develop")
        app = plans.publisher_application(choice["application_id"])
        try:
            iteration = plans.reserve_discussion_plan(app.application_id, review, response_id=choice["response_id"],
                actor=choice["user_ref"], target=choice["project_ref"], change_id=change_id, goal=choice["input_text"], launch=launch)
        except PlanRevisionConflict as exc:
            return {"status": "input_required", "reason_code": "review_current_discussion", "message": str(exc)}
        iteration_id = iteration["iteration_id"]
        kind, _, identity = choice["project_ref"].partition(":")
        result = workflow.invoke_interaction_response(kind, identity, response, actor=choice["actor_ref"],
            metadata={"webspace_id": choice["webspace_id"]})
        receipt = result["decision_receipt"]
        if receipt["status"] != "succeeded":
            plans.record_discussion_dispatch(app.application_id, iteration_id, "reconcile_change", receipt=receipt)
            return receipt
        plans.record_discussion_dispatch(app.application_id, iteration_id, "change_recorded", receipt=receipt)
        if not launch:
            return receipt
        plans.record_discussion_dispatch(app.application_id, iteration_id, "dispatching")
    outcome = _start_discussion_change(choice, app, change_id, review)
    with development_context("builder.discussion.record_dispatch"):
        plans.record_discussion_dispatch(app.application_id, iteration_id, outcome["status"], receipt=outcome)
    return outcome


def _start_discussion_change(choice, app, change_id, review):
    """Dispatch only the first admitted stage of the signed plan through the native SDK."""
    from adaos.sdk.builder import workflow
    kind, _, identity = choice["project_ref"].partition(":")
    state = workflow.get_state(kind, identity)
    change = state.get("change") or state.get("change_set") or {}
    if (change.get("change_set_id") or change.get("change_id")) != change_id:
        return {"status": "input_required", "reason_code": "review_current_discussion"}
    if choice["command"] == "plan_automation_change":
        from adaos.sdk.builder import lifecycle
        result = lifecycle.invoke_activity_command("start_automation", kind, identity, actor=choice["user_ref"],
            idempotency_key="discussion:" + choice["response_id"], input_value={
                "confirmed_technical_application_id": app.legacy_project_id,
                "execution_budget": ({"schema": "adaos.builder.execution_budget.v1", "source": "publisher_iteration",
                                      "max_tokens": review["max_tokens"], "token_budget_metric": "fresh_plus_output"}
                                     if review["max_tokens"] else None)},
            metadata={"webspace_id": choice["webspace_id"], "conversation_id": choice["conversation_id"]})
        session = result.get("session") or {}
        if session.get("current_task_id") and session.get("status") in {"queued", "assigned", "running", "processing", "completed"}:
            return {"status": "dispatched", "attempt_id": session["current_task_id"]}
        return {"status": "input_required", "reason_code": "continue_current_implementation"}
    if choice["command"] != "plan_prototype_change" or kind != "scenario":
        return {"status": "input_required", "reason_code": "continue_current_prototype"}
    from adaos.sdk.builder import prototype
    from adaos.sdk.developer import prompt_context
    from .semantic_request_scope import confirmed_decision
    frame = workflow.get_interaction_frame(kind, identity, locale=choice["locale"])
    if frame["context"].get("change_ref") != "change:" + change_id:
        return {"status": "input_required", "reason_code": "review_current_discussion"}
    revision = frame["context"].get("prototype_revision")
    if revision is None:
        revision = _initialize_prototype_canvas(choice["project_ref"], "change:" + change_id, choice["user_ref"])
    if revision is None:
        return {"status": "input_required", "reason_code": "prototype_revision_required"}
    profile = (prompt_context.get(kind, identity) or {}).get("llm_profile") or {}
    fields = {"resource_ref": "builder_ai_resource_ref", "binding_ref": "builder_ai_expected_binding",
              "subscription_output_policy": "builder_subscription_output_policy", "model": "builder_llm_model"}
    metadata = {"conversation_id": choice["conversation_id"], "thread_id": choice["thread_id"],
                "message_id": choice["response_id"], "source_message_id": choice["source_message_id"],
                "builder_selected_target": {"object_type": kind, "object_id": identity},
                "builder_change_ref": "change:" + change_id}
    if any(key in profile for key in ("resource_ref", "binding_ref", "subscription_output_policy")):
        if not all(isinstance(profile.get(key), str) and profile[key] for key in fields):
            return {"status": "input_required", "reason_code": "personal_profile_incomplete"}
        metadata.update({dest: profile[key] for key, dest in fields.items()})
    elif profile.get("model"):
        metadata["builder_llm_model"] = profile["model"]
    else:
        return {"status": "input_required", "reason_code": "llm_profile_required"}
    # The brief is a deterministic derivative of the exact reviewed scope.
    # Implementation-only items remain in the Change for the later handoff.
    from .discussion import prototype_execution_brief
    statement = prototype_execution_brief(
        review["items"], choice["locale"],
        create_first=frame["status"].get("prototype_review") in {"no_revision", "scaffold_only"},
    )
    edit = {**choice, "operation": "builder.prototype.edit", "input_text": statement,
            "change_ref": "change:" + change_id, "prototype_revision": revision}
    with confirmed_decision(edit):
        result = prototype.submit_request(statement, webspace_id=choice["webspace_id"], locale=choice["locale"],
            source_kind="chat", expected_ui_revision=revision, metadata=metadata,
            conversation_context={key: choice[key] for key in ("conversation_id", "thread_id")})
    outcome = (result.get("sdk") or {}).get("decision_outcome") or {
        "status": "input_required", "reason_code": "prototype_result_unconfirmed"}
    if outcome["status"] == "dispatched":
        outcome = {**outcome, "prototype_dispatch": {"change_ref": "change:" + change_id, "base_revision": revision}}
    return outcome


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
    initial_canvas_revision = None
    try:
        with _owner_caller(choice["user_ref"]):
            if choice["operation"] == "builder.prototype.edit" and choice.get("prototype_revision") is None:
                initial_canvas_revision = _initialize_prototype_canvas(
                    choice.get("project_ref"), choice.get("change_ref"), choice["user_ref"])
                if initial_canvas_revision is not None:
                    choice = {**choice, "prototype_revision": initial_canvas_revision}
            with confirmed_decision(choice):
                receipt = apply(choice)
        status = receipt["status"]
        if status not in {"succeeded", "dispatched", "input_required", "rejected", "outcome_unknown"}:
            raise ValueError("A Builder action requires an observed owner result")
        key = {"succeeded": "receipt_ref", "dispatched": "attempt_id",
               "input_required": "reason_code", "rejected": "reason_code", "outcome_unknown": "reason_code"}[status]
        if not isinstance(receipt.get(key), str) or not 1 <= len(receipt[key].strip()) <= 240:
            raise ValueError("A Builder action requires a bounded owner reference or reason")
        outcome = {key: receipt[key], "operation": choice["operation"], "target_ref": choice["target_ref"]}
        if status == "dispatched" and initial_canvas_revision is not None:
            outcome["base_revision"] = initial_canvas_revision
        if (status == "dispatched" and choice["operation"] == "builder.change.plan_and_start"
                and choice["command"] == "plan_prototype_change" and receipt.get("prototype_dispatch")):
            outcome["prototype_dispatch"] = receipt["prototype_dispatch"]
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
            "Builder decision needs reconciliation response_id=%s error_type=%s", response_id, type(exc).__name__,
            exc_info=True)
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
