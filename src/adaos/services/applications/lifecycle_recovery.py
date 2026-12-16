"""Core recovery of exact local transitions, including non-executable expired data."""
from pathlib import Path
from typing import Any, Mapping
from adaos.domain.application import utc_now
from .runtime import get_application_service
from .lifecycle_operations import ApplicationLifecycleOperations
from .materialization import request_materialization


def _application_for_project(owner, service, project_id):
    matches = service.store.list_source_applications(
        "project", project_id,
        require_addressed=bool(getattr(owner, "application_registry_profile_required", False)),
    )
    if len(matches) != 1:
        raise ValueError("Recovery requires exactly one Application for the immutable Project")
    return matches[0]


def cancel_local_finalize_before_effects(owner, candidate_id: str, *, release_digest: str,
                                        actor_ref: str, subnet_ref: str, capability: str) -> dict:
    """Retire an exact failed Finalize only after proving Stable never changed.

    The selected Beta, its admission and its data are retained. This neither
    accepts the release nor rolls back an adopted data migration.
    """
    from .local_release_transition import bind_local_data_lifecycle
    from .trial_runtime import NativeTrialRuntime
    from adaos.services.artifact_pipeline.trial_activation import load_workspace_lock
    from adaos.services.artifact_pipeline.storage import mutation_lock
    owner = getattr(owner, "authority_context", None) or owner
    service = get_application_service(Path(owner.paths.state_dir()))
    operations = ApplicationLifecycleOperations(owner)
    operations._authorize(actor_ref, subnet_ref, capability, "applications.recover")
    runtime = NativeTrialRuntime._resolve_immutable(owner, candidate_id, release_digest, for_data_recovery=True)
    application = _application_for_project(owner, service, runtime.project_id)
    if application.publisher_ref.lower() != subnet_ref.lower():
        raise PermissionError("Only the local publisher may cancel its Finalize")
    release = service.store.get_release(application.application_id, release_digest).project_release
    lifecycle = bind_local_data_lifecycle(owner, runtime, release, application_id=application.application_id)

    def verify(_key):
        installation = service.store.get_installation(application.application_id)
        channels = service.store.get_channels(application.application_id).get("channels") or {}
        if (not lifecycle.stable_digest or installation.status != "active"
                or installation.installed_release_digest != lifecycle.stable_digest
                or channels.get("stable") != lifecycle.stable_digest):
            raise ValueError("Stable changed; exact publication reconciliation is required")
        lock = load_workspace_lock(
            Path(owner.paths.workspace_dir()) / ".adaos/workspace.lock.json"
        )
        slots = [
            slot for slot in (lock.slots if lock else ())
            if slot.project_id == runtime.project_id
        ]
        if len(slots) != 1 or slots[0].release_digest != lifecycle.stable_digest:
            raise ValueError(
                "Stable package registration changed; exact publication reconciliation is required"
            )
        # The exact Candidate runtime was resolved and the Stable/target package
        # archives were verified while binding the data lifecycle.  This
        # recovery keeps that Candidate selected, so mutable Workspace runtime
        # bytes are not an execution source and must not block retirement of a
        # journal proven to have produced no Stable effects.
        return {"ok": True, "release_digest": lifecycle.stable_digest,
                "source_verified": True, "workspace_registration_verified": True}

    result = lifecycle.abort_stable_adoption_before_effects(verify_source=verify,
        source_guard=lambda: mutation_lock(Path(owner.paths.workspace_dir()) / ".adaos/.workspace-writer.lock", timeout_s=30))
    return {"ok": True, "status": "finalize_cancelled", "operation_id": result["operation_id"],
            "selected_beta_retained": True, "runtime_refresh": request_materialization(owner, application.application_id)}


def abort_local_trial_preparation(owner, candidate_id: str, *, release_digest: str, actor_ref: str,
                         subnet_ref: str, capability: str) -> dict[str, Any]:
    """Recover only the exact admitted local transition; never execute expired code."""
    owner = getattr(owner, "authority_context", None) or owner
    service = get_application_service(Path(owner.paths.state_dir()))
    operations = ApplicationLifecycleOperations(owner)
    import json

    from adaos.domain.artifact_release import ProjectRelease, WorkspaceLock
    from adaos.services.applications.local_release_transition import bind_local_data_lifecycle
    from adaos.services.applications.trial_runtime import NativeTrialRuntime
    from adaos.services.artifact_pipeline.storage import mutation_lock

    if not actor_ref.strip():
        raise ValueError("Recovery requires an actor")
    operations._authorize(actor_ref, subnet_ref, capability, "applications.recover")
    runtime = NativeTrialRuntime._resolve_immutable(owner, candidate_id, release_digest, for_data_recovery=True)
    path = runtime.root / ".adaos/releases" / f"{runtime.release_digest.split(':')[1]}.json"
    release = ProjectRelease.from_mapping(json.loads(path.read_text(encoding="utf-8"))).seal()
    application = _application_for_project(owner, service, release.project_id)
    if application.publisher_ref.lower() != subnet_ref.lower():
        raise ValueError("Only the local publisher may recover its Beta preparation")
    binding_path = runtime.root / ".adaos/data-transition.json"
    if not binding_path.is_file():
        # The immutable Trial may have been materialized and registered before
        # ownership/data admission rejected it.  In that case no migration
        # intent, runtime selection, or Workspace mutation exists to roll back.
        # Prove those negatives and retire only the exact activation record;
        # attempting to reconstruct a lifecycle here would repeat the original
        # admission failure and make the failed Candidate unrecoverable.
        channel = service.store.read_application_runtime_channel(
            application.application_id,
            require_addressed=bool(getattr(owner, "application_registry_profile_required", False)),
        )
        selected = channel.selected_edition
        if selected is not None and (
            selected.release_digest == release_digest
            or selected.runtime_root_ref == f"trial:{candidate_id}"
        ):
            raise ValueError(
                "Trial runtime selection exists without a data-transition binding"
            )
        lock_path = Path(owner.paths.workspace_dir()) / ".adaos/workspace.lock.json"
        if lock_path.is_file():
            lock = WorkspaceLock.from_mapping(
                json.loads(lock_path.read_text(encoding="utf-8"))
            )
            if any(
                slot.project_id == release.project_id
                and slot.release_digest == release_digest
                for slot in lock.slots
            ):
                raise ValueError(
                    "Workspace contains the failed release without a data-transition binding"
                )
        from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

        activations = TrialActivationStore(
            Path(owner.paths.state_dir()) / "artifact_pipeline/trial-activations"
        )
        activation = activations.load(candidate_id)
        candidate_ref = (
            activation.get("candidate_ref") if isinstance(activation, dict) else None
        )
        if (
            not isinstance(candidate_ref, Mapping)
            or candidate_ref.get("candidate_id") != candidate_id
            or candidate_ref.get("release_digest") != release_digest
        ):
            raise ValueError("Exact failed TrialActivation record is missing")
        activations.update(
            candidate_id,
            status="failed",
            detached_at=utc_now(),
            safety_evidence={
                **dict(activation.get("safety_evidence") or {}),
                "status": "aborted_before_data_transition",
                "reason": "ownership_or_data_admission_rejected_before_mutation",
                "actor_ref": actor_ref,
            },
        )
        return {
            "ok": True,
            "status": "aborted_before_data_transition",
            "operation_id": None,
            "runtime_refresh": request_materialization(owner, application.application_id),
        }
    lifecycle = bind_local_data_lifecycle(owner, runtime, release, application_id=application.application_id)
    metadata = Path(owner.paths.workspace_dir()) / ".adaos"

    def verify(_key):
        if lifecycle.beta_source_ref:
            NativeTrialRuntime._resolve_immutable(owner, lifecycle.beta_source_ref[0].split(":", 1)[1],
                lifecycle.beta_source_ref[1])
            return {"ok": True, "release_digest": lifecycle.beta_source_ref[1]}
        lock = WorkspaceLock.from_mapping(json.loads((metadata / "workspace.lock.json").read_text(encoding="utf-8")))
        slots = [slot for slot in lock.slots if slot.project_id == release.project_id]
        if lifecycle.stable_digest:
            installation = service.store.get_installation(application.application_id)
            if (installation.status != "active" or installation.installed_release_digest != lifecycle.stable_digest
                    or len(slots) != 1 or slots[0].release_digest != lifecycle.stable_digest):
                raise ValueError("Stable code/installation changed; explicit publication recovery required")
        elif slots:
            raise ValueError("Workspace installation appeared after Beta preparation")
        return {"ok": True, "release_digest": lifecycle.stable_digest}

    result = lifecycle.abort_beta_preparation(verify_source=verify,
        source_guard=lambda: mutation_lock(metadata / ".workspace-writer.lock", timeout_s=30))
    return {"ok": True, "status": "aborted", "operation_id": result["operation_id"],
            "runtime_refresh": request_materialization(owner, application.application_id)}


def retire_failed_local_publication_preflight(owner, candidate_id: str, *, release_digest: str, actor_ref: str,
                         subnet_ref: str, capability: str) -> dict[str, Any]:
    """Recover only the exact admitted local transition; never execute expired code."""
    owner = getattr(owner, "authority_context", None) or owner
    service = get_application_service(Path(owner.paths.state_dir()))
    operations = ApplicationLifecycleOperations(owner)
    import json

    from adaos.domain.artifact_release import ProjectRelease, WorkspaceLock
    from adaos.services.applications.local_release_transition import bind_local_data_lifecycle
    from adaos.services.applications.trial_runtime import NativeTrialRuntime
    from adaos.services.artifact_pipeline.storage import mutation_lock

    if not actor_ref.strip():
        raise ValueError("Recovery requires an actor")
    operations._authorize(actor_ref, subnet_ref, capability, "applications.recover")
    runtime = NativeTrialRuntime._resolve_immutable(owner, candidate_id, release_digest, for_data_recovery=True)
    release_path = (
        runtime.root
        / ".adaos/releases"
        / f"{runtime.release_digest.split(':')[1]}.json"
    )
    release = ProjectRelease.from_mapping(
        json.loads(release_path.read_text(encoding="utf-8"))
    ).seal()
    application = _application_for_project(owner, service, release.project_id)
    if application.publisher_ref.lower() != subnet_ref.lower():
        raise ValueError("Only the local publisher may recover its Stable preflight")
    lifecycle = bind_local_data_lifecycle(owner, runtime, release, application_id=application.application_id)
    metadata = Path(owner.paths.workspace_dir()) / ".adaos"

    def verify(_key):
        lock = WorkspaceLock.from_mapping(
            json.loads((metadata / "workspace.lock.json").read_text(encoding="utf-8"))
        )
        slots = [slot for slot in lock.slots if slot.project_id == release.project_id]
        if lifecycle.stable_digest:
            installation = service.store.get_installation(
                application.application_id
            )
            if (
                installation.status != "active"
                or installation.installed_release_digest != lifecycle.stable_digest
                or len(slots) != 1
                or slots[0].release_digest != lifecycle.stable_digest
            ):
                raise ValueError(
                    "Stable code/installation changed; explicit publication recovery required"
                )
        elif slots:
            raise ValueError("Workspace installation appeared after Beta preparation")
        return {"ok": True, "release_digest": lifecycle.stable_digest}

    def guard():
        return mutation_lock(metadata / ".workspace-writer.lock", timeout_s=30)

    retired = lifecycle.abort_stable_adoption_before_effects(
        verify_source=verify,
        source_guard=guard,
    )
    cut = lifecycle.channel.read_snapshot()
    edition = cut.selected_edition if cut else None
    if (edition is None or edition.source != "local_trial"
            or edition.runtime_root_ref != f"trial:{candidate_id}" or edition.release_digest != release_digest):
        raise ValueError("Exact failed Trial selection is unavailable")
    from .runtime_transition import ApplicationRuntimeTransition
    runner = ApplicationRuntimeTransition(lifecycle.channel)
    origin_id = f"application-beta:{application.application_id}:{candidate_id}"
    retained = runner.get(origin_id + ":rejected")
    legacy_retained = retained is not None and "expected_channel" not in retained["intent"]
    origin = runner.get(origin_id)
    rejected = lifecycle.reject_beta(
        webspace_id=origin["intent"]["target"].get("webspace_id") if origin else None,
        verify_source=verify,
        source_guard=guard,
        **({} if legacy_retained else {"expected_current": cut.placements,
                                      "expected_current_channel": cut.review_payload()}),
    )
    return {
        "ok": True,
        "status": "retired_before_effects",
        "stable_recovery": retired,
        "beta_rejection": rejected,
        "runtime_refresh": request_materialization(owner, application.application_id),
    }
