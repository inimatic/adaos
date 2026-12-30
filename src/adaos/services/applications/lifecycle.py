"""Core-owned, read-only operational facts; authoring workflow is not authority.

This projection joins existing records. It never repairs, selects, publishes,
renews a lease, hashes entire package trees, or executes application code.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.candidates import CandidateStore
from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

from .runtime_channel import ApplicationRuntimeChannel
from .store import ApplicationStore
from .transition_observation import (
    install_access_review_reason, observe_transition, observed_finalization_task, operation_task_action_fields,
)
from .publication_readiness import candidate_publication_blocker, missing_trial_package


LIFECYCLE_SCHEMA = "adaos.application.lifecycle.v1"
EXPIRING_SECONDS = 48 * 60 * 60


def timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Lifecycle timestamps must include a timezone")
    return parsed.astimezone(timezone.utc)


def _action(eligible: bool, reason: str, capability: str = "applications.apply") -> dict[str, Any]:
    return {"eligible": bool(eligible), "reason": reason,
            "required_capability": capability, "requires_authorization": True}


def _recovery_candidate_id(*, operation: Any, transition: Mapping[str, Any] | None,
                           selected_candidate_id: str | None) -> str:
    """Project the exact Trial identity required by runtime recovery.

    A Stable transition targets ``workspace``.  That target is a runtime
    position, not an artifact Candidate, so exposing it as a Candidate id makes
    the reviewed recovery path look for ``candidates/workspace.json``.  Prefer
    the durable lifecycle operation identity, then either side of the retained
    transition when it names a Trial.
    """
    operation_candidate = (operation.plan.get("candidate_id") if operation else None)
    if operation_candidate:
        return str(operation_candidate)
    intent = (transition or {}).get("intent") or {}
    source = (intent.get("expected_channel") or {}).get("selected_edition") or {}
    runtime_refs = [(intent.get("target") or {}).get("runtime_root_ref"),
                    (intent.get("restored_edition") or {}).get("runtime_root_ref"),
                    source.get("runtime_root_ref")]
    runtime_refs.extend(item.get("runtime_root_ref") for item in intent.get("expected") or []
                        if isinstance(item, Mapping))
    trial_ids = {str(ref).removeprefix("trial:") for ref in runtime_refs
                 if isinstance(ref, str) and ref.startswith("trial:")}
    if len(trial_ids) == 1:
        return trial_ids.pop()
    return str(selected_candidate_id or "")


def workspace_release_kind(store, application_id: str, digest: str, *, verified_lifecycle: str | None = None,
                           channels: Mapping[str, str] | None = None) -> str:
    """The legacy stable_installation source means Workspace, not stability."""
    if channels is None:
        channels = store.get_channels(application_id).get("channels", {}) if hasattr(store, "get_channels") else {}
    if channels.get("stable") == digest:
        return "stable"
    if channels.get("prerelease") == digest:
        return "prerelease"
    if hasattr(store, "get_release_link_stage"):
        stage = store.get_release_link_stage(application_id, digest)
        if stage is not None:
            return "stable" if stage == "stable" else "prerelease"
    lifecycle = verified_lifecycle if verified_lifecycle is not None else getattr(
        store.get_release(application_id, digest), "lifecycle", "stable")
    return "stable" if lifecycle == "stable" else "prerelease"


_INSTALLATION_UNOBSERVED = object()


def matches_active_installation(installation: Any, release_digest: str) -> bool:
    return bool(installation is not None and installation.status == "active"
                and installation.installed_release_digest == release_digest)


def observe_runtime_admission(state: Path, selected: Any, *, now: datetime | None = None,
                              store=None, transition_pending: bool | None = None,
                              installation: Any = _INSTALLATION_UNOBSERVED,
                              workspace_kind: str | None = None,
                              workspace_channels: Mapping[str, str] | None = None) -> dict[str, Any]:
    """One cheap admission projection shared by inventory, detail and clock observer."""
    fact = _observe_selected_runtime_admission(state, selected, now=now, store=store,
                                               installation=installation, workspace_kind=workspace_kind,
                                               workspace_channels=workspace_channels)
    if selected is not None and (transition_pending if transition_pending is not None
                                 else bool(ApplicationRuntimeChannel(state, selected.application_id).pending_transitions())):
        fact.update(admission="recovery_required", reason="RuntimeTransitionPending")
    return fact


def _workspace_admission(kind: str) -> dict[str, Any]:
    return {"admission": "admitted", "reason": "StableInstallation" if kind == "stable" else "InstalledPrerelease",
            "expires_at": None, "remaining_seconds": None,
            "admission_kind": "stable" if kind == "stable" else "installed_prerelease", "trial_expires_at": None}


def observe_effective_runtime_admission(state: Path, application_id: str, edition: Any, installation: Any = None,
                                        *, now: datetime | None = None, store=None, baseline_kind: str | None = None,
                                        transition_pending: bool | None = None,
                                        workspace_channels: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Observe selection or the installed baseline without fabricating a placement."""
    if edition is not None:
        return observe_runtime_admission(state, edition, now=now, store=store,
                                         transition_pending=transition_pending, installation=installation,
                                         workspace_kind=baseline_kind, workspace_channels=workspace_channels)
    baseline_active = installation is not None and installation.status == "active"
    if baseline_active:
        kind = baseline_kind or workspace_release_kind(store or ApplicationStore(state), application_id,
                                                       installation.installed_release_digest, channels=workspace_channels)
        fact = _workspace_admission(kind)
    else:
        fact = _observe_selected_runtime_admission(state, None, now=now, store=store)
    pending = (transition_pending if transition_pending is not None
               else bool(baseline_active and ApplicationRuntimeChannel(state, application_id).pending_transitions()))
    if pending:
        fact.update(admission="recovery_required", reason="RuntimeTransitionPending")
    return fact


def trial_launcher_blocker(admission: dict[str, Any]) -> str | None:
    """Admission belongs to the selected edition, not to desktop placement.

    The existing Application channel, expiry, binding and transition fences
    still apply. Desktop placements are materialized on open; pins alone do
    not create runtime state.
    """
    if admission.get("admission") not in {"admitted", "expiring"}:
        return str(admission.get("reason") or "TrialAdmissionUnavailable")
    return None


def _observe_selected_runtime_admission(state: Path, selected: Any, *, now: datetime | None = None,
                                        store=None, installation: Any = _INSTALLATION_UNOBSERVED,
                                        workspace_kind: str | None = None,
                                        workspace_channels: Mapping[str, str] | None = None) -> dict[str, Any]:
    observed = now or datetime.now(timezone.utc)
    if selected is None:
        return {"admission": "not_selected", "reason": "NoSelectedRuntime", "expires_at": None,
                "remaining_seconds": None, "admission_kind": None, "trial_expires_at": None}
    if selected.runtime_root_ref == "workspace":
        actual_store = store or ApplicationStore(state)
        if installation is _INSTALLATION_UNOBSERVED:
            try:
                installation = actual_store.get_installation(selected.application_id)
            except FileNotFoundError:
                installation = None
        if not matches_active_installation(installation, selected.release_digest):
            return {"admission": "unavailable", "reason": "SelectedInstallationChanged",
                    "expires_at": None, "remaining_seconds": None, "admission_kind": None,
                    "trial_expires_at": None}
        kind = workspace_kind or workspace_release_kind(actual_store, selected.application_id, selected.release_digest,
                                                        channels=workspace_channels)
        return _workspace_admission(kind)
    from .local_beta_admission import read_local_beta_admission
    candidate_id = selected.runtime_root_ref.removeprefix("trial:")
    activation = TrialActivationStore(Path(state) / "artifact_pipeline/trial-activations").load(candidate_id) or {}
    identity = activation.get("candidate_ref") or {}
    expiry = timestamp(activation.get("expires_at"))
    seconds_until_expiry = (expiry - observed).total_seconds() if expiry else None
    try:
        installed = (read_local_beta_admission(state, candidate_id, selected.release_digest, activation)
                     if selected.source == "local_trial" else None)
    except (OSError, ValueError, KeyError):
        return {"admission": "unavailable", "reason": "InstalledLocalBetaAdmissionInvalid",
                "expires_at": None, "remaining_seconds": None, "admission_kind": "invalid_local_beta",
                "trial_expires_at": activation.get("expires_at")}
    admission, reason = "admitted", "TrialActive"
    if (activation.get("status") not in {"active", "completed"}
            or identity.get("candidate_id") != candidate_id
            or identity.get("release_digest") != selected.release_digest):
        admission, reason = "unavailable", "TrialAdmissionUnavailable"
    elif installed:
        reason = "InstalledLocalBeta"
    elif seconds_until_expiry is not None and seconds_until_expiry <= 0:
        admission, reason = "expired", "TrialExpired"
    elif seconds_until_expiry is not None and seconds_until_expiry <= EXPIRING_SECONDS:
        admission, reason = "expiring", "TrialExpiring"
    return {"admission": admission, "reason": reason,
            "expires_at": activation.get("expires_at") if not installed else None,
            "trial_expires_at": activation.get("expires_at"),
            "remaining_seconds": max(0, int(seconds_until_expiry)) if seconds_until_expiry is not None and not installed else None,
            "admission_kind": "installed_local_beta" if installed else "temporary_trial"}


def _operation_review(operation, baseline):
    plan = operation.plan
    # The captured installation revision proves the original source. Matching
    # version labels alone cannot distinguish restoration from another build.
    restored = bool(baseline and operation.kind == "update"
        and plan.get("release_digest") == baseline.installed_release_digest
        and getattr(operation, "expected_revision", None) == getattr(baseline, "revision", None)
        and getattr(baseline, "revision", None) is not None)
    return {"purpose": plan.get("purpose") or ("restore_runtime" if restored else operation.kind),
            "can_apply": plan.get("can_apply") is not False and not bool(plan.get("conflicts")),
            "conflicts": list(plan.get("conflicts") or [])}


def _operation_superseded_by_selection(operation, selected) -> bool:
    """A later committed edition may supersede a failed attempt for older bytes."""
    field = lambda value, key: value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)
    digest = field(operation, "release_digest") or (field(operation, "plan") or {}).get("release_digest")
    if (not selected or field(operation, "status") != "failed" or not digest
            or digest == field(selected, "release_digest")):
        return False
    try:
        selected_at = timestamp(field(selected, "updated_at"))
        failed_at = timestamp(field(operation, "updated_at"))
    except (TypeError, ValueError):
        return False
    return bool(selected_at and failed_at and selected_at > failed_at)


class ApplicationLifecycleService:
    """Node authority shared by SDK/MCP, Builder, Applications and Management."""

    def __init__(self, owner: Any, *, store: ApplicationStore | None = None):
        self.owner = getattr(owner, "authority_context", None) or owner
        self.state = Path(self.owner.paths.state_dir())
        self.store = store or ApplicationStore(self.state)

    def for_source(self, source_kind: str, source_id: str, *, webspace_id: str = "desktop") -> dict:
        """Resolve declared Application ownership; never guess from display names."""
        if source_kind not in {"project", "skill", "scenario"} or not source_id:
            raise ValueError("An explicit authoring source kind/id is required")
        from .registry_navigation import NavigationProjectionUnavailable

        def unavailable(exc: NavigationProjectionUnavailable) -> dict:
            reason = ("ApplicationRegistryPreparing" if exc.reason_code in {
                "source_profile_unprepared", "operation_profile_unprepared", "registry_rebuilding",
            } else "ApplicationRegistryUnavailable")
            return {"schema": "adaos.application.lifecycle_source.v1", "available": False,
                    "reason": reason, "registry_reason": exc.reason_code,
                    "summary": "Current Application owner observation is not available; retry the observation.",
                    "source_ref": f"{source_kind}:{source_id}"}

        try:
            matches = self.store.list_source_applications(
                source_kind, source_id,
                require_addressed=bool(getattr(self.owner, "application_registry_profile_required", False)),
            )
        except NavigationProjectionUnavailable as exc:
            return unavailable(exc)
        if len(matches) != 1:
            return {"schema": "adaos.application.lifecycle_source.v1", "available": False,
                    "reason": "ApplicationNotRegistered" if not matches else "ApplicationOwnershipAmbiguous",
                    "summary": "No unique Core Application owner is registered for this source.",
                    "source_ref": f"{source_kind}:{source_id}"}
        try:
            return self.snapshot(matches[0].application_id, webspace_id=webspace_id)
        except NavigationProjectionUnavailable as exc:
            return unavailable(exc)

    def operations(self, application_id: str, *, limit: int = 50) -> dict:
        """Correlated, bounded, redacted history over existing journals."""
        self.store.get_application(application_id)
        limit = max(1, min(int(limit), 200))
        records = []
        require_addressed = bool(getattr(self.owner, "application_registry_profile_required", False))
        operations, operation_total = self.store.recent_operations(
            application_id, limit=limit, require_addressed=require_addressed,
        )
        for op in operations:
            records.append({"operation_id": op.operation_id, "source": "application", "action": op.plan.get("action", op.kind),
                "status": op.status, "summary": op.plan.get("summary") or op.plan.get("review_summary") or op.kind,
                "updated_at": op.updated_at, "recovery_reason": "ExactCoreRecoveryRequired" if op.recovery_reason else None,
                "plan_digest": op.plan_digest,
                "recoverable": op.status in {"applying", "unknown", "reconciling"} and (
                    op.plan.get("schema") == "adaos.application.lifecycle_plan.v1" or op.kind == "remove"),
                "correlated_operation_id": op.result.get("runtime_transition_operation_id")})
        from .development import ApplicationDevelopmentCoordinator, RECOVERABLE_PUBLICATION_ACTIONS
        authoring, authoring_total = ApplicationDevelopmentCoordinator(
            self.state, require_addressed=require_addressed,
        ).recent_history(application_id, limit=limit)
        for op in authoring:
            records.append({"operation_id": op["operation_id"], "source": "authoring", "action": op["action"],
                "status": op["status"], "summary": "Authoring operation: " + op["action"], "updated_at": op["updated_at"],
                "plan_digest": op["intent_digest"],
                "recoverable": op["status"] in {"applying", "unknown"} and (
                    op["action"] in RECOVERABLE_PUBLICATION_ACTIONS or
                    op["action"] == "decide_trial" and "expected_selections" in op["intent"]),
                "recovery_reason": "ExactCoreRecoveryRequired" if op.get("recovery_reason") else None})
        channel = ApplicationRuntimeChannel(self.state, application_id)
        transitions, transition_total = channel.recent_transitions(limit=limit)
        for op_id, op in transitions:
            progress = observe_transition(op)
            intent = op.get("intent") or {}
            review = intent.get("publication_review") or {}
            records.append({"operation_id": op_id, "source": "runtime", "action": "runtime_transition",
                "status": progress["status"], "progress": progress,
                "summary": "Runtime journal: " + str(op.get("running_step") or "checkpoint"),
                "updated_at": progress["updated_at"] or str((intent.get("target") or {}).get("updated_at") or ""),
                "recovery_reason": None if op.get("completed") or op.get("aborted") else "RuntimeFenced",
                "correlated_operation_id": review.get("review_id"),
                "recovered_from_operation_id": review.get("previous_operation_id")})
        from .distribution_journal import DistributionOperationJournal
        publication, publication_total = DistributionOperationJournal(self.state).recent_history(
            application_id, limit=limit, require_addressed=require_addressed,
        )
        for op in publication:
            records.append({"operation_id": op["display_operation_id"],
                "source": "publication", "action": "publication", "status": op["status"],
                "summary": "Immutable distribution journal", "updated_at": op["updated_at"],
                "recovery_reason": None if op["status"] == "completed" else "ReviewDistributionJournal"})
        records.sort(key=lambda r: (r.get("updated_at") or "", r["operation_id"]), reverse=True)
        total = operation_total + authoring_total + transition_total + publication_total
        return {"schema": "adaos.application.lifecycle_operation_page.v1", "application_id": application_id,
                "operations": records[:limit], "total": total, "private_content_included": False}

    def snapshot(self, application_id: str, *, webspace_id: str = "desktop",
                 runtime_revisions: Mapping[str, Any] | None = None,
                 now: datetime | None = None) -> dict[str, Any]:
        observed = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        application = self.store.get_application(application_id)
        observation = self.store.observe_application_runtime_channel(application_id)
        runtime_channel = observation.snapshot
        selections = tuple(sorted(runtime_channel.placements, key=lambda item: item.webspace_id))
        selected = runtime_channel.selected_edition
        try:
            baseline = self.store.get_installation(application_id)
        except FileNotFoundError:
            baseline = None
        baseline_active = baseline is not None and baseline.status == "active"
        baseline_kind = workspace_release_kind(self.store, application_id, baseline.installed_release_digest) if baseline_active else None
        stable_baseline = baseline_active and baseline_kind == "stable"
        is_beta = bool(selected and selected.source == "local_trial")
        digest = selected.release_digest if selected else (
            baseline.installed_release_digest if baseline_active else None)
        release = self.store.get_release(application_id, digest) if digest else None
        candidate_id = (selected.runtime_root_ref.removeprefix("trial:") if is_beta
                        else getattr(release, "accepted_candidate_id", None))
        candidate = None
        candidate_reason = "NoCandidate"
        if candidate_id:
            try:
                candidate = CandidateStore(self.state / "artifact_pipeline/candidates").load(candidate_id)
                if (candidate.project_id != application.legacy_project_id
                        or candidate.release_digest != digest):
                    raise ValueError("Candidate identity differs from selected Application")
                candidate_reason = "ExactCandidate"
            except (OSError, ValueError, KeyError):
                candidate = None
                candidate_reason = "CandidateUnavailable"
        activation = (TrialActivationStore(self.state / "artifact_pipeline/trial-activations").load(candidate_id)
                      if is_beta and candidate_id else None) or {}
        from .local_beta_admission import read_local_beta_admission

        try:
            installed_beta = (read_local_beta_admission(self.state, candidate_id, digest, activation)
                              if is_beta and candidate_id else None)
        except (OSError, ValueError, KeyError):
            installed_beta = None  # Observation stays available for data-only recovery.
        pending = observation.pending_transitions
        transition = next(iter(pending), None)
        admission_fact = observe_effective_runtime_admission(
            self.state, application_id, selected, baseline, now=observed, store=self.store,
            baseline_kind=baseline_kind, transition_pending=transition is not None,
        )
        admission, reason = admission_fact["admission"], admission_fact["reason"]
        if transition:
            admission, reason = "recovery_required", "RuntimeTransitionPending"
        if candidate_id:
            # These exact operation records are already included in the same
            # native read cut. Preserve the preference for the active
            # Candidate's publication journal without reopening SQLite.
            by_id = {record.get("operation_id"): record for record in pending}
            for prefix in ("application-stable", "application-beta"):
                record = by_id.get(f"{prefix}:{application_id}:{candidate_id}")
                if record:
                    transition = record
                    admission, reason = "recovery_required", "RuntimeTransitionPending"
                    break
        integrity = dict(runtime_revisions or {})
        if integrity.get("status") in {"unavailable", "drift"} and admission in {"admitted", "expiring"}:
            expired = any(item.get("release_digest") == digest and item.get("reason") == "TrialExpired"
                          for item in integrity.get("beta") or ())
            admission, reason = ("expired", "TrialExpired") if is_beta and expired else (
                "unavailable", "RuntimeIntegrityUnavailable")
        stable_integrity = integrity.get("stable") or {}
        stable_drift = (baseline_active and stable_integrity.get("release_digest") == baseline.installed_release_digest
                        and stable_integrity.get("status") in {"drift", "unavailable"})
        operation = self.store.latest_application_operation(application_id,
            require_addressed=bool(getattr(self.owner, "application_registry_profile_required", False)))
        from .materialization import request_path, _materialization_identity
        path = request_path(self.state, application_id)
        materialization_record = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        materialization_status = materialization_record.get("status", "not_requested")
        if materialization_record:
            rooms = sorted(set(materialization_record.get("webspace_ids", [])) | {s.webspace_id for s in selections})
            expected_projection = _materialization_identity(application_id, selections, rooms,
                materialization_record.get("priority_webspace_ids", []), selected_edition=selected)
            if materialization_record.get("request_digest") != expected_projection:
                materialization_status = "stale"
        materialization = {"status": materialization_status,
                           "observed_at": materialization_record.get("observed_at"),
                           "attempts": materialization_record.get("attempts", 0),
                           "priority_webspace_ids": materialization_record.get("priority_webspace_ids", []),
                           "webspaces": materialization_record.get("observations", []),
                           "selected_webspace_status": next(("ready" if item.get("ok") else "pending"
                               for item in materialization_record.get("observations", [])
                               if item.get("webspace_id") == webspace_id), "not_observed")}
        if digest and materialization["selected_webspace_status"] != "ready":
            from .materialization import live_projection_ready
            if live_projection_ready(application_id, digest, webspace_id,
                    since=materialization_record.get("requested_at")):
                materialization["selected_webspace_status"] = "ready"
        operation_projection = None
        if operation:
            pending = (bool(operation.result.get("runtime_refresh", {}).get("pending"))
                       and materialization["status"] != "completed")
            operation_projection = {
                "operation_id": operation.operation_id, "kind": operation.kind,
                "action": operation.plan.get("action"),
                "candidate_id": operation.plan.get("candidate_id"),
                "release_digest": operation.plan.get("release_digest"),
                "source_version": operation.plan.get("source_version"),
                "target_version": operation.plan.get("target_version"),
                "superseded_by_runtime": _operation_superseded_by_selection(operation, selected),
                "review": _operation_review(operation, baseline),
                "automatic": bool((operation.result.get("confirmation") or {}).get("confirmed")),
                "execution_status": (operation.result.get("execution") or {}).get("status"),
                "execution_effects_started": (operation.result.get("execution") or {}).get("effects_started"),
                "preflight_check": (operation.result.get("execution") or {}).get("preflight_check"),
                "execution_failure": (operation.result.get("execution") or {}).get("failure"),
                "retry_at": (operation.result.get("execution") or {}).get("retry_at"),
                "status": operation.status, "revision": operation.revision,
                "started_at": operation.created_at,
                "phase": "committed_refresh_pending" if operation.status == "succeeded" and pending
                         else operation.status,
                "recovery_reason": operation.recovery_reason,
                "updated_at": operation.updated_at,
            }
            if access_reason := install_access_review_reason({"status": operation.status, "result": operation.result}):
                operation_projection["install_access_reason"] = access_reason
        protected = bool((application.protection or {}).get("system_application"))
        removable = bool((application.protection or {}).get("active_installation_removable", not protected))
        exact = bool(candidate and candidate_reason == "ExactCandidate")
        usable = admission in {"admitted", "expiring"}
        reviewable_beta = (is_beta and exact and candidate.status in {"trial", "accepted"}
            and transition is None and admission in {"expired", "expiring", "admitted"}
            and (activation.get("health_evidence") or {}).get("status") == "passed"
            and not (operation and operation.status in {"unknown", "applying", "reconciling"}))
        publication_blocker = candidate_publication_blocker(candidate, self.state) if candidate else None
        test_recovery = None
        if is_beta and exact:
            from .publication_followup import selected_test_blocker

            blocked = selected_test_blocker(self.owner, self.store, application_id, candidate)
            if blocked:
                execution = blocked.result["execution"]
                failure = execution["failure"]
                test_recovery = {"operation_id": blocked.operation_id, "status": blocked.status,
                    "action": "promote_stable", "revision": blocked.revision, "updated_at": blocked.updated_at,
                    "candidate_id": candidate_id, "release_digest": digest, "target_version": candidate.version,
                    "execution_status": execution["status"], "execution_failure": failure,
                    **operation_task_action_fields(blocked.to_dict())}
        package = missing_trial_package(self.state, activation) if reviewable_beta else None
        missing_package = {"component_ref": package.key, "package_digest": package.digest} if package else None
        if not is_beta:
            promote_reason = "SelectedBetaRequired"
        elif not exact:
            promote_reason = candidate_reason
        elif admission not in {"admitted", "expiring", "expired"}:
            promote_reason = reason
        elif (activation.get("health_evidence") or {}).get("status") != "passed":
            promote_reason = "TrialHealthUnverified"
        elif test_recovery:
            promote_reason = test_recovery["execution_failure"]["code"]
        else:
            promote_reason = publication_blocker["error"] if publication_blocker else "ExactHealthyCandidateRequired"
        actions = {
            "open": _action(usable, reason, "applications.read"),
            "renew_beta": _action(reviewable_beta and not installed_beta
                and admission in {"expiring", "expired"},
                "BetaRenewalNotDue" if reviewable_beta and not installed_beta and admission == "admitted"
                else "ExactTemporaryBetaRequired", "applications.apply"),
            "promote_stable": _action(reviewable_beta and publication_blocker is None and test_recovery is None,
                promote_reason, "applications.publish"),
            "retain_local_beta": _action(is_beta and exact and candidate.status == "accepted" and usable and not installed_beta,
                "ExactAcceptedTrialRequired", "applications.apply"),
            "deactivate_beta": _action(is_beta and transition is None,
                "SelectedBetaRequired" if not is_beta else "ReviewRuntimeAndDataDisposition"),
            "restore_stable": _action(is_beta and stable_baseline and not stable_drift and transition is None,
                "StableSourceChanged" if stable_drift else "VerifiedStableBaselineRequired"),
            "uninstall_beta": _action(is_beta and not baseline_active and removable and transition is None,
                "BetaOnlyInstallationRequired"),
            "uninstall": _action(bool(digest) and removable and transition is None,
                "ProtectedApplication" if not removable else "ReviewUninstallPlan"),
            "recover": _action(bool(transition and observe_transition(transition)["status"] == "recovery_required") or bool(operation and operation.status in {"unknown", "reconciling"}),
                "ExactPendingOperationRequired", "applications.recover"),
            "cancel_plan": _action(bool(operation and operation.status == "planned"),
                "UnstartedPlanRequired", "applications.plan"),
            "accept_candidate": _action(is_beta and exact and candidate.status == "trial" and transition is None,
                "ExactTrialCandidateRequired", "applications.develop"),
            "reject_candidate": _action(is_beta and exact and candidate.status == "trial" and transition is None,
                "ExactTrialCandidateRequired", "applications.develop"),
        }
        if missing_package:
            for name in ("renew_beta", "promote_stable"):
                actions[name].update(eligible=False, reason="TrialPackageUnavailable")
        if transition is not None or operation and operation.status in {"applying", "reconciling", "unknown"}:
            for name in ("renew_beta", "promote_stable", "retain_local_beta", "deactivate_beta",
                         "restore_stable", "uninstall_beta", "uninstall", "accept_candidate", "reject_candidate"):
                actions[name].update(eligible=False, reason="RuntimeOperationPending")
        if operation_projection and operation is not None:
            from .execution_outcome import execution_error
            error = execution_error(operation.result or {})
            if error is not None:
                operation_projection["error"] = error
                operation_projection["message"] = error["message"]
            if operation_projection["action"] == "promote_stable" and operation_projection["automatic"]:
                operation_projection["task"] = observed_finalization_task(operation, self.state)
                operation_projection.update(operation_task_action_fields(operation.to_dict()))
        from .retained_betas import observe_retained_betas
        retained_betas = observe_retained_betas(self.owner, self.store, application_id)
        stable_candidate = None
        stable_digest = baseline.installed_release_digest if stable_baseline else None
        if not stable_digest and hasattr(self.store, 'get_channels'):
            stable_digest = (self.store.get_channels(application_id).get('channels') or {}).get('stable')
        if stable_digest:
            stable_release = self.store.get_release(application_id, stable_digest)
            stable_id = stable_release.accepted_candidate_id
            try:
                exact_stable = CandidateStore(self.state / "artifact_pipeline/candidates").load(stable_id)
                if (exact_stable.project_id == application.legacy_project_id
                        and exact_stable.release_digest == stable_release.release_digest
                        and exact_stable.status == "accepted"):
                    stable_candidate = {"candidate_id": stable_id,
                        "release_digest": exact_stable.release_digest,
                        "publication_blocker": candidate_publication_blocker(exact_stable, self.state)}
            except (OSError, ValueError, RuntimeError):
                pass
        refs = {"application_revision": getattr(application, "revision", 0),
                "retained_betas": retained_betas,
                "stable_candidate": stable_candidate,
                "publisher_ref": getattr(application, "publisher_ref", None),
                "selection_revisions": {s.webspace_id: s.revision for s in selections},
                "runtime_channel_cut": runtime_channel.review_payload(),
                "installation_revision": baseline.revision if baseline else 0,
                "release_digest": digest, "candidate_digest": candidate.digest if candidate else None,
                "candidate_status": candidate.status if candidate else None,
                "publication_blocker": publication_blocker,
                "test_recovery": test_recovery,
                **({"missing_package": missing_package} if missing_package else {}),
                "admission_reason": reason,
                "pending_transition": transition.get("fingerprint") if transition else None,
                "transition_progress": observe_transition(transition) if transition else None,
                "activation_updated_at": activation.get("updated_at"),
                "activation_status": activation.get("status"), "expires_at": activation.get("expires_at"),
                "local_beta_admission": (installed_beta or {}).get("receipt_digest")}
        transition_projection = observe_transition(transition) if transition else None
        if transition_projection is not None:
            target_digest = ((transition.get("intent") or {}).get("target") or {}).get("release_digest")
            try:
                transition_projection["target_version"] = self.store.get_release(application_id, target_digest).project_release.version if target_digest else None
            except FileNotFoundError:
                transition_projection["target_version"] = None
            transition_projection["source_version"] = release.project_release.version if release else None
        return {
            "schema": LIFECYCLE_SCHEMA, "application_id": application_id,
            "observed_at": observed.isoformat(), "read_only": True,
            "revision": canonical_payload_digest(refs), "freshness": "observed",
            "retained_betas": retained_betas,
            "stable_candidate": stable_candidate,
            "installation": {"present": bool(digest), "beta_only": is_beta and not baseline_active,
                             "stable_baseline_present": stable_baseline,
                             "stable_release_digest": baseline.installed_release_digest if stable_baseline else None,
                             "stable_version": self.store.get_release(application_id, baseline.installed_release_digest).project_release.version if stable_baseline else None,
                             "workspace_baseline_present": baseline_active,
                             "workspace_release_digest": baseline.installed_release_digest if baseline_active else None},
            "runtime": {"selected": bool(digest), "source": selected.source if selected else
                        "stable_installation" if baseline_active else None,
                        "release_digest": digest, "version": release.project_release.version if release else None,
                        "runtime_root_ref": selected.runtime_root_ref if selected else "workspace" if baseline_active else None,
                        "webspace_ids": sorted(s.webspace_id for s in selections),
                        "selections": [s.to_dict() for s in selections],
                        "selected_edition": selected.to_dict() if selected else None,
                        "edition_revision": runtime_channel.edition_revision,
                        "placements_revision": runtime_channel.placements_revision,
                        "placed_here": runtime_channel.placement(webspace_id) is not None,
                        "channel_cut": refs["runtime_channel_cut"],
                        "admission": admission, "reason": reason,
                        "admission_kind": admission_fact["admission_kind"],
                        "trial_expires_at": admission_fact["trial_expires_at"],
                        "expires_at": admission_fact["expires_at"],
                        "remaining_seconds": admission_fact["remaining_seconds"],
                        "integrity": integrity.get("status", "not_checked")},
            "candidate": {"candidate_id": candidate_id, "candidate_digest": candidate.digest if candidate else None,
                          "package_digest": candidate.package_digest if candidate else None,
                          "release_digest": digest, "status": candidate.status if candidate else "unknown",
                          "accepted": bool(candidate and candidate.status == "accepted"), "reason": candidate_reason,
                          "publication_blocker": publication_blocker, "missing_package": missing_package},
            "data": {"disposition": "retained", "transition_pending": transition is not None,
                     "operation_id": transition.get("operation_id") if transition else None,
                     "recovery_candidate_id": _recovery_candidate_id(operation=operation,
                         transition=transition, selected_candidate_id=candidate_id)},
            "operation": operation_projection, "test_recovery": test_recovery, "actions": actions,
            "transition": transition_projection,
            "materialization": materialization,
            "summary": f"{('Beta' if is_beta or baseline_kind == 'prerelease' else 'Stable') if digest else 'Not installed'}: "
                       f"{release.project_release.version if release else '—'}; {reason}",
        }
