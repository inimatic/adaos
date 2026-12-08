from __future__ import annotations

from typing import Any, Mapping

from adaos.sdk import conversation
from adaos.sdk.core.contracts import public_contract
from adaos.sdk.core.human_decision_types import (
    ChannelCapabilityProfile,
    ConversationInteraction,
    EntityRef,
    HumanDecisionMetadata,
    HumanDecisionRequestResult,
    HumanDecisionResponseResult,
    InteractionAction,
    InteractionInputSpec,
    InteractionResponseValues,
    InteractionSpecification,
    IntentProposalReference,
)
from adaos.services import conversation_response
from adaos.services import conversation_interactions, conversation_store
from adaos.services.agent_context import get_ctx
from adaos.services.yjs.webspace import default_webspace_id


def send(
    content: Any,
    *,
    conversation_id: str,
    webspace_id: str | None = None,
    channel_id: str = "general",
    owner: str = "core",
    route_id: str = "dialog",
    actor_id: str | None = None,
    actor_label: str | None = None,
    actor_icon: str | None = None,
    request_id: str | None = None,
    turn_trace_id: str | None = None,
    thread_id: str | None = None,
    render_targets: tuple[str, ...] | list[str] = ("text_tail",),
    speech_text: str | None = None,
    meta: Mapping[str, Any] | None = None,
    bus: Any | None = None,
) -> dict[str, Any]:
    ws = str(webspace_id or default_webspace_id()).strip() or default_webspace_id()
    response = _response_from_content(
        content,
        conversation_id=conversation_id,
        request_id=request_id,
        render_targets=render_targets,
        speech_text=speech_text,
        meta=meta,
    )
    return conversation_response.materialize_response(
        response,
        webspace_id=ws,
        conversation_id=conversation_id,
        channel_id=channel_id,
        owner=owner,
        bus=bus if bus is not None else _ctx_bus(),
        route_id=route_id,
        actor_id=actor_id,
        actor_label=actor_label,
        actor_icon=actor_icon,
        request_id=request_id,
        turn_trace_id=turn_trace_id,
        thread_id=thread_id,
        meta=meta,
        source="adaos.sdk.chat",
    )


def ask(
    prompt: Any,
    *,
    conversation_id: str,
    webspace_id: str | None = None,
    channel_id: str = "general",
    owner: str = "core",
    route_id: str = "dialog",
    actor_id: str | None = None,
    actor_label: str | None = None,
    actor_icon: str | None = None,
    request_id: str | None = None,
    turn_trace_id: str | None = None,
    thread_id: str | None = None,
    meta: Mapping[str, Any] | None = None,
    bus: Any | None = None,
) -> dict[str, Any]:
    question_meta = {**dict(meta or {}), "dialog_act": "ask", "expects_reply": True}
    return send(
        prompt,
        conversation_id=conversation_id,
        webspace_id=webspace_id,
        channel_id=channel_id,
        owner=owner,
        route_id=route_id,
        actor_id=actor_id,
        actor_label=actor_label,
        actor_icon=actor_icon,
        request_id=request_id,
        turn_trace_id=turn_trace_id,
        thread_id=thread_id,
        render_targets=("text_tail", "speech_text"),
        meta=question_meta,
        bus=bus,
    )


@public_contract(
    capabilities=("human_decision.present", "conversation.interaction"),
    effects=("durable_write", "conversation_delivery"),
    errors=("interaction_invalid", "channel_unsupported", "durable_store_unavailable"),
    boundedness={"kind": "single_result"},
    pagination={"supported": False, "arguments": []},
    stability="beta",
    since="1.5.0",
    runtime_support={"owner": "conversation_runtime", "min_contract": 1},
    action_closure={
        "requires": [
            "standard_action_preset_or_custom_semantics",
            "semantic_digest",
            "expiry",
            "presentation_bound_action_token",
            "per_choice_assurance",
            "principal_scope",
            "generation_cas",
        ],
        "execution_api": "adaos.sdk.workflow.invoke_interaction_response",
    },
)
def request(
    interaction: InteractionSpecification | ConversationInteraction | str,
    *,
    conversation_id: str,
    owner: str,
    webspace_id: str | None = None,
    channel_id: str = "general",
    route_id: str = "dialog",
    thread_id: str | None = None,
    input_spec: InteractionInputSpec | None = None,
    actions: tuple[InteractionAction, ...] | list[InteractionAction] = (),
    required_capabilities: tuple[str, ...] | list[str] = (),
    optional_capabilities: tuple[str, ...] | list[str] = (),
    fallbacks: tuple[str, ...] | list[str] = ("numbered_text", "plain_text", "unsupported"),
    task_ref: EntityRef | None = None,
    workflow_ref: EntityRef | None = None,
    reply_route_ref: EntityRef | None = None,
    expires_at: str | None = None,
    content_retention_until_epoch: float | None = None,
    audit_retention_until_epoch: float | None = None,
    capability_profile: ChannelCapabilityProfile | None = None,
    deep_link_base: str | None = None,
    actor_id: str | None = None,
    actor_label: str | None = None,
    request_id: str | None = None,
    turn_trace_id: str | None = None,
    meta: HumanDecisionMetadata | None = None,
    bus: Any | None = None,
) -> HumanDecisionRequestResult:
    """Persist and present a capability-negotiated human decision.

    Conversational requests default to action menus with a one-hour lifetime.
    A workflow waiting for an answer declares required_decision with an exact
    workflow or task reference and a deadline.

    This call never holds a process-local waiter. The returned handle can be
    resumed later through :func:`respond`, including after process restart.
    """

    specification = dict(interaction) if isinstance(interaction, Mapping) else {}
    prompt = str(specification.get("prompt") or interaction or "").strip()
    task = specification.get("task_ref") if isinstance(specification.get("task_ref"), Mapping) else task_ref
    workflow = specification.get("workflow_ref") if isinstance(specification.get("workflow_ref"), Mapping) else workflow_ref
    metadata = {**dict(specification.get("metadata") or {}), **dict(meta or {})}
    if not metadata.get("pending_action_kind") and not metadata.get("continuation"):
        metadata.setdefault("interaction_role", "action_menu")
    created = conversation_interactions.create_interaction(
        interaction_id=str(specification.get("interaction_id") or "").strip() or None,
        conversation_id=conversation_id,
        thread_id=thread_id,
        owner=owner,
        prompt=prompt,
        prompt_ref=str(specification.get("prompt_ref") or "").strip() or None,
        prompt_message=(
            specification.get("prompt_message")
            if isinstance(specification.get("prompt_message"), Mapping)
            else None
        ),
        locale_context=(
            specification.get("locale_context")
            if isinstance(specification.get("locale_context"), Mapping)
            else None
        ),
        input_spec=specification.get("input_spec") if isinstance(specification.get("input_spec"), Mapping) else input_spec,
        actions=specification.get("actions") if isinstance(specification.get("actions"), list) else actions,
        required_capabilities=specification.get("required_capabilities") or required_capabilities,
        optional_capabilities=specification.get("optional_capabilities") or optional_capabilities,
        fallbacks=specification.get("fallbacks") or fallbacks,
        task_ref=task,
        workflow_ref=workflow,
        reply_route_ref=specification.get("reply_route_ref") if isinstance(specification.get("reply_route_ref"), Mapping) else reply_route_ref,
        expires_at=str(specification.get("expires_at") or expires_at or "").strip() or None,
        content_retention_until_epoch=(
            float(specification["content_retention_until_epoch"])
            if specification.get("content_retention_until_epoch") is not None
            else content_retention_until_epoch
        ),
        audit_retention_until_epoch=(
            float(specification["audit_retention_until_epoch"])
            if specification.get("audit_retention_until_epoch") is not None
            else audit_retention_until_epoch
        ),
        metadata=metadata,
    )
    return present(
        created,
        conversation_id=conversation_id,
        owner=owner,
        webspace_id=webspace_id,
        channel_id=channel_id,
        route_id=route_id,
        thread_id=thread_id,
        capability_profile=capability_profile,
        deep_link_base=deep_link_base,
        actor_id=actor_id,
        actor_label=actor_label,
        request_id=request_id,
        turn_trace_id=turn_trace_id,
        meta=meta,
        bus=bus,
    )


def prepare_presentation(
    interaction: Mapping[str, Any],
    *,
    conversation_id: str,
    owner: str,
    channel_id: str = "general",
    route_id: str = "dialog",
    capability_profile: Mapping[str, Any] | None = None,
    deep_link_base: str | None = None,
    request_id: str | None = None,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Prepare a signed response_envelope for the tool caller that already owns chat delivery."""

    created = dict(interaction or {})
    if str(created.get("conversation_id") or "").strip() != str(conversation_id or "").strip():
        raise ValueError("interaction conversation does not match the requested conversation")
    if str(created.get("owner") or "").strip() != str(owner or "").strip():
        raise ValueError("interaction owner does not match the requested owner")
    transport = str(dict(meta or {}).get("io_type") or (route_id if route_id in {"telegram", "max"} else "web")).strip()
    profile = dict(capability_profile) if isinstance(capability_profile, Mapping) else conversation_interactions.standard_capability_profile(
        transport,
        client=str(dict(meta or {}).get("client") or transport),
        surface=channel_id,
        locale=str(dict(meta or {}).get("locale") or (created.get("locale_context") or {}).get("locale") or "en"),
    )
    presentation = conversation_interactions.negotiate_presentation(
        created,
        profile,
        deep_link_base=deep_link_base,
    )
    latest = conversation_store.get_interaction(created["interaction_id"]) or created
    response = {
        "conversation_id": conversation_id,
        "request_id": request_id,
        "content": [{"type": "text", "text": presentation["prompt"]}],
        "render_targets": ("text_tail",),
        "actions": presentation["actions"],
        "interaction": {
            "interaction_id": created["interaction_id"],
            "generation": created["generation"],
            "presentation_id": presentation["presentation_id"],
            "mode": presentation["mode"],
            "supported": presentation["supported"],
        },
        "meta": {
            **dict(meta or {}),
            "dialog_act": "request",
            "expects_reply": True,
            "interaction_id": created["interaction_id"],
            "interaction_generation": created["generation"],
            "interaction_presentation_id": presentation["presentation_id"],
        },
    }
    return {"ok": True, "handle": conversation_interactions.interaction_handle(latest).to_dict(),
            "interaction": latest, "presentation": presentation, "response_envelope": response}


def present(
    interaction: Mapping[str, Any],
    *,
    conversation_id: str,
    owner: str,
    webspace_id: str | None = None,
    channel_id: str = "general",
    route_id: str = "dialog",
    thread_id: str | None = None,
    capability_profile: Mapping[str, Any] | None = None,
    deep_link_base: str | None = None,
    actor_id: str | None = None,
    actor_label: str | None = None,
    request_id: str | None = None,
    turn_trace_id: str | None = None,
    meta: Mapping[str, Any] | None = None,
    bus: Any | None = None,
) -> dict[str, Any]:
    """Negotiate and materialize an already persisted semantic interaction."""
    result = prepare_presentation(interaction, conversation_id=conversation_id, owner=owner, channel_id=channel_id,
                                  route_id=route_id, capability_profile=capability_profile, deep_link_base=deep_link_base,
                                  request_id=request_id, meta=meta)
    result["materialization"] = send(
        result.pop("response_envelope"),
        conversation_id=conversation_id,
        webspace_id=webspace_id,
        channel_id=channel_id,
        owner=owner,
        route_id=route_id,
        actor_id=actor_id,
        actor_label=actor_label,
        request_id=request_id,
        turn_trace_id=turn_trace_id,
        thread_id=thread_id,
        meta=meta,
        bus=bus,
    )
    return result


@public_contract(
    capabilities=("human_decision.respond", "conversation.interaction"),
    effects=("durable_write",),
    errors=(
        "action_token_invalid",
        "presentation_mismatch",
        "assurance_not_admitted",
        "principal_denied",
        "stale_generation",
        "interaction_expired",
    ),
    boundedness={"kind": "single_result"},
    pagination={"supported": False, "arguments": []},
    stability="beta",
    since="1.5.0",
    runtime_support={"owner": "conversation_runtime", "min_contract": 1},
    action_closure={
        "requires": [
            "presentation_bound_action_token",
            "per_choice_assurance",
            "principal_scope",
            "verified_session_principal",
            "semantic_digest",
            "expiry",
            "generation_cas",
            "idempotency_key",
            "durable_dispatch",
        ],
    },
)
def respond(
    interaction_id: str,
    *,
    actor_id: str,
    expected_generation: int,
    idempotency_key: str,
    values: InteractionResponseValues | None = None,
    text: str | None = None,
    action_token: str | None = None,
    presentation_id: str | None = None,
    intent_proposal: IntentProposalReference | None = None,
    supersedes_response_id: str | None = None,
    metadata: HumanDecisionMetadata | None = None,
) -> HumanDecisionResponseResult:
    return conversation_interactions.submit_response(
        interaction_id,
        actor_id=actor_id,
        expected_generation=expected_generation,
        idempotency_key=idempotency_key,
        values=values,
        original_text=text,
        action_token=action_token,
        presentation_id=presentation_id,
        intent_proposal=intent_proposal,
        supersedes_response_id=supersedes_response_id,
        metadata=metadata,
    )


def accept(
    interaction_id: str,
    response_id: str,
    *,
    expected_generation: int,
) -> dict[str, Any]:
    return conversation_interactions.accept_response(
        interaction_id,
        response_id,
        expected_generation=expected_generation,
    )


def pending(
    conversation_id: str,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    return conversation_store.list_interactions(
        conversation_id=conversation_id,
        statuses=["created", "projected", "awaiting_input", "partially_answered", "validation_failed"],
        limit=limit,
    )


def history(
    conversation_id: str,
    *,
    thread_id: str | None = None,
    before_cursor: Any = None,
    limit: int = 50,
) -> dict[str, Any]:
    return conversation.get(
        conversation_id,
        thread_id=thread_id,
        before_cursor=before_cursor,
        limit=limit,
    )


def context(
    conversation_id: str,
    *,
    requester_owner: str,
    channel_id: str | None = None,
    agent_id: str | None = None,
    memory_owner: str | None = None,
    include_global_user: bool = True,
    allow_cross_owner_memory: bool = False,
    budgets: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return conversation.context(
        conversation_id,
        requester_owner=requester_owner,
        channel_id=channel_id,
        agent_id=agent_id,
        memory_owner=memory_owner,
        include_global_user=include_global_user,
        allow_cross_owner_memory=allow_cross_owner_memory,
        budgets=budgets,
    )


def start_thread(
    conversation_id: str,
    *,
    thread_id: str | None = None,
    title: str | None = None,
    created_by: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    return conversation.start_thread(
        conversation_id,
        thread_id=thread_id,
        title=title,
        created_by=created_by,
        meta=meta,
    )


def _response_from_content(
    content: Any,
    *,
    conversation_id: str,
    request_id: str | None,
    render_targets: tuple[str, ...] | list[str],
    speech_text: str | None,
    meta: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if isinstance(content, Mapping):
        response = dict(content)
        response.setdefault("conversation_id", conversation_id)
        if request_id:
            response.setdefault("request_id", request_id)
        response.setdefault("render_targets", tuple(render_targets))
        if speech_text:
            response.setdefault("speech_text", speech_text)
        response.setdefault("meta", dict(meta or {}))
        return response
    return {
        "conversation_id": conversation_id,
        "request_id": request_id,
        "content": [{"type": "text", "text": str(content or "")}],
        "render_targets": tuple(render_targets),
        "speech_text": speech_text,
        "meta": dict(meta or {}),
    }


def _ctx_bus() -> Any | None:
    try:
        return getattr(get_ctx(), "bus", None)
    except Exception:
        return None


__all__ = [
    "accept",
    "ask",
    "context",
    "history",
    "pending",
    "present",
    "request",
    "respond",
    "send",
    "start_thread",
]
