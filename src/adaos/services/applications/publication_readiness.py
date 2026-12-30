"""Read-only publication blockers for an immutable, locally reviewed Candidate."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from adaos.domain.artifact_release import ArtifactPackageRef
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore


STABLE_PREFLIGHT_CHECKS = {
    "recovery_storage": "Admit recovery storage",
    "reviewed_beta": "Verify the reviewed Beta",
    "release_access": "Verify the release and its permissions",
    "workspace_admission": "Check Workspace dependencies",
    "data_inventory": "Check Stable and Beta data",
    "candidate_tests": "Qualify the exact Beta",
    "review_recheck": "Recheck the reviewed selection",
}


class PublicationPreconditionFailed(ValueError):
    """A bounded, read-only rejection; never an observation of external effects."""

    MESSAGES = {
        "TrialIdentityMismatch": "The Trial does not match the reviewed Candidate and release.",
        "TrialHealthUnverified": "The exact Trial has no successful health verification.",
        "TrialRuntimeNotSelected": "The reviewed release is not selected in this Webspace.",
        "ReviewedApplicationChannelChanged": "The reviewed selected edition or its placement cut changed. Review the current Application before publishing.",
        "TrialWorkspaceLockUnavailable": "The Trial has no immutable WorkspaceLock evidence.",
        "TrialPackageUnavailable": "An exact package required by this Beta is missing from the local archive. Restore the package before renewing or accepting the Beta.",
        "StableDatabaseSnapshotMissing": "The reviewed Stable database snapshot is missing. Reconcile the Stable and Beta data before accepting Stable.",
        "StableDatabaseSnapshotUnverified": "The retained Stable database snapshot could not be verified. Restore the exact snapshot and its receipt.",
        "StableAdoptionInputsRejected": "Undeclared runtime data or incompatible storage prevents Stable acceptance. Review the affected component's data.",
        "CommittedStablePublicationUnverified": "The Stable runtime switched, but Core could not verify the retained publication result. Recover this exact operation.",
        "CandidateReleasePlanUnavailable": "The exact Candidate release plan is missing locally. Restore it and review Stable acceptance again.",
        "CandidateSourceUnavailable": "The reviewed source snapshot is unavailable.",
        "CandidateTestsUnverified": "Builder needs to qualify the complete Project test plan for this Beta.",
        "CandidateTestSourceListChanged": "Prepare and qualify a Beta from the currently selected source list in Builder.",
        "CandidateTestSourceUnavailable": "This Beta lacks a verified full-Project test snapshot. Qualify the Project in Builder.",
        "CandidateTestPlanMissing": "The frozen Project is missing a complete executable test plan.",
        "CandidateTestsFailed": "Tests failed for the exact Candidate. Inspect the retained test evidence in Builder.",
        "CandidateTestEnvironmentChanged": "The test environment changed during validation. Resume publication to repeat checks for this release.",
        "CandidateTestExecutionUnavailable": "The full test plan could not run in this environment. Inspect the test execution.",
        "PublicationVerificationRequired": "Verify the exact active Beta for publication and retry.",
        "SelectedTrialChanged": "The selected Beta or its desktop placements changed after review. Review the current selection before accepting Stable.",
        "RecoveryRelocationInProgress": "Application recovery relocation is in progress. The confirmed acceptance will resume after storage admission reopens.",
    }

    def __init__(self, code: str, *, evidence: dict | None = None):
        self.code = code
        self.evidence = evidence or {}
        super().__init__(self.MESSAGES[code])


TEST_QUALIFICATION_BLOCKERS = frozenset({
    "CandidateTestsUnverified", "CandidateTestSourceUnavailable", "CandidateTestSourceListChanged",
    "CandidateTestPlanMissing", "CandidateTestsFailed", "CandidateTestExecutionUnavailable",
})

STABLE_DATA_PREFLIGHT_FAILURES = frozenset({
    "StableDatabaseSnapshotMissing", "StableDatabaseSnapshotUnverified", "StableAdoptionInputsRejected",
})


def missing_trial_package(state: Path, activation: dict) -> ArtifactPackageRef | None:
    """Check archive presence for action eligibility without reading package bytes."""
    packages = ContentAddressedPackageStore(state / "artifact_pipeline/packages")
    for item in activation.get("package_refs") or ():
        package = ArtifactPackageRef.from_mapping(item)
        if not packages.has(package.digest):
            return package
    return None


def verify_trial_publication(store, activation: dict, *, application_id: str,
                             webspace_id: str | None, candidate_id: str, package_digest: str,
                             release_digest: str, allow_completed: bool = False) -> str:
    """Verify identity and placement separately from the Trial's origin Webspace.

    A Trial may have zero or more placements. Its activation target is
    provenance. Owner-reviewed logical publication uses the edition (None
    scope); an explicitly scoped compatibility caller must still name its
    actual placement. Neither observation grants execution/access.
    """
    identity = activation.get("candidate_ref") or {}
    binding = activation.get("runtime_binding") or {}
    if (activation.get("status") not in ({"active", "completed"} if allow_completed else {"active"})
            or identity.get("candidate_id") != candidate_id
            or identity.get("release_digest") != release_digest
            or identity.get("package_digest") != package_digest
            or binding.get("authority") != "immutable_candidate"):
        raise PublicationPreconditionFailed("TrialIdentityMismatch")
    if (activation.get("health_evidence") or {}).get("status") != "passed":
        raise PublicationPreconditionFailed("TrialHealthUnverified")
    if webspace_id is None:
        selected = store.read_application_runtime_channel(application_id).selected_edition
    else:
        try:
            selected = store.get_runtime_selection(webspace_id, application_id)
        except FileNotFoundError:
            raise PublicationPreconditionFailed("TrialRuntimeNotSelected") from None
    allowed = {("local_trial", f"trial:{candidate_id}")}
    if allow_completed:
        allowed.add(("stable_installation", "workspace"))
    if (selected is None or selected.application_id != application_id
            or (webspace_id is not None and selected.webspace_id != webspace_id)
            or selected.release_digest != release_digest
            or (selected.source, selected.runtime_root_ref) not in allowed):
        raise PublicationPreconditionFailed("TrialRuntimeNotSelected")
    lock_digest = str(binding.get("workspace_lock_digest") or "")
    if (len(lock_digest) != 71 or not lock_digest.startswith("sha256:")
            or any(char not in "0123456789abcdef" for char in lock_digest[7:])):
        raise PublicationPreconditionFailed("TrialWorkspaceLockUnavailable")
    return lock_digest


def verify_candidate_publication_tests(owner, candidate) -> dict[str, Any]:
    """Qualify the published package before channel and Workspace cutover."""
    from .test_acceptance import CandidateTestSourceListChanged, CandidateTestSourceUnavailable, require_candidate_test_acceptance
    from adaos.services.artifact_pipeline.source_validation import (
        SourceValidationEnvironmentChanged, SourceValidationError, SourceValidationTimeout, SourceValidationUnavailable,
    )
    try:
        return require_candidate_test_acceptance(owner, candidate)
    except CandidateTestSourceUnavailable as exc:
        raise PublicationPreconditionFailed("CandidateTestSourceUnavailable") from exc
    except CandidateTestSourceListChanged as exc:
        raise PublicationPreconditionFailed("CandidateTestSourceListChanged") from exc
    except SourceValidationEnvironmentChanged as exc:
        raise PublicationPreconditionFailed("CandidateTestEnvironmentChanged") from exc
    except (SourceValidationTimeout, SourceValidationUnavailable) as exc:
        raise PublicationPreconditionFailed("CandidateTestExecutionUnavailable") from exc
    except SourceValidationError as exc:
        failure = test_plan_failure(exc)
        if failure:
            raise PublicationPreconditionFailed(failure["code"], evidence={
                k: v for k, v in failure.items() if k != "code"
            }) from exc
        raise PublicationPreconditionFailed("CandidateTestsUnverified") from exc
    except ValueError as exc:
        raise PublicationPreconditionFailed("CandidateTestsUnverified") from exc


def test_plan_failure(error: Exception) -> dict | None:
    from adaos.services.artifact_pipeline.source_validation import (
        SourceValidationTestPlanMissing, SourceValidationTestsFailed,
    )
    if isinstance(error, SourceValidationTestPlanMissing):
        return {"code": "CandidateTestPlanMissing"}
    if isinstance(error, SourceValidationTestsFailed):
        return {"code": "CandidateTestsFailed", "test_receipt_digest": error.receipt_digest,
                "failed_suites": list(error.failed_suites[:32])}
    return None


def candidate_publication_blocker(candidate: Any, state_dir: Path) -> dict[str, Any] | None:
    # Project releases intentionally have a content-addressed aggregate SourceRef.
    # Finalize can establish the published component binding separately.
    source = getattr(candidate, "verification_source_ref", None) or getattr(candidate, "source_ref", None)
    if source is None or source.forge != "content-addressed-dev":
        return None

    # Finalize publishes this exact retained tree itself. A local checkpoint
    # is preparation work, not a reason to replace an already reviewed Beta.
    tree = str(getattr(candidate, "source_tree", None) or "")
    if len(tree) in {40, 64} and all(char in "0123456789abcdef" for char in tree):
        return None

    return {
        "ok": False,
        "status": "blocked",
        "error": "candidate_source_unavailable",
        "message": (
            "The reviewed Beta source snapshot is unavailable. Restore that exact "
            "snapshot before Finalize. The current Beta and its data are retained."
        ),
        "candidate_id": candidate.candidate_id,
        "release_digest": candidate.release_digest,
        "version": candidate.version,
        "recovery": {
            "action": "restore_reviewed_source_snapshot",
            "requires_user_review": False,
            "preserves_current_beta": True,
        },
    }
