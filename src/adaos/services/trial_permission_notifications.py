"""Deliver a Trial decision through selected personal notification endpoints."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from collections.abc import Mapping
from typing import Any

from adaos.domain.notifications import NotificationConflict, ProducerBinding, digest
from adaos.services.notifications.runtime import NotificationService
from adaos.services.personalization_runtime import current_user_profile_service
from adaos.services.trial_permission_actions import active_request, decision_copy, owner_ref


APPLICATION = "adaos.pending-actions"
CATEGORY = "trial.permissions"
ORIGIN = "core.trial_permission_notice.v1"
CALLBACK_PREFIX = "pa:"
_CALLBACK = re.compile(r"pa:[A-Za-z0-9_-]{60}")
_CHOICES = {0: "approve", 1: "refuse"}
_MANIFEST = {
    "schema": "adaos.notifications.manifest.v1",
    "categories": [{
        "id": CATEGORY,
        "title_key": "pending_actions.trial.title",
        "purpose_key": "pending_actions.trial.purpose",
        "source_event": ORIGIN,
        "payload_schema": {
            "type": "object", "required": ["message"],
            "properties": {"message": {"type": "string", "maxLength": 3000}},
            "additionalProperties": False,
        },
        "recipient_policy": "current_user",
        "default_mode": "center_only",
        "maximum_urgency": "normal",
        "sensitivity": "private",
        "lifetime_seconds": 7 * 86400,
        "template": {"en": "{message}", "ru": "{message}"},
    }],
}


def notice_authority(record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    binding = record.get("producer_binding") or {}
    authority = binding.get("authority") or {}
    if (
        record.get("application_id") == APPLICATION
        and record.get("category_id") == CATEGORY
        and record.get("author_ref") == "core:pending-actions"
        and binding.get("principal_ref") == record.get("principal_ref")
        and authority.get("origin") == ORIGIN
    ):
        return authority
    return None


def _matching_request(ticket, authority):
    if not ticket or (authority.get("expires_at") and authority["expires_at"] <= time.time()):
        return None
    request = active_request(ticket)
    if request and all(request[key] == authority.get(key) for key in ("action_id", "task_id", "package_digest")):
        return request
    return None


def _current_notice(record: Mapping[str, Any], ctx: Any) -> tuple[dict, dict] | None:
    from adaos.services.development_tickets import DevelopmentTicketService

    authority = notice_authority(record)
    if not authority or record.get("principal_ref") != owner_ref(ctx):
        return None
    ticket = DevelopmentTicketService().get_ticket(authority["ticket_id"])
    request = _matching_request(ticket, authority)
    return (ticket, request) if request else None


def notice_is_current(record: Mapping[str, Any], ctx: Any) -> bool:
    return _current_notice(record, ctx) is not None


def _owner_ticket(record, ctx):
    from adaos.services.development_tickets import DevelopmentTicketService
    from adaos.services.personalization_runtime import current_subnet_id

    authority = notice_authority(record)
    if (not authority or record["principal_ref"] != owner_ref(ctx)
        or record.get("subnet_ref") != "subnet:" + current_subnet_id(ctx)
        or record.get("source_id") != authority.get("action_id")
        or record["producer_binding"].get("principal_ref") != record["principal_ref"]):
        return None
    ticket = DevelopmentTicketService().get_ticket(authority["ticket_id"])
    if not ticket or ticket.get("ticket_id") != authority["ticket_id"]:
        return None
    return authority, ticket


def _recorded_outcome(record, authority, ticket):
    from adaos.services.development_tickets import PUBLICATION_PERMISSION_PENDING_ACTION_KIND
    from adaos.services.pending_actions import list_pending_actions

    meta = ticket.get("metadata") or {}
    action_id = authority["action_id"]
    decision = meta.get("publication_permission_decision") or {}
    def applied(entry):
        return (entry.get("actor") == record["principal_ref"] and type(entry.get("approved")) is bool
                and all(entry.get(key) == authority[key] for key in ("task_id", "package_digest")))

    if decision.get("approval_id") == f"pending-action:{action_id}" and applied(decision):
        return "responded", "approve" if decision["approved"] else "refuse"
    # A later package may reuse this ticket and replace its current decision.
    for event in reversed(ticket.get("history") or []):
        if (event.get("kind") == "publication_permission_decided" and event.get("pending_action_id") == action_id
            and applied(event)):
            return "responded", "approve" if event["approved"] else "refuse"

    # The PA journals the answer before the ticket consumer applies it.
    webspace = authority.get("webspace_id") or meta.get("webspace_id")
    if not webspace:
        return None
    action = list_pending_actions(webspace_id=webspace)["by_id"].get(action_id)
    if not action or action.get("id") != action_id or action.get("kind") != PUBLICATION_PERMISSION_PENDING_ACTION_KIND:
        return None
    domain = action.get("domain_ref") or {}
    if any(domain.get(key) != authority.get(key) for key in ("ticket_id", "task_id", "package_digest")):
        return None
    status = action.get("status")
    if status == "cancelled":
        reason = (action.get("cancellation") or {}).get("reason")
        return ("superseded" if reason == "superseded" else status), None
    if status == "expired":
        return status, None
    response = action.get("response") or {}
    responder = response.get("responder") or {}
    choice = response.get("response_action_id")
    if (status == "responded" and responder.get("verified") is True
        and responder.get("actor") == record["principal_ref"] and choice in _CHOICES.values()):
        return "processing", choice
    return None


def message_outcome(record: Mapping[str, Any], ctx: Any) -> tuple[str, str | None] | None:
    """Distinguish a recorded owner response from its applied permission decision."""
    source = _owner_ticket(record, ctx)
    return _recorded_outcome(record, *source) if source else None


def initial_delivery_block(record: Mapping[str, Any], ctx: Any) -> str | None:
    """An answer on any endpoint closes outstanding invitations for this exact Trial."""
    source = _owner_ticket(record, ctx)
    if source:
        authority, ticket = source
        if _recorded_outcome(record, authority, ticket):
            return "decision_changed"
        if _matching_request(ticket, authority):
            return None
    return "permission_denied"


def _notice_content(ticket: Mapping[str, Any], request: Mapping[str, Any], locale: str):
    copy = decision_copy(ticket, request, locale=locale)
    message = f"{copy['title']}\n\n{copy['request_text']}"
    if len(message.encode("utf-16-le")) // 2 > 2900:
        return None  # The complete question remains available in the owner's desktop.
    return message, copy["labels"]


def notice_content(record: Mapping[str, Any], ctx: Any, *, locale: str | None = None):
    current = _current_notice(record, ctx)
    if not current:
        return None
    ticket, request = current
    return _notice_content(ticket, request, locale or notice_authority(record).get("locale") or "en")


def publish_notice(ctx: Any, ticket: Mapping[str, Any], action: Mapping[str, Any], *, locale: str | None = None) -> dict | None:
    from adaos.services.trial_permission_actions import matches_action

    request = active_request(ticket)
    if not request or not matches_action(request, action) or action.get("status") not in {"pending", "postponed"}:
        return None
    hub_id = str(ctx.config.subnet_id)
    if not hub_id:
        return None
    if locale is None:
        profile = current_user_profile_service(ctx).get_profile()
        locale = profile.language or profile.locale or "en"
    locale = "ru" if locale.lower().startswith("ru") else "en"
    content = _notice_content(ticket, request, locale)
    if not content:
        return None
    message, labels = content
    authority = {"origin": ORIGIN, "labels": labels, "application_id": request["object_id"],
                 "webspace_id": request["webspace_id"],
                 "locale": locale, "expires_at": action.get("expires_at"), **{
        key: request[key] for key in ("action_id", "ticket_id", "task_id", "package_digest")
    }}
    binding = ProducerBinding(APPLICATION, f"core-pending-actions:{hub_id}", "pending-actions",
                              ORIGIN, owner_ref(ctx), f"subnet:{hub_id}", "core:pending-actions", "Builder",
                              authority=authority)
    service = NotificationService(ctx)
    service.admit_catalog(binding, _MANIFEST)
    with service.store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        previous = con.execute("""SELECT record_json FROM notification_records
            WHERE principal_ref=? AND subnet_ref=? AND application_id=? AND instance_id=?
            AND namespace=? AND category_id=? AND source_id=?""", (
                binding.principal_ref, binding.subnet_ref, APPLICATION, binding.instance_id,
                binding.namespace, CATEGORY, request["action_id"],
            )).fetchone()
        if previous:
            record = json.loads(previous[0])
            original = notice_authority(record)
            identity = ("action_id", "ticket_id", "task_id", "package_digest", "application_id", "webspace_id")
            if not original or any(original.get(key) != authority[key] for key in identity):
                raise NotificationConflict("Trial notification belongs to a different decision")
            # The inbox may now render a newer translation or a verified project
            # version. Replaying a delivery uses its admitted original message.
            message = record["text"]
        return service.emit(binding, category_id=CATEGORY, event_id=request["action_id"], source_id=request["action_id"],
                            source_revision=1, occurred_at=action["created_at"], payload={"message": message},
                            locale=locale, connection=con)


def _compact(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _callback(intent_id: str, choice: int, guard: Mapping[str, Any]) -> str:
    # Telegram permits 64 bytes. The hub fingerprint only routes the click.
    # Core authenticates the full outbox identity, choice and personal binding.
    hub = hashlib.sha256(guard["hub_id"].encode("utf-8")).digest()[:4]
    message = bytes.fromhex(intent_id.removeprefix("notification-output:")) + hub + bytes([choice])
    tag = hmac.new(bytes.fromhex(guard["token"]), message, hashlib.sha256).digest()[:8]
    return CALLBACK_PREFIX + _compact(message + tag)


def messenger_buttons(envelope: Mapping[str, Any]) -> list[dict[str, str]]:
    data = envelope["payload"]["data"]
    if link := data.get("builder_ticket_link"):
        if data.get("relay_guard") and envelope.get("envelope_id", "").startswith("notification-output:"):
            return [{"label": link["label"], "url": link["url"]}]
    labels = data.get("trial_permission_buttons")
    if not labels:
        return []
    return [{"label": labels[choice], "token": _callback(envelope["envelope_id"], code, data["relay_guard"])}
            for code, choice in _CHOICES.items()]


def trusted_callback(transport: str, source: str) -> bool:
    return (transport, source) in {("telegram", "io.nats"), ("max", "max.root.mailbox")}


def _authorized_button(ctx: Any, token: str, metadata: Mapping[str, Any]) -> tuple[dict[str, Any], str, str]:
    from adaos.services import durable_delivery
    from adaos.services.notifications.delivery import _row_record
    from adaos.services.notifications.message_updates import _delivered_copy
    from adaos.services.notifications.policy import effective_choice

    if not _CALLBACK.fullmatch(token):
        raise PermissionError("invalid Trial decision button")
    pointer = base64.urlsafe_b64decode(token.removeprefix(CALLBACK_PREFIX))
    code = pointer[36]
    if code not in _CHOICES:
        raise PermissionError("invalid Trial decision choice")
    intent_id = "notification-output:" + pointer[:32].hex()
    service = NotificationService(ctx)
    now = service.clock()
    with service.store.connect(read_only=True) as con:
        link = con.execute("SELECT * FROM notification_outputs WHERE intent_id=?", (intent_id,)).fetchone()
        if not link or link["digest_window_id"]:
            raise PermissionError("Trial decision button is unavailable")
        record = _row_record(con, link["notification_id"])
        endpoint = con.execute("SELECT * FROM notification_endpoints WHERE endpoint_id=?", (link["endpoint_id"],)).fetchone()
        item = con.execute("SELECT * FROM conversation_output_intents WHERE intent_id=?", (intent_id,)).fetchone()
        if (
            not record or not endpoint or not item or not item["transport_attempt_id"]
            or item["status"] in {"suppressed", "dead_letter"}
            or record["content_revision"] != link["content_revision"]
            or record["expires_at"] <= now or record["source_state"] != "active"
            or endpoint["status"] != "active" or endpoint["revision"] != link["endpoint_revision"]
            or endpoint["principal_ref"] != record["principal_ref"] or endpoint["subnet_ref"] != record["subnet_ref"]
            or endpoint["expires_at"] is not None and endpoint["expires_at"] <= now
            or json.loads(endpoint["capabilities_json"]).get("source_audience") != "personal"
        ):
            raise PermissionError("Trial decision destination is no longer active")
        # A provider can deliver a real click before its outbound receipt reaches Core.
        # Once the original keyboard is receipted, reject buttons forwarded to a different message.
        clicked_id = metadata.get(f"{metadata.get('io_type')}_source_message_id")
        if clicked_id is not None and item["status"] == "delivered":
            proven_copy = _delivered_copy(con, intent_id)
            if proven_copy and str(clicked_id) not in proven_copy[2]:
                raise PermissionError("Trial decision belongs to another messenger message")
        preferences = service.preferences.read(record["principal_ref"], record["subnet_ref"], connection=con)
    envelope = durable_delivery.get_envelope(intent_id)
    route = durable_delivery.get_reply_route(endpoint["route_id"])
    current = _current_notice(record, ctx)
    request = current[1] if current else None
    transport = metadata.get("io_type")
    if (
        not request or not envelope or not route or route["status"] != "active"
        or route["transport"] != transport or route["principal_scope"] != [record["principal_ref"]]
        or durable_delivery._expired(route.get("expires_at"), now=durable_delivery._now())
    ):
        raise PermissionError("Trial decision or its verified route is no longer current")
    destination = route["destination_ref"]
    identity = ("hub_id", "bot_id", "chat_id", "user_id", "binding_id") if transport == "max" else ("hub_id", "bot_id", "chat_id")
    if (any(not destination.get(key) or str(destination[key]) != str(metadata.get(key)) for key in identity)
        or (transport == "telegram" and str(metadata.get("user_id")) != str(destination["chat_id"]))):
        raise PermissionError("Trial decision belongs to another messenger binding")
    route_digest = digest({key: route[key] for key in (
        "route_id", "conversation_id", "transport", "destination_ref", "principal_scope",
    )})
    data = envelope["payload"]["data"]
    one_shot = data.get("one_shot")
    if one_shot:
        if one_shot["policy_revision"] != preferences["revision"] or one_shot["decision_ref"] != request["action_id"]:
            raise PermissionError("Trial decision delivery is no longer authorized")
    else:
        choice = effective_choice(record, preferences)
        targets = choice["endpoint_ids"] + choice.get("fallback_endpoint_ids", [])
        if choice["mode"] not in {"immediate", "digest"} or endpoint["endpoint_id"] not in targets:
            raise PermissionError("Trial decision destination was deselected")
    if (
        route_digest != endpoint["binding_digest"] or data.get("route_digest") != route_digest
        or not data.get("trial_permission_buttons")
        or not hmac.compare_digest(token, _callback(intent_id, code, data["relay_guard"]))
    ):
        raise PermissionError("Trial decision button does not match this delivery")
    return request, _CHOICES[code], data["trial_permission_buttons"][_CHOICES[code]]


async def respond_from_messenger(ctx: Any, token: str, metadata: Mapping[str, Any], *, source: str) -> dict[str, Any]:
    from adaos.services.pending_actions import respond_pending_action_async
    from adaos.services.runtime_executor import run_runtime_interactive

    transport = str(metadata.get("io_type") or "")
    if not trusted_callback(transport, source):
        raise PermissionError("Trial decision needs verified messenger ingress")
    request, choice, label = await run_runtime_interactive(_authorized_button, ctx, token, metadata)
    result = await respond_pending_action_async(
        request["action_id"], choice, ctx=ctx, webspace_id=request["webspace_id"],
        idempotency_key=str(metadata["idempotency_key"]),
        responder={"type": "transport", "transport": transport, "actor": owner_ref(ctx), "verified": True},
        response_payload={"channel": transport, "surface": "pending_actions"},
    )
    return {"action_id": request["action_id"], "label": label, **result}
