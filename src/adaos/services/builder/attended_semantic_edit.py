"""Prepare an exact Prototype change from a verified ordinary Web conversation."""
from __future__ import annotations

from collections.abc import Mapping

from . import semantic_edit_requests, semantic_options
from .activity_advice_revision import discover_advice_suggestion_scope, parse_advice_suggestion
from .activity_order_revision import parse_order_refinement
from .attended_activity_order_scope import discover_order_suggestion_scope, parse_order_suggestion
from .attended_copy_refinement import parse_copy_refinement
from .attended_model_scope import discover_copy_scope, parse_copy_suggestion
from .dialogue_ingress import router_topic_context
from .semantic_admission import SemanticAdmissionService
from .surface import builder_turn_decision


def maybe_review_native_edit(turn: Mapping, focus: Mapping, *, cancelled=None) -> dict | None:
    # This is not a second language interpreter or an integration endpoint.
    # Only the owning application/thread and the verified Web author can use
    # the exact-edit shortcut; open questions keep the ordinary model route.
    project = turn.get("project_ref") or ""
    identity = project.removeprefix("scenario:")
    actor = turn.get("actor_ref")
    if (turn.get("status") != "ready" or turn.get("scope") != "application"
            or not project.startswith("scenario:") or not identity or focus.get("project_ref") != project
            or turn.get("thread_id") != "prompt-project:" + project
            or turn.get("ingress_route_id") != "voice_chat"
            or not actor or actor != turn.get("user_ref") or not actor.startswith("user:")):
        return None
    order_reply = parse_order_refinement(turn["text"])
    refinement = order_reply if order_reply is not None else parse_copy_refinement(turn["text"])
    refinement_kind = "order" if order_reply is not None else "copy"
    refinement_family = "activity_order" if order_reply is not None else "copy"
    literal = semantic_edit_requests.parse_request(turn["text"]) if refinement is None else None
    order_request = literal is not None and (literal["kind"] == "moment_order"
        or literal.get("reason") == "exact_panel_and_activity_names_required")
    advice_request = literal is not None and (literal["kind"] == "moment_advice"
        or literal.get("reason") == "activity_advice_exact_request")
    suggestion = parse_copy_suggestion(turn["text"]) if literal is None and refinement is None else None
    suggestion = suggestion or (parse_order_suggestion(turn["text"]) if literal is None and refinement is None else None)
    suggestion = suggestion or (parse_advice_suggestion(turn["text"]) if literal is None and refinement is None else None)
    order_suggestion = suggestion is not None and suggestion.get("kind") == "order_suggestion"
    advice_suggestion = suggestion is not None and suggestion.get("kind") == "advice_suggestion"
    if turn.get("addressed_projects") and refinement is None and not (
            order_suggestion or order_request or advice_request or advice_suggestion):
        return None
    if literal is None and suggestion is None and refinement is None:
        return None

    from adaos.sdk import access, chat
    from adaos.services.conversation_links import BUILDER_CHANNEL_ID

    source_id = turn["source_message_id"]
    locale = turn.get("locale") or "en"
    russian = locale.startswith("ru")
    reply = {"source_message_id": source_id, "proposals": [], "effects": [], "model_calls": 0}

    def stop(reason: str, ru: str, en: str) -> dict:
        return {**reply, "disposition": "input_required", "reason": reason, "message": ru if russian else en}

    def cancelled_reply() -> dict:
        return stop("dialogue_cancelled", "Подготовка изменения остановлена. Прототип не менялся.",
                    "Change preparation was stopped. The Prototype was not edited.")

    def hint(reason):
        return {**reply, "disposition": "input_required", "reason": reason,
                "message": builder_turn_decision(reason, locale)}

    if refinement is not None:
        if turn.get("addressed_projects"):
            return hint(refinement_family + "_refinement_unavailable")
        if refinement["status"] not in {"exact_text", "exact_pair"}:
            return hint(refinement_family + "_refinement_expected")
    if turn.get("addressed_projects") and (order_suggestion or order_request):
        return hint("activity_order_suggestion_scope")
    if turn.get("addressed_projects") and (advice_request or advice_suggestion):
        return hint("activity_advice_exact_moment")
    service = SemanticAdmissionService.from_context()
    try:
        head = service.graph.workflow._committed_prototype_publication("scenario", identity, include_snapshot=False)
        if head is None:
            if refinement is not None:
                return hint(refinement_family + "_refinement_unavailable")
            if order_request or order_suggestion:
                return hint("activity_order_needs_prototype")
            if advice_request or advice_suggestion:
                return hint("activity_advice_needs_prototype")
            return hint("copy_suggestion_needs_prototype") if suggestion is not None else None
        if cancelled is not None and cancelled.is_set():
            return cancelled_reply()
        if not focus.get("prototype_revision") or head["seed"]["revision"] != focus["prototype_revision"]:
            return stop("prototype_changed", "Прототип сменился. Откройте текущую редакцию и повторите запрос.",
                        "The Prototype changed. Open the current revision and repeat your request.")
        access.require("workspace.write")
        proposal = None
        if suggestion is not None:
            # Keep inference inside the admitted skill execution. Only the
            # subsequent interaction uses the Router's ledger context.
            proposal = _propose_scoped_review(service, turn, head, suggestion, cancelled=cancelled)
            reply["model_calls"] = proposal.get("model_calls", 0)
            if proposal["status"] == "cancelled":
                return cancelled_reply()
            if proposal["status"] != "review_ready":
                return hint(proposal["reason"])
        with router_topic_context(source_id=source_id):
            address = {"conversation_id": turn["conversation_id"], "thread_id": turn["thread_id"],
                       "webspace_id": turn["webspace_id"], "principal_scope": [actor], "locale": locale}
            if refinement is not None:
                result = semantic_options.present_refinement(service, turn, focus["prototype_revision"], refinement_kind)
            elif proposal is not None:
                decision = semantic_options.present_model_decision(service, project_ref=project,
                    admission_id=proposal["admission_id"], allow_chat_refinement=True, **address)
                result = {**decision, "status": "review_ready"}
            else:
                result = semantic_options.present_verbatim_review(service, project_ref=project, instruction=turn["text"],
                    source_message_id=source_id, expected_revision=focus["prototype_revision"],
                    allow_chat_refinement=True, **address)
            if result["status"] == "no_change":
                return {**reply, "disposition": "no_change", "message": (
                    "В текущем прототипе уже так. Новая редакция не нужна." if russian else
                    "The current Prototype already matches. No new revision is needed.")}
            if result["status"] != "review_ready":
                if refinement is not None:
                    return hint(refinement_family + "_" + result["status"])
                if order_request:
                    if result.get("reason") == "panel_order_names_unavailable":
                        return hint("activity_order_names_unavailable")
                    return hint("activity_order_exact_names")
                if advice_request:
                    return hint(result.get("reason", "activity_advice_exact_request"))
                if literal["kind"] == "undo":
                    return stop("explicit_inverse_required",
                        "У последнего изменения нет подходящего точного отменяющего действия. Опишите, что вернуть.",
                        "The last change has no matching exact reversal. Describe what you want to restore.")
                return stop("semantic_edit_needs_clarification",
                    "Укажите точные надписи в кавычках и язык. Прототип не изменён.",
                    "Use the exact visible labels in quotes and specify their language. The Prototype was not edited.")
            interaction = result["interaction"]
            presentation = chat.prepare_presentation(interaction, conversation_id=turn["conversation_id"],
                owner=semantic_options.OWNER, channel_id=BUILDER_CHANNEL_ID, route_id="voice_chat",
                request_id=source_id, meta={"io_type": "web", "locale": locale})
    except PermissionError:
        return stop("development_access_required", "Нет доступа на изменение этого прототипа.",
                    "You do not have edit access to this Prototype.")
    except (ValueError, FileNotFoundError):
        return stop("semantic_edit_unavailable", "Не удалось подготовить изменение для текущего прототипа. Ничего не применено.",
                    "I could not prepare a change for the current Prototype. Nothing was applied.")

    # Publish the canonical interaction for Pending Actions, where the typed
    # before/after is visible next to the button. Chat itself must not expose
    # an Apply shortcut detached from the evidence.
    message = ("Изменение готово к проверке. Сравните «до» и «после» в списке ожидающих действий."
               if russian else "Your change is ready to review. Compare before and after in Pending Actions.")
    envelope = {**presentation["response_envelope"], "content": [{"type": "text", "text": message}], "actions": []}
    return {**reply, "disposition": "semantic_review_ready", "message": message, "response_envelope": envelope}


def _propose_scoped_review(service, turn, head, parsed, *, cancelled):
    """Use the already selected personal provider without widening one reviewed property."""
    from adaos.sdk import ai
    from adaos.sdk.builder.conversation import _dialog_model
    from adaos.sdk.llm.llm_client import LlmJobWaitTimeout
    from adaos.services.ai.chatgpt import AccountError
    from adaos.services.root.client import RootHttpError

    from .publication_edit_basis import PublicationEditBasis
    from .semantic_graph import MOMENT_ADVICE_COPY, MOMENT_MEMBER_ORDER
    from .semantic_proposer import SemanticProposer

    if parsed["status"] != "parsed":
        return parsed
    authored_order = parsed.get("kind") == "order_suggestion"
    authored_advice = parsed.get("kind") == "advice_suggestion"
    if authored_order:
        discover_scope, operation = discover_order_suggestion_scope, MOMENT_MEMBER_ORDER
        reason_prefix = "activity_order_suggestion_"
    elif authored_advice:
        discover_scope, operation = discover_advice_suggestion_scope, MOMENT_ADVICE_COPY
        reason_prefix = "activity_advice_suggestion_"
    else:
        discover_scope, operation = discover_copy_scope, "label.set"
        reason_prefix = "copy_suggestion_"
    project = turn["project_ref"]
    identity = project.removeprefix("scenario:")
    base = PublicationEditBasis.current(service.graph.workflow, identity)
    if not base or base.publication_ref != head["publication_ref"]:
        return {"status": "unavailable", "reason": reason_prefix + "not_ready"}
    scope = discover_scope(base.document, parsed)
    if scope["status"] != "scoped":
        return scope
    try:
        model, profile, _selection_source = _dialog_model(("scenario", identity))
    except ValueError:
        return {"status": "unavailable", "reason": reason_prefix + "select_chatgpt"}
    if (not model or profile.get("resource_ref") != ai.RESOURCE_REF or not profile.get("binding_ref")
            or profile.get("subscription_output_policy") != "provider_default"):
        return {"status": "unavailable", "reason": reason_prefix + "select_chatgpt"}
    if cancelled is not None and cancelled.is_set():
        return {"status": "cancelled"}
    admission = service.begin(project_ref=project, instruction=turn["text"], source_message_id=turn["source_message_id"],
        write_refs=scope["write_refs"], write_properties=scope["write_properties"],
        operation_kinds=[operation],
        expected_publication_ref=base.publication_ref, expected_revision=base.revision,
        require_human_decision=True, _model_order_scope=scope.get("order_scope"), _model_advice_scope=scope.get("advice_scope"))
    try:
        prepared = SemanticProposer(service).propose(project_ref=project, admission_id=admission["admission_id"], model=model,
            max_tokens=1024, timeout_s=150, reasoning_effort="low", output_mode=parsed["output_mode"],
            ai_resource_ref=ai.RESOURCE_REF, ai_expected_binding=profile["binding_ref"], subscription_output_policy="provider_default")
    except (AccountError, LlmJobWaitTimeout, RootHttpError, TimeoutError, ValueError):
        from adaos.sdk.builder.semantic_ui import proposal_observation

        observed = proposal_observation(project_ref=project, admission_id=admission["admission_id"])
        return {"status": "unavailable", "reason": reason_prefix + "not_ready", "model_calls": observed["model_calls"]}
    calls = prepared["model_calls"]
    if cancelled is not None and cancelled.is_set():
        return {"status": "cancelled", "model_calls": calls}
    if prepared["status"] not in {"review_ready", "options_ready"}:
        reason = reason_prefix + ("not_ready" if prepared["status"] == "stale_contract" else "no_effect")
        return {"status": "unavailable", "reason": reason, "model_calls": calls}
    return {"status": "review_ready", "model_calls": calls, "admission_id": admission["admission_id"]}
