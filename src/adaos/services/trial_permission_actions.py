"""Personal presentation of the exact outstanding Builder Trial decision."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adaos.services.development_tickets import (
    PUBLICATION_PERMISSION_PENDING_ACTION_KIND,
    DevelopmentTicketService,
)
from adaos.services.personalization_runtime import current_user_id


def owner_ref(ctx: Any) -> str:
    return f"user:{current_user_id(ctx)}"


def active_request(ticket: Mapping[str, Any]) -> dict[str, Any] | None:
    request = DevelopmentTicketService.publication_permission_request(ticket)
    if not request:
        return None
    for ref in reversed(ticket.get("pending_action_refs") or []):
        if (
            ref.get("kind") == PUBLICATION_PERMISSION_PENDING_ACTION_KIND
            and ref.get("status") in {"pending", "postponed"}
            and ref.get("task_id") == request["task_id"]
            and ref.get("package_digest") == request["package_digest"]
            and ref.get("id")
        ):
            return {**request, "action_id": ref["id"], "ticket_id": ticket["ticket_id"]}
    return None


def matches_action(request: Mapping[str, Any], action: Mapping[str, Any]) -> bool:
    domain = action.get("domain_ref") or {}
    return (
        action.get("id") == request["action_id"]
        and action.get("webspace_id") == request["webspace_id"]
        and action.get("kind") == PUBLICATION_PERMISSION_PENDING_ACTION_KIND
        and all(domain.get(key) == request[key] for key in (
            "ticket_id", "task_id", "package_digest", "object_type", "object_id",
        ))
    )


def require_response_authority(ctx: Any, responder: Mapping[str, Any] | None) -> None:
    if not responder or responder.get("verified") is not True or responder.get("actor") != owner_ref(ctx):
        raise PermissionError("Trial permission response requires the verified owner")


def is_current(action: Mapping[str, Any]) -> bool:
    ticket = DevelopmentTicketService().get_ticket(str((action.get("domain_ref") or {}).get("ticket_id") or ""))
    request = active_request(ticket) if ticket else None
    return bool(request and matches_action(request, action))


_PERMISSIONS = {
    "ai.inference": ("request model responses", "отправлять запросы модели"),
    "network.egress": ("make outgoing network requests", "выполнять исходящие сетевые запросы"),
    "applications.read": ("read the application catalog", "читать каталог приложений"),
    "applications.plan": ("plan application changes", "планировать изменения приложений"),
    "applications.apply": ("apply application changes", "применять изменения приложений"),
    "applications.develop": ("develop applications", "разрабатывать приложения"),
    "applications.publish": ("publish application releases", "публиковать релизы приложений"),
    "applications.recover": ("recover applications", "восстанавливать приложения"),
    "applications.report": ("submit and review application reports", "отправлять и разбирать отчёты о приложениях"),
    "development.read.tickets": ("read Dev Tickets", "читать Dev Tickets"),
    "development.write.tickets": ("create and update Dev Tickets", "создавать и изменять Dev Tickets"),
    "external_provider.use": ("call external providers", "обращаться к внешним провайдерам"),
    "storage.relational": ("use relational storage", "использовать реляционное хранилище"),
    "workspace.read": ("read workspace data", "читать данные рабочего пространства"),
    "workspace.write": ("write workspace data", "записывать данные рабочего пространства"),
}


def reviewed_trial_project(session: Mapping[str, Any], object_type: str, object_id: str, task_id: str, package_digest: str) -> dict | None:
    """Associate the version of an applied composition with its reviewed component."""
    readiness = session.get("completion_readiness")
    if not isinstance(readiness, Mapping):
        return None
    project = readiness.get("project_composition_checkpoint")
    component_ref = f"{object_type}:{object_id}"
    if (not isinstance(project, Mapping) or not task_id or not package_digest or session.get("current_task_id") != task_id
            or project.get("status") != "applied" or project.get("task_id") != task_id
            or not str(project.get("project_ref") or "").startswith("project:") or not project.get("version")
            or component_ref not in (project.get("checkpointed_component_refs") or [])):
        return None
    for row in readiness.get("vcs_checkpoints") or []:
        if (isinstance(row, Mapping) and row.get("ok") is True and row.get("kind") == object_type and row.get("name") == object_id
                and row.get("package_digest") == package_digest):
            return {"project_ref": project["project_ref"], "version": project["version"], "task_id": task_id,
                    "package_digest": package_digest, "component_ref": component_ref}
    return None


def _decision_project(meta: Mapping[str, Any], request: Mapping[str, Any]) -> dict | None:
    component_ref = f"{request['object_type']}:{request['object_id']}"
    if "trial_project" in meta:
        project = meta["trial_project"]
        if (isinstance(project, dict) and project.get("component_ref") == component_ref
                and project.get("task_id") == request["task_id"] and project.get("package_digest") == request["package_digest"]):
            return project
        return None
    if meta.get("session_id"):
        # Older tickets retained the package version alone. Read only their original
        # Builder session and require both the task and immutable package to match.
        from adaos.services.builder.automation import BuilderAutomationService

        try:
            session = BuilderAutomationService.from_context(background=False).get_session(request["object_type"], request["object_id"])
        except (OSError, RuntimeError, ValueError):
            return None
        if session and session.get("session_id") == meta["session_id"]:
            return reviewed_trial_project(session, request["object_type"], request["object_id"], request["task_id"], request["package_digest"])
    return None


def decision_copy(ticket: Mapping[str, Any], request: Mapping[str, Any], *, locale: str) -> dict[str, Any]:
    meta = ticket.get("metadata") or {}
    project = _decision_project(meta, request) or {}
    project_id = str(project.get("project_ref") or "").removeprefix("project:")
    title = str(meta.get("application_title") or _application_title(project_id or request["object_id"]))[:160]
    subject = " ".join(filter(None, (title, str(project.get("version") or "")[:64])))
    ru = str(locale).lower().startswith("ru")
    permissions = sorted(set(request["permissions"]))
    purposes = meta.get("permission_purposes")
    if any(meta.get(key) != request[key] for key in ("task_id", "package_digest")):
        purposes = None
    bullets = []
    for permission in permissions:
        label = _PERMISSIONS.get(permission, (permission, permission))[int(ru)]
        purpose = purposes.get(permission) if isinstance(purposes, Mapping) else None
        description = " ".join(purpose.split())[:220] if isinstance(purpose, str) else ""
        bullets.append(f"• {label} · {description}" if description else f"• {label}")
    if ru:
        heading = f"{subject} · Разрешения для Trial"
        question = "Builder завершил проверки и ждёт разрешения на пробный запуск перед Beta."
        effect = "Разрешение действует для этой сборки. Builder продолжит проверку в Trial. При отказе переход в Beta остановится."
        labels = {"approve": "Разрешить для Trial", "refuse": "Отказать", "postpone": "Решить позже"}
    else:
        heading = f"{subject} · Trial permissions"
        question = "Builder has validated the build and needs permission to run its Trial before Beta."
        effect = "Permission applies to this build. Builder will continue the Trial. Refusing stops the transition to Beta."
        labels = {"approve": "Allow for this Trial", "refuse": "Refuse", "postpone": "Decide later"}
    package_type = {"scenario": ("Scenario package", "Пакет сценария"), "skill": ("Skill package", "Пакет навыка")}
    component = package_type[request["object_type"]][int(ru)]
    package = " ".join(filter(None, (component, request["object_id"], str(meta.get("package_version") or "")[:64])))
    return {"title": heading, "subject": subject, "request_text": "\n".join([package, question, *bullets, "", effect]), "labels": labels}


def _application_title(object_id: str) -> str:
    from adaos.services.applications.store import ApplicationStore, ApplicationStoreError
    from adaos.services.runtime_paths import current_authority_state_dir

    try:
        display = ApplicationStore(current_authority_state_dir()).get_application(object_id).display
    except (ApplicationStoreError, FileNotFoundError, ValueError):
        return object_id
    return str(display.get("title") or display.get("name") or object_id)


def present(action: Mapping[str, Any], ticket: Mapping[str, Any], request: Mapping[str, Any], *, locale: str) -> dict[str, Any]:
    copy = decision_copy(ticket, request, locale=locale)
    choices = [
        {**{key: value for key, value in choice.items() if key != "label_i18n"},
         "label": copy["labels"].get(choice["id"], choice.get("label"))}
        for choice in action.get("allowed_actions") or []
    ]
    return {
        **action,
        "title": copy["title"],
        "summary": "",
        "request_text": copy["request_text"],
        "allowed_actions": choices,
        "process": {
            "id": request["task_id"],
            "title": copy["subject"],
            "stage": "Разрешение на Trial" if str(locale).lower().startswith("ru") else "Trial permission",
            "owner": "Builder",
        },
    }


def _past_requests(ticket: Mapping[str, Any]):
    scope = ticket.get("target_scope") or {}
    for ref in ticket.get("pending_action_refs") or []:
        if (ref.get("kind") == PUBLICATION_PERMISSION_PENDING_ACTION_KIND
                and ref.get("status") in {"responded", "expired", "cancelled", "superseded"}
                and all(ref.get(key) for key in ("id", "task_id", "package_digest", "webspace_id"))):
            yield {"action_id": ref["id"], "ticket_id": ticket["ticket_id"],
                   "object_type": scope.get("type"), "object_id": scope.get("id"),
                   **{key: ref[key] for key in ("task_id", "package_digest", "webspace_id")}}


async def list_personal_actions(ctx: Any, *, principal: Mapping[str, Any], locale: str = "en",
                                history: bool = False) -> list[dict[str, Any]]:
    """Render the same legacy action in the owner's authenticated sessions."""
    if principal.get("kind") != "user" or principal.get("actor_id") != owner_ref(ctx):
        return []
    from adaos.services.pending_actions import list_pending_actions_async
    from adaos.services.runtime_executor import run_runtime_interactive

    tickets = await run_runtime_interactive(
        DevelopmentTicketService().list_tickets,
        status=None if history else "accepted,waiting_for_user", source="builder_publication_gate", limit=50,
    )
    projections: dict[str, dict[str, Any]] = {}
    async def read_room(webspace_id):
        if webspace_id not in projections:
            snapshot = await list_pending_actions_async(webspace_id=webspace_id, include_terminal=history)
            projections[webspace_id] = snapshot["by_id"]
        return projections[webspace_id]

    from adaos.services import core_capability_notifications
    result = await core_capability_notifications.personal_actions(principal["actor_id"], history, read_room)
    for ticket in tickets:
        requests = _past_requests(ticket) if history else [active_request(ticket)]
        for request in requests:
            if not request:
                continue
            webspace_id = request["webspace_id"]
            action = (await read_room(webspace_id)).get(request["action_id"])
            if not action or not matches_action(request, action):
                continue
            if history:
                if action.get("status") not in {"responded", "expired", "cancelled", "superseded"}:
                    continue
                responder = (action.get("response") or {}).get("responder") or {}
                if action["status"] == "responded" and (
                        responder.get("verified") is not True or responder.get("actor") != principal["actor_id"]):
                    continue
                action = {**action, "allowed_actions": []}
                meta = ticket.get("metadata") or {}
                if not all(meta.get(key) == request[key] for key in ("task_id", "package_digest")):
                    result.append(action)
                    continue
                request = {**request, "permissions": (action.get("metadata") or {}).get("permissions") or []}
            result.append(await run_runtime_interactive(present, action, ticket, request, locale=locale))
    return result


def invalidate_personal_actions() -> None:
    from adaos.services.conversation_store import _publish_interaction_projection_invalidation

    _publish_interaction_projection_invalidation("conversation.interaction.changed")
