"""Publish and apply a frozen semantic option through one canonical decision."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import time
from typing import Any
from uuid import uuid4

from adaos.services import conversation_interactions, conversation_store

from .semantic_admission import SemanticAdmissionService
from .workflow import BuilderWorkflowError


KIND = "builder_semantic_option_set"
COMMAND = "builder.semantic.option.accept"
REFINE_COMMAND = "builder.semantic.option.refine"
OWNER = "builder.semantic_options"
REPLAY_CONTRACT = "adaos.builder.semantic_option_set.replay.v1"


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
                            thread_id: str) -> dict[str, Any]:
    """Use the same decision owner for a verified turn with no model proposal."""
    scopes = _review_principals(conversation_id, principal_scope)
    result = admission.prepare_verbatim_review(project_ref=project_ref, instruction=instruction,
        source_message_id=source_message_id, expected_revision=expected_revision)
    if result['status'] != 'review_ready':
        return result
    return {**result, **_present_frozen(result['option_set'], conversation_id, scopes, locale, webspace_id, thread_id)}


def present_model_decision(admission: SemanticAdmissionService, *, project_ref: str, admission_id: str,
                           conversation_id: str, principal_scope: Sequence[str], locale: str,
                           webspace_id: str, thread_id: str | None) -> dict[str, Any]:
    scopes = _review_principals(conversation_id, principal_scope)
    option_set = admission.read_model_decision(project_ref=project_ref, admission_id=admission_id)
    return _present_frozen(option_set, conversation_id, scopes, locale, webspace_id, thread_id)


def _review_principals(conversation_id: str, principal_scope: Sequence[str]) -> list[str]:
    scopes = list(dict.fromkeys(str(scope).strip() for scope in principal_scope))
    if not conversation_id.strip() or not scopes or any(
        scope.partition(":")[0] not in {"user", "transport"} or not scope.partition(":")[2] or "*" in scope
        for scope in scopes
    ):
        raise BuilderWorkflowError("semantic options require a selected conversation and exact author principals")
    return scopes


def _present_frozen(option_set, conversation_id, scopes, locale, webspace_id, thread_id):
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
    existing = conversation_store.get_interaction(identifier)
    if existing is not None:
        retained = existing.get("metadata") or {}
        if (existing.get("owner") != OWNER or existing.get("conversation_id") != conversation_id
                or any(retained.get(key) != value for key, value in metadata.items())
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
    interaction = conversation_interactions.create_interaction(
        interaction_id=identifier, conversation_id=conversation_id, owner=OWNER,
        prompt=prompt,
        input_spec={"kind": "choice", "choices": [{"value": action["value"], "label": action["label"]} for action in actions]},
        actions=actions, task_ref={"kind": "semantic_option_set", "id": option_set["option_set_id"]},
        expires_at=datetime.fromtimestamp(option_set["expires_epoch"], timezone.utc).isoformat(),
        metadata=metadata,
    )
    return {"option_set": option_set, "interaction": interaction}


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
