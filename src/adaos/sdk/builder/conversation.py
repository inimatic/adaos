"""Stable Builder SDK ports for package-bound conversational development."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adaos.services.builder.dialogue_ingress import with_dialogue_reader as _with_dialogue_reader

_LOG = logging.getLogger(__name__)


def _dialog_model(project):
    import os
    from adaos.sdk.developer import prompt_context
    from adaos.services.ai.conversation_defaults import project_selection

    state = prompt_context.get(*project) if project else project_selection({})
    model = (state.get("builder_llm_model") or state.get("llm_profile_id")
             or os.getenv("ADAOS_BUILDER_LLM_MODEL") or os.getenv("ADAOS_LLM_MODEL"))
    profile = state.get("llm_profile") or {}
    if profile.get("resource_ref"):
        from adaos.sdk import ai
        if (profile["resource_ref"] != ai.RESOURCE_REF or not profile.get("binding_ref")
                or profile.get("subscription_output_policy") != "provider_default" or not model):
            raise ValueError("Select and confirm the ChatGPT account in Development")
    effort = state.get("builder_llm_selected_reasoning_effort")
    if effort and effort != "default":
        profile = {**profile, "reasoning_effort": effort}
    return model, profile, state.get("builder_llm_selection_source")


@_with_dialogue_reader
def current_turn() -> dict[str, Any]:
    """Read this authenticated Builder message and its bounded history from the owning topic.

    With status=ready, scope is application or projectless. Use the returned text,
    source_message_id, conversation_id, thread_id and conversation_context for the model.
    No identity or project selector is accepted. An unavailable turn carries reason and next_action.
    """
    from adaos.services.builder.dialogue_ingress import current_turn as read
    return read()


@_with_dialogue_reader
def respond(text: str, *, frame, request_id: str, project=None, projects=(), reviews=(),
            run=None, route=None, reply_to=None, project_matches=None, evidence=(), conversation_context=None,
            conversation_id=None, thread_id=None, locale=None, cancelled=None,
            spend_scope=None, spend_run_id=None) -> dict[str, Any]:
    """Answer free language using the selected model, authorized MCP facts and scoped history.

    Pass the current owner frame and the Router's ledger packet for this topic. The message
    is usable on its own. Optional proposals are bound to owner actions at this generation.
    Only the owning application may present/execute them. This call cannot change the project.
    """
    from adaos.services.builder import dialogue, dialogue_ingress
    from adaos.services import conversation_inference
    from adaos.services.builder.conversation_turn import turn_view
    from adaos.services.builder.surface import builder_turn_decision
    from adaos.services.ai.chatgpt import AccountError
    from adaos.sdk.llm.llm_client import LlmJobWaitTimeout
    from adaos.services.root.client import RootHttpError
    from httpx import TransportError
    from jsonschema import ValidationError

    if not isinstance(text, str) or not text.strip() or len(text) > 8000 or not isinstance(request_id, str) or not 1 <= len(request_id) <= 180:
        raise ValueError("A bounded user turn and stable source message ID are required")
    observed = dialogue_ingress.recent_actions(request_id, conversation_id, thread_id)
    facts = {**(run or {}), "recent_actions": observed}
    if not facts.get("prototype_attempt"):
        facts["prototype_attempt"] = dialogue.observe_prototype_edit_failure(frame.get("context", {}), observed, thread_id)
    view = turn_view(frame, projects=projects, reviews=reviews, run=facts, route=route,
                     reply_to=reply_to, project_matches=project_matches)
    history = dialogue.previous_exchange(conversation_context, conversation_id=conversation_id,
                                         thread_id=thread_id, source_id=request_id)
    tools = dialogue.DialogueTools(view, history, evidence)
    language = locale or (frame.get("locale_context") or {}).get("locale")
    model = transport = source = None
    receipt = {}
    def unavailable(reason):
        message = builder_turn_decision(reason, language)
        if reason in {"dialogue_provider_unavailable", "dialogue_root_upgrade"} and source == "project" and model:
            channel = "ChatGPT" if transport == "personal" else "API"
            hint = builder_turn_decision("dialogue_project_model", language)
            message += " " + hint.format(channel=channel, model=model)
        return {"ok": False, "disposition": "model_unavailable", "reason": reason, "source_message_id": request_id,
                "message": message, "transport": transport, "model": model,
                "selection_source": source, "context_digest": tools.digest, "context_read": receipt,
                "effects": [], "proposals": []}
    try:
        model, profile, source = _dialog_model(project)
    except ValueError:
        return unavailable("select_dialogue_model")
    transport = "personal" if profile.get("resource_ref") else "root"
    effort = profile.get("reasoning_effort")
    messages = [{"role": "user", "content": text}]
    try:
        from adaos.services.conversation_images import with_turn_images

        messages = with_turn_images(messages, source_id=request_id)
        if transport == "personal":
            from adaos.sdk import ai
            output = "".join(ai.stream(model=model, inputs=messages, instructions=dialogue.INSTRUCTIONS,
                                       expected_binding=profile["binding_ref"], text=tools.reply_format(),
                                       cancelled=cancelled, request_id=request_id,
                                       on_admission=conversation_inference.observer(request_id, locale=language, dialogue_transport="personal"),
                                       toolset={"id": dialogue.TOOLSET, "view": tools.view, "history": tools.history, "evidence": tools.evidence},
                                       on_tool_telemetry=receipt.update,
                                       **({"reasoning_effort": effort} if effort else {})))
            receipt["reads"] = [{key: entry[key] for key in ("name", "sections", "project_ref") if key in entry}
                                for entry in receipt.get("tool_calls", ())]
        else:
            output, receipt = _root_dialogue(messages, model=model, tools=tools, request_id=request_id,
                                             cancelled=cancelled, spend_scope=spend_scope, spend_run_id=spend_run_id, locale=language,
                                             **({"reasoning": {"effort": effort}} if effort else {}))
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Builder dialogue cancelled")
        result = dialogue.inspect_reply(output, tools, locale=language)
        if result.get("research_query"):
            from adaos.services.builder.dialogue_research import research
            query = result.pop("research_query")
            try:
                found = research(query, request_id=request_id, model=model, profile=profile, locale=language,
                                 cancelled=cancelled, spend_scope=spend_scope, spend_run_id=spend_run_id)
                result.update(found)
                receipt["research"] = found["research_receipt"]
            except (AccountError, RootHttpError, LlmJobWaitTimeout, TimeoutError, TransportError, ValueError):
                result["message"] = builder_turn_decision("dialogue_research_unavailable", language)
                result["research_receipt"] = {"status": "unavailable"}
    except InterruptedError:
        return unavailable("dialogue_cancelled")
    except RootHttpError as exc:
        _LOG.info("Builder dialogue API request failed turn=%s status=%s selection=%s",
                  hashlib.sha256(request_id.encode()).hexdigest()[:16], exc.status_code, source)
        if exc.error_code == "llm_viewer_route_unavailable":
            return unavailable("dialogue_root_upgrade")
        if exc.error_code in {"verified_hub_viewer_required", "llm_viewer_executing_root_required"}:
            return unavailable("dialogue_private_route")
        if exc.error_code == "llm_outcome_unknown":
            return unavailable("dialogue_outcome_unknown")
        if exc.status_code == 409 and exc.error_code == "llm_job_already_dispatched":
            return unavailable("dialogue_already_dispatched")
        if exc.status_code in {401, 403}:
            return unavailable("dialogue_api_access")
        if _root_capacity_refusal(exc):
            return unavailable("dialogue_capacity_busy")
        return unavailable("dialogue_rate_limit" if exc.status_code == 429 else "dialogue_provider_unavailable")
    except AccountError as exc:
        rejection = exc.provider_rejection or {}
        if rejection.get("code") == "subscription_sharing_usage_limit_exceeded":
            return unavailable("dialogue_personal_limit")
        if rejection.get("http_status") == 429:
            return unavailable("dialogue_personal_unavailable")
        if rejection.get("code") == "subscription_sharing_usage_unavailable":
            return unavailable("dialogue_personal_unavailable")
        connection = str(exc) in {"ai_connection_changed", "ai_connection_not_enabled"}
        return unavailable("dialogue_reconnect" if connection else "dialogue_provider_unavailable")
    except LlmJobWaitTimeout as exc:
        if conversation_inference.release_observer(request_id, exc.observation["job_id"]):
            return {"ok": True, "status": "observing", "message_mode": "receipt_only",
                    "message": conversation_inference.notice("processing", language),
                    "proposals": [], "effects": [], "source_message_id": request_id}
        return unavailable("dialogue_outcome_unknown")
    except (TimeoutError, TransportError) as exc:
        _LOG.info("Builder dialogue transport unavailable turn=%s route=%s failure=%s selection=%s",
                  hashlib.sha256(request_id.encode()).hexdigest()[:16], transport, type(exc).__name__, source)
        return unavailable("dialogue_provider_unavailable")
    except (ValueError, ValidationError):
        return unavailable("dialogue_invalid_response")
    return {**result, "source_message_id": request_id, "transport": transport, "model": model,
            "selection_source": source, "context_read": receipt}


def _root_capacity_refusal(error) -> bool:
    if error.status_code not in {429, 503}:
        return False
    codes = {"llm_execution_capacity_exhausted", "llm_queue_capacity_exhausted",
             "llm_http_capacity_exhausted", "llm_relay_capacity_exhausted", "redis_capacity_exhausted"}
    if (error.error_code or str(error)) in codes:
        return True
    # Older zone relays wrap the Global Root response in upstream.json.
    payload = error.payload
    for _ in range(3):
        if not isinstance(payload, Mapping):
            break
        if any(isinstance(value, str) and value in codes for value in (payload.get("error"), payload.get("detail"))):
            return True
        upstream = payload.get("upstream")
        payload = upstream.get("json") if isinstance(upstream, Mapping) else None
    return False


@_with_dialogue_reader
def respond_in_application(text: str, *, application_id: str, request_id: str, locale: str = "en",
                           conversation_context=None, conversation_id=None, thread_id=None,
                           cancelled=None, spend_scope=None, spend_run_id=None) -> dict[str, Any]:
    """Answer in an existing publisher-owned project using its current interaction frame.

    The application ID comes from the verified topic. The publisher service resolves
    the primary component and the model selection follows that component. A proposed
    operation and a current job receipt are rechecked after inference.
    """
    from adaos.sdk.builder.applications import get_conversation_context
    from adaos.services.builder.surface import builder_turn_decision
    from adaos.services.policy.invocation import current_invocation

    turn = current_turn() if (current_invocation() or {}).get("conversation_actor_id") else {}
    scoped = (turn.get("scope") == "application" and turn.get("application_id") == application_id
              and turn.get("source_message_id") == request_id)
    references = [row["project_ref"] for row in turn.get("addressed_projects", ())] if scoped else []
    selection = {"reference_projects": references} if references else {}
    snapshot = get_conversation_context(application_id, locale, **selection)
    view = snapshot["view"]
    focus = view["project"]
    kind, _, identity = focus["project_ref"].partition(":")
    frame = {"context": focus, "generation": focus["generation"], "status": view["process"], "actions": view["actions"]}
    projects = view["projects"]
    if scoped and turn.get("project_ref") == focus["project_ref"]:
        navigation = turn["portfolio_frame"]
        frame["context"] = {**focus, **navigation["context"]}
        frame["actions"] = [*frame["actions"], *({**row, "expected_generation": focus["generation"]}
                                                 for row in navigation["actions"])]
    if scoped and turn.get("text") == text and turn.get("conversation_id") == conversation_id and turn.get("thread_id") == thread_id:
        from adaos.services.builder.attended_semantic_edit import maybe_review_native_edit

        exact = maybe_review_native_edit(turn, focus, cancelled=cancelled)
        if exact is not None:
            return {**exact, "owner_context_digest": snapshot["context_digest"]}
    observed_discussion = None
    run = view["process"]
    if scoped and turn.get("text") == text and turn.get("user_ref") and turn.get("discussion_context") is not None:
        from adaos.sdk import development_tickets
        from adaos.services.builder import discussion
        plans = development_tickets._publisher_plans("applications.develop")
        observed_discussion = discussion.model_observation(plans.discussion_snapshot(application_id), turn)
        run = {**run, "discussion": observed_discussion}
    result = respond(text, frame=frame, project=(kind, identity), projects=projects, run=run,
                     reviews=view["reviews"], route=focus.get("route"), reply_to=focus, locale=locale,
                     evidence=snapshot.get("evidence", ()),
                     project_matches=frame["context"].get("project_matches"), request_id=request_id,
                     conversation_context=conversation_context, conversation_id=conversation_id, thread_id=thread_id,
                     cancelled=cancelled, spend_scope=spend_scope, spend_run_id=spend_run_id)
    result["owner_context_digest"] = snapshot["context_digest"]
    if (scoped and result.get("disposition") == "model_unavailable" and result.get("reason") not in
            {"dialogue_cancelled", "dialogue_outcome_unknown", "dialogue_already_dispatched"}):
        pending = [{key: row[key] for key in ("review_id", "generation", "project_ref")}
                   for row in view["reviews"] if row.get("status") == "awaiting_input"
                   and row.get("project_ref") == focus["project_ref"] and row["review_id"] in snapshot.get("review_destinations", {})]
        if pending:
            result["choices"] = pending
    if result.get("observation_ref"):
        from adaos.services.builder import dialogue, dialogue_ingress

        current = get_conversation_context(application_id, locale, **selection)["view"]
        trial_observation = result.get("observation_kind") == "trial_status"
        if trial_observation:
            observation = dialogue.trial_status(current["project"], current["process"])
        else:
            recent = dialogue_ingress.recent_actions(request_id, conversation_id, thread_id)
            process = {**current["process"], "recent_actions": recent}
            if not process.get("prototype_attempt"):
                process["prototype_attempt"] = dialogue.observe_prototype_edit_failure(current["project"], recent, thread_id)
            observation = dialogue.prototype_submission(current["project"], process)
        if not observation or observation["observation_ref"] != result["observation_ref"]:
            result.pop("observation_ref")
            result.pop("observation_kind", None)
            latest = current["project"]
            revision = latest.get("prototype_revision")
            if (not trial_observation and latest.get("project_ref") == focus["project_ref"] and latest.get("change_ref") == focus.get("change_ref")
                    and revision and revision != focus.get("prototype_revision")
                    and current["process"].get("prototype_review") in {"awaiting_decision", "browser_evidence_required", "accepted"}):
                result["message"] = (f"Пока готовился ответ, Builder сохранил ревизию {revision}. Вы можете попросить показать её в этом чате."
                                     if locale == "ru" else f"While I was replying, Builder saved revision {revision}. You can ask to see it here.")
            else:
                result.update(message=builder_turn_decision("unavailable", locale), disposition="context_changed")
    elif result["proposals"] or result.get("scope_delta"):
        current = get_conversation_context(application_id, locale, **selection)
        if current.get("decision_digest", current["context_digest"]) != snapshot.get("decision_digest", snapshot["context_digest"]):
            result.pop("proposal_text", None)
            result.pop("scope_delta", None)
            result.update(message=builder_turn_decision("unavailable", locale), proposals=[], disposition="context_changed")
    if observed_discussion is not None and result.get("ok", True):
        from adaos.services.builder.work_plans import PlanRevisionConflict
        from jsonschema import ValidationError
        try:
            result = discussion.prepare_result(plans, turn, observed_discussion, result)
        except (ValueError, PlanRevisionConflict, ValidationError):
            result.pop("scope_delta", None)
            result.pop("proposal_text", None)
            result.update(proposals=[], disposition="input_required", reason="discussion_review_required",
                message=("План обсуждения пока нельзя подтвердить. Ранее записанные требования сохранены. "
                         "Попросите показать текущий план и уточните только его недостающую часть; работа не запущена."
                         if locale == "ru" else
                         "The discussion draft needs review. Earlier requirements are retained. "
                         "Ask to see the current plan and clarify only the missing part. No work was started."))
    else:
        # Only an authenticated application turn may persist a discussion.
        result.pop("scope_delta", None)
    return result


def prepare_reply(result: Mapping[str, Any]) -> dict[str, Any]:
    """Return one Router reply for this verified Builder message. Never invoke a proposed action.

    Ordinary answers keep their message. Choices are checked against the current owner and carry
    a response_envelope for the originating chat. Read a consumed choice using read_confirmed_action.
    """
    from adaos.sdk.io.context import get_current_meta
    from adaos.services.builder import dialogue_choices, dialogue_ingress

    if not result.get("proposals"):
        if not isinstance(result.get("message"), str) or not result["message"].strip():
            raise ValueError("A Builder dialogue reply needs a message")
        # A provider or scope error is still a valid answer to deliver in the user's topic.
        message = result["message"]
        if result.get("disposition") == "choose_project":
            message += "".join(f"\n{i}. {r['name']} ({r['project_ref']})" for i, r in enumerate(result["choices"], 1))
        elif result.get("disposition") == "choose_review" or (result.get("disposition") == "model_unavailable" and result.get("choices")):
            keep_failure = result["disposition"] == "model_unavailable"
            turn = current_turn()
            current, links = [], {}
            if (turn.get("scope") == "application" and turn.get("application_id")
                    and turn.get("source_message_id") == result.get("source_message_id")):
                from adaos.sdk.builder.applications import get_conversation_context
                with dialogue_ingress.bind_messenger_user("builder_skill", "chat", get_current_meta()):
                    snapshot = get_conversation_context(turn["application_id"], turn["locale"])
                bound = {(r["review_id"], r["generation"], r["project_ref"]) for r in result["choices"]}
                links = snapshot.get("review_destinations") or {}
                current = [r for r in snapshot["view"]["reviews"] if r.get("status") == "awaiting_input"
                           and (r["review_id"], r["generation"], r["project_ref"]) in bound
                           and (not keep_failure or r["review_id"] in links)]
            if not current and not keep_failure:
                return dialogue_choices.unavailable(turn.get("locale"), "changed_review")
            result = {**result, "choices": current}
            if current and keep_failure:
                from adaos.services.builder.surface import builder_turn_decision
                message += "\n\n" + builder_turn_decision("dialogue_current_reviews", turn["locale"])
            for i, row in enumerate(current, 1):
                message += f"\n{i}. {row['prompt']}"
                if links.get(row["review_id"]):
                    message += "\n" + links[row["review_id"]]
        return {**result, "message": message, "ok": True}
    turn = current_turn()
    if turn.get("status") != "ready" or result.get("source_message_id") != turn.get("source_message_id"):
        return dialogue_choices.unavailable(turn.get("locale"))
    meta = get_current_meta()
    review = None
    if any(p.get("disposition") == "present_review" for p in result["proposals"]) and turn.get("application_id"):
        from adaos.sdk.builder.applications import get_conversation_context
        with dialogue_ingress.bind_messenger_user("builder_skill", "chat", meta):
            review = get_conversation_context(turn["application_id"], turn["locale"])
    actor = turn["actor_ref"].split(":", 2)
    transport = actor[1] if len(actor) == 3 and actor[0] == "transport" and actor[1] in {"telegram", "max"} else "web"
    with dialogue_ingress.bind_messenger_user("builder_skill", "chat", meta), dialogue_ingress.router_topic_context(source_id=turn["source_message_id"]):
        return dialogue_choices.present(turn, result, transport=transport, review_snapshot=review)


def read_confirmed_action(response_id: str) -> dict[str, Any]:
    """Read the exact decision from the current authenticated Builder receiver. Takes no caller-supplied scope.

    ready returns operation, command, target_ref, input_text, project_title, actor_ref, focus_ref, project_ref, change_ref,
    frame_generation, candidate_id, prototype_revision, locale and the original topic. For creation use the signed
    project_title for the display name and input_text for the brief. Historical choices can lack project_title.
    Use response_id for idempotency.
    handled or in_progress returns the durable outcome. unavailable carries a reason. Only ready admits handling.
    """
    from adaos.services.builder import dialogue_decisions
    return dialogue_decisions.read_confirmed_action(response_id)


def handle_confirmed_action(response_id: str, apply) -> dict[str, Any]:
    """Dispatch one scoped choice to an application-owned callback; repeats return its durable receipt.

    apply(choice) returns status=succeeded with a durable receipt_ref, dispatched with an attempt_id,
    or input_required/rejected with a reason_code. The callback admits work and returns its receipt promptly.
    A callback fault yields outcome_unknown. Inspect the receipt before any new action.
    """
    from adaos.services.builder import dialogue_decisions
    return dialogue_decisions.handle_confirmed_action(response_id, apply)


def select_confirmed_project(response_id: str) -> dict[str, Any]:
    """Restore the selected project topic for this person after a signed builder.project.select choice.

    Supply the response_id delivered to the verified Builder receiver. On success the outcome
    contains receipt_ref, selected_project_ref and destination_thread_id. A later turn from this
    participant continues there, including after restart. Preview and other participants have their own selection.
    """
    from adaos.services.builder import dialogue_decisions
    return dialogue_decisions.select_confirmed_project(response_id)


def invoke_confirmed_workflow(response_id: str) -> dict[str, Any]:
    """Deliver a signed stage command once, in its owning project, and return the durable outcome.

    Use for a ready application choice whose command differs from its surface operation. The SDK
    loads the exact response, actor, project, reviewed inputs and target. target_ref is a mapping
    describing the Change, Candidate or other object acted on; project_ref selects the workflow.
    """
    from adaos.services.builder import dialogue_decisions

    return dialogue_decisions.invoke_confirmed_workflow(response_id)


def _root_dialogue(messages, *, model, tools, request_id, cancelled, spend_scope, spend_run_id, locale=None, reasoning=None):
    import json
    from adaos.sdk.llm.llm_client import send_response
    from adaos.services.builder import dialogue
    from adaos.services import conversation_inference

    history = [{"role": "developer", "content": dialogue.INSTRUCTIONS}, *messages]
    reads = []
    seen = set()
    for step in range(tools.max_provider_calls):
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Builder dialogue cancelled")
        may_read = step + 1 < tools.max_provider_calls and len(reads) < tools.max_tool_calls
        definitions = tools.first_definitions if step == 0 else tools.definitions
        choice = "required" if step == 0 else ("auto" if may_read else "none")
        result = send_response(history, model=model, profile_scope="development",
                               max_tokens=5000 if tools.view["process"].get("discussion") else 1700,
                               timeout=60, request_id=f"{request_id}.dialogue.{step}",
                               durable=True, cancelled=cancelled,
                               on_admission=conversation_inference.observer(request_id, step=step, locale=locale,
                                   dialogue_transport="root", context_read=any(r["name"] == dialogue.READ["name"] for r in reads)),
                               spend_scope=spend_scope, spend_run_id=spend_run_id, text=tools.reply_format(),
                               tools=definitions, tool_choice=choice, parallel_tool_calls=False, reasoning=reasoning)
        output = (result.get("response") or result).get("output") or []
        calls = [item for item in output if item.get("type") == "function_call"]
        if not calls:
            if any(row["name"] == dialogue.READ["name"] for row in reads) and result.get("output_text"):
                return result["output_text"], {"provider_calls": step + 1, "reads": reads}
            raise ValueError("Builder did not read the current context or return a reply")
        if not may_read or len(calls) != 1:
            raise ValueError("Builder exceeded its context read budget")
        call = calls[0]
        identity = call.get("call_id")
        if not isinstance(identity, str) or not identity or identity in seen or call.get("name") not in {d["name"] for d in definitions}:
            raise ValueError("Invalid Builder context read ID")
        seen.add(identity)
        arguments = json.loads(call["arguments"])
        facts = tools.execute(call["name"], arguments)
        reads.append({"name": call["name"], **arguments})
        history.extend(output)
        history.append({"type": "function_call_output", "call_id": identity,
                        "output": json.dumps(facts, ensure_ascii=False)})
    raise ValueError("Builder dialogue did not finish")


def interpret_turn(text: str, *, frame, request_id: str, project=None, projects=(), reviews=(),
                   run=None, route=None, reply_to=None, project_matches=None, cancelled=None,
                   spend_scope=None, spend_run_id=None, locale=None, observe_proposal=None) -> dict[str, Any]:
    """Interpret one user turn against already authorized observations. Returns proposals only.

    Pass the current Interaction frame, visible project shortlist, pending reviews and
    journaled run. An explicit project is a (kind, id) pair used for model selection.
    New conversations inherit the verified user's model before a project exists.
    Pass the enclosing Run's API spend scope to charge both observations to it.
    """
    from adaos.services.builder.conversation_turn import FORMAT, INSTRUCTIONS, TOOLSET, TurnTools, inspect_proposal, turn_view
    from adaos.services import conversation_inference

    if not isinstance(text, str) or not text.strip() or len(text) > 8000 or not request_id or len(request_id) > 180:
        raise ValueError("A bounded user turn and stable source message ID are required")
    tools = TurnTools(turn_view(frame, projects=projects, reviews=reviews, run=run, route=route,
                               reply_to=reply_to, project_matches=project_matches))
    model, selection, source = _dialog_model(project)
    effort = selection.get("reasoning_effort")
    messages = [{"role": "user", "content": text}]
    if selection.get("resource_ref"):
        from adaos.sdk import ai
        output = "".join(ai.stream(model=model, inputs=messages, instructions=INSTRUCTIONS,
                                   expected_binding=selection["binding_ref"], text=FORMAT, cancelled=cancelled,
                                   request_id=request_id, toolset={"id": TOOLSET, "view": tools.view},
                                   on_admission=conversation_inference.observer(request_id, locale=locale),
                                   **({"reasoning_effort": effort} if effort else {})))
        transport = "personal"
        receipt = {"tool": "read_builder_turn", "provider_calls": 2}
    else:
        output, receipt = _root_turn(messages, model=model, tools=tools, request_id=request_id, cancelled=cancelled, locale=locale,
                                     spend_scope=spend_scope, spend_run_id=spend_run_id,
                                     **({"reasoning": {"effort": effort}} if effort else {}))
        transport = "root"
    result = inspect_proposal(output, tools, locale=locale or (frame.get("locale_context") or {}).get("locale"))
    if observe_proposal is not None:
        import json
        observe_proposal(json.loads(output))
    return {**result, "transport": transport, "model": model,
            "selection_source": source, "context_read": receipt}


def _root_turn(messages, *, model, tools, request_id, cancelled, spend_scope, spend_run_id, locale=None, reasoning=None):
    import json
    from adaos.sdk.llm.llm_client import send_response
    from adaos.services.builder.conversation_turn import FORMAT, INSTRUCTIONS, READ
    from adaos.services import conversation_inference

    def request(messages, suffix, **kwargs):
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Builder turn cancelled")
        return send_response(messages, model=model, profile_scope="development",
                             max_tokens=1250, timeout=60, request_id=f"{request_id}.{suffix}",
                             durable=True, cancelled=cancelled,
                             on_admission=conversation_inference.observer(request_id, step=int(suffix=="propose"), locale=locale),
                             spend_scope=spend_scope, spend_run_id=spend_run_id, reasoning=reasoning, **kwargs)

    history = [{"role": "developer", "content": INSTRUCTIONS}, *messages]
    first = request(history, "read", tools=[READ], tool_choice="required", parallel_tool_calls=False)
    output = (first.get("response") or first).get("output") or []
    calls = [item for item in output if item.get("type") == "function_call"]
    if len(calls) != 1 or not calls[0].get("call_id"):
        raise ValueError("Builder turn requires one scoped context read")
    call = calls[0]
    arguments = json.loads(call["arguments"])
    result = tools.execute(call["name"], arguments)
    history.extend(output)
    history.append({"type": "function_call_output", "call_id": call["call_id"],
                    "output": json.dumps(result, ensure_ascii=False)})
    final = request(history, "propose", text=FORMAT)
    if not final.get("output_text"):
        raise ValueError("Builder turn did not return an interpretation")
    return final["output_text"], {"tool": call["name"], "provider_calls": 2, "sections": arguments["sections"]}


def emit_intent_proposal(
    artifact_root: Path | str,
    *,
    manifest_name: str,
    intent_id: str,
    source_text: str,
    source_message_id: str,
    conversation_id: str,
    locale: str,
    channel: str,
    modality: str = "text",
    slots: Mapping[str, Any] | None = None,
    workflow_instance_ref: Mapping[str, Any] | None = None,
    allowed_command_snapshot: Sequence[Mapping[str, Any]] = (),
    context_ref: Mapping[str, Any] | None = None,
    reply_route_ref: Mapping[str, Any] | None = None,
    confidence: float = 1.0,
) -> dict[str, Any]:
    from adaos.services.conversational_ingress import mediate_package_intent

    return mediate_package_intent(
        artifact_root,
        manifest_name=manifest_name,
        intent_id=intent_id,
        source_text=source_text,
        source_message_id=source_message_id,
        conversation_id=conversation_id,
        locale=locale,
        channel=channel,
        modality=modality,
        slots=slots,
        workflow_instance_ref=workflow_instance_ref,
        allowed_command_snapshot=allowed_command_snapshot,
        context_ref=context_ref,
        reply_route_ref=reply_route_ref,
        confidence=confidence,
    )


def semantic_output(
    artifact_root: Path | str,
    *,
    manifest_name: str,
    output_ref: str,
    conversation_id: str,
    locale: str,
    correlation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from adaos.services.conversational_ingress import semantic_output_from_package

    return semantic_output_from_package(
        artifact_root,
        manifest_name=manifest_name,
        output_ref=output_ref,
        conversation_id=conversation_id,
        locale=locale,
        correlation=correlation,
    )


def promote_teacher_candidate(
    candidate_id: str,
    *,
    privacy_scope: str | None = None,
    actor: str = "builder",
) -> dict[str, Any]:
    from adaos.services.nlu.teacher_overlay_store import promote_candidate_to_builder_change

    return promote_candidate_to_builder_change(
        candidate_id,
        privacy_scope=privacy_scope,
        actor=actor,
    )


__all__ = ["current_turn", "emit_intent_proposal", "handle_confirmed_action", "interpret_turn", "invoke_confirmed_workflow", "prepare_reply", "read_confirmed_action", "select_confirmed_project", "promote_teacher_candidate", "respond",
           "respond_in_application", "semantic_output"]
