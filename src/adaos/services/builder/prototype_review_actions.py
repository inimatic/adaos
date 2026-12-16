"""Deliver and consume the exact prototype decision through Pending Actions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import time
from uuid import uuid4

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.notifications import ProducerBinding
from adaos.domain.personalization_access import SubjectRef
from adaos.services import conversation_interactions as interactions, conversation_store
from adaos.services.artifact_pipeline.storage import mutation_lock
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.notifications.runtime import NotificationService
from adaos.services.personalization_runtime import current_subnet_id, current_user_profile_service
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.trial_permission_actions import owner_ref

from .human_review import (
    accept_reviewed_preview, owner_observation, preview_identity, review_viewports, reviewable_preview,
)
from .workbench import BuilderWorkbenchService
from .workflow import BuilderWorkflowError, BuilderWorkflowService


KIND = "builder.prototype.result_review"
OWNER = "core:builder-prototype-review"
COMMAND = "builder.prototype.approve_review"
CATEGORY = "builder.prototype_review"
APPLICATION = "adaos.pending-actions"
REPLAY_CONTRACT = "adaos.builder.prototype_review.replay.v1"
_TERMINAL = {"completed", "cancelled", "superseded", "expired"}
_LIFETIME = timedelta(days=30)
_LOG = logging.getLogger(__name__)
_MANIFEST = {"schema": "adaos.notifications.manifest.v1", "categories": [{
    "id": CATEGORY, "title_key": "pending_actions.prototype_review.title", "purpose_key": "pending_actions.prototype_review.purpose",
    "source_event": KIND, "payload_schema": {"type": "object", "additionalProperties": False,
        "required": ["message", "interaction_id"], "properties": {"message": {"type": "string", "maxLength": 3000},
            "interaction_id": {"type": "string", "maxLength": 160}}},
    "actions": [{"kind": "interaction", "target": "{interaction_id}"}],
    "recipient_policy": "current_user", "default_mode": "center_only", "maximum_urgency": "normal",
    "sensitivity": "private", "lifetime_seconds": int(_LIFETIME.total_seconds()), "template": {"en": "{message}", "ru": "{message}"},
}]}


def owns(interaction: dict) -> bool:
    return interaction.get("owner") == OWNER and (interaction.get("metadata") or {}).get("pending_action_kind") == KIND


def _require_access(actor: str, source: str, preview: str) -> None:
    if not actor.startswith("user:"):
        raise CallerAccessDenied("prototype_reviewer_required")
    principal = DesktopPrincipal(SubjectRef("user", actor.removeprefix("user:")))
    policy = DesktopAccessService()
    policy.require(principal, source, administer=True)
    policy.require_attachment(principal, source)
    policy.require_attachment(principal, preview)


def _target(source: str, preview: dict, plan: dict) -> dict:
    destination = preview["destination"]
    return {"source_webspace_id": source, "webspace_id": preview["preview_webspace_id"],
            "scenario_id": destination["expected_scenario_id"], "plan_digest": plan["digest"],
            "project_ref": plan["project_ref"], "change_id": plan["change_id"],
            "webui_digest": plan["webui_digest"], **preview_identity(owner_observation(preview))}


def _current(workbench, workflow, target: dict, actor: str) -> tuple[dict, dict, dict]:
    source = target["source_webspace_id"]
    _require_access(actor, source, target["webspace_id"])
    preview, plan = reviewable_preview(workbench, workflow, source)
    if _target(source, preview, plan) != target:
        raise BuilderWorkflowError("The Prototype review changed. Open the current edition in Builder")
    owner = owner_observation(preview)
    observed = review_viewports(workflow.state_dir, source, owner, plan, actor)
    return owner, plan, observed


def validate_decision(interaction: dict, actor: str, action: dict | None, *, verified: bool, locale: str = "en") -> None:
    target = interaction["metadata"]["prototype_review"]
    if not verified or not action or action.get("command") != COMMAND or action.get("principal_scope") != [actor]:
        raise interactions.TrustedChoiceRequired("Use the approval button for this Prototype")
    try:
        _current(BuilderWorkbenchService(), BuilderWorkflowService.from_context(), target, actor)
    except CallerAccessDenied as exc:
        raise interactions.ConversationInteractionError("Prototype review access denied") from exc
    except ValueError as exc:
        message = ("Редакция или условия согласования изменились. Откройте текущий прототип в Builder."
                   if locale.lower().startswith("ru") else
                   "The edition or its review changed. Open the current prototype in Builder.")
        raise interactions.ConversationInteractionError(message) from exc


def _acceptance(workflow, target: dict) -> dict | None:
    try:
        record = workflow.require_current_prototype_acceptance("scenario", target["scenario_id"])
    except (ValueError, FileNotFoundError):
        return None
    fields = ("project_ref", "change_id", "revision", "webui_digest")
    return record if record and all(record[key] == target[key] for key in fields) else None


def execute_response(interaction_id: str, response_id: str) -> dict | None:
    interaction = conversation_store.get_interaction(interaction_id)
    response = conversation_store.get_interaction_response(response_id)
    dispatch = conversation_store.get_interaction_dispatch(response_id=response_id)
    if not interaction or not owns(interaction) or not response or not dispatch:
        return None
    meta = interaction["metadata"]
    target = meta["prototype_review"]
    actor = response["actor_id"]
    command = response.get("consumed_command") or {}
    effect = (command.get("semantics") or {}).get("effect_ref")
    if (response["interaction_id"] != interaction_id or meta.get("latest_response_id") != response_id
            or response.get("source") != "action" or not (response.get("assurance_receipt") or {}).get("admitted")
            or actor not in meta["participants"] or command.get("command") != COMMAND or dispatch["command"] != command
            or effect != _effect(target)):
        raise BuilderWorkflowError("The verdict must match the admitted Prototype decision")
    if dispatch["status"] in {"succeeded", "failed", "cancelled", "rejected", "outcome_unknown"}:
        return dispatch
    if interaction["status"] == "answered":
        interaction = interactions.accept_response(interaction_id, response_id, expected_generation=interaction["generation"])
    if interaction["status"] != "accepted":
        return None
    lease = f"{OWNER}:{uuid4().hex}"
    claimed = conversation_store.claim_interaction_dispatch(response_id, lease_owner=lease, reconciliation_contract=REPLAY_CONTRACT)
    if not claimed or claimed["status"] != "dispatching":
        return claimed or dispatch
    workflow = BuilderWorkflowService.from_context()
    record = _acceptance(workflow, target)
    if record is None:
        try:
            owner, plan, observed = _current(BuilderWorkbenchService(), workflow, target, actor)
            result = accept_reviewed_preview(workflow, "scenario", target["scenario_id"], reviewer={"kind": "human", "id": actor},
                plan_digest=plan["digest"], confirmed=True, recorded_preview=observed, owner_preview=owner)
            record = result["acceptance"]
        except (ValueError, CallerAccessDenied):
            record = _acceptance(workflow, target)
    if record is None:
        completed = conversation_store.complete_interaction_dispatch(claimed["dispatch_id"], lease_owner=lease,
            status="failed", outcome={"reason_code": "prototype_review_changed"})
        interactions.transition_interaction(interaction_id, "supersede", expected_generation=interaction["generation"],
                                            reason="prototype_review_changed")
        return completed
    completed = conversation_store.complete_interaction_dispatch(claimed["dispatch_id"], lease_owner=lease,
        status="succeeded", outcome={"acceptance_id": record["acceptance_id"], "effect_assertion": {
            "schema": "adaos.conversation.action_effect_assertion.v1", "preset": "custom", "operation": COMMAND,
            "observed": True, "domain_mutated": True, "effect_ref": effect}})
    interactions.transition_interaction(interaction_id, "complete", expected_generation=interaction["generation"], reason=KIND)
    return completed


def _effect(target: dict) -> dict:
    return {"kind": "builder_prototype_review", "id": target["operation_id"], "digest": canonical_payload_digest(target)}


def _present(conversation: str, principal: str, target: dict, preview: dict, locale: str) -> dict:
    identity = "prototype-review." + canonical_payload_digest({"principal": principal, **target})[7:47]
    stored = conversation_store.get_interaction(identity)
    if not stored:
        ru = locale == "ru"
        revision = target["revision"]
        scenario = target["scenario_id"]
        stored = interactions.create_interaction(conversation_id=conversation, interaction_id=identity, owner=OWNER,
            prompt=("Откройте прототип и согласуйте дизайн. Проверка действий и разных ширин рекомендована."
                    if ru else "Open the prototype and approve the design. Checking the main task and layout widths is recommended."),
            input_spec={"kind": "choice"}, task_ref={"id": target["change_id"]},
            expires_at=(datetime.now(timezone.utc) + _LIFETIME).isoformat(),
            actions=[{"action_id": "approve", "command": COMMAND, "value": "approve", "risk": "local_reversible",
                "confirmation_required": True, "label": "Согласовать прототип" if ru else "Approve prototype",
                "principal_scope": [principal], "target_ref": {
                    "prototype_preview": preview["destination"], "prototype_preview_url": preview["url"]},
                "semantics": {"executor": OWNER, "effect_class": "decision", "effect_ref": _effect(target),
                              "assertion_required": True}}],
            metadata={"interaction_role": "required_decision", "pending_action_kind": KIND, "participants": [principal],
                "source_webspace_id": target["source_webspace_id"], "process_stage": "prototype",
                "process_title": f"Прототип {scenario} · {revision}" if ru else f"{scenario} prototype · {revision}",
                "prototype_review_locale": locale,
                "decision_authority": {"kind": "domain_record", "id": identity}, "prototype_review": target})
    if stored["status"] not in _TERMINAL and not conversation_store.latest_interaction_presentation(identity):
        interactions.negotiate_presentation(stored, interactions.standard_capability_profile("web", locale=locale))
    return stored


def _notify(service: NotificationService, interaction: dict, subnet: str, principal: str) -> None:
    identity = interaction["interaction_id"]
    binding = ProducerBinding(APPLICATION, "builder-prototype-reviews:" + subnet, "prototype-reviews",
        KIND, principal, "subnet:" + subnet, OWNER, "Builder")
    service.admit_catalog(binding, _MANIFEST)
    url = interaction["actions"][0]["target_ref"]["prototype_preview_url"]
    text = f"{interaction['metadata']['process_title']}\n{interaction['prompt']}\n{url}"
    service.emit(binding, category_id=CATEGORY, event_id=identity, source_id=identity, source_revision=1,
        occurred_at=datetime.fromisoformat(interaction["created_at"]).timestamp(),
        payload={"message": text, "interaction_id": identity}, locale=interaction["metadata"]["prototype_review_locale"])


def _retire(previous: dict, workflow, current: dict | None) -> None:
    identity = previous["interaction_id"]
    if previous["status"] in {"answered", "accepted"}:
        response_id = previous["metadata"].get("latest_response_id")
        dispatch = conversation_store.get_interaction_dispatch(response_id=response_id) if response_id else None
        if dispatch and dispatch["status"] == "succeeded" and previous["status"] == "accepted":
            interactions.transition_interaction(identity, "complete", expected_generation=previous["generation"], reason=KIND)
        return
    target = previous["metadata"]["prototype_review"]
    if _acceptance(workflow, target):
        interactions.complete_domain_review(identity, owner=OWNER, record_id=identity, verdict="accepted")
    elif current is not None and current != target:
        interactions.transition_interaction(identity, "supersede", expected_generation=previous["generation"],
                                            reason="prototype_review_changed")


def reconcile(ctx) -> None:
    """Recover durable verdicts and project ready exact revisions for this node's owner."""
    for row in conversation_store.list_interaction_dispatches(statuses=("pending", "dispatching"), executor=OWNER, limit=50):
        if row["status"] == "dispatching" and float(row.get("lease_until") or 0) > time.time():
            continue
        execute_response(row["interaction_id"], row["response_id"])
    principal, subnet = owner_ref(ctx), current_subnet_id(ctx)
    profile = current_user_profile_service(ctx).get_profile()
    locale = "ru" if str(profile.language or profile.locale or "").lower().startswith("ru") else "en"
    workbench, workflow = BuilderWorkbenchService(), BuilderWorkflowService.from_context()
    service = NotificationService(ctx)
    with mutation_lock(workflow.state_dir / "builder" / ".prototype-review-delivery.lock", timeout_s=10):
        for relation in workbench.relationships.list():
            source = relation.source_webspace_id
            conversation = "builder-prototype-review:" + source
            target = None
            try:
                try:
                    preview, plan = reviewable_preview(workbench, workflow, source)
                    _require_access(principal, source, preview["preview_webspace_id"])
                except (ValueError, FileNotFoundError, CallerAccessDenied):
                    pass
                else:
                    target = _target(source, preview, plan)
                    stored = _present(conversation, principal, target, preview, locale)
                    if stored["status"] not in _TERMINAL:
                        _notify(service, stored, subnet, principal)
                for previous in conversation_store.list_interactions(conversation_id=conversation, projection_view="active"):
                    if owns(previous) and previous["metadata"]["participants"] == [principal]:
                        _retire(previous, workflow, target)
            except Exception:
                _LOG.exception("Prototype review reconciliation deferred for %s", source)
