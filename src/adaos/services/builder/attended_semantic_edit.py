"""Prepare an exact Prototype change from a verified ordinary Web conversation."""
from __future__ import annotations

from collections.abc import Mapping

from . import semantic_edit_requests, semantic_options
from .dialogue_ingress import router_topic_context
from .semantic_admission import SemanticAdmissionService


def maybe_review_native_edit(turn: Mapping, focus: Mapping, *, cancelled=None) -> dict | None:
    # This is not a second language interpreter or an integration endpoint.
    # Only the owning application/thread and the verified Web author can use
    # the exact-edit shortcut; open questions keep the ordinary model route.
    project = turn.get("project_ref") or ""
    identity = project.removeprefix("scenario:")
    actor = turn.get("actor_ref")
    if (turn.get("status") != "ready" or turn.get("scope") != "application"
            or not project.startswith("scenario:") or not identity or focus.get("project_ref") != project
            or turn.get("thread_id") != "prompt-project:" + project or turn.get("addressed_projects")
            or turn.get("ingress_route_id") != "voice_chat"
            or not actor or actor != turn.get("user_ref") or not actor.startswith("user:")):
        return None
    parsed = semantic_edit_requests.parse_request(turn["text"])
    if parsed is None:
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

    service = SemanticAdmissionService.from_context()
    try:
        head = service.graph.workflow._committed_prototype_publication("scenario", identity, include_snapshot=False)
        if head is None:
            return None
        if cancelled is not None and cancelled.is_set():
            return cancelled_reply()
        if not focus.get("prototype_revision") or head["seed"]["revision"] != focus["prototype_revision"]:
            return stop("prototype_changed", "Прототип сменился. Откройте текущую редакцию и повторите запрос.",
                        "The Prototype changed. Open the current revision and repeat your request.")
        access.require("workspace.write")
        with router_topic_context(source_id=source_id):
            result = semantic_options.present_verbatim_review(service, project_ref=project, instruction=turn["text"],
                source_message_id=source_id, expected_revision=focus["prototype_revision"],
                conversation_id=turn["conversation_id"], thread_id=turn["thread_id"],
                webspace_id=turn["webspace_id"], principal_scope=[actor], locale=locale)
            if result["status"] == "no_change":
                return {**reply, "disposition": "no_change", "message": (
                    "В текущем прототипе уже так. Новая редакция не нужна." if russian else
                    "The current Prototype already matches. No new revision is needed.")}
            if result["status"] != "review_ready":
                if parsed["kind"] == "undo":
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
