"""Notification links retain canonical Interaction/navigation authority."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from adaos.domain.notifications import token
from adaos.services.conversation_interactions import _is_expired, principal_can_read_interaction
from adaos.services.conversation_store import is_conversation_action_menu


def decision_refs(record):
    """Return exact decisions linked by the admitted notification source."""
    from adaos.services.trial_permission_notifications import notice_authority

    trial = notice_authority(record)
    if trial:
        return (trial["action_id"],)
    return tuple(record.get("decision_refs") or (
        action["target"] for action in record.get("actions", ()) if action["kind"] == "interaction"
    ))


def decision_application(record):
    from adaos.services.builder.trial_review_actions import notice_authority as review_authority
    if review := review_authority(record):
        return review["application_id"]
    from adaos.services.core_capability_notifications import notice_authority as core_authority
    from adaos.services.trial_permission_notifications import notice_authority

    core = core_authority(record)
    if core:
        return core["application_id"]
    trial = notice_authority(record)
    if not trial:
        return record.get("application_id")
    if trial.get("application_id"):
        return trial["application_id"]
    # Older retained Trial notices carry the exact ticket but no subject field.
    from adaos.services.development_tickets import DevelopmentTicketService
    from adaos.services.trial_permission_actions import active_request

    ticket = DevelopmentTicketService().get_ticket(trial["ticket_id"])
    request = active_request(ticket) if ticket else None
    if request and all(request[key] == trial.get(key) for key in ("action_id", "task_id", "package_digest")):
        return request["object_id"]
    return record.get("application_id")


def decision_generation(con, record, ref, *, now):
    row = con.execute(
        "SELECT payload_json FROM conversation_interactions WHERE interaction_id=?", (ref,),
    ).fetchone()
    if not row:
        return None
    interaction = json.loads(row[0])
    if (interaction["status"] not in {"created", "projected", "awaiting_input", "partially_answered", "validation_failed"}
            or is_conversation_action_menu(interaction)
            or _is_expired(interaction.get("expires_at"), now=datetime.fromtimestamp(now, timezone.utc).isoformat())
            or not principal_can_read_interaction(interaction, {"kind": "user", "actor_id": record["principal_ref"]})):
        return None
    return interaction["generation"]


def one_shot_current(con, record, one_shot, *, now):
    ref = one_shot["decision_ref"]
    if decision_refs(record) != (ref,):
        return False
    from adaos.services.trial_permission_notifications import notice_authority

    from adaos.services.core_capability_notifications import notice_authority as core_authority
    if notice_authority(record) or core_authority(record):
        # Local and relay dispatch separately recheck the active Trial request.
        return one_shot["generation"] is None
    generation = decision_generation(con, record, ref, now=now)
    return generation is not None and generation == one_shot["generation"]


def resolve_actions(con, binding, category, payload, principal_ref):
    actions = []
    for declaration in category["actions"]:
        target = declaration["target"].format_map(dict(payload))
        token(target, "notification action target")
        if declaration["kind"] == "navigate":
            if not target.startswith("application:" + binding.application_id + "/"):
                raise PermissionError("notification navigation must remain in the admitted Application")
        else:
            row = con.execute("SELECT payload_json FROM conversation_interactions WHERE interaction_id=?", (target,)).fetchone()
            interaction = json.loads(row[0]) if row else None
            if (not interaction or interaction["owner"] not in {binding.author_ref, "application:" + binding.application_id}
                or not principal_can_read_interaction(interaction, {"kind": "user", "id": principal_ref.removeprefix("user:")})):
                raise PermissionError("notification cannot link an unavailable or foreign Interaction")
            if is_conversation_action_menu(interaction):
                raise PermissionError("a notification decision link requires a decision Interaction")
        actions.append({"kind": declaration["kind"], "target": target})
    return actions
