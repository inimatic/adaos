"""Recover an admitted discussion's failed Prototype without discarding its scope."""
from __future__ import annotations

from adaos.adapters.builder.legacy_dev_skill import observe_prototype_attempt
from .discussion import is_reviewed_prototype_intake_replay


REPLAN = "builder.change.replan"
COMMAND = "replan_failed_prototype"


def observe(plans, app, project_ref, change_ref):
    """The recorded dispatch identifies an attempt; its result identifies the outcome.

    A failed attempt can be superseded only if no later authoring transition
    changed that exact Change. A completed AI call is not an accepted UI.
    """
    if not project_ref.startswith("scenario:") or not change_ref or not hasattr(plans, "discussion_iteration"):
        return None, None
    from .workflow import BuilderWorkflowService

    change_id = change_ref.removeprefix("change:")
    iteration = plans.discussion_iteration(app.application_id, change_id)
    if not iteration:
        return None, None
    record = iteration["conversation"]
    attempt_id = (record.get("dispatch", {}).get("receipt") or {}).get("attempt_id")
    if record.get("target") != project_ref or not attempt_id or not any(i["lane"] == "prototype" for i in record["items"]):
        return None, None
    kind, _, identity = project_ref.partition(":")
    owner = BuilderWorkflowService.from_context()
    attempt = observe_prototype_attempt(owner.project_root(kind, identity), identity, attempt_id)
    state = owner.lifecycle_state(kind, identity)
    change = state.get("change") or state.get("change_set") or {}
    if change.get("change_id") != change_id or state.get("active_phase") != "prototype":
        return None, None
    if attempt["status"] not in {"failed", "cancelled", "canceled", "interrupted"}:
        return attempt, None
    if (state.get("governed") or {}).get("state") != "prototype_editing":
        return attempt, None
    # Older packages may have registered the exact reviewed execution brief
    # a second time. That is not a new author decision. Any other transition
    # is a new situation requiring a fresh observation rather than cancellation.
    history = state.get("history") or []
    position = next((i for i, row in enumerate(history) if row.get("action") == "plan_change_set"
                     and (row.get("metadata") or {}).get("interaction_response_id") == record["response_id"]), None)
    if position is None or any(row.get("action") != "change_issues_added" or
            not is_reviewed_prototype_intake_replay(state, row.get("metadata") or {}) for row in history[position + 1:]):
        return attempt, None
    replan = {"attempt_id": attempt_id, "change_id": change_id, "iteration_id": iteration["iteration_id"],
              "application_id": app.application_id, "review_digest": record["review_digest"],
              "generation": state["generation"], "count": len(record["items"]), "project_ref": project_ref,
              "failure_detail": attempt.get("detail", "")}
    return attempt, replan


def offered(record, frame_generation, locale, *, workflow_generation=None):
    result = {"command": REPLAN, "label": ("Перенести согласованный план в реализацию" if locale == "ru"
                                             else "Move the approved plan to implementation"),
              "target_ref": "change:" + record["change_id"], "risk": "isolated_write",
              "expected_generation": frame_generation, "workflow_command": COMMAND}
    if workflow_generation is not None:
        result["workflow_generation"] = workflow_generation
    return result


def execute(choice):
    from adaos.sdk.core.authoring import development_context

    # Only the admitted authoring operation uses the publisher's authority.
    # The enclosing Builder Trial, its model connections and package remain
    # isolated. Reading the publisher's Change through that Trial's runtime
    # selector would incorrectly require a Trial of the target Application.
    with development_context("builder.discussion.replan"):
        return _execute_authoring(choice)


def _execute_authoring(choice):
    from adaos.sdk import development_tickets
    from adaos.sdk.builder import workflow
    from .work_plans import PlanRevisionConflict

    plans = development_tickets._publisher_plans("applications.develop")
    signed = choice["replan"]
    app = plans.publisher_application(signed["application_id"])
    _, current = observe(plans, app, choice["project_ref"], choice["change_ref"])
    if current != signed:
        return {"status": "rejected", "reason_code": "prototype_recovery_changed"}
    try:
        # Persist the recovery plan first. If the canonical transition fails,
        # the old iteration still owns the line and its requirements survive.
        plans.restore_discussion_for_implementation(app.application_id,
            **{k: signed[k] for k in ("iteration_id", "change_id", "attempt_id", "review_digest")})
    except PlanRevisionConflict as exc:
        return {"status": "input_required", "reason_code": "review_current_discussion", "message": str(exc)}
    kind, _, identity = choice["project_ref"].partition(":")
    result = workflow.transition(kind, identity, "supersede_change", actor=choice["user_ref"],
        expected_generation=signed["generation"], reason="reviewed_prototype_recovery",
        metadata={"confirmed": True, "change_set_id": signed["change_id"],
                  "idempotency_key": "replan:" + choice["response_id"],
                  "interaction_response_id": choice["response_id"],
                  "evidence_refs": ["prototype_attempt:" + signed["attempt_id"]]})
    after = result.get("workflow") or {}
    if (after.get("change") or {}).get("status") != "superseded":
        return {"status": "outcome_unknown", "reason_code": "inspect_replan_receipt"}
    return {"status": "succeeded", "receipt_ref": "change:" + signed["change_id"]}
