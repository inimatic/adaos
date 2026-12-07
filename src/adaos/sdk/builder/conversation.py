"""Stable Builder SDK ports for package-bound conversational development."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


def interpret_turn(text: str, *, frame, request_id: str, project=None, projects=(), reviews=(),
                   run=None, route=None, reply_to=None, project_matches=None, cancelled=None,
                   spend_scope=None, spend_run_id=None, locale=None, observe_proposal=None) -> dict[str, Any]:
    """Interpret one user turn against already authorized observations. Returns proposals only.

    Pass the current Interaction frame, visible project shortlist, pending reviews and
    journaled run. An explicit project is a (kind, id) pair used for model selection.
    New conversations inherit the verified user's model before a project exists.
    Pass the enclosing Run's API spend scope to charge both observations to it.
    """
    import os
    from adaos.sdk.developer import prompt_context
    from adaos.services.ai.conversation_defaults import project_selection
    from adaos.services.builder.conversation_turn import FORMAT, INSTRUCTIONS, TOOLSET, TurnTools, inspect_proposal, turn_view

    if not isinstance(text, str) or not text.strip() or len(text) > 8000 or not request_id or len(request_id) > 180:
        raise ValueError("A bounded user turn and stable source message ID are required")
    state = prompt_context.get(*project) if project else project_selection({})
    tools = TurnTools(turn_view(frame, projects=projects, reviews=reviews, run=run, route=route,
                               reply_to=reply_to, project_matches=project_matches))
    model = (state.get("builder_llm_model") or state.get("llm_profile_id")
             or os.getenv("ADAOS_BUILDER_LLM_MODEL") or os.getenv("ADAOS_LLM_MODEL"))
    selection = state.get("llm_profile") or {}
    source = state.get("builder_llm_selection_source")
    messages = [{"role": "user", "content": text}]
    if selection.get("resource_ref"):
        from adaos.sdk import ai
        if (selection["resource_ref"] != ai.RESOURCE_REF or not selection.get("binding_ref")
                or selection.get("subscription_output_policy") != "provider_default" or not model):
            raise ValueError("Select and confirm the ChatGPT account in Development")
        output = "".join(ai.stream(model=model, inputs=messages, instructions=INSTRUCTIONS,
                                   expected_binding=selection["binding_ref"], text=FORMAT, cancelled=cancelled,
                                   request_id=request_id, toolset={"id": TOOLSET, "view": tools.view}))
        transport = "personal"
        receipt = {"tool": "read_builder_turn", "provider_calls": 2}
    else:
        output, receipt = _root_turn(messages, model=model, tools=tools, request_id=request_id, cancelled=cancelled,
                                     spend_scope=spend_scope, spend_run_id=spend_run_id)
        transport = "root"
    result = inspect_proposal(output, tools, locale=locale or (frame.get("locale_context") or {}).get("locale"))
    if observe_proposal is not None:
        import json
        observe_proposal(json.loads(output))
    return {**result, "transport": transport, "model": model,
            "selection_source": source, "context_read": receipt}


def _root_turn(messages, *, model, tools, request_id, cancelled, spend_scope, spend_run_id):
    import json
    from adaos.sdk.llm.llm_client import send_response
    from adaos.services.builder.conversation_turn import FORMAT, INSTRUCTIONS, READ

    def request(messages, suffix, **kwargs):
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Builder turn cancelled")
        return send_response(messages, model=model, profile_scope="development",
                             max_tokens=1250, timeout=60, request_id=f"{request_id}.{suffix}",
                             spend_scope=spend_scope, spend_run_id=spend_run_id, **kwargs)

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


__all__ = ["emit_intent_proposal", "interpret_turn", "promote_teacher_candidate", "semantic_output"]
