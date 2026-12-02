"""Resolve automatic Conversation outputs from the shared user delivery policy."""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone

from adaos.domain.notifications import digest
from adaos.services import durable_delivery
from adaos.services.agent_context import get_ctx
from adaos.services.attention_schedule import quiet_period
from adaos.services.notifications.endpoints import SPEECH_PRESENCE_SECONDS
from adaos.services.notifications.policy import effective_choice, select_endpoints
from adaos.services.user.attention_preferences import AttentionPreferences


def _facts(conversation, subnet, thread_id):
    meta = conversation.get("meta") or {}
    return {"purpose": "conversation", "subnet_ref": subnet,
            "conversation_id": conversation["conversation_id"], "thread_id": thread_id,
            "application_id": meta.get("application_id")}


def _binding(con, endpoint_id, principal, subnet, now, *, speech=False):
    row = con.execute("""SELECT e.*, r.payload_json AS route FROM notification_endpoints e
         JOIN conversation_reply_routes r ON r.route_id=e.route_id
         WHERE e.endpoint_id=? AND e.principal_ref=? AND e.subnet_ref=? AND e.status='active'
         AND (e.expires_at IS NULL OR e.expires_at>?)""",
        (endpoint_id, principal, subnet, now)).fetchone()
    if not row:
        return None
    endpoint = dict(row)
    route = json.loads(endpoint.pop("route"))
    caps = json.loads(endpoint["capabilities_json"])
    if (caps.get("source_audience") != "personal" or caps.get("maximum_sensitivity") not in {"private", "sensitive"}
        or route["status"] != "active" or route["principal_scope"] != [principal]
        or durable_delivery._expired(route.get("expires_at"), now=datetime.fromtimestamp(now, timezone.utc).isoformat())):
        return None
    if speech:
        if (route["transport"] != "web" or route["channel_context"].get("notification_device") != "browser"
                or caps.get("permission") != "granted" or not route["destination_ref"].get("session_ref")
                or not caps.get("speech_playback") or now - endpoint["observed_at"] >= SPEECH_PRESENCE_SECONDS):
            return None
    elif (route["transport"] not in {"telegram", "max"}
          or route["destination_ref"].get("hub_id") != subnet.removeprefix("subnet:")):
        return None
    return endpoint, route


def _uses_shared_policy(conversation, prefs, choice):
    explicit = any(scope.get("conversation_id") for scope in choice["matched_scopes"])
    if ("output_route_ids" in conversation["policy"] and not explicit and not choice["hard_mutes"]
            and conversation["conversation_id"] not in prefs.get("inherited_conversations", [])):
        return False
    return bool(prefs.get("share_with_conversations") or choice["matched_scopes"]
                or conversation["conversation_id"] in prefs.get("inherited_conversations", []))


def plan(conversation, principal, thread_id, origin, *, application=None):
    """Return scoped routes and proof, or None for a retained legacy selection."""
    ctx = get_ctx()
    from adaos.services.personalization_runtime import current_subnet_id
    subnet = "subnet:" + current_subnet_id(ctx).removeprefix("subnet:")
    preferences = AttentionPreferences(ctx)
    now = time.time()
    prefs = preferences.read(principal, subnet)
    facts = _facts(conversation, subnet, thread_id)
    if application:
        facts["application_id"] = application["application_id"]
    choice = effective_choice(facts, prefs, now=now)
    if not _uses_shared_policy(conversation, prefs, choice):
        return None
    from adaos.services.notifications.store import NotificationStore
    store = NotificationStore(ctx)
    targets = dict.fromkeys(choice["endpoint_ids"] + choice.get("fallback_endpoint_ids", [])) if choice["mode"] == "immediate" else {}
    with store.connect(read_only=True) as con:
        eligible = {key: pair for key in targets if (pair := _binding(con, key, principal, subnet, now))}
        playback = choice.get("playback_endpoint_id")
        speech = (_binding(con, playback, principal, subnet, now, speech=True)
                  if playback and choice["mode"] in {"center_only", "immediate"} and not origin.get("voice_output_owner") else None)
    origin_transport = "telegram" if origin.get("io_type") == "tg" else origin.get("io_type")
    eligible = {key: pair for key, pair in eligible.items() if not (
        pair[1]["transport"] == origin_transport
        and str(pair[1]["destination_ref"].get("chat_id")) == str(origin.get("chat_id")))}
    result = {}
    destinations = select_endpoints(choice, eligible)
    if speech:
        destinations.append(speech)
    for endpoint, base in destinations:
        route_id, proof = _route_plan(endpoint, base, principal, facts, prefs["revision"], choice["matched_scopes"], application)
        result[route_id] = {**proof, "origin_transport": origin_transport, "origin_chat_id": origin.get("chat_id")}
    return result


def _route_plan(endpoint, base, principal, facts, policy_revision, scopes, application):
    conversation_id, thread_id = facts["conversation_id"], facts["thread_id"]
    speech = base["transport"] == "web"
    route_id = "interaction-route:" + digest([conversation_id, thread_id, endpoint["endpoint_id"], endpoint["revision"]])
    if durable_delivery.get_reply_route(route_id) is None:
        try:
            durable_delivery.create_reply_route(conversation_id, route_id=route_id,
                transport=base["transport"], destination_ref=base["destination_ref"], principal_scope=[principal],
                thread_id=thread_id, expires_at=base.get("expires_at"), now=base["created_at"],
                channel_context={"notification_device": "browser"} if speech else None)
        except sqlite3.IntegrityError:
            if durable_delivery.get_reply_route(route_id) is None:
                raise
    return route_id, {"principal_ref": principal, "subnet_ref": facts["subnet_ref"], "endpoint_id": endpoint["endpoint_id"],
                      "endpoint_revision": endpoint["revision"], "policy_revision": policy_revision,
                      "facts": facts, "matched_scopes": scopes, "speech": speech,
                      **({"application": {key: application.get(key) for key in (
                          "application_id", "webspace_id", "release_digest", "runtime_root_ref",
                      )}} if application else {})}


def explicit_copy(conversation, principal, thread_id, endpoint_id, endpoint_revision, *, application=None):
    """Plan an already authorized one-shot share of an owned source message."""
    from adaos.services.notifications.store import NotificationStore
    from adaos.services.personalization_runtime import current_subnet_id
    ctx = get_ctx()
    subnet = "subnet:" + current_subnet_id(ctx).removeprefix("subnet:")
    store = NotificationStore(ctx)
    with store.connect(read_only=True) as con:
        binding = _binding(con, endpoint_id, principal, subnet, time.time())
        if not binding or binding[0]["revision"] != endpoint_revision:
            raise PermissionError("share destination is not an active personal messenger binding")
        prefs = AttentionPreferences(ctx).read(principal, subnet, connection=con)
    endpoint, base = binding
    route_id, proof = _route_plan(endpoint, base, principal, _facts(conversation, subnet, thread_id), prefs["revision"], [], application)
    return {route_id: {**proof, "explicit": True}}


def legacy_selection_replaced(ctx, con, conversation, route, *, now):
    recipients = route["principal_scope"]
    hub = route["destination_ref"].get("hub_id")
    if len(recipients) != 1 or not recipients[0].startswith("user:") or not hub:
        return False
    prefs = AttentionPreferences(ctx).read(recipients[0], "subnet:" + hub.removeprefix("subnet:"), connection=con)
    facts = _facts(conversation, "subnet:" + hub.removeprefix("subnet:"), conversation.get("thread_id"))
    return _uses_shared_policy(conversation, prefs, effective_choice(facts, prefs, now=now))


def dispatch_permission(ctx, con, route, proof, *, now):
    """Apply restrictive live policy to this exact historical destination."""
    principal, subnet, endpoint_id = (proof[key] for key in ("principal_ref", "subnet_ref", "endpoint_id"))
    speech = proof.get("speech", False)
    binding = _binding(con, endpoint_id, principal, subnet, now, speech=speech)
    if (not binding or binding[0]["revision"] != proof["endpoint_revision"]
            or binding[1]["destination_ref"] != route["destination_ref"]
            or route["principal_scope"] != [principal]):
        return "endpoint_unavailable", None
    prefs = AttentionPreferences(ctx).read(principal, subnet, connection=con)
    choice = effective_choice(proof["facts"], prefs, now=now)
    if not proof.get("explicit"):
        if speech:
            selected = choice.get("playback_endpoint_id") == endpoint_id and choice["mode"] in {"center_only", "immediate"}
        elif choice["mode"] == "immediate":
            eligible = {}
            for key in dict.fromkeys(choice["endpoint_ids"] + choice.get("fallback_endpoint_ids", [])):
                pair = binding if key == endpoint_id else _binding(con, key, principal, subnet, now)
                if pair and not (pair[1]["transport"] == proof.get("origin_transport")
                                 and str(pair[1]["destination_ref"].get("chat_id")) == str(proof.get("origin_chat_id"))):
                    eligible[key] = key
            selected = endpoint_id in select_endpoints(choice, eligible)
        else:
            selected = False
        if not selected:
            return "route_deselected", None
    quiet, until = quiet_period(prefs["quiet_hours"], now=now)
    if quiet and not choice.get("quiet_exception"):
        return "quiet_hours", until.timestamp() if until else None
    return None, None


def disclosure_permission(ctx, con, envelope, route, *, now):
    """Check the exact source and current route at any shared delivery boundary."""
    data = envelope["payload"]["data"]
    proof = data["shared_route"]
    if data["expires_at"] <= now:
        return "expired", None
    if (route["status"] != "active" or envelope["status"] in {"superseded", "cancelled"}
            or durable_delivery._expired(route.get("expires_at"), now=datetime.fromtimestamp(now, timezone.utc).isoformat())):
        return "binding_or_envelope_changed", None
    if proof.get("application") and not _current_application_release(ctx, proof["application"]):
        return "permission_denied", None
    source = con.execute("""SELECT m.text,m.thread_id,c.policy_json FROM conversation_messages m
        JOIN conversation_conversations c ON c.conversation_id=m.conversation_id AND c.owner=m.owner
        WHERE m.message_id=? AND m.conversation_id=? AND m.redaction_state='active' AND c.redaction_state='active'""",
        (data["message_id"], route["conversation_id"])).fetchone()
    if not source or source["text"] != envelope["payload"]["text"] or source["thread_id"] != proof["facts"]["thread_id"]:
        return "source_removed_or_redacted", None
    reason, due = dispatch_permission(ctx, con, route, proof, now=now)
    if reason:
        return reason, due
    from adaos.services.conversation_attention import default_attention_policy, plan_attention
    attention = json.loads(source["policy_json"]).get("attention_policy") or default_attention_policy()
    attention = {**attention, "quiet_hours": {**attention["quiet_hours"], "enabled": False}}
    plan = plan_attention(envelope["category"], policy=attention, requested_attention=envelope["attention"],
                          now=datetime.fromtimestamp(now, timezone.utc).isoformat())
    return (None if plan["notify"] else "attention_policy"), None


def _current_application_release(ctx, application):
    from pathlib import Path
    from adaos.services.applications.store import ApplicationStore, ApplicationStoreError

    store = ApplicationStore(Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir()))
    try:
        selected = store.get_runtime_selection(application["webspace_id"] or "", application["application_id"])
        return (selected.release_digest == application["release_digest"]
                and selected.runtime_root_ref == (application["runtime_root_ref"] or "workspace"))
    except (OSError, ValueError, ApplicationStoreError):
        return False
