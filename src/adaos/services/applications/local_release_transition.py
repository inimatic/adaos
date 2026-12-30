"""Bind local cutover to immutable package ownership, never caller-supplied paths."""

from io import BytesIO
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import yaml

from adaos.domain.artifact_release import ProjectRelease
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.artifact_pipeline.trial_activation import (
    legacy_cbs_shared_skill_rebindings,
    load_workspace_lock,
    shared_skill_contract_fingerprint,
)
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment
from .data_lifecycle import LocalApplicationDataLifecycle, OwnedDataComponent
from .recovery_storage import ApplicationRecoveryStorage
from .runtime_channel import ApplicationRuntimeChannel
from .store import ApplicationStore


_LOG = logging.getLogger(__name__)


def _retained_retired_components(release) -> set[str]:
    """Return exact owned skill refs whose retired data must be retained."""

    composition = getattr(release, "composition_lock", None)
    lifecycle = getattr(composition, "lifecycle", {}) if composition else {}
    lifecycle = lifecycle if isinstance(lifecycle, dict) else {}
    upgrade = lifecycle.get("upgrade")
    upgrade = upgrade if isinstance(upgrade, dict) else {}
    retirements = upgrade.get("retired_components") or ()
    return {
        str(item.get("ref") or "").strip()
        for item in retirements
        if isinstance(item, dict)
        and item.get("data") == "retain"
        and str(item.get("ref") or "").strip()
    }


def _invoke_trial_lifecycle(runtime, lifecycle, hook: str, *, reason: str) -> dict:
    """Invoke one exact immutable Trial lifecycle hook without exposing state."""

    receipts = []
    prepared_runtime = False
    for component in lifecycle.components:
        hooks = component.target_manifest.get("lifecycle")
        hooks = hooks if isinstance(hooks, dict) else {}
        tool = str(hooks.get(hook) or "").strip()
        if not tool:
            continue
        skill = component.component_ref.split(":", 1)[1]
        try:
            manager = runtime.ready_manager(skill)
        except (RuntimeError, ValueError) as exc:
            # Older Candidate activations verified and materialized immutable
            # packages without preparing native runtime slots.  Stable cutover
            # must still execute declared drain/rehydrate hooks, but may repair
            # only that exact missing-runtime condition.  Package, source and
            # identity failures remain fail-closed in ``ready_manager``.
            message = str(exc).strip().lower()
            if message not in {
                "no versions installed",
                "trial native runtime is not prepared",
            }:
                raise
            if not prepared_runtime:
                runtime.manager(prepare=True)
                prepared_runtime = True
            manager = runtime.ready_manager(skill)
        result = manager.invoke_active_runtime_lifecycle_hook(
            skill,
            hook_key=hook,
            reason=reason,
            event_type="application.runtime_transition",
            state=f"application_{hook}",
        )
        hook_result = result.get("hook_result") if isinstance(result, dict) else None
        if (
            not isinstance(result, dict)
            or result.get("ok") is not True
            or result.get("skipped") is True
            or not isinstance(hook_result, dict)
            or hook_result.get("ok") is not True
        ):
            raise ValueError(f"Trial {hook} hook did not return a verified receipt")
        receipts.append(
            {
                "component_ref": component.component_ref,
                "tool": tool,
                "ok": True,
            }
        )
    return {"ok": True, "hook": hook, "components": receipts}


_BETA_DATA_SOURCES = {"continue_beta", "stable_snapshot", "empty"}


def bind_local_data_lifecycle(
    owner,
    runtime,
    release: ProjectRelease,
    *,
    preserve_selected_beta=False,
    application_id=None,
    beta_data_source: str | None = None,
    beta_runtime_root: Path | None = None,
    persist_binding: bool = True,
):
    """Caller must admit the local publisher before preparing this exact Candidate.

    Retain the original Stable identity before publication can advance the
    installation record. Recovery must not reinterpret the new release as its
    own migration base. Only package manifests enter this plan, not runtime data.
    """
    requested_data_source = (
        str(beta_data_source or "").strip().lower().replace("-", "_") or None
    )
    if requested_data_source not in _BETA_DATA_SOURCES | {None}:
        raise ValueError(
            "beta_data_source must be continue_beta, stable_snapshot, or empty"
        )
    if preserve_selected_beta and requested_data_source not in {None, "continue_beta"}:
        raise ValueError("preserve_selected_beta conflicts with beta_data_source")
    if preserve_selected_beta:
        requested_data_source = "continue_beta"

    state = Path(owner.paths.state_dir()).resolve()
    workspace = Path(owner.paths.workspace_dir()).resolve()
    effective_beta_runtime_root = Path(
        beta_runtime_root if beta_runtime_root is not None else runtime.root
    ).resolve()
    store = ApplicationStore(state)
    application_id = application_id or release.project_id
    if release.release_digest != runtime.release_digest:
        raise ValueError("Data transition Candidate identity mismatch")
    binding_path = runtime.root / ".adaos/data-transition.json"
    identity = {"schema": "adaos.application.local_data_binding.v1", "application_id": application_id,
                "candidate_id": runtime.candidate_id, "release_digest": runtime.release_digest}
    with mutation_lock(binding_path.with_suffix(".lock")):
        if binding_path.exists():
            binding = json.loads(binding_path.read_text(encoding="utf-8"))
            if any(binding.get(key) != value for key, value in identity.items()):
                raise ValueError("Retained data transition binding changed")
            retained_request = str(
                (binding.get("data_transition") or {}).get("requested_source") or ""
            ).strip()
            if (
                requested_data_source
                and retained_request
                and retained_request != requested_data_source
            ):
                raise ValueError("Retained Beta data source decision changed")
            stable_digest = binding["stable_release_digest"]
        else:
            try:
                installed = store.get_installation(application_id)
            except FileNotFoundError:
                installed = None
            removed_tombstone = bool(installed and installed.status == "removed")
            if removed_tombstone:
                # A reviewed removal is the current local authority.  The
                # workspace lock can still carry its historical slot until a
                # later materialization commit; a new Trial must start from a
                # clean data identity instead of treating that slot as Stable.
                installed = None
            if installed and installed.status != "active":
                raise ValueError("Resolve the in-progress Application installation before data cutover")
            stable_digest = installed.installed_release_digest if installed else None
            workspace_lock_path = workspace / ".adaos/workspace.lock.json"
            workspace_lock = (
                load_workspace_lock(workspace_lock_path)
                if workspace_lock_path.is_file()
                else None
            )
            has_installed_slot = bool(
                workspace_lock
                and any(
                    slot.project_id == release.project_id
                    for slot in workspace_lock.slots
                )
            )
            if not installed and has_installed_slot and not removed_tombstone:
                raise ValueError(
                    "Reconcile the existing Workspace installation before preparing migrated Beta"
                )
            if stable_digest == runtime.release_digest:
                raise ValueError("Published Candidate has no retained migration binding; explicit recovery required")
            selected = store.read_application_runtime_channel(application_id).selected_edition
            selected_source = (selected.runtime_root_ref, selected.release_digest) if selected else None
            selected_beta = bool(
                selected_source
                and selected_source[0].startswith("trial:")
                and selected_source[0] != f"trial:{runtime.candidate_id}"
            )

            effective_request = requested_data_source
            if effective_request is None:
                effective_request = (
                    "continue_beta"
                    if preserve_selected_beta
                    else "stable_snapshot"
                    if stable_digest
                    else "empty"
                )
            retained_beta_source = None
            if effective_request == "continue_beta" and selected_beta:
                source_ref, source_digest = selected_source
                retained_beta_source = {
                    "runtime_root_ref": source_ref,
                    "release_digest": source_digest,
                }
                resolved_source = "beta_snapshot_forward"
            elif effective_request == "empty":
                if stable_digest or selected_beta:
                    raise ValueError(
                        "Empty Beta data is allowed only before the first Stable or retained Beta"
                    )
                resolved_source = "empty_initialization"
            else:
                if effective_request == "stable_snapshot" and not stable_digest:
                    raise ValueError(
                        "Stable snapshot data is unavailable; choose empty for the first release"
                    )
                resolved_source = (
                    "stable_snapshot_forward" if stable_digest else "empty_initialization"
                )
            binding = {
                **identity,
                "stable_release_digest": stable_digest,
                "data_transition": {
                    "schema": "adaos.application.beta_data_source.v1",
                    "requested_source": effective_request,
                    "resolved_source": resolved_source,
                    "copy_mode": "isolated_snapshot",
                },
                **({"beta_source": retained_beta_source} if retained_beta_source else {}),
            }
        stable = store.get_release(application_id, stable_digest).project_release if stable_digest else None
        beta_source = binding.get("beta_source")
        source_root = None
        source_release = None
        completed_beta = None
        if beta_source:
            from .runtime_transition import ApplicationRuntimeTransition
            from .trial_runtime import NativeTrialRuntime

            source_candidate_id = beta_source["runtime_root_ref"].removeprefix("trial:")
            transition = ApplicationRuntimeTransition(
                ApplicationRuntimeChannel(state, application_id)
            ).get(f"application-beta:{application_id}:{runtime.candidate_id}")
            if transition and transition.get("completed") and not transition.get("aborted"):
                # The current Beta already owns the migrated working data.
                # Its predecessor's executable workspace may have been retired;
                # only immutable metadata is needed to reproduce the exact
                # completed contract, never to execute or copy that source.
                from adaos.services.artifact_pipeline.trial_activation import trial_workspace_root

                source_envelope = store.get_release(application_id, beta_source["release_digest"])
                if (not beta_source["runtime_root_ref"].startswith("trial:")
                        or source_envelope.accepted_candidate_id != source_candidate_id):
                    raise ValueError("Beta upgrade source Candidate identity changed")
                source_root = trial_workspace_root(workspace, source_candidate_id).resolve()
                source_release = source_envelope.project_release
                completed_beta = transition
            else:
                source_runtime = NativeTrialRuntime._resolve_immutable(owner,
                    source_candidate_id, beta_source["release_digest"], for_data_recovery=True)
                source_root = source_runtime.root
                source_release = ProjectRelease.from_mapping(json.loads((source_root / ".adaos/releases" /
                    f"{source_runtime.release_digest.split(':')[1]}.json").read_text(encoding="utf-8"))).seal()
            if source_release.project_id != release.project_id:
                raise ValueError("Beta upgrade source belongs to another Application")
            if source_release.release_digest != beta_source["release_digest"]:
                raise ValueError("Beta upgrade source release digest mismatch")
        packages = ContentAddressedPackageStore(state / "artifact_pipeline/packages")
        active_lock_path = workspace / ".adaos/workspace.lock.json"
        active_lock = (
            load_workspace_lock(active_lock_path)
            if active_lock_path.is_file()
            else None
        )

        def shared_components(value):
            """Return exact package identities consumed without data ownership."""

            if value is None:
                return {}
            result = {
                item.key: item.package_digest
                for item in getattr(value, "resolved_dependencies", ())
            }
            if value.composition_lock is None:
                return result
            members = {item.ref: item for item in value.composition_lock.members}
            for package in value.components:
                member = members.get(package.key)
                if member is not None and member.lifecycle == "shared":
                    result[package.key] = package.digest
            return result

        def owned_skill_refs(value):
            """Read ownership from the sealed composition without opening packages."""

            if value is None:
                return set()
            if value.composition_lock is None:
                raise ValueError("Data transition requires exact composition ownership")
            members = {item.ref: item for item in value.composition_lock.members}
            return {
                package.key
                for package in value.components
                if package.kind == "skill"
                and members.get(package.key) is not None
                and members[package.key].lifecycle != "shared"
            }

        def skills(value, *, skip_refs=frozenset()):
            if value is None:
                return {}
            if value.composition_lock is None:
                raise ValueError("Data transition requires exact composition ownership")
            members = {item.ref: item for item in value.composition_lock.members}
            result = {}
            for package in value.components:
                if package.kind != "skill":
                    continue
                if package.key in skip_refs:
                    # An explicitly retained retirement has no executable or
                    # migration effect. Its private data remains where the
                    # predecessor owned it, so reopening an obsolete archive
                    # would add risk without contributing to the transition.
                    continue
                member = members.get(package.key)
                # Shared dependencies are materialized by the package resolver,
                # but their state authority belongs to another Application.
                # They must therefore remain outside this Application's data
                # transition instead of being treated as an unsupported owner.
                if member is None or member.lifecycle == "shared":
                    continue
                try:
                    archive, verified = packages.read_verified(package.digest)
                except FileNotFoundError:
                    # Data adoption needs both the exact previous Stable and
                    # target manifests. Requalify retained quarantine bytes at
                    # this explicit boundary before any data effects, including
                    # a predecessor excluded from the new release closure.
                    if packages.restore_quarantined(package.digest) is None:
                        raise
                    archive, verified = packages.read_verified(package.digest)
                if verified.ref != package:
                    raise ValueError("Data transition package identity mismatch")
                with ZipFile(BytesIO(archive)) as bundle:
                    manifest = yaml.safe_load(bundle.read("skill.yaml").decode("utf-8"))
                if not isinstance(manifest, dict):
                    raise ValueError("Data transition requires a skill manifest")
                result[package.key] = (package, manifest)
            return result

        retained_retirements = _retained_retired_components(release)
        target_owned_refs = owned_skill_refs(release)
        retained_relinquished = (
            retained_retirements
            .intersection(owned_skill_refs(stable))
            .difference(target_owned_refs)
        )
        previous = skills(stable, skip_refs=retained_relinquished)
        target = skills(release)
        legacy_rebindings = {
            str(item.get("skill_ref") or ""): item
            for item in legacy_cbs_shared_skill_rebindings(
                SimpleNamespace(packages=release.components),
                active_lock,
                packages,
            )
        }
        target_shared = shared_components(release)
        relinquished = previous.keys() - target.keys()
        unsafe_relinquished = []
        for ref in sorted(relinquished):
            if ref in retained_retirements:
                continue
            previous_package = previous[ref][0]
            target_digest = target_shared.get(ref)
            if target_digest == previous_package.digest:
                continue
            try:
                _archive, verified = packages.read_verified(target_digest)
                equivalent = (
                    verified.ref.kind == "skill"
                    and verified.ref.key == ref
                    and shared_skill_contract_fingerprint(
                        previous_package, packages
                    )
                    == shared_skill_contract_fingerprint(verified.ref, packages)
                )
            except Exception:
                equivalent = False
            if not equivalent:
                unsafe_relinquished.append(ref)
        if unsafe_relinquished:
            raise ValueError("Removing owned skill data requires an explicit retention/migration adapter")
        binding["retained_retired_components"] = sorted(retained_relinquished)
        shared_adoptions = {}
        for installation in store.list_installations():
            if installation.application_id == application_id or installation.status == "removed":
                continue
            for item in installation.component_refs:
                ref = item["component_ref"]
                if ref not in target:
                    continue
                if item["lifecycle"] == "bound":
                    raise ValueError("Owned skill is referenced by another installation; reconcile ownership before cutover")
                if ref in previous:
                    # An existing owner uses its own exact Stable data source.
                    # A recipient's historical package pin cannot redirect it.
                    # Activation separately admits current shared consumers;
                    # only new ownership needs shared-data adoption below.
                    continue
                active_package = next(
                    (
                        package
                        for package in (active_lock.components if active_lock else ())
                        if package.key == ref
                        and package.digest == item["package_digest"]
                    ),
                    None,
                )
                if active_package is None:
                    raise ValueError("Shared skill package is absent from the active Workspace lock")
                try:
                    archive, verified = packages.read_verified(active_package.digest)
                    if verified.ref != active_package:
                        raise ValueError("Shared skill package identity changed")
                    with ZipFile(BytesIO(archive)) as bundle:
                        active_manifest = yaml.safe_load(
                            bundle.read("skill.yaml").decode("utf-8")
                        )
                    if not isinstance(active_manifest, dict):
                        raise ValueError("Shared skill package has no valid manifest")
                    if active_package.digest != target[ref][0].digest:
                        legacy_proof = legacy_rebindings.get(ref)
                        legacy_equivalent = bool(
                            legacy_proof
                            and legacy_proof.get("active_package_digest")
                            == active_package.digest
                            and legacy_proof.get("candidate_package_digest")
                            == target[ref][0].digest
                        )
                        if not legacy_equivalent and (
                            shared_skill_contract_fingerprint(active_package, packages)
                            != shared_skill_contract_fingerprint(target[ref][0], packages)
                        ):
                            raise ValueError(
                                "Shared skill package differs from the proposed owner delivery"
                            )
                except (FileNotFoundError, KeyError, ValueError):
                    raise
                except Exception as exc:
                    raise ValueError(
                        "Shared skill package differs from the proposed owner delivery"
                    ) from exc
                shared_adoptions[ref] = (active_package, active_manifest)
        components = []
        retained_source_refs = (
            retained_retirements
            .intersection(owned_skill_refs(source_release))
            .difference(target.keys())
        )
        source_components = skills(source_release, skip_refs=retained_source_refs)
        if source_components.keys() - target.keys() - retained_retirements:
            raise ValueError("Beta upgrade removes owned components without a data retention contract")
        for ref, (package, manifest) in target.items():
            environment = SkillRuntimeEnvironment(skills_root=workspace / "skills", skill_name=package.artifact_id)
            old = previous.get(ref)
            beta_environment = SkillRuntimeEnvironment(
                skills_root=effective_beta_runtime_root / "skills",
                skill_name=package.artifact_id,
            )
            adopted_shared = shared_adoptions.get(ref) if old is None else None
            components.append(OwnedDataComponent(ref,
                environment.data_root(old[0].version) if old else (
                    environment.data_root(adopted_shared[0].version)
                    if adopted_shared else None
                ),
                beta_environment.data_root(package.version), environment.data_root(package.version),
                old[1] if old else (adopted_shared[1] if adopted_shared else {}), manifest,
                (SkillRuntimeEnvironment(skills_root=source_root / "skills", skill_name=package.artifact_id)
                    .data_root(source_components[ref][0].version)) if ref in source_components else None))
        lifecycle = LocalApplicationDataLifecycle(state_root=state, private_root=workspace.parent,
            application_id=application_id, candidate_id=runtime.candidate_id,
            release_digest=release.release_digest, stable_digest=stable_digest, components=tuple(components),
            beta_source_ref=(beta_source["runtime_root_ref"], beta_source["release_digest"]) if beta_source else None)
        lifecycle.beta_source_runtime_root = source_root
        lifecycle.beta_data_transition = dict(binding.get("data_transition") or {})
        if completed_beta is not None:
            from .runtime_transition import reviewed_source_channel
            intent = completed_beta.get("intent") or {}
            target = intent.get("target") or {}
            source_edition = reviewed_source_channel(application_id, intent).selected_edition
            snapshot = (completed_beta.get("receipts") or {}).get("snapshot_migrate_data") or {}
            if (intent.get("contract_digest") != lifecycle._contract()
                    or target.get("application_id") != application_id
                    or target.get("runtime_root_ref") != f"trial:{runtime.candidate_id}"
                    or target.get("release_digest") != release.release_digest
                    or source_edition is None
                    or (source_edition.runtime_root_ref, source_edition.release_digest) != lifecycle.beta_source_ref
                    or snapshot.get("ok") is not True
                    or snapshot.get("contract_digest") != lifecycle._contract()):
                raise ValueError("Completed Beta migration differs from the retained data binding")
        if persist_binding and not binding_path.exists():
            atomic_write_json(binding_path, binding)
        # Adopt legacy selections without changing their channel or revision.
        channel = ApplicationRuntimeChannel(state, application_id)
        if persist_binding and channel.read_snapshot() is None:
            legacy = store.read_application_runtime_channel(application_id).placements
            with channel._connection() as connection:
                channel._initialize(connection, legacy)
        return lifecycle


def reconcile_rejected_local_trial(owner, candidate_id: str, release_digest: str):
    """Finish local runtime compensation after authoritative Candidate rejection."""
    from dataclasses import replace

    from adaos.domain.artifact_release import ArtifactPackageRef, ProjectRelease, WorkspaceLock
    from adaos.services.applications.trial_runtime import NativeTrialRuntime
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    state = Path(owner.paths.state_dir()).resolve()
    workspace = Path(owner.paths.workspace_dir()).resolve()
    activation = TrialActivationStore(state / "artifact_pipeline/trial-activations").load(candidate_id)
    rollback = dict((activation or {}).get("rollback") or {})
    archive_value = str(rollback.get("archive") or "").strip()
    if not activation or activation.get("status") != "detached" or not archive_value:
        return {"ok": True, "status": "not_local_or_not_detached"}
    store = ApplicationStore(state)
    editions = store.list_selected_runtime_editions()
    expected_root = f"trial:{candidate_id}"
    has_exact_selection = any(
        item.runtime_root_ref == expected_root
        and item.release_digest == release_digest
        for item in editions
    )
    root = Path(archive_value).resolve()
    from adaos.services.artifact_pipeline.trial_activation import trial_rollback_workspace, trial_workspace_root
    if not has_exact_selection and not root.is_dir():
        # A superseded decision may be reconciled after its retained archive
        # has already expired. With no exact active selection and no archive,
        # there is no local effect left to compensate.
        return {
            "ok": True,
            "status": "superseded_runtime_selection",
            "candidate_id": candidate_id,
            "release_digest": release_digest,
        }
    from .private_storage import load_candidate_storage
    placement = load_candidate_storage(workspace.parent, candidate_id,
                                      release_digest=release_digest)
    if placement:
        expected_archive = trial_rollback_workspace(workspace, state / 'artifact_pipeline', candidate_id,
                                                   str(activation.get('trial_id') or '')).resolve()
        archive_allowed = root == expected_archive
    else:
        archive_allowed = root.is_relative_to((state / 'artifact_pipeline/trial-rollbacks').resolve())
    if not root.is_dir() or not archive_allowed:
        raise ValueError("Rejected Trial archive is outside the retained recovery root")
    binding = root / ".adaos/data-transition.json"
    if not binding.is_file():
        return {"ok": True, "status": "no_local_data_transition"}
    release_path = root / ".adaos/releases" / f"{release_digest.split(':')[-1]}.json"
    release = ProjectRelease.from_mapping(json.loads(release_path.read_text(encoding="utf-8"))).seal()
    if release.release_digest != release_digest:
        raise ValueError("Rejected Trial release identity changed")
    packages = tuple(ArtifactPackageRef.from_mapping(item) for item in activation.get("package_refs") or [])
    original_root = Path(str((activation.get("runtime_binding") or {}).get("path") or "")).resolve()
    expected_trial_root = trial_workspace_root(workspace, candidate_id).resolve()
    if original_root != expected_trial_root:
        raise ValueError("Rejected Trial retained a different original runtime root")
    runtime = NativeTrialRuntime(owner, candidate_id, release_digest, root, packages,
                                 project_id=release.project_id)
    # The archive is the immutable evidence source, while the completed
    # transition contract was sealed against the original Trial paths.  Build
    # the lifecycle with that original path identity so rejection can verify
    # the retained journal after Windows has detached/moved the live tree.
    lifecycle = bind_local_data_lifecycle(
        owner,
        runtime,
        release,
        beta_runtime_root=original_root,
    )
    lifecycle = LocalApplicationDataLifecycle(
        state_root=lifecycle.state,
        private_root=lifecycle.private,
        application_id=lifecycle.application_id,
        candidate_id=lifecycle.candidate_id,
        release_digest=lifecycle.release_digest,
        stable_digest=lifecycle.stable_digest,
        components=lifecycle.components,
        beta_source_ref=lifecycle.beta_source_ref,
    )
    webspace_id = str((activation.get("target") or {}).get("webspace_id") or "").strip()
    if not webspace_id:
        raise ValueError("Rejected Trial has no production Webspace identity")
    metadata = workspace / ".adaos"

    def verify(_key):
        if lifecycle.beta_source_ref:
            NativeTrialRuntime._resolve_immutable(owner, lifecycle.beta_source_ref[0].split(":", 1)[1],
                lifecycle.beta_source_ref[1])
            return {"ok": True, "release_digest": lifecycle.beta_source_ref[1]}
        lock = WorkspaceLock.from_mapping(json.loads((metadata / "workspace.lock.json").read_text(encoding="utf-8")))
        slots = [slot for slot in lock.slots if slot.project_id == release.project_id]
        store = ApplicationStore(state)
        if lifecycle.stable_digest:
            installation = store.get_installation(release.project_id)
            if (installation.status != "active"
                    or installation.installed_release_digest != lifecycle.stable_digest
                    or len(slots) != 1 or slots[0].release_digest != lifecycle.stable_digest):
                raise ValueError("Stable code/installation changed during Trial rejection")
        elif slots:
            raise ValueError("Workspace installation appeared during Trial rejection")
        return {"ok": True, "release_digest": lifecycle.stable_digest}

    from .runtime_transition import ApplicationRuntimeTransition

    operation_id = f"application-beta:{release.project_id}:{candidate_id}"
    transition = ApplicationRuntimeTransition(lifecycle.channel).get(operation_id)
    if transition is not None and not transition["completed"]:
        # Preparation can fail before RuntimeSelection ever points at Trial.
        # Candidate rejection archives the immutable runtime, but the retained
        # data journal must still be cancelled against the unchanged Stable
        # source or it will correctly fence every later Candidate.
        result = lifecycle.abort_beta_preparation(
            verify_source=verify,
            source_guard=lambda: mutation_lock(
                metadata / ".workspace-writer.lock", timeout_s=30
            ),
        )
        return {
            "ok": True,
            "status": "aborted_failed_preparation",
            "operation_id": result["operation_id"],
        }

    current_cut = store.read_application_runtime_channel(lifecycle.application_id)
    edition = current_cut.selected_edition
    if edition is None or (edition.runtime_root_ref, edition.release_digest) != (expected_root, release_digest):
        # Candidate decisions and runtime placement are separate durable
        # authorities. A newer Beta may replace this Candidate before its
        # workflow projection resumes; rejecting the stale Candidate must not
        # roll back that newer selection. An unfinished journal is handled
        # above even though preparation has not selected Trial yet.
        return {
            "ok": True,
            "status": "superseded_runtime_selection",
            "candidate_id": candidate_id,
            "release_digest": release_digest,
        }

    retained_rejection = ApplicationRuntimeTransition(lifecycle.channel).get(operation_id + ":rejected")
    reviewed_cut = (None if retained_rejection and "expected_channel" not in retained_rejection["intent"]
                    else current_cut.review_payload())
    result = lifecycle.reject_beta(
        webspace_id=webspace_id,
        verify_source=verify,
        source_guard=lambda: mutation_lock(metadata / ".workspace-writer.lock", timeout_s=30),
        # Opening another host may add an exact Candidate placement after
        # preparation. Review the current complete channel; the transition
        # coordinator still rejects another release or any concurrent change.
        expected_current=tuple(sorted(current_cut.placements, key=lambda item: item.webspace_id)),
        expected_current_channel=reviewed_cut,
    )
    return {
        "ok": True,
        "status": "rejected",
        "operation_id": result["operation_id"],
        "restored_selections": list(result["intent"]["restored"]),
    }


def promote_with_local_data(owner, candidate_id, promote, *, prepare=None):
    """Run native publication inside an admitted local Beta data transaction.

    Called by the Root service so Builder Web, chat, SDK and CLI share the same
    boundary. Legacy/unplaced Candidates retain their existing publication path;
    a selected legacy Trial with mutable data cannot silently discard that data.
    """
    from adaos.domain.artifact_release import ProjectRelease, WorkspaceLock
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore, trial_workspace_root
    from adaos.services.policy.skill_capabilities import require_skill_capability
    from .runtime_channel import RuntimeChannelConflict
    from .runtime_transition import ApplicationRuntimeTransition
    from .service import ApplicationService
    from .trial_runtime import NativeTrialRuntime

    state = Path(owner.paths.state_dir()).resolve()
    workspace = Path(owner.paths.workspace_dir()).resolve()
    activation = TrialActivationStore(state / "artifact_pipeline/trial-activations").load(candidate_id)
    root = trial_workspace_root(workspace, candidate_id).resolve()
    binding = root / ".adaos/data-transition.json"
    if not binding.exists():
        if activation:
            store = ApplicationStore(state)
            channels, _ = store.runtime_channel_catalog_snapshot(include_pending=False)
            selected = next((cut for cut in channels if cut.selected_edition
                             and cut.selected_edition.runtime_root_ref == f"trial:{candidate_id}"), None)
            if selected and (not selected.placements or any(path.is_file() for path in (root / "skills/.runtime").glob("*/v*/data/**/*"))):
                raise ValueError("Selected legacy Trial data has no migration evidence; explicit data recovery required")
        return promote()
    if not activation or activation.get("status") != "completed":
        raise ValueError("Local Beta data adoption requires the exact accepted Candidate")
    runtime = NativeTrialRuntime.resolve(owner, candidate_id, activation["candidate_ref"]["release_digest"])
    release_path = root / ".adaos/releases" / (runtime.release_digest.split(":")[1] + ".json")
    release = ProjectRelease.from_mapping(json.loads(release_path.read_text(encoding="utf-8"))).seal()
    service = ApplicationService(ApplicationStore(state))
    application = service.store.get_application(release.project_id)
    config = owner.config
    subnet = str(config.subnet_id_value if hasattr(config, "subnet_id_value") else config.subnet_id)
    subnet = subnet if subnet.startswith("subnet:") else f"subnet:{subnet}"
    if application.publisher_ref.lower() != subnet.lower():
        raise ValueError("Only the local publisher may adopt local Beta data")
    if getattr(owner.skill_ctx.get(), "name", None):
        require_skill_capability(owner, "applications.publish")
    lifecycle = bind_local_data_lifecycle(owner, runtime, release)
    lifecycle.select_stable_attempt()
    result_path = lifecycle.stable_recovery / "publication-result.json"
    webspace_id = str(
        (activation.get("target") or {}).get("webspace_id") or ""
    ).strip()
    prior_transition = ApplicationRuntimeTransition(lifecycle.channel).get(
        lifecycle.stable_operation_id
    )
    if prior_transition:
        webspace_id = prior_transition["intent"]["target"].get("webspace_id")
    if prior_transition and prior_transition.get("completed"):
        result = ApplicationRecoveryStorage(lifecycle.private).replay_document(result_path)
        if result is None:
            raise RuntimeChannelConflict(
                "Completed Stable adoption has no publication result"
            )

        def reject_duplicate_publication(_key):
            raise RuntimeChannelConflict(
                "Completed Stable adoption attempted publication again"
            )

        transition = lifecycle.accept_beta(
            webspace_id=webspace_id,
            publish=reject_duplicate_publication,
        )
        return {
            **result,
            "data_transition": transition,
            "drain": {
                "ok": True,
                "status": "already_completed",
                "receipts": [],
            },
        }
    cut = lifecycle.channel.read_snapshot()
    selections = cut.placements if cut else ()
    edition = cut.selected_edition if cut else None
    if not prior_transition and not selections:
        webspace_id = None
    elif not prior_transition and all(item.webspace_id != webspace_id for item in selections):
        # The original placement may have been removed since the Trial was prepared.
        webspace_id = min(item.webspace_id for item in selections)
    if (edition is None or edition.source != "local_trial" or edition.runtime_root_ref != f"trial:{candidate_id}"
            or edition.release_digest != release.release_digest
            or (webspace_id is None and selections)
            or (webspace_id is not None and cut.placement(webspace_id) is None)):
        # Validate the exact reviewed Beta before drain, runtime preparation,
        # data snapshots or publication.  The transition coordinator repeats
        # this fence under its mutation lock; this early check prevents a
        # legacy artifact-only Trial from creating executable/data effects
        # before the authoritative Application channel rejects it.
        raise RuntimeChannelConflict("Accept only the exact selected Beta")
    from .publication_attempts import current_publication_channel_review
    reviewed = current_publication_channel_review(lifecycle.application_id, candidate_id)
    if reviewed is not None and not cut.matches_review(reviewed.placements, reviewed.review_payload()):
        raise RuntimeChannelConflict("Reviewed Application channel changed before data cutover")
    if prior_transition is None:
        lifecycle.verify_stable_adoption_preflight()
        if prepare is not None:
            prepare()

    def publish(_key):
        from .native_data_adoption import adopted_native_data
        lifecycle.verify_or_restore_missing_stable_data()
        with adopted_native_data(lifecycle.components):
            result = promote()
        if not result.get("ok") or result.get("error") or result.get("status") == "stale":
            raise ValueError("Native publication is not verified; data and runtime remain fenced")
        metadata_root = workspace / ".adaos"
        with mutation_lock(metadata_root / ".workspace-writer.lock", timeout_s=30):
            lock = WorkspaceLock.from_mapping(json.loads((metadata_root / "workspace.lock.json").read_text(encoding="utf-8")))
            installation = service.reconcile_workspace_installation(application.application_id, runtime.release_digest, lock)
        atomic_write_json(result_path, result)
        return {"ok": True, "release_digest": runtime.release_digest, "installation_revision": installation.revision}

    drain_started = False
    drained = None

    def drain():
        nonlocal drain_started, drained
        drain_started = True
        drained = _invoke_trial_lifecycle(runtime, lifecycle, "drain", reason="application_stable_cutover")

    try:
        transition = lifecycle.accept_beta(
            webspace_id=webspace_id,
            publish=publish,
            prepare_core_state=lambda key: _prepare_core_owned_state(owner, lifecycle, key),
            drain=drain,
        )
    except BaseException:
        if drain_started:
            try:
                _invoke_trial_lifecycle(runtime, lifecycle, "rehydrate", reason="application_stable_cutover_failed")
            except Exception:
                _LOG.warning("Trial rehydration after failed cutover did not complete candidate=%s", candidate_id, exc_info=True)
        raise
    result = json.loads(result_path.read_text(encoding="utf-8"))
    return {**result, "data_transition": transition, "drain": drained}


def _prepare_core_owned_state(owner, lifecycle, operation_key):
    from adaos.services.ai.legacy_state_retirement import retire_adopted_legacy_state
    from adaos.services.drive_download_adoption import adopt_application_downloads

    adopted = adopt_application_downloads(owner, lifecycle)
    if adopted.get("ok") is not True:
        return adopted
    return retire_adopted_legacy_state(owner, lifecycle, operation_key=operation_key)
