"""Close a Finalize fence only from exact recovery or preflight evidence."""
from datetime import datetime
import hashlib

from adaos.domain.application import RuntimeSelection
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.candidates import CandidateStore
from adaos.services.artifact_pipeline.publication import PublicationError, promotion_is_only_preparation, read_candidate_promotion
from adaos.services.artifact_pipeline.storage import mutation_lock
from adaos.services.artifact_pipeline.trial_activation import load_workspace_lock
from .publication_readiness import STABLE_DATA_PREFLIGHT_FAILURES
from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict, RuntimeChannelSnapshot, decode_runtime_target
from .runtime_transition import ApplicationRuntimeTransition, reviewed_source_channel


def _reviewed_trial_source(application_id, candidate_id, release_digest, source):
    edition = source.selected_edition
    return bool(edition and (edition.application_id, edition.source, edition.runtime_root_ref, edition.release_digest)
                == (application_id, "local_trial", f"trial:{candidate_id}", release_digest))


def reviewed_finalization_transition(operations, operation):
    candidate_id = operation.plan.get("candidate_id")
    base = f"application-stable:{operation.application_id}:{candidate_id}"
    runner = ApplicationRuntimeTransition(ApplicationRuntimeChannel(operations.state, operation.application_id))
    return _reviewed_transition(runner, base, operation.operation_id)


def _reviewed_transition(runner, base, review_id):
    attempt = base + ":attempt:" + hashlib.sha256(review_id.encode()).hexdigest()
    record = runner.get(attempt) or runner.get(base)
    if record and (record["intent"].get("publication_review") or {}).get("review_id") in {None, review_id}:
        return record
    return None


def _belongs_to_review(record, operation):
    plan = operation.plan
    intent = record.get("intent") or {}
    target = intent.get("target") or {}
    try:
        source = reviewed_source_channel(operation.application_id, intent)
    except (KeyError, ValueError, RuntimeChannelConflict):
        return False
    return (_reviewed_trial_source(operation.application_id, plan["candidate_id"], plan["release_digest"], source)
            and record.get("fingerprint") == canonical_payload_digest(intent).removeprefix("sha256:")
            and (target.get("application_id"), target.get("source"), target.get("runtime_root_ref"), target.get("release_digest"))
                == (operation.application_id, "stable_installation", "workspace", plan["release_digest"])
            and intent.get("expected") == sorted(plan.get("expected_selections") or [], key=lambda row: row["webspace_id"])
            and (plan.get("expected_channel") is None or intent.get("expected_channel") == plan["expected_channel"]))


def committed_finalization_publication(operations, operation, candidate, record):
    """Qualify a committed cutover before completing its Application projection."""
    from .promotion_reconciliation import completed_promotion

    if not record or not record.get("completed") or record.get("aborted") or not _belongs_to_review(record, operation):
        return None
    intent = record["intent"]
    if (intent.get("publication_review") or {}).get("review_id") != operation.operation_id:
        return None
    steps = intent.get("steps") or []
    receipts = record.get("receipts") or {}
    if (record.get("running_step") or "publish_verify" not in steps
            or any((receipts.get(step) or {}).get("ok") is not True for step in steps)):
        return None
    cut = operations.store.read_application_runtime_channel(operation.application_id)
    if (cut.selected_edition is None
            or cut.selected_edition.to_dict() != (record.get("completed_channel") or {}).get("selected_edition")
            or not cut.selected_edition.matches(decode_runtime_target(intent["target"]))):
        return None
    return completed_promotion(operations.state, candidate)


def _settle_publication_preflight(operations, operation, runner, base):
    """Close verified preflight failures before publication or data adoption."""
    execution = operation.result.get("execution") or {}
    failure = execution.get("failure") or {}
    legacy_failure = (failure.get("code") == "FinalizationBlocked"
                      and "effects_started" not in execution
                      and operation.recovery_reason in {"ValueError", "PublicationError"})
    test_rejection = failure.get("code") == "CandidateTestsUnverified"
    data_rejection = failure.get("code") in STABLE_DATA_PREFLIGHT_FAILURES
    plan = operation.plan
    stale_placement_review = (operation.recovery_reason == "RuntimeChannelConflict"
                              and failure.get("code") == "FinalizationBlocked"
                              and execution.get("effects_started") is True
                              and plan.get("expected_channel") is not None)
    already_settled = (operation.status == "failed" and operation.recovery_reason == "PublicationPreflightRejected"
                       and failure.get("stage") == "preflight" and execution.get("effects_started") is not False)
    if (not (operation.status == "unknown" or already_settled) or execution.get("status") != "blocked"
            or "stable_release_digest" not in plan):
        return None

    application_id, candidate_id = operation.application_id, plan["candidate_id"]
    release_digest, baseline = plan["release_digest"], plan["stable_release_digest"]
    expected = tuple(RuntimeSelection.from_mapping(item) for item in plan.get("expected_selections") or ())
    review = plan.get("expected_channel")
    try:
        source = (RuntimeChannelSnapshot.from_review(application_id, expected, review)
                  if review is not None else RuntimeChannelSnapshot.from_legacy(application_id, expected))
    except (ValueError, RuntimeChannelConflict):
        return None
    if not _reviewed_trial_source(application_id, candidate_id, release_digest, source):
        return None

    pipeline = operations.state / "artifact_pipeline"
    candidate_path = CandidateStore(pipeline / "candidates").path(candidate_id)
    promotion = pipeline / "promotions" / candidate_path.name
    workspace = operations.workspace / ".adaos"
    # The transition and publication writers take these leases in the same order.
    with (mutation_lock(runner.channel.path.with_suffix(".transition.lock"), timeout_s=.25),
          mutation_lock(promotion.with_suffix(".lock"), timeout_s=.25),
          mutation_lock(workspace / ".workspace-writer.lock", timeout_s=.25)):
        attempt = base + ":attempt:" + hashlib.sha256(operation.operation_id.encode()).hexdigest()
        historical = runner.current(base)
        if (runner.get(attempt) or runner.channel.pending_transitions() or historical
                and (not historical.get("aborted") or canonical_payload_digest(historical) != plan.get("recovered_adoption_digest"))):
            return None
        try:
            prepared = read_candidate_promotion(promotion, candidate_id)
        except PublicationError:
            return None
        if prepared is not None and not promotion_is_only_preparation(prepared, release_digest):
            return None
        if not (prepared is not None or stale_placement_review or data_rejection
                or execution.get("attempts") == 1 and (legacy_failure or test_rejection)):
            return None
        store = operations.store
        actual = store.read_application_runtime_channel(application_id)
        if stale_placement_review:
            # The effect boundary can be recorded before the cutover owns a
            # journal. Placement churn alone cannot authorize an old review.
            if actual.selected_edition != source.selected_edition or actual.matches_review(expected, review):
                return None
            failure = {"code": "SelectedTrialChanged"}
        elif not actual.matches_review(expected, review):
            # A legacy preflight rejection may outlive attachment of the same
            # Trial to new Webspaces. This only releases the rejected review;
            # it never authorizes publication under an expanded review scope.
            by_webspace = {item.webspace_id: item for item in actual.placements}
            if (not legacy_failure or not _reviewed_trial_source(application_id, candidate_id, release_digest, actual)
                    or (review is not None and actual.selected_edition != source.selected_edition)
                    or len(by_webspace) != len(actual.placements)
                    or len({item.webspace_id for item in expected}) != len(expected)
                    or any(by_webspace.get(item.webspace_id) != item for item in expected)
                    or any((item.application_id, item.source, item.runtime_root_ref, item.release_digest)
                           != (application_id, "local_trial", f"trial:{candidate_id}", release_digest)
                           for item in actual.placements)):
                return None
        if (store.get_channels(application_id).get("channels") or {}).get("stable") != baseline or baseline == release_digest:
            return None
        try:
            candidate, activation = operations._trial(application_id, candidate_id)
        except (FileNotFoundError, ValueError):
            return None
        app = store.get_application(application_id)
        if (app.publisher_ref != operation.subnet_ref or candidate.digest != plan.get("candidate_digest")
                or candidate.release_digest != release_digest or candidate.package_digest != plan.get("package_digest")
                or canonical_payload_digest(activation.get("runtime_binding") or {}) != plan.get("trial_binding_digest")):
            return None
        try:
            installation = store.get_installation(application_id)
        except FileNotFoundError:
            installation = None
        installed = installation.installed_release_digest if installation and installation.status == "active" else None
        lock = load_workspace_lock(workspace / "workspace.lock.json")
        slots = [slot.release_digest for slot in lock.slots if slot.project_id == app.legacy_project_id] if lock else []
        if installed != baseline or slots != ([baseline] if baseline else []):
            return None

        return operations.service._transition_operation(operation, "failed", recovery_reason="PublicationPreflightRejected",
            result={**operation.result, "execution": {**execution, "effects_started": False,
                "failure": {**failure, "stage": "preflight"},
                **({"observed_no_cutover": True} if prepared is not None else {})}})


def settle_recovered_finalization(operations, operation):
    """Caller owns the Application operation lease; never infer success or replay."""
    plan = operation.plan
    if (operation.status not in {"unknown", "applying", "reconciling", "failed"}
            or plan.get("schema") != "adaos.application.lifecycle_plan.v1"
            or plan.get("action") != "promote_stable"
            or canonical_payload_digest(plan) != operation.plan_digest
            or operation.result.get("confirmation") != {"confirmed": True,
                "plan_digest": operation.plan_digest, "actor_ref": operation.actor_ref,
                "subnet_ref": operation.subnet_ref}):
        return None
    candidate_id = plan.get("candidate_id")
    base = f"application-stable:{operation.application_id}:{candidate_id}"
    channel = ApplicationRuntimeChannel(operations.state, operation.application_id)
    runner = ApplicationRuntimeTransition(channel)
    record = _reviewed_transition(runner, base, operation.operation_id)
    if not record:
        return _settle_publication_preflight(operations, operation, runner, base)
    if operation.status == "failed" or record.get("completed"):
        return None
    intent = record.get("intent") or {}
    review_id = (intent.get("publication_review") or {}).get("review_id")
    execution = operation.result.get("execution") or {}
    if not record.get("aborted"):
        from .data_lifecycle import stable_preparation_only
        if (operation.status != "unknown" or execution.get("status") != "blocked"
                or review_id != operation.operation_id or not stable_preparation_only(record)
                or not _belongs_to_review(record, operation)):
            return None
        from .lifecycle_recovery import cancel_prepared_finalization
        try:
            record = cancel_prepared_finalization(operations, operation, record)
        except (ValueError, RuntimeChannelConflict, PermissionError, PublicationError):
            return None  # The retained fence needs an exact recovery decision.
    recovery = record.get("recovery") or {}
    steps = (recovery.get("intent") or {}).get("steps") or []
    receipts = recovery.get("receipts") or {}
    expected = intent.get("expected") or []
    digest = canonical_payload_digest(record)
    if (review_id not in {None, operation.operation_id}
            or plan.get("recovered_adoption_digest") == digest
            or not recovery.get("completed_at") or recovery.get("running_step")
            or not steps or len(set(steps)) != len(steps)
            or any((receipts.get(step) or {}).get("ok") is not True for step in steps)
            or not intent.get("contract_digest") or not _belongs_to_review(record, operation)
            or steps != ["prove_no_stable_effects", "verify_source"]
            or (recovery.get("intent") or {}).get("source") != expected
            or (recovery.get("intent") or {}).get("source_channel") != intent.get("expected_channel")):
        return None
    # Historical journals predate review_id. Their exact original selections
    # and ordering in time are required; a fresh review cannot inherit them.
    try:
        if not review_id and datetime.fromisoformat(operation.created_at).replace(microsecond=0) > datetime.fromisoformat(recovery["completed_at"]):
            return None
    except (ValueError, TypeError):
        return None
    return operations.service._transition_operation(operation, "cancelled", result={
        **operation.result, "ok": False, "status": "finalize_cancelled",
        "selected_beta_retained": True,
        "recovery": {"operation_id": record["operation_id"], "receipt_digest": digest,
                     "completed_at": recovery["completed_at"]},
        "execution": {"attempts": execution.get("attempts", 0), "status": "cancelled", "effects_started": False,
                      **({"failure": execution["failure"]} if execution.get("failure") else {})},
    })
