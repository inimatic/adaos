"""Resolve the source of a Builder turn from transport, ledger and publisher authorities."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, nullcontext
from functools import wraps
import hashlib
import json
from pathlib import Path
import re

from adaos.sdk import access, development_tickets
from adaos.sdk.developer import compositions
from adaos.services import conversation_links, conversation_store
from adaos.services.agent_context import get_ctx, use_ctx
from adaos.services.policy.invocation import current_invocation, dialog_source_message_id
from adaos.services.builder.surface import builder_action_label, normalize_builder_locale


def _unavailable(reason: str, next_action: str) -> dict:
    return {"status": "unavailable", "reason": reason, "next_action": next_action}


def router_topic_context(*, source_id=None, response_id=None):
    """Address the Router's ledger for one verified Builder turn or callback.

    Only Core reads, presentations and receipts run here. Inference and
    application callbacks keep the invoking package's execution context.
    """
    ctx = get_ctx()
    owner = getattr(ctx, "authority_context", None)
    if owner is None:
        return nullcontext()
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.policy.skill_capabilities import require_skill_capability

    invocation = current_invocation() or {}
    workspace = invocation.get("webspace_id")
    skill = ctx.skill_ctx.get()
    turn = source_id and dialog_source_message_id(workspace) == source_id
    callback = response_id and invocation.get("interaction_response_id") == response_id
    if (not workspace or not (turn or callback) or owner is ctx
            or getattr(skill, "name", None) != conversation_links.BUILDER_SKILL
            or owner.skill_ctx.get() is not skill):
        raise CallerAccessDenied("verified_builder_topic_required")
    require_skill_capability(ctx, "applications.develop")
    return use_ctx(owner)


def _words(text):
    return " ".join("".join(c if c.isalnum() else " " for c in text.casefold()).split())


def _project_refs(text):
    # These are identifiers in the publisher's catalogue, including the references shown in a clarification.
    return [ref.rstrip(".") for ref in re.findall(r"(?<![\w:.-])project:[\w.-]+", text.casefold())]


def project_shortlist(applications, text, *, previous_answer=""):
    """Rank publisher-owned names for this utterance. This lookup never interprets a command."""
    query = " " + _words(text) + " "
    terms = set(query.split())
    requested_refs = set(_project_refs(text))
    previous_refs = list(dict.fromkeys(_project_refs(previous_answer)))[:32]
    prior_rank = {ref: len(previous_refs) - i for i, ref in enumerate(previous_refs)}
    ranked = []
    for app in applications:
        ref = "project:" + app.legacy_project_id
        title = (app.display.get("title") or app.application_id)[:180]
        name = _words(title)
        exact_id = ref.casefold() in requested_refs
        named = bool(name) and f" {name} " in query
        score = (exact_id, named, prior_rank.get(ref.casefold(), 0), len(terms.intersection(name.split())))
        ranked.append((score, {"project_ref": ref, "name": title}))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    visible = [row for _, row in ranked[:32]]
    addressed = [row for (exact_id, named, _, _), row in ranked if exact_id or named]
    duplicates = Counter(_words(row["name"]) for row in addressed)
    same_name = [row["project_ref"] for (exact_id, named, _, _), row in ranked[:32]
                 if not exact_id and named and duplicates[_words(row["name"])] > 1]
    if not addressed:
        addressed = [row for (_, _, prior, _), row in ranked if prior]
    return visible, addressed[:8], same_name, len(ranked)


def intake_frame(workspace, thread, projects, locale, *, ambiguous=(), total=None):
    """Describe the owner's draft creation and project selection in this exact intake."""
    digest = hashlib.sha256(json.dumps([workspace, thread, projects], ensure_ascii=False, sort_keys=True).encode())
    generation = int(digest.hexdigest()[:12], 16)
    target = "webspace:" + workspace
    actions = [{"command": "builder.project.create", "target_ref": target, "risk": "isolated_write",
                "expected_generation": generation, "label": builder_action_label("builder.project.create", locale=locale)}]
    for row in projects:
        actions.append({"command": "builder.project.select", "target_ref": row["project_ref"], "risk": "local_reversible",
                        "expected_generation": generation,
                        "label": f"{builder_action_label('builder.project.select', locale=locale)} · {row['name']}"})
    return {"generation": generation, "context": {"project_matches": list(ambiguous),
            "portfolio_total": len(projects) if total is None else total},
            "status": {"phase": "intake"}, "actions": actions,
            "locale_context": {"locale": locale}}


def turn_portfolio(applications, turn):
    messages = turn["conversation_context"]["messages"]
    previous = messages[-2] if len(messages) >= 2 else {}
    previous_answer = previous.get("text", "") if previous.get("role") in {"assistant", "hub", "agent"} else ""
    return project_shortlist(applications, turn["text"], previous_answer=previous_answer)


@contextmanager
def bind_messenger_user(skill: str, tool: str, metadata):
    """Lend a verified principal to a bounded SDK read, never to the chat handler."""
    invocation = current_invocation() or {}
    actor = invocation.get("conversation_actor_id") or ""
    transport = metadata.get("io_type")
    if not actor.startswith(("transport:telegram:", "transport:max:")):
        yield
        return
    from adaos.domain.personalization_access import ScopeRef, SubjectRef
    from adaos.services.dialog_runtime import transport_focus_scope
    from adaos.services.notifications.endpoints import EndpointService
    from adaos.services.policy.caller import verified_caller

    principal = None
    workspace = invocation.get("webspace_id")
    if (skill == conversation_links.BUILDER_SKILL and tool == "chat" and transport in {"telegram", "max"}
            and workspace and workspace == metadata.get("webspace_id") and invocation.get("conversation_focus_ref")
            and actor == f"transport:{transport}:{metadata.get('user_id')}"):
        try:
            focus = transport_focus_scope(workspace, metadata)
        except ValueError:
            focus = None
        if focus == invocation["conversation_focus_ref"]:
            principal = EndpointService().personal_dialog_principal(transport, metadata)
    user = SubjectRef("user", principal.removeprefix("user:")) if principal else None
    with verified_caller(user, ScopeRef("skill", conversation_links.BUILDER_SKILL)):
        yield


def with_dialogue_reader(function):
    """Keep account use on private messengers scoped to the exact ledger turn."""
    @wraps(function)
    def invoke(*args, **kwargs):
        from adaos.sdk.io.context import get_current_meta

        actor = (current_invocation() or {}).get("conversation_actor_id") or ""
        if not actor.startswith(("transport:telegram:", "transport:max:")):
            return function(*args, **kwargs)
        skill = getattr(get_ctx().skill_ctx.get(), "name", None)
        with bind_messenger_user(skill, "chat", get_current_meta()):
            if function.__name__ == "current_turn":
                return function(*args, **kwargs)
            turn = current_turn()
            project = kwargs.get("project")
            text = args[0] if args else kwargs.get("text")
            if (turn["status"] != "ready" or text != turn["text"] or kwargs.get("request_id") != turn["source_message_id"]
                    or kwargs.get("application_id", turn["application_id"]) != turn["application_id"]
                    or (function.__name__ == "respond" and (":".join(project) if project else None) != turn.get("project_ref"))
                    or any(kwargs.get(k, turn[k]) != turn[k] for k in ("conversation_id", "thread_id"))):
                ru = str(kwargs.get("locale") or "").lower().startswith("ru")
                return {"ok": False, "disposition": "input_required", "reason": turn.get("reason", "turn_scope_changed"),
                        "next_action": turn.get("next_action", "reopen_original_topic"),
                        "message": ("Откройте исходную тему Builder под своей учётной записью." if ru
                                    else "Open the original Builder topic with your signed-in account."),
                        "source_message_id": kwargs.get("request_id"), "effects": [], "proposals": []}
            for key in ("conversation_id", "thread_id", "conversation_context"):
                kwargs[key] = turn[key]
            return function(*args, **kwargs)
    return invoke


def recent_actions(source, conversation_id, thread_id):
    """Read owner outcomes only for the authenticated turn being answered."""
    invocation = current_invocation() or {}
    workspace = invocation.get("webspace_id")
    actor = invocation.get("conversation_actor_id")
    if (not actor or not conversation_id or not thread_id or dialog_source_message_id(workspace) != source
            or getattr(get_ctx().skill_ctx.get(), "name", None) != conversation_links.BUILDER_SKILL):
        return []
    user = access.current_user()
    if not user or (actor.startswith("user:") and actor != "user:" + user["id"]):
        return []
    try:
        access.require("workspace.read")
        access.require("applications.develop")
    except PermissionError:
        return []
    with router_topic_context(source_id=source):
        actions = conversation_store.read_topic_action_outcomes(
            source, conversation_id=conversation_id, thread_id=thread_id, webspace_id=workspace,
            channel_id=conversation_links.BUILDER_CHANNEL_ID, owner=conversation_links.BUILDER_OWNER,
            actor_id=actor, user_ref="user:" + user["id"], focus_ref=invocation.get("conversation_focus_ref") or actor,
            include_dispatch_identity=True)
    skill = get_ctx().skill_ctx.get()
    observed = set()
    if actions and getattr(skill, "runtime_log_path", None):
        from .prototype_launch_observation import observe_preflight_rejections

        observed = observe_preflight_rejections(actions, Path(skill.runtime_log_path), Path(skill.path))
    for action in actions:
        if action.pop("response_id", None) in observed:
            action.update(status="rejected", dispatch_status="outcome_unknown",
                          reason_code="prototype_baseline_rejected_before_provider")
        action.pop("dispatch_updated_at", None)
    return actions


def _confirmed_project_topic(project_ref, user_ref):
    """Recheck a saved destination before the Router dispatches the selected skill."""
    from adaos.domain.personalization_access import ScopeRef, SubjectRef
    from adaos.services.builder.dialogue_decisions import owned_project_topic, publisher_project_topic
    from adaos.services.personalization_runtime import personalization_access_service
    from adaos.services.policy.caller import CallerAccessDenied, current_caller, current_caller_scope
    from adaos.services.policy.invocation import current_envelope

    ctx = get_ctx()
    if ctx.skill_ctx.get() is not None or current_envelope() is not None:
        return owned_project_topic(project_ref, user_ref)
    actor = SubjectRef("user", user_ref.removeprefix("user:"))
    scope = ScopeRef("skill", conversation_links.BUILDER_SKILL)
    if current_caller() not in (None, actor) or current_caller_scope() not in (None, scope):
        raise CallerAccessDenied("builder_topic_principal_scope_mismatch")
    policy = personalization_access_service(ctx)
    for action in ("workspace.read", "applications.develop"):
        decision = policy.evaluate(actor=actor, action=action, scope=scope, resource=conversation_links.BUILDER_OWNER,
                                   audit_success=False)
        if decision.decision != "allow":
            raise CallerAccessDenied(decision.reason_code)
    return publisher_project_topic(project_ref)


def route_thread(workspace, conversation_id, requested_thread, metadata):
    """Resolve an ordinary Builder turn to a participant's last confirmed project topic."""
    invocation = current_invocation() or {}
    source = dialog_source_message_id(workspace)
    if not source:
        return requested_thread
    actor = invocation["conversation_actor_id"]
    focus = invocation.get("conversation_focus_ref") or actor
    intake = conversation_links.builder_intake_thread(workspace, focus)
    requested = requested_thread or intake
    if requested == conversation_links.builder_intake_thread(workspace):
        requested = intake
    if actor.startswith("user:"):
        user = actor
    elif actor.startswith(("transport:telegram:", "transport:max:")):
        from adaos.services.dialog_runtime import transport_focus_scope
        from adaos.services.notifications.endpoints import EndpointService
        _, transport, sender = actor.split(":", 2)
        if metadata.get("io_type") != transport or str(metadata.get("user_id")) != sender:
            return intake
        try:
            if transport_focus_scope(workspace, metadata) != focus:
                return intake
        except ValueError:
            return intake
        user = EndpointService().personal_dialog_principal(transport, metadata)
    else:
        return intake
    if not user:
        return intake
    previous = conversation_store.owned_user_turn(source, webspace_id=workspace, channel_id=conversation_links.BUILDER_CHANNEL_ID,
                                                  owner=conversation_links.BUILDER_OWNER)
    if previous and previous["conversation_id"] == conversation_id:
        if previous.get("route_resolution"):
            metadata["builder_route_resolution"] = previous["route_resolution"]
        return previous["thread_id"]
    explicit = None
    selected = metadata.get("builder_selected_target") if actor.startswith("user:") else None
    if selected is not None:
        # The Web projection may hydrate the selected Project before its
        # previous asynchronous topic read completes. Resolve the visible
        # selection through the same publisher/ownership gate used by a chat
        # project switch; never execute on the stale previous topic.
        try:
            kind, identity = selected["object_type"], selected["object_id"]
            if not isinstance(identity, str) or not identity:
                raise ValueError("a selected project identity is required")
            if kind != "project":
                if kind not in {"scenario", "skill"}:
                    raise ValueError("invalid Builder component kind")
                component = f"{kind}:{identity}"
                owner = compositions.project_for_component(component)
                if not owner or owner.get("primary_ref") != component:
                    raise ValueError("the selected component does not own a Builder topic")
                identity = owner["id"]
            explicit = _confirmed_project_topic("project:" + identity, user)
        except (TypeError, ValueError, PermissionError, KeyError, FileNotFoundError, compositions.ProjectCompositionError):
            return retain_unresolved_route(workspace, requested, metadata, reason="selected_project_unavailable")
    saved = conversation_store.last_confirmed_topic(
        conversation_id=conversation_id, webspace_id=workspace, owner=conversation_links.BUILDER_OWNER,
        actor_id=actor, user_ref=user, focus_ref=focus)
    if saved and requested in {intake, saved["source_thread_id"], saved["thread_id"]} and (
        explicit is None or explicit in {saved["source_thread_id"], saved["thread_id"]}
    ):
        try:
            current = _confirmed_project_topic(saved["project_ref"], user)
        except (ValueError, PermissionError, FileNotFoundError, compositions.ProjectCompositionError):
            return intake
        return current if current == saved["thread_id"] else intake
    return explicit or requested


def retain_unresolved_route(workspace, requested_thread, metadata, *, reason="registry_busy"):
    """Retain an authenticated turn while its explicitly requested target is unverified."""
    invocation = current_invocation() or {}
    focus = invocation.get("conversation_focus_ref") or invocation.get("conversation_actor_id")
    metadata["builder_route_resolution"] = reason
    metadata["builder_requested_topic"] = str(requested_thread or "")[:180]
    return conversation_links.builder_intake_thread(workspace, focus)


def verified_followup(workspace, text, route_id, metadata):
    """The explicitly addressed Builder channel is not the ambient active agent."""
    source = dialog_source_message_id(workspace)
    if (not source or metadata.get("source_message_id") != source or not metadata.get("thread_id")
            or metadata.get("builder_route_resolution")):
        return None
    conversation_id = conversation_links.builder_conversation_id(workspace, metadata.get("conversation_id"))
    meta = {**metadata, "dialog_channel_id": conversation_links.BUILDER_CHANNEL_ID,
            "conversation_owner": conversation_links.BUILDER_OWNER,
            "conversation_id": conversation_id, "route_id": route_id}
    return {"kind": "skill_tool", "skill": conversation_links.BUILDER_SKILL, "tool": "chat",
            "channel": {"channel_id": conversation_links.BUILDER_CHANNEL_ID,
                        "owner": conversation_links.BUILDER_OWNER, "conversation_id": conversation_id},
            "payload": {"text": text, "webspace_id": workspace, "_meta": meta}}


def _turn_locale(meta, user_id):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.personalization_runtime import current_user_profile_service

    language = meta.get("locale") or meta.get("language_code") or meta.get("language")
    if not language:
        try:
            profile = current_user_profile_service().get_profile(user_id, actor=SubjectRef("user", user_id))
            language = profile.language or profile.locale
        except PermissionError:
            pass
    return normalize_builder_locale(language)


def current_turn() -> dict:
    from adaos.sdk.io.context import get_current_meta
    invocation = current_invocation() or {}
    workspace = invocation.get("webspace_id")
    source = dialog_source_message_id(workspace)
    if not source or getattr(get_ctx().skill_ctx.get(), "name", None) != conversation_links.BUILDER_SKILL:
        return _unavailable("verified_builder_message_required", "open_builder_chat")
    actor = invocation["conversation_actor_id"]
    user = access.current_user()
    if not user or (actor.startswith("user:") and actor != "user:" + user["id"]):
        return _unavailable("verified_user_required", "open_authenticated_builder_or_link_messenger")
    try:
        access.require("workspace.read")
        access.require("applications.develop")
        plans = development_tickets._publisher_plans("applications.develop")
    except PermissionError:
        return _unavailable("development_access_required", "request_development_access")
    meta = get_current_meta()
    user_ref = "user:" + user["id"]
    principals = {}
    def authored_by_current_user(source_meta):
        # The shared project topic is not a grant to another person's private
        # message history. Legacy private messenger rows have an endpoint
        # binding; resolve it to the same owner even when this turn is Web.
        if not isinstance(source_meta, dict):
            return False
        transport = source_meta.get("io_type")
        if transport not in {"telegram", "max"}:
            return source_meta.get("verified_user_ref") == user_ref
        from adaos.services.notifications.endpoints import EndpointService
        key = tuple(str(source_meta.get(name) or "") for name in (
            "io_type", "hub_id", "bot_id", "binding_id", "chat_id", "user_id"))
        if key not in principals:
            try:
                principals[key] = EndpointService().personal_dialog_principal(transport, source_meta)
            except (ValueError, PermissionError, RuntimeError, OSError):
                principals[key] = None
        return principals[key] == user_ref
    with router_topic_context(source_id=source):
        turn = conversation_store.owned_user_turn(source, webspace_id=workspace, channel_id=conversation_links.BUILDER_CHANNEL_ID,
                                                  owner=conversation_links.BUILDER_OWNER, include_discussion=True,
                                                  discussion_source_allowed=authored_by_current_user)
        if not turn:
            return _unavailable("source_message_unavailable", "reopen_original_topic")
        if turn.get("route_resolution") == "registry_busy":
            return _unavailable("project_catalog_busy", "retry_after_catalog_ready")
        if turn.get("route_resolution") == "selected_project_unavailable":
            return _unavailable("selected_project_unavailable", "open_project_in_builder")
        locale = _turn_locale(meta, user["id"])
    thread = turn["thread_id"]
    base = {**turn, "status": "ready", "actor_ref": actor, "user_ref": "user:" + user["id"],
            "webspace_id": workspace, "focus_ref": invocation.get("conversation_focus_ref") or actor, "locale": locale}
    if actor.startswith(("transport:telegram:", "transport:max:")):
        base["principal_route"] = {key: meta[key] for key in ("hub_id", "user_id", "chat_id", "bot_id", "binding_id", "transport_thread_id") if key in meta}
    definitions = plans.publisher_applications()
    projects, addressed, ambiguous, total = turn_portfolio(definitions, turn)
    if thread == conversation_links.builder_intake_thread(workspace, invocation.get("conversation_focus_ref") or actor):
        return {**base, "scope": "projectless", "application_id": None, "projects": projects,
                "frame": intake_frame(workspace, thread, projects, locale, ambiguous=ambiguous, total=total)}
    prefix = "prompt-project:"
    if thread.startswith(prefix):
        component = thread[len(prefix):]
        kind, _, identity = component.partition(":")
        if kind in {"scenario", "skill"} and identity:
            try:
                project = compositions.project_for_component(component)
            except compositions.ProjectOwnershipAmbiguous:
                project = None
            if project and project.get("primary_ref") == component:
                apps = [app for app in definitions if app.legacy_project_id == project["id"]]
                if len(apps) == 1:
                    others = [row for row in addressed if row["project_ref"] != "project:" + project["id"]]
                    return {**base, "scope": "application", "application_id": apps[0].application_id,
                            "technical_application_id": project["id"], "project_title": apps[0].display.get("title"),
                            "project_ref": component, "addressed_projects": others,
                            "portfolio_frame": intake_frame(workspace, thread, others, locale,
                                ambiguous=[p for p in ambiguous if any(r["project_ref"] == p for r in others)], total=total)}
    return _unavailable("project_topic_unresolved", "open_project_in_builder")
