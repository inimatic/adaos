"""Personal delivery for a verified Core dependency of a Builder ticket."""
from __future__ import annotations

from adaos.domain.notifications import ProducerBinding
from adaos.sdk import navigation
from adaos.services.notifications.runtime import NotificationService
from adaos.services.trial_permission_actions import owner_ref


APPLICATION = "adaos.pending-actions"
CATEGORY = "development.core_available"
ORIGIN = "core.development_ticket_notice.v1"
KIND = "development_ticket.core_capability.available"
_MANIFEST = {
    "schema": "adaos.notifications.manifest.v1",
    "categories": [{
        "id": CATEGORY, "title_key": "pending_actions.core_available.title",
        "purpose_key": "pending_actions.core_available.purpose", "source_event": ORIGIN,
        "payload_schema": {"type": "object", "required": ["message"], "additionalProperties": False,
                           "properties": {"message": {"type": "string", "maxLength": 3000}}},
        "recipient_policy": "current_user", "default_mode": "center_only", "maximum_urgency": "normal",
        "sensitivity": "private", "lifetime_seconds": 7 * 86400, "template": {"en": "{message}", "ru": "{message}"},
    }],
}


def notice_authority(record):
    binding = record.get("producer_binding") or {}
    source = binding.get("authority") or {}
    if (record.get("application_id") == APPLICATION and record.get("category_id") == CATEGORY
            and record.get("author_ref") == "core:pending-actions" and source.get("origin") == ORIGIN
            and binding.get("principal_ref") == record.get("principal_ref")
            and source.get("action_id") == record.get("source_id")):
        return source
    return None


def _belongs_to_ticket(ticket, action, principal):
    if not ticket or not action or action.get("kind") != KIND:
        return False
    scope = action.get("owner_scope") or {}
    scoped_user = scope.get("user_id") or (scope.get("id") if scope.get("type") == "user" else None)
    if scoped_user and str(scoped_user).removeprefix("user:") != principal.removeprefix("user:"):
        return False
    domain = action.get("domain_ref") or {}
    return (domain.get("ticket_id") == ticket["ticket_id"] and domain.get("core_ticket_id")
            and any(ref.get("kind") == KIND and ref.get("id") == action["id"]
                    and ref.get("core_ticket_id") == domain.get("core_ticket_id") for ref in ticket["pending_action_refs"]))


def _matches(ticket, action, principal):
    if not _belongs_to_ticket(ticket, action, principal) or action.get("status") != "pending":
        return False
    dependency = (ticket.get("metadata") or {}).get("core_capability") or {}
    return (ticket.get("status") == "ready_for_builder" and (ticket.get("policy") or {}).get("notify_core_available") is not False
            and dependency.get("stage") == "verified" and dependency.get("core_ticket_id") == action["domain_ref"]["core_ticket_id"])


async def personal_actions(principal, history, read_room):
    from adaos.services.development_tickets import DevelopmentTicketService
    from adaos.services.runtime_executor import run_runtime_interactive

    result = {}
    tickets = await run_runtime_interactive(DevelopmentTicketService().tickets_with_pending_action, KIND)
    for ticket in tickets:
        for ref in ticket["pending_action_refs"]:
            if ref.get("kind") != KIND or not ref.get("id"):
                continue
            room = ref.get("webspace_id") or (ticket.get("owner_scope") or {}).get("webspace_id") or "desktop"
            action = (await read_room(room)).get(ref["id"])
            if not _belongs_to_ticket(ticket, action, principal):
                continue
            if history:
                status = action.get("status")
                responder = (action.get("response") or {}).get("responder") or {}
                if status not in {"responded", "expired", "cancelled", "superseded"} or (status == "responded" and
                        (responder.get("verified") is not True or responder.get("actor") != principal)):
                    continue
                result[action["id"]] = {**action, "allowed_actions": []}
            elif _matches(ticket, action, principal):
                result[action["id"]] = action
    return list(result.values())


def notice_is_current(record, ctx):
    from adaos.services.development_tickets import DevelopmentTicketService
    from adaos.services.pending_actions import list_pending_actions

    source = notice_authority(record)
    if not source or record["principal_ref"] != owner_ref(ctx) or record["subnet_ref"] != f"subnet:{ctx.config.subnet_id}":
        return False
    action = list_pending_actions(webspace_id=source["webspace_id"])["by_id"].get(source["action_id"])
    ticket = DevelopmentTicketService().get_ticket(source["ticket_id"])
    return (_matches(ticket, action, record["principal_ref"])
            and action["domain_ref"]["core_ticket_id"] == source["core_ticket_id"])


def publish_notice(ctx, ticket, action):
    from adaos.services.personalization_runtime import current_user_profile_service

    principal = owner_ref(ctx)
    if not _matches(ticket, action, principal):
        return None
    subnet = str(ctx.config.subnet_id)
    profile = current_user_profile_service(ctx).get_profile()
    ru = str(profile.language or profile.locale or "en").lower().startswith("ru")
    target = ticket["target_scope"]
    project = target.get("project_id") or target.get("id")
    label = "Открыть задачу в Builder" if ru else "Open ticket in Builder"
    title = "Зависимость Core проверена" if ru else "Core dependency verified"
    message = f"{title} · {project}\n{ticket['summary'][:2200]}\n{ticket['ticket_id']}"
    source = {"origin": ORIGIN, "action_id": action["id"], "webspace_id": action["webspace_id"],
              "ticket_id": ticket["ticket_id"], "core_ticket_id": action["domain_ref"]["core_ticket_id"],
              "application_id": project, "label": label}
    destination = navigation.webspace_destination(zone=navigation.runtime_scope()["zone"], subnet_id=subnet,
        webspace_id=source["webspace_id"], space_kind="workspace", expected_scenario_id="builder",
        builder_ticket_id=source["ticket_id"])
    source["url"] = navigation.build_url(destination)
    binding = ProducerBinding(APPLICATION, f"core-dependency-actions:{subnet}", "core-dependencies",
        ORIGIN, principal, f"subnet:{subnet}", "core:pending-actions", "Builder", authority=source)
    service = NotificationService(ctx)
    service.admit_catalog(binding, _MANIFEST)
    with service.store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        # A retry retains the first admitted wording and content revision, including after a locale change.
        original = con.execute("""SELECT notification_id FROM notification_records WHERE principal_ref=? AND subnet_ref=?
            AND application_id=? AND instance_id=? AND namespace=? AND category_id=? AND source_id=?""",
            (principal, binding.subnet_ref, APPLICATION, binding.instance_id, binding.namespace, CATEGORY, action["id"])).fetchone()
        if original:
            return {"notification_id": original[0], "status": "already_committed"}
        return service.emit(binding, category_id=CATEGORY, event_id=action["id"], source_id=action["id"],
            source_revision=1, occurred_at=action["created_at"], payload={"message": message},
            locale="ru" if ru else "en", connection=con)
