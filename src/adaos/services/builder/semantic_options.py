"""Publish and apply a frozen semantic option through one canonical decision."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import time
from typing import Any
from uuid import uuid4

from adaos.services import conversation_interactions, conversation_links, conversation_store

from .semantic_admission import SemanticAdmissionService
from .workflow import BuilderWorkflowError


KIND = "builder_semantic_option_set"
COMMAND = "builder.semantic.option.accept"
REFINE_COMMAND = "builder.semantic.option.refine"
OWNER = "builder.semantic_options"
REPLAY_CONTRACT = "adaos.builder.semantic_option_set.replay.v1"
_REFINEMENT_ORIGIN_FIELDS = {"copy": "copy_origin_message_id", "order": "order_origin_message_id"}


def present_options(
    admission: SemanticAdmissionService,
    *,
    project_ref: str,
    admission_id: str,
    proposals: Sequence[Mapping[str, Any]],
    conversation_id: str,
    principal_scope: Sequence[str],
    locale: str = "en",
    webspace_id: str | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    scopes = _review_principals(conversation_id, principal_scope)
    option_set = admission.prepare_options(project_ref=project_ref, admission_id=admission_id, proposals=proposals)
    return _present_frozen(option_set, conversation_id, scopes, locale, webspace_id, thread_id)


def present_verbatim_review(admission: SemanticAdmissionService, *, project_ref: str, instruction: str,
                            source_message_id: str, expected_revision: str | None, conversation_id: str,
                            principal_scope: Sequence[str], locale: str, webspace_id: str,
                            thread_id: str, allow_chat_refinement: bool = False) -> dict[str, Any]:
    """Use the same decision owner for a verified turn with no model proposal."""
    scopes = _review_principals(conversation_id, principal_scope)
    result = admission.prepare_verbatim_review(project_ref=project_ref, instruction=instruction,
        source_message_id=source_message_id, expected_revision=expected_revision)
    if result['status'] != 'review_ready':
        return result
    refinement = _refinement_origin(admission, result['option_set'], scopes, allow_chat_refinement)
    activity_prompt = _activity_review_prompt(admission, result['option_set'], locale)
    _require_activity_topic(activity_prompt, scopes, project_ref, thread_id, webspace_id)
    return {**result, **_present_frozen(result['option_set'], conversation_id, scopes, locale, webspace_id, thread_id,
                                       refinement=refinement, extra_prompt=activity_prompt)}


def present_model_decision(admission: SemanticAdmissionService, *, project_ref: str, admission_id: str,
                           conversation_id: str, principal_scope: Sequence[str], locale: str,
                           webspace_id: str, thread_id: str | None,
                           allow_chat_refinement: bool = False) -> dict[str, Any]:
    scopes = _review_principals(conversation_id, principal_scope)
    option_set = admission.read_model_decision(project_ref=project_ref, admission_id=admission_id)
    refinement = _refinement_origin(admission, option_set, scopes, allow_chat_refinement)
    activity_prompt = _activity_review_prompt(admission, option_set, locale)
    _require_activity_topic(activity_prompt, scopes, project_ref, thread_id, webspace_id)
    return _present_frozen(option_set, conversation_id, scopes, locale, webspace_id, thread_id,
                           refinement=refinement, extra_prompt=activity_prompt)


def _refinement_origin(admission, option_set, scopes, enabled):
    if not enabled or len(scopes) != 1 or not scopes[0].startswith("user:"):
        return None
    target = admission.refinement_target(**{key: option_set[key] for key in ("project_ref", "admission_id", "option_set_id")})
    return (target["kind"], target["source_message_id"]) if target else None


def _activity_review_prompt(admission, option_set, locale):
    """Keep the exact localized evidence readable even by a legacy action renderer."""
    if not any(ref.startswith("moment:") for option in option_set["options"] for ref in option["write_refs"]):
        return None
    address = {key: option_set[key] for key in ("project_ref", "admission_id", "option_set_id")}
    review = admission.read_option_review(**address)
    from adaos.services.pending_action_review import validate_review
    from .surface import builder_turn_decision, normalize_builder_locale

    validate_review(review)
    [alternative] = review["alternatives"]
    [effect] = alternative["facts"]
    language = normalize_builder_locale(locale)
    if effect["kind"] == "localized_text" and effect["property"] == "advice." + effect["language"]:
        from .option_review import preserved_advice_placeholders

        text = builder_turn_decision("activity_advice_exact_review", language).format(
            before=effect["before"], after=effect["after"])
        names = preserved_advice_placeholders(effect)
        if names:
            text += " " + builder_turn_decision("activity_advice_keep_placeholders", language).format(names=", ".join(names))
        return text
    if effect["kind"] != "presentation_order":
        raise BuilderWorkflowError("activity presentation action requires complete review evidence")
    captions = effect["captions"][language]
    return builder_turn_decision("activity_order_exact_review", language).format(
        before=" → ".join(captions[ref] for ref in effect["before"]),
        after=" → ".join(captions[ref] for ref in effect["after"]),
    )


def _require_activity_topic(prompt, scopes, project_ref, thread_id, webspace_id):
    if prompt and (len(scopes) != 1 or not scopes[0].startswith("user:")
                   or thread_id != "prompt-project:" + project_ref or not webspace_id):
        raise BuilderWorkflowError("activity presentation edit requires one authenticated Web project topic")


def present_refinement(admission: SemanticAdmissionService, turn: Mapping[str, Any],
                       expected_revision: str, kind: str) -> dict[str, Any]:
    """Join the verified current Web turn to the exact earlier trusted Refine gesture."""
    project = turn["project_ref"]
    actor = turn["actor_ref"]
    address = {"conversation_id": turn["conversation_id"], "thread_id": turn["thread_id"], "webspace_id": turn["webspace_id"]}
    source_id = turn["source_message_id"]
    observed = conversation_store.read_latest_topic_semantic_decision(source_id, **address,
        channel_id=conversation_links.BUILDER_CHANNEL_ID, message_owner=conversation_links.BUILDER_OWNER,
        decision_owner=OWNER, actor_id=actor, exact_text=turn["text"])
    if not observed:
        return {"status": "refinement_unavailable"}
    interaction, response, dispatch = (observed[key] for key in ("interaction", "response", "dispatch"))
    origin = observed["origin_message_id"]
    metadata = interaction["metadata"]
    command = response.get("consumed_command") or {}
    response_id = response.get("response_id")
    refine = next((action for action in interaction.get("actions", []) if action["action_id"] == "refine"), {})
    outcome = dispatch.get("outcome") or {}
    ready_epoch = outcome.get("refinement_ready_epoch")
    origin_field = _REFINEMENT_ORIGIN_FIELDS[kind]
    assurance = response.get("assurance_receipt") or {}
    if (not origin or origin != metadata.get(origin_field) or response.get("actor_id") != actor
            or any(metadata.get(field) for field in _REFINEMENT_ORIGIN_FIELDS.values() if field != origin_field)
            or interaction.get("status") not in {"accepted", "cancelled"}
            or metadata.get("pending_action_kind") != KIND or metadata.get("project_ref") != project
            or interaction["interaction_id"] != "interaction." + str(metadata.get("option_set_id"))
            or (interaction.get("task_ref") or {}).get("id") != metadata.get("option_set_id")
            or (command.get("command"), command.get("value"), command.get("action_id")) != (REFINE_COMMAND, "refine", "refine")
            or (command.get("semantics") or {}).get("executor") != OWNER
            or response.get("source") != "action" or refine.get("principal_scope") != [actor]
            or (command.get("assurance") or {}).get("trusted_interface_required") is not True
            or not assurance.get("admitted") or not (assurance.get("capabilities") or {}).get("trusted_interface")
            or not assurance.get("presentation_id") or response.get("presentation_id") != assurance["presentation_id"]
            or dispatch.get("command") != command
            or dispatch.get("response_id") != response_id or dispatch.get("status") != "cancelled"
            or outcome.get("reason_code") != "semantic_option_refinement_requested"
            or type(ready_epoch) not in (int, float)):
        return {"status": "refinement_unavailable"}
    if not observed["reply_epoch"] >= ready_epoch:
        return {"status": "refinement_answer_too_early"}
    result = admission.prepare_refinement(kind=kind, project_ref=project, admission_id=metadata["admission_id"],
        option_set_id=metadata["option_set_id"], response_id=response_id, origin_message_id=origin,
        source_message_id=source_id, instruction=turn["text"], expected_revision=expected_revision)
    if result["status"] != "review_ready":
        return result
    locale = turn.get("locale") or "en"
    activity_prompt = _activity_review_prompt(admission, result["option_set"], locale)
    _require_activity_topic(activity_prompt, [actor], project, address["thread_id"], address["webspace_id"])
    return {**result, **_present_frozen(result["option_set"], address["conversation_id"], [actor],
        locale, address["webspace_id"], address["thread_id"], refinement=(kind, source_id), extra_prompt=activity_prompt)}


def _review_principals(conversation_id: str, principal_scope: Sequence[str]) -> list[str]:
    scopes = list(dict.fromkeys(str(scope).strip() for scope in principal_scope))
    if not conversation_id.strip() or not scopes or any(
        scope.partition(":")[0] not in {"user", "transport"} or not scope.partition(":")[2] or "*" in scope
        for scope in scopes
    ):
        raise BuilderWorkflowError("semantic options require a selected conversation and exact author principals")
    return scopes


def _present_frozen(option_set, conversation_id, scopes, locale, webspace_id, thread_id, *, refinement=None, extra_prompt=None):
    identifier = "interaction." + option_set["option_set_id"]
    metadata = {
        "domain": "builder",
        "pending_action_kind": KIND,
        "interaction_role": "required_decision",
        "option_set_id": option_set["option_set_id"],
        "admission_id": option_set["admission_id"],
        "project_ref": option_set["project_ref"],
    }
    if webspace_id:
        metadata["reply_webspace_id"] = webspace_id
    if thread_id:
        metadata["thread_id"] = thread_id
    origin_field = _REFINEMENT_ORIGIN_FIELDS[refinement[0]] if refinement else None
    existing = conversation_store.get_interaction(identifier)
    if existing is not None:
        retained = existing.get("metadata") or {}
        if (existing.get("owner") != OWNER or existing.get("conversation_id") != conversation_id
                or existing.get("thread_id") not in (None, thread_id)
                or any(retained.get(key) != value for key, value in metadata.items())
                or (origin_field is not None and (retained.get(origin_field) not in (None, refinement[1])
                    or any(retained.get(field) for field in _REFINEMENT_ORIGIN_FIELDS.values() if field != origin_field)))
                or any(action.get("principal_scope") != scopes for action in existing.get("actions", []))):
            raise BuilderWorkflowError("frozen semantic options already have a different acceptance binding")
        return {"option_set": option_set, "interaction": existing}
    russian = locale.lower().startswith("ru")
    single = option_set.get("review_mode") in {"verbatim_edit", "model_proposal"}
    actions = []
    for row in option_set["options"]:
        ordinal = row["ordinal"]
        label = f"{ordinal}. {row['description'] or ('Вариант' if russian else 'Option')}"
        if single:
            label = "Применить изменение" if russian else "Apply change"
        actions.append({
            "action_id": row["option_id"], "label": label[:240], "command": COMMAND,
            "value": row["option_id"], "risk": "local_reversible", "confirmation_required": True,
            "principal_scope": scopes,
            "semantics": {
                "executor": OWNER,
                "effect_ref": {"kind": "semantic_option", "id": row["option_id"], "digest": row["operation_digest"]},
                "assertion_required": True,
            },
        })
    actions.append({
        "action_id": "refine", "label": (("Уточнить запрос" if russian else "Refine the request") if single
                                                 else ("Уточнить варианты" if russian else "Refine the options")),
        "command": REFINE_COMMAND, "value": "refine", "risk": "read",
        "assurance": {"trusted_interface_required": True}, "principal_scope": scopes,
        "semantics": {"executor": OWNER},
    })
    prompt = ("Проверьте изменение прототипа. Оно вступит в силу только после подтверждения." if russian else
              "Review the Prototype change. It will take effect only after you confirm.") if single else (
              "Какой вариант применить?" if russian else "Which option should be applied?")
    if origin_field:
        from .surface import builder_turn_decision

        metadata[origin_field] = refinement[1]
        hint = "copy_refinement_hint" if refinement[0] == "copy" else "activity_order_refinement_hint"
        prompt += " " + builder_turn_decision(hint, locale)
    if extra_prompt:
        prompt += " " + extra_prompt
    interaction = conversation_interactions.create_interaction(
        interaction_id=identifier, conversation_id=conversation_id, thread_id=thread_id, owner=OWNER,
        prompt=prompt,
        input_spec={"kind": "choice", "choices": [{"value": action["value"], "label": action["label"]} for action in actions]},
        actions=actions, task_ref={"kind": "semantic_option_set", "id": option_set["option_set_id"]},
        expires_at=datetime.fromtimestamp(option_set["expires_epoch"], timezone.utc).isoformat(),
        metadata=metadata,
    )
    return {"option_set": option_set, "interaction": interaction}


def activity_decision_evidence(*, project_ref, admission_id, option_set_id, option_id, response_id, operation_digest):
    """A presentation edit that derives the Brief requires the actual trusted UI gesture."""
    identifier = "interaction." + option_set_id
    interaction = conversation_store.get_interaction(identifier) or {}
    metadata = interaction.get("metadata") or {}
    response = conversation_store.get_interaction_response(response_id) or {}
    dispatch = conversation_store.get_interaction_dispatch(response_id=response_id) or {}
    command = response.get("consumed_command") or {}
    effect = (command.get("semantics") or {}).get("effect_ref")
    actor = response.get("actor_id") or ""
    action = next((item for item in interaction.get("actions", []) if item["action_id"] == option_id), {})
    assurance = response.get("assurance_receipt") or {}
    if (interaction.get("owner") != OWNER or interaction.get("status") not in {"accepted", "completed"}
            or metadata.get("pending_action_kind") != KIND or metadata.get("project_ref") != project_ref
            or metadata.get("admission_id") != admission_id or metadata.get("option_set_id") != option_set_id
            or metadata.get("accepted_response_id") != response_id or metadata.get("latest_response_id") != response_id
            or response.get("interaction_id") != identifier or response.get("source") != "action"
            or not actor.startswith("user:") or action.get("principal_scope") != [actor]
            or not assurance.get("admitted") or not (assurance.get("capabilities") or {}).get("trusted_interface")
            or not assurance.get("presentation_id") or response.get("presentation_id") != assurance["presentation_id"]
            or (command.get("command"), command.get("value"), command.get("action_id")) != (COMMAND, option_id, option_id)
            or command.get("confirmation_required") is not True
            or effect != {"kind": "semantic_option", "id": option_id, "digest": operation_digest}
            or dispatch.get("response_id") != response_id or dispatch.get("command") != command
            or dispatch.get("status") not in {"dispatching", "succeeded"}):
        raise BuilderWorkflowError("presentation edit requires its exact trusted human decision")
    return {"interaction_id": identifier, "presentation_id": response["presentation_id"],
            "response_id": response_id, "operation_digest": operation_digest}


def execute_response(admission: SemanticAdmissionService, interaction_id: str, response_id: str) -> dict[str, Any]:
    interaction = conversation_store.get_interaction(interaction_id)
    response = conversation_store.get_interaction_response(response_id)
    dispatch = conversation_store.get_interaction_dispatch(response_id=response_id)
    metadata = (interaction or {}).get("metadata") or {}
    if (not interaction or interaction.get("owner") != OWNER or metadata.get("pending_action_kind") != KIND
            or not response or response.get("interaction_id") != interaction_id or not dispatch
            or metadata.get("latest_response_id") != response_id):
        raise BuilderWorkflowError("semantic options require their current durable author decision")
    consumed = response.get("consumed_command") or {}
    semantics = consumed.get("semantics") or {}
    effect = semantics.get("effect_ref") or {}
    option_id = consumed.get("value")
    command = consumed.get("command")
    if (command not in {COMMAND, REFINE_COMMAND} or not option_id or consumed.get("action_id") != option_id
            or semantics.get("executor") != OWNER
            or not (response.get("assurance_receipt") or {}).get("admitted")
            or dispatch.get("command") != consumed
            or (command == REFINE_COMMAND and option_id != "refine")
            or (command == COMMAND and (effect.get("kind"), effect.get("id")) != ("semantic_option", option_id))):
        raise BuilderWorkflowError("semantic option decision must match its admitted presentation")
    if dispatch["status"] in {"succeeded", "failed", "cancelled", "rejected", "outcome_unknown"}:
        return dispatch
    if interaction["status"] == "answered":
        interaction = conversation_interactions.accept_response(
            interaction_id, response_id, expected_generation=int(interaction["generation"]),
        )
    if interaction["status"] != "accepted":
        raise BuilderWorkflowError("semantic option decision is unavailable for execution")
    lease_owner = f"{OWNER}:{uuid4().hex}"
    claimed = conversation_store.claim_interaction_dispatch(
        response_id, lease_owner=lease_owner, reconciliation_contract=REPLAY_CONTRACT,
    )
    if claimed is None or claimed["status"] != "dispatching":
        return claimed or dispatch
    outcome: dict[str, Any]
    if command == REFINE_COMMAND and option_id == "refine":
        outcome = {"reason_code": "semantic_option_refinement_requested"}
        if sum(bool(metadata.get(field)) for field in _REFINEMENT_ORIGIN_FIELDS.values()) == 1:
            # Interaction response timestamps have whole-second resolution.
            # A queued turn before the trusted choice cannot use it, even
            # when both arrived within the same second.
            outcome["refinement_ready_epoch"] = time.time()
        status, event = "cancelled", "cancel"
    else:
        try:
            result = admission.apply_option_selection(
                project_ref=metadata["project_ref"], admission_id=metadata["admission_id"],
                option_set_id=metadata["option_set_id"], option_id=option_id, response_id=response_id,
                operation_digest=effect.get("digest") or "",
            )
        except ValueError:
            conversation_store.complete_interaction_dispatch(
                claimed["dispatch_id"], lease_owner=lease_owner, status="failed",
                outcome={"reason_code": "bound_option_could_not_be_applied"},
            )
            raise
        outcome = {name: result[name] for name in ("option_set_id", "option_id", "revision", "semantic_digest", "artifact_digest", "model_calls")}
        if result.get("publication_ref") is not None:
            outcome["publication_ref"] = result["publication_ref"]
        outcome["effect_assertion"] = {
            "schema": "adaos.conversation.action_effect_assertion.v1", "preset": "custom",
            "operation": COMMAND, "observed": True, "domain_mutated": True,
            "effect_ref": effect,
        }
        status, event = "succeeded", "complete"
    completed = conversation_store.complete_interaction_dispatch(
        claimed["dispatch_id"], lease_owner=lease_owner, status=status, outcome=outcome,
    )
    conversation_interactions.transition_interaction(
        interaction_id, event, expected_generation=int(interaction["generation"]), reason=KIND,
    )
    return completed or claimed


def reconcile_dispatches() -> float:
    """Reclaim only durable option decisions; return the remaining live-lease delay."""
    records = conversation_store.list_interaction_dispatches(
        statuses=("pending", "dispatching"), executor=OWNER, limit=100,
    )
    if not records:
        return 0
    admission = SemanticAdmissionService.from_context()
    waiting_until = 0.0
    for record in records:
        lease_until = float(record.get("lease_until") or 0)
        if record["status"] == "dispatching" and lease_until > time.time():
            waiting_until = max(waiting_until, lease_until)
            continue
        try:
            execute_response(admission, record["interaction_id"], record["response_id"])
        except BuilderWorkflowError:
            # Determinate rejection is retained in the canonical dispatch.
            continue
    return max(0.0, waiting_until - time.time())
