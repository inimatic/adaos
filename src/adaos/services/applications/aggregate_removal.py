"""Fail-closed retirement of a Stable aggregate, independent of consumer UIs."""
from dataclasses import replace
from pathlib import Path

from adaos.domain.application import RuntimeSelection, utc_now
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.trial_activation import trial_workspace_root
from .lifecycle_operations import assert_idle_jobs
from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict, RuntimeChannelSnapshot
from .runtime_transition import ApplicationRuntimeTransition, TransitionStep


def apply_reviewed_removal(service, operation, *, recover=False):
    state = service.store.state_dir
    channel = ApplicationRuntimeChannel(state, operation.application_id)
    runner = ApplicationRuntimeTransition(channel)
    transition_id = "application-remove:" + operation.operation_id
    retained = runner.get(transition_id) or {}
    external_may_have_run = _removal_may_have_run(retained, operation)
    if recover and not external_may_have_run:
        if retained.get("aborted"):
            proof = (retained.get("recovery") or {}).get("receipts", {}).get("verify_removal_preflight") or {}
            if not proof.get("component_ref") or not proof.get("blocker_digest"):
                raise RuntimeChannelConflict("Aborted removal has no verified preflight receipt")
            return service._reject_review_change(operation, "component_removal_review_changed",
                component_ref=proof["component_ref"], component_count=proof["component_count"],
                blocker_digest=proof["blocker_digest"])
        blockers = service._removal_review_blockers(operation)
        if blockers:
            if retained:
                def verify_preflight(_key):
                    latest = runner.get(transition_id) or {}
                    if _removal_may_have_run(latest, service.store.get_operation(operation.operation_id)):
                        raise RuntimeChannelConflict("Removal effects started before recovery")
                    return {"ok": True, "component_ref": blockers[0]["component_ref"],
                            "component_count": len(blockers), "blocker_digest": canonical_payload_digest(blockers)}

                runner.abort(transition_id, contract_digest=operation.plan_digest,
                    steps=[TransitionStep("verify_removal_preflight", verify_preflight)])
            return service._reject_review_change(operation, "component_removal_review_changed", components=blockers)
    expected = tuple(RuntimeSelection.from_mapping(s) for s in operation.plan.get("expected_runtime_selections", []))
    review = operation.plan.get("expected_channel")
    source = (RuntimeChannelSnapshot.from_review(operation.application_id, expected, review)
              if review is not None else RuntimeChannelSnapshot.from_legacy(operation.application_id, expected))
    applying = service._transition_operation(operation, "reconciling" if recover else "applying")
    owner = None
    try:
        from adaos.services.agent_context import get_ctx
        context = get_ctx()
        context = getattr(context, "authority_context", None) or context
        if Path(context.paths.state_dir()).resolve() == Path(state).resolve():
            owner = context
    except RuntimeError:
        pass
    workspace = Path(owner.paths.workspace_dir()) if owner else Path(state).parent / "workspace"

    def idle(_key):
        assert_idle_jobs(state, operation.application_id, workspace)
        selected = source.selected_edition
        if selected is not None and selected.runtime_root_ref.startswith("trial:"):
            assert_idle_jobs(state, operation.application_id,
                trial_workspace_root(workspace, selected.runtime_root_ref.removeprefix("trial:")))
        return {"ok": True}

    def remove(_key):
        current = service.store.get_operation(operation.operation_id)
        receipt = current.result.get("removal_executor_receipt")
        if receipt is None:
            if recover and external_may_have_run:
                # No proof that an external executor didn't already act. A
                # new apply would be a blind replay, even with the same key.
                raise RuntimeChannelConflict("RemovalExecutorOutcomeUnknown:inspect retained deployment journal")
            receipt = dict(service.executor(operation.plan))
            if not receipt.get("ok") or receipt.get("status") not in {"removed", "succeeded"}:
                raise RuntimeChannelConflict("RemovalExecutorNotVerified")
            service._transition_operation(current, current.status,
                result={"removal_executor_receipt": receipt})
        return {"ok": True, "status": "removed", "plan_digest": operation.plan_digest}

    def metadata(_key):
        current = service.store.get_installation(operation.application_id)
        already_removed = current.status == "removed" and current.revision == operation.expected_revision + 1
        if current.revision != operation.expected_revision and not already_removed:
            raise RuntimeChannelConflict("InstallationChangedDuringRemoval")
        retire_workspace = getattr(service.executor, "retire_workspace_release", None)
        workspace_receipt = retire_workspace(operation.plan, current) if callable(retire_workspace) else None
        if current.revision == operation.expected_revision:
            service.store.save_installation(replace(current, status="removed",
                data_policy=str(operation.plan.get("data_policy") or "retain"),
                revision=current.revision + 1, updated_at=utc_now()), expected_revision=current.revision)
        receipt = {"ok": True, "status": "removed"}
        if workspace_receipt is not None:
            receipt["workspace_retirement"] = workspace_receipt
        return receipt

    try:
        journal = runner.retire_reviewed(transition_id,
            contract_digest=operation.plan_digest, expected=expected, expected_channel=review,
            steps=[TransitionStep("verify_idle_jobs", idle), TransitionStep("remove_packages", remove),
                   TransitionStep("retire_installation", metadata)])
        result = dict(service.store.get_operation(operation.operation_id).result.get("removal_executor_receipt") or {})
        result.update(installation=service.store.get_installation(operation.application_id).to_dict(),
                      runtime_transition_operation_id=journal["operation_id"])
        workspace_receipt = journal["receipts"]["retire_installation"].get("workspace_retirement")
        if workspace_receipt is not None:
            result["workspace_retirement"] = workspace_receipt
        if owner:
            from .materialization import request_materialization
            result["runtime_refresh"] = request_materialization(owner, operation.application_id,
                webspace_ids=[s.webspace_id for s in expected])
        return service._transition_operation(service.store.get_operation(operation.operation_id), "succeeded", result=result)
    except Exception as exc:
        service._transition_operation(service.store.get_operation(operation.operation_id), "unknown",
            recovery_reason="RemovalRecoveryRequired:" + type(exc).__name__)
        raise


def _removal_may_have_run(transition, operation):
    return (transition.get("running_step") == "remove_packages"
            or "remove_packages" in transition.get("receipts", {})
            or "removal_executor_receipt" in operation.result)
