from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

import yaml
from packaging.version import InvalidVersion, Version

from adaos.domain.artifact_release import (
    ArtifactPackageRef,
    ArtifactSourceRef,
    ProjectRelease,
    StableSubscription,
    WorkspaceLock,
    canonical_payload_digest,
)
from adaos.services.artifact_pipeline.activation import (
    ActivationError,
    ActivationResult,
    WorkspaceActivationManager,
)
from adaos.services.artifact_pipeline.attestation_publication import (
    ArtifactAttestationPublisher,
    AttestationPublicationResult,
    AttestationPublicationUncertain,
)
from adaos.services.artifact_pipeline.attestation_sets import ReleaseAttestationSet
from adaos.services.artifact_pipeline.attestations import ArtifactAttestationAdmission
from adaos.services.artifact_pipeline.candidates import (
    CandidateRecord,
    CandidateStore,
    assert_promotable,
    assess_freshness,
    begin_trial,
    candidate_from_release,
    complete_trial,
    mark_stale,
    record_validation,
)
from adaos.services.artifact_pipeline.channels import (
    ChannelPointer,
    ReleaseRepository,
    SubscriptionStore,
)
from adaos.services.artifact_pipeline.packages import (
    BuiltArtifactPackage,
    ContentAddressedPackageStore,
    PackageVerificationError,
    artifact_source_snapshot,
    build_artifact_package,
    _assert_publishable_file,
)
from adaos.services.artifact_pipeline.project_build import (
    build_workspace_project_release,
    review_project_composition,
)
from adaos.services.artifact_pipeline.releases import (
    DependencyRequirement,
    PackageCatalog,
    ReleasePlan,
    build_project_release,
    parse_artifact_requirements,
)
from adaos.services.artifact_pipeline.reconciliation import (
    RegistryReconciliationPlan,
    WorkspaceRegistryReconciler,
)
from adaos.services.artifact_pipeline.recovery import (
    RemoteRegistryRecoveryManager,
    RemoteRegistryRecoveryPlan,
)
from adaos.services.artifact_pipeline.storage import (
    MutationLockTimeout,
    atomic_write_json,
    atomic_write_bytes,
    mutation_lock,
    replace_with_retry,
)
from adaos.services.artifact_pipeline.source_checkpoints import CandidateSourceCheckpoints
from adaos.services.artifact_pipeline.trial_activation import (
    TRIAL_WORKSPACE_LAYOUT_SCHEMA,
    TrialActivationError,
    TrialActivationStore,
    TrialWorkspaceLayout,
    build_trial_activation,
    ensure_trial_workspace_shape,
    load_workspace_lock,
    unresolved_shared_skill_conflicts,
)
from adaos.services.conversational_pipeline import compile_conversational_package
from adaos.services.workflow_artifacts import load_manifest_bound_workflow
from adaos.services.workflow_metrics import (
    workflow_metrics_evidence,
    workflow_metrics_report,
)
from adaos.services.workspace_registry import (
    set_workspace_registry_channel,
    upsert_workspace_registry_entry,
)
from adaos.services.skill.setup_plan import publication_setup_evidence


PUSHED_SOURCE_SCHEMA = "adaos.artifact.pushed_source.v1"
REBASE_PLAN_SCHEMA = "adaos.artifact.rebase_plan.v1"
PROMOTION_OPERATION_SCHEMA = "adaos.artifact.promotion_operation.v1"
_DEVELOPMENT_SOURCE_ROOTS = ("tests",)
_PROJECT_PUBLIC_DOCUMENTS = ("README.md",)
_DEVELOPMENT_SOURCE_IGNORE = shutil.ignore_patterns(
    "__pycache__",
    ".pytest_cache",
    "*.pyc",
    "*.pyo",
)
_DEVELOPMENT_SOURCE_TEXT_SUFFIXES = {
    ".json",
    ".md",
    ".py",
    ".toml",
    ".txt",
    ".yaml",
    ".yml",
}


def _active_project_release(
    active_lock: WorkspaceLock | None,
    project_id: str,
    release_cache: Any,
) -> ProjectRelease | None:
    """Load the exact ProjectRelease pinned by the project's active slot."""

    if active_lock is None:
        return None
    for slot in active_lock.slots:
        if slot.project_id != project_id:
            continue
        try:
            return release_cache.get_release(
                slot.project_id,
                slot.release_digest,
            ).release
        except Exception:
            # Missing local release evidence must fail closed.
            return None
    return None


def _canonical_development_source_bytes(path: Path) -> bytes:
    data = path.read_bytes()
    if path.suffix.lower() in _DEVELOPMENT_SOURCE_TEXT_SUFFIXES:
        data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return data


def _normalize_development_source_tree(root: Path) -> None:
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        if path.suffix.lower() not in _DEVELOPMENT_SOURCE_TEXT_SUFFIXES:
            continue
        canonical = _canonical_development_source_bytes(path)
        if canonical != path.read_bytes():
            atomic_write_bytes(path, canonical)


class PublicationError(RuntimeError):
    pass


def read_candidate_promotion(path: Path, candidate_id: str) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise PublicationError(f"cannot read promotion operation: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema") != PROMOTION_OPERATION_SCHEMA:
        raise PublicationError("unsupported promotion operation")
    if payload.get("candidate_id") != candidate_id:
        raise PublicationError("promotion operation belongs to another candidate")
    return payload


def workspace_apply_evidence(candidate: CandidateRecord, lock: WorkspaceLock, operation_id: str,
                             activation_receipt: Mapping[str, Any], permission: Mapping[str, Any]) -> dict[str, Any]:
    """Project the original activation and approval evidence for a Workspace release."""
    trial = next((item for item in reversed(candidate.trials) if item.status == "accepted"), None)
    observations = [dict(item) for item in trial.observations] if trial is not None else []
    actor = str(permission.get("actor") or "").strip() or next(
        (str(item.get("actor") or item.get("actor_id") or "").strip() for item in observations
         if str(item.get("actor") or item.get("actor_id") or "").strip()),
        "builder.user",
    )
    slot = next((item.slot_id for item in lock.slots if item.project_id == candidate.project_id),
                f"workspace-lock:{lock.lock_revision}")
    return {
        "draft_ref": {"draft_id": f"candidate:{candidate.candidate_id}", "revision": candidate.source_ref.revision},
        "validation_evidence": [dict(item) for item in candidate.validation_evidence],
        "approval": {
            "approval_id": str(permission.get("approval_id") or f"candidate:{candidate.candidate_id}:approval"),
            "actor_id": actor,
            "actor_type": str(permission.get("actor_type") or "user"),
            "approved_at": candidate.updated_at,
            "policy_evidence": [{"kind": "publication_permission", "approved": permission.get("approved") is True,
                                 "actor": actor}, *observations],
        },
        "activation": {
            "operation_id": operation_id,
            "runtime_slot": slot,
            "health_receipt": dict(activation_receipt.get("health_receipt") or {}),
            "reload_receipt": dict(activation_receipt.get("reload_receipt") or {}),
            "workspace_lock_digest": lock.to_dict()["lock_digest"],
        },
        "rollback": {"mode": "workspace_lock_restore", "operation_ref": operation_id},
    }


def promotion_is_only_preparation(operation: Mapping[str, Any], release_digest: str) -> bool:
    """The owner has recorded no Stable pointer or Workspace cutover attempt."""
    receipts = operation.get("receipts")
    return (operation.get("release_digest") == release_digest
            and operation.get("stable_cutover_started") is False
            and operation.get("status") in {"running", "paused", "prepared"}
            and isinstance(receipts, Mapping) and set(receipts) <= {
                "admitted", "reviewed_genesis_base_admission", "workflow_admitted",
                "attestations_published", "attestations_bound", "development_sources_prepared",
            })


class TrialPermissionReviewRequired(PublicationError):
    """A deterministic Trial rejection before remote release publication."""

    code = "trial_permission_approval_required"

    def __init__(self, introduced, *, review=None):
        self.requirements = tuple(introduced)
        self.review = review
        super().__init__("Trial introduces permissions and requires an explicit approved permission decision")


def _read_public_project_document(root: Path, name: str) -> bytes | None:
    if name not in _PROJECT_PUBLIC_DOCUMENTS:
        raise PublicationError("unsupported public Project document")
    path = root / name
    if path.is_symlink() or path.resolve().parent != root.resolve():
        raise PublicationError("public Project document must not be a link")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > 131072:
        raise PublicationError("public Project document exceeds 128 KiB or is not a file")
    with path.open("rb") as handle:
        raw = handle.read(131073)
    if len(raw) > 131072:
        raise PublicationError("public Project document exceeds 128 KiB")
    try:
        raw.decode("utf-8-sig")
    except UnicodeError as exc:
        raise PublicationError("public Project document must be UTF-8") from exc
    _assert_publishable_file(name, raw, error_type=PublicationError)
    return raw


class PublicationStaleError(PublicationError):
    def __init__(self, plan: "CandidateRebasePlan") -> None:
        super().__init__(
            f"candidate is stale: {plan.stale_reason}; recreate DEV on the target base and reapply its bounded changes"
        )
        self.plan = plan


class PublicationRemote(Protocol):
    def put_release(self, plan: ReleasePlan, archives: Mapping[str, bytes]) -> None: ...

    def get_release(self, project_id: str, release_digest: str) -> ReleasePlan: ...

    def put_release_attestation_set(
        self,
        attestation_set: ReleaseAttestationSet,
    ) -> ReleaseAttestationSet: ...

    def get_release_attestation_set(
        self,
        project_id: str,
        release_digest: str,
    ) -> ReleaseAttestationSet: ...

    def set_channel(
        self,
        plan: ReleasePlan,
        channel: str = "stable",
        *,
        expected_release_digest: str | None,
    ) -> ChannelPointer: ...

    def get_channel(self, project_id: str, channel: str = "stable") -> ChannelPointer: ...

    def fetch_package(self, package: ArtifactPackageRef) -> bytes: ...

    def tree_revision(self, source_ref: ArtifactSourceRef) -> str: ...


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _source_tree(value: Any, *, required: bool = False) -> str | None:
    tree = str(value or "").strip().lower()
    if not tree and not required:
        return None
    if len(tree) not in {40, 64} or any(char not in "0123456789abcdef" for char in tree):
        raise PublicationError("source tree must be an immutable Git object id")
    return tree


@dataclass(frozen=True, slots=True)
class PushedSourceRecord:
    kind: str
    artifact_id: str
    source_ref: ArtifactSourceRef
    package: ArtifactPackageRef
    pushed_at: str
    change_ids: tuple[str, ...] = ()
    source_tree: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "schema": PUSHED_SOURCE_SCHEMA,
            "kind": self.kind,
            "artifact_id": self.artifact_id,
            "source_ref": self.source_ref.to_dict(),
            "package": self.package.to_dict(),
            "pushed_at": self.pushed_at,
            "change_ids": list(self.change_ids),
        }
        if self.source_tree:
            payload["source_tree"] = self.source_tree
        return payload

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "PushedSourceRecord":
        source = value.get("source_ref")
        package = value.get("package")
        if not isinstance(source, Mapping) or not isinstance(package, Mapping):
            raise PublicationError("pushed source record is missing package/source identity")
        return cls(
            kind=str(value.get("kind") or ""),
            artifact_id=str(value.get("artifact_id") or ""),
            source_ref=ArtifactSourceRef.from_mapping(source),
            package=ArtifactPackageRef.from_mapping(package),
            pushed_at=str(value.get("pushed_at") or ""),
            change_ids=tuple(
                sorted(
                    {
                        str(item).strip()
                        for item in value.get("change_ids") or ()
                        if str(item).strip()
                    }
                )
            ),
            source_tree=_source_tree(value.get("source_tree")),
        )


@dataclass(frozen=True, slots=True)
class CandidateRebasePlan:
    candidate_id: str
    project_id: str
    stale_reason: str
    change_ids: tuple[str, ...]
    previous_base_release: str
    previous_base_digest: str
    target_base_release: str
    target_base_digest: str
    target_source_ref: ArtifactSourceRef
    path_scope: tuple[str, ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": REBASE_PLAN_SCHEMA,
            "candidate_id": self.candidate_id,
            "project_id": self.project_id,
            "stale_reason": self.stale_reason,
            "change_ids": list(self.change_ids),
            "previous_base_release": self.previous_base_release,
            "previous_base_digest": self.previous_base_digest,
            "target_base_release": self.target_base_release,
            "target_base_digest": self.target_base_digest,
            "target_source_ref": self.target_source_ref.to_dict(),
            "path_scope": list(self.path_scope),
            "action": "recreate_dev_and_reapply",
            "requires_new_validation": True,
            "requires_new_trial": True,
            "created_at": self.created_at,
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CandidateRebasePlan":
        source = value.get("target_source_ref")
        if not isinstance(source, Mapping):
            raise PublicationError("rebase plan is missing its exact target source")
        return cls(
            candidate_id=str(value.get("candidate_id") or ""),
            project_id=str(value.get("project_id") or ""),
            stale_reason=str(value.get("stale_reason") or ""),
            change_ids=tuple(str(item) for item in value.get("change_ids") or ()),
            previous_base_release=str(value.get("previous_base_release") or ""),
            previous_base_digest=str(value.get("previous_base_digest") or ""),
            target_base_release=str(value.get("target_base_release") or ""),
            target_base_digest=str(value.get("target_base_digest") or ""),
            target_source_ref=ArtifactSourceRef.from_mapping(source),
            path_scope=tuple(str(item) for item in value.get("path_scope") or ()),
            created_at=str(value.get("created_at") or ""),
        )


@dataclass(frozen=True, slots=True)
class PreparedCandidate:
    candidate: CandidateRecord
    plan: ReleasePlan
    trial_workspace: Path
    trial_activation: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class PromotionResult:
    candidate: CandidateRecord
    plan: ReleasePlan
    pointer: ChannelPointer
    activation: ActivationResult
    subscription: StableSubscription


@dataclass(frozen=True, slots=True)
class SubscriptionUpdateNotice:
    subscription: StableSubscription
    pointer: ChannelPointer
    available: bool
    activation_allowed: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "subscription": self.subscription.to_dict(),
            "pointer": self.pointer.to_dict(),
            "available": self.available,
            "activation_allowed": self.activation_allowed,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class SubscriptionUpdateResult:
    subscription: StableSubscription
    pointer: ChannelPointer
    plan: ReleasePlan
    activation: ActivationResult


@dataclass(frozen=True, slots=True)
class SubscriptionUpdatePlan:
    notice: SubscriptionUpdateNotice
    release_plan: ReleasePlan
    activation_plan: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": "adaos.artifact.subscription_update_plan.v1",
            "notice": self.notice.to_dict(),
            "activation": dict(self.activation_plan),
        }
        payload["plan_digest"] = canonical_payload_digest(payload)
        return payload

    @property
    def plan_digest(self) -> str:
        return str(self.to_dict()["plan_digest"])


class ArtifactPublicationService:
    def __init__(
        self,
        *,
        state_root: Path,
        workspace_root: Path,
        remote: PublicationRemote,
        attestation_publisher: ArtifactAttestationPublisher | None = None,
        attestation_admission: ArtifactAttestationAdmission | None = None,
        source_checkpoint_publisher: Callable[..., Mapping[str, Any]] | None = None,
        source_checkpoint_reader: Callable[[CandidateRecord], Mapping[str, bytes] | None] | None = None,
        reviewed_base_admission: Callable[[CandidateRecord, ProjectRelease | None], Mapping[str, Any] | None] | None = None,
        preflight_portable_contracts: Callable[[ReleasePlan, ContentAddressedPackageStore], None] | None = None,
        migrate_legacy_layouts: bool = True,
        source_branch: str = "main",
    ) -> None:
        self.state_root = Path(state_root).expanduser().resolve()
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.remote = remote
        self.attestation_publisher = attestation_publisher
        self.attestation_admission = attestation_admission
        self.reviewed_base_admission = reviewed_base_admission
        self.preflight_portable_contracts = preflight_portable_contracts
        self.package_store = ContentAddressedPackageStore(self.state_root / "packages")
        self.source_checkpoints = CandidateSourceCheckpoints(self.state_root, self.package_store,
            source_checkpoint_publisher, source_checkpoint_reader)
        self.release_cache = ReleaseRepository(self.state_root / "release-cache", source_branch=source_branch)
        self.candidate_store = CandidateStore(self.state_root / "candidates")
        self.trial_activations = TrialActivationStore(
            self.state_root / "trial-activations"
        )
        self.trial_workspaces = TrialWorkspaceLayout(
            workspace_root=self.workspace_root,
            state_root=self.state_root,
        )
        if migrate_legacy_layouts:
            self._migrate_legacy_trial_layouts()
        self.subscriptions = SubscriptionStore(self.workspace_root / ".adaos" / "subscriptions.json")
        self.registry_reconciler = WorkspaceRegistryReconciler(
            state_root=self.state_root,
            workspace_root=self.workspace_root,
            remote=self.remote,
        )
        self.remote_registry_recovery = RemoteRegistryRecoveryManager(
            state_root=self.state_root,
            workspace_root=self.workspace_root,
            remote=self.remote,
        )

    def _migrate_legacy_trial_layouts(self) -> None:
        try:
            migrations = self.trial_workspaces.migrate_all()
            migrations_by_candidate = {
                str(item.get("candidate_id") or "").strip(): item
                for item in migrations
                if str(item.get("candidate_id") or "").strip()
            }
            for activation in self.trial_activations.list_all():
                candidate_ref = (
                    activation.get("candidate_ref")
                    if isinstance(activation.get("candidate_ref"), Mapping)
                    else {}
                )
                candidate_id = str(candidate_ref.get("candidate_id") or "").strip()
                if not candidate_id:
                    continue
                migration = migrations_by_candidate.get(candidate_id)
                if migration is None:
                    migration = self.trial_workspaces.load_receipt(candidate_id)
                if not isinstance(migration, Mapping):
                    continue
                canonical = self.trial_workspaces.canonical(candidate_id)
                if (
                    str(migration.get("status") or "") != "completed"
                    or not canonical.is_dir()
                    or Path(str(migration.get("canonical_path") or "")).resolve()
                    != canonical
                ):
                    continue
                binding = (
                    dict(activation.get("runtime_binding") or {})
                    if isinstance(activation.get("runtime_binding"), Mapping)
                    else {}
                )
                expected_binding = {
                    **binding,
                    "kind": "isolated_trial_workspace",
                    "path": str(canonical),
                    "channel": "beta",
                    "authority": "immutable_candidate",
                    "layout_schema": TRIAL_WORKSPACE_LAYOUT_SCHEMA,
                }
                if (
                    binding != expected_binding
                    or activation.get("layout_migration") != migration
                ):
                    self.trial_activations.update(
                        candidate_id,
                        runtime_binding=expected_binding,
                        layout_migration=dict(migration),
                    )
        except TrialActivationError as exc:
            raise PublicationError(str(exc)) from exc

    def _trial_workspace(self, candidate_id: str, *, release=None) -> Path:
        try:
            if release is not None:
                from adaos.services.applications.private_storage import enroll_candidate_storage
                enroll_candidate_storage(self.workspace_root.parent, candidate_id, release,
                                         workspace_root=self.workspace_root)
            return self.trial_workspaces.ensure_for_activation(candidate_id, self.trial_activations)
        except TrialActivationError as exc:
            raise PublicationError(str(exc)) from exc

    def _candidate_development_source_root(self, candidate_id: str) -> Path:
        return (
            self.state_root
            / "candidate-development-sources"
            / self.candidate_store.path(candidate_id).stem
        )

    def _candidate_verification_source_ref(
        self,
        candidate: CandidateRecord,
        plan: ReleasePlan,
    ) -> ArtifactSourceRef:
        del plan
        from .legacy_project_source import is_legacy_project_source
        if is_legacy_project_source(candidate):
            checkpoint = self.source_checkpoints.receipt(candidate)
            if checkpoint and checkpoint.get('custody') == 'retained_legacy_project_source':
                return ArtifactSourceRef.from_mapping(checkpoint['source_ref'])
        verification_source_ref = candidate.verification_source_ref
        if verification_source_ref is None:
            source_scope = candidate.source_ref.path_scope
            aggregate_source = bool(
                len(source_scope) == 1
                and source_scope[0]
                .replace("\\", "/")
                .strip("/")
                .startswith("projects/")
            )
            if aggregate_source:
                raise PublicationError(
                    "Project candidate requires an explicit component verification source ref"
                )
            verification_source_ref = candidate.source_ref
        verification_scope = verification_source_ref.path_scope
        aggregate_project_ref = bool(
            len(verification_scope) == 1
            and verification_scope[0].replace("\\", "/").strip("/").startswith(
                "projects/"
            )
        )
        if aggregate_project_ref:
            raise PublicationError(
                "Project candidate verification source ref must identify one component"
            )
        if verification_source_ref.forge == "content-addressed-dev":
            checkpoint = self.source_checkpoints.receipt(candidate)
            if checkpoint is not None:
                return ArtifactSourceRef.from_mapping(checkpoint["source_ref"])
        return verification_source_ref

    @staticmethod
    def _development_source_manifest(root: Path) -> dict[str, Any]:
        files = []
        for path in sorted(item for item in root.rglob("*") if item.is_file()):
            relative = path.relative_to(root).as_posix()
            relative_parts = Path(relative).parts
            if (
                "__pycache__" in relative_parts
                or ".pytest_cache" in relative_parts
                or path.suffix.lower() in {".pyc", ".pyo"}
            ):
                continue
            data = _canonical_development_source_bytes(path)
            files.append(
                {
                    "path": relative,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "bytes": len(data),
                }
            )
        payload: dict[str, Any] = {
            "schema": "adaos.artifact.development_source_snapshot.v1",
            "files": files,
        }
        payload["digest"] = canonical_payload_digest(payload)
        return payload

    def _snapshot_candidate_development_sources(
        self,
        candidate_id: str,
        artifact_dir: Path,
    ) -> dict[str, Any]:
        target = self._candidate_development_source_root(candidate_id)
        if target.is_dir():
            return self._development_source_manifest(target)
        staging = target.with_name(f".{target.name}.staging")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=False)
        try:
            for name in _DEVELOPMENT_SOURCE_ROOTS:
                source = Path(artifact_dir).resolve() / name
                if source.is_dir():
                    shutil.copytree(
                        source,
                        staging / name,
                        ignore=_DEVELOPMENT_SOURCE_IGNORE,
                    )
                    _normalize_development_source_tree(staging / name)
            target.parent.mkdir(parents=True, exist_ok=True)
            replace_with_retry(staging, target)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return self._development_source_manifest(target)

    def _snapshot_project_candidate_development_sources(
        self,
        candidate_id: str,
        *,
        project_id: str,
        project_dir: Path,
        source_workspace_root: Path,
        plan: ReleasePlan,
    ) -> dict[str, Any]:
        target = self._candidate_development_source_root(candidate_id)
        if target.is_dir():
            return self._development_source_manifest(target)
        workspace = Path(source_workspace_root).expanduser().resolve()
        staging = target.with_name(f".{target.name}.staging")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=False)
        try:
            project_manifest = Path(project_dir).resolve() / "project.yaml"
            if not project_manifest.is_file():
                raise PublicationError("Project source manifest is unavailable")
            project_snapshot = staging / "project" / project_id / "project.yaml"
            project_snapshot.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(project_manifest, project_snapshot)
            for name in _PROJECT_PUBLIC_DOCUMENTS:
                raw = _read_public_project_document(project_manifest.parent, name)
                if raw is not None:
                    atomic_write_bytes(project_snapshot.parent / name, raw)
            for package in plan.release.components:
                collection = "skills" if package.kind == "skill" else "scenarios"
                source_root = workspace / collection / package.artifact_id
                package_root = staging / package.kind / package.artifact_id
                for name in _DEVELOPMENT_SOURCE_ROOTS:
                    source = source_root / name
                    if source.is_dir():
                        shutil.copytree(
                            source,
                            package_root / name,
                            ignore=_DEVELOPMENT_SOURCE_IGNORE,
                        )
                        _normalize_development_source_tree(package_root / name)
            target.parent.mkdir(parents=True, exist_ok=True)
            replace_with_retry(staging, target)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return self._development_source_manifest(target)

    def _workspace_package_target(self, package: ArtifactPackageRef) -> Path:
        relative = package.materialization_path or (
            f"skills/{package.artifact_id}"
            if package.kind == "skill"
            else f"scenarios/{package.artifact_id}"
        )
        target = (self.workspace_root / Path(relative)).resolve()
        if self.workspace_root not in target.parents:
            raise PublicationError(f"package target escapes Workspace: {target}")
        return target

    def _prepare_development_source_projection(
        self,
        *,
        candidate: CandidateRecord,
        plan: ReleasePlan,
    ) -> dict[str, Any]:
        root = (
            self.state_root
            / "promotion-development-sources"
            / self.candidate_store.path(candidate.candidate_id).stem
        )
        entries = []
        candidate_source = self._candidate_development_source_root(candidate.candidate_id)
        for package in plan.release.components:
            project_candidate_source = candidate_source / package.kind / package.artifact_id
            source_root = (
                project_candidate_source
                if project_candidate_source.is_dir()
                else candidate_source
                if package.artifact_id == candidate.project_id and candidate_source.is_dir()
                else self._workspace_package_target(package)
            )
            package_root = root / package.kind / package.artifact_id
            copied = []
            for name in _DEVELOPMENT_SOURCE_ROOTS:
                source = source_root / name
                target = package_root / name
                if source.is_dir():
                    if not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copytree(
                            source,
                            target,
                            ignore=_DEVELOPMENT_SOURCE_IGNORE,
                        )
                        _normalize_development_source_tree(target)
                    copied.append(name)
            entries.append(
                {
                    "package": package.key,
                    "snapshot_root": str(package_root),
                    "roots": copied,
                }
            )
        payload: dict[str, Any] = {
            "schema": "adaos.artifact.development_source_projection.v1",
            "candidate_id": candidate.candidate_id,
            "entries": entries,
        }
        project_source = candidate_source / "project" / candidate.project_id / "project.yaml"
        if project_source.is_file():
            project_snapshot = root / "project" / candidate.project_id / "project.yaml"
            if not project_snapshot.is_file():
                project_snapshot.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(project_source, project_snapshot)
            payload["project"] = {
                "project_ref": f"project:{candidate.project_id}",
                "snapshot_path": str(project_snapshot),
                "sha256": hashlib.sha256(project_snapshot.read_bytes()).hexdigest(),
            }
            documents = []
            for name in _PROJECT_PUBLIC_DOCUMENTS:
                raw = _read_public_project_document(project_source.parent, name)
                if raw is None:
                    continue
                target = project_snapshot.parent / name
                if not target.exists():
                    atomic_write_bytes(target, raw)
                if _read_public_project_document(target.parent, name) != raw:
                    raise PublicationError("retained public Project document differs from candidate")
                documents.append({"name": name, "sha256": hashlib.sha256(raw).hexdigest()})
            payload["project"]["public_documents"] = documents
        payload["digest"] = canonical_payload_digest(payload)
        return payload

    def _project_development_sources(
        self,
        projection: Mapping[str, Any],
        *,
        plan: ReleasePlan,
    ) -> dict[str, Any]:
        packages = {item.key: item for item in plan.release.components}
        projected = []
        for raw in projection.get("entries") or []:
            if not isinstance(raw, Mapping):
                continue
            package = packages.get(str(raw.get("package") or ""))
            if package is None:
                raise PublicationError("development source projection references an unknown package")
            snapshot_root = Path(str(raw.get("snapshot_root") or "")).resolve()
            target_root = self._workspace_package_target(package)
            roots = []
            declared_roots = {
                str(item or "").strip()
                for item in raw.get("roots") or []
                if str(item or "").strip()
            }
            for raw_name in raw.get("roots") or []:
                name = str(raw_name or "").strip()
                if name not in _DEVELOPMENT_SOURCE_ROOTS:
                    raise PublicationError("development source projection contains an unsafe root")
                source = snapshot_root / name
                target = target_root / name
                if not source.is_dir():
                    raise PublicationError("development source projection item is missing")
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(
                    source,
                    target,
                    ignore=_DEVELOPMENT_SOURCE_IGNORE,
                )
                _normalize_development_source_tree(target)
                roots.append(name)
            for name in _DEVELOPMENT_SOURCE_ROOTS:
                if name in declared_roots:
                    continue
                target = target_root / name
                if target.exists():
                    shutil.rmtree(target)
            projected.append({"package": package.key, "roots": roots})
        project_projection: dict[str, Any] | None = None
        raw_project = projection.get("project")
        if isinstance(raw_project, Mapping):
            project_ref = str(raw_project.get("project_ref") or "").strip()
            prefix, separator, project_id = project_ref.partition(":")
            if separator != ":" or prefix != "project" or not project_id:
                raise PublicationError("development source projection has an invalid Project ref")
            source = Path(str(raw_project.get("snapshot_path") or "")).resolve()
            expected_digest = str(raw_project.get("sha256") or "").strip().lower()
            if not source.is_file() or source.name != "project.yaml":
                raise PublicationError("development Project source projection is missing")
            actual_digest = hashlib.sha256(source.read_bytes()).hexdigest()
            if expected_digest != actual_digest:
                raise PublicationError("development Project source projection digest mismatch")
            documents = []
            raw_documents = raw_project.get("public_documents", [])
            if not isinstance(raw_documents, list) or len(raw_documents) > len(_PROJECT_PUBLIC_DOCUMENTS):
                raise PublicationError("invalid public Project document projection")
            for document in raw_documents:
                if not isinstance(document, Mapping):
                    raise PublicationError("invalid public Project document projection")
                name = str(document.get("name") or "")
                raw = _read_public_project_document(source.parent, name)
                if raw is None or hashlib.sha256(raw).hexdigest() != document.get("sha256"):
                    raise PublicationError("public Project document projection digest mismatch")
                documents.append((name, raw))
            projects_root = (self.workspace_root / "projects").resolve()
            target = (projects_root / project_id / "project.yaml").resolve()
            if projects_root not in target.parents:
                raise PublicationError("development Project target escapes Workspace")
            for name, _raw in documents:
                document_target = target.parent / name
                if document_target.is_symlink() or document_target.resolve().parent != target.parent:
                    raise PublicationError("public Project document target must not be a link")
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f".{target.name}.tmp")
            shutil.copy2(source, temporary)
            replace_with_retry(temporary, target)
            for name, raw in documents:
                atomic_write_bytes(target.parent / name, raw)
            project_projection = {
                "project_ref": project_ref,
                "path": str(target),
                "sha256": actual_digest,
                "public_documents": list(raw_documents),
            }
        return {
            "status": "completed",
            "candidate_id": str(projection.get("candidate_id") or ""),
            "packages": projected,
            "project": project_projection,
        }

    def _verify_development_source_projection(
        self,
        projection: Mapping[str, Any],
        *,
        plan: ReleasePlan,
    ) -> dict[str, Any]:
        """Verify retained development-only source against its Workspace copy."""

        packages = {item.key: item for item in plan.release.components}
        checked_packages: list[dict[str, Any]] = []
        for raw in projection.get("entries") or []:
            if not isinstance(raw, Mapping):
                raise PublicationError("invalid development source projection entry")
            package_key = str(raw.get("package") or "")
            package = packages.get(package_key)
            if package is None:
                raise PublicationError(
                    "development source projection references an unknown package"
                )
            snapshot_root = Path(str(raw.get("snapshot_root") or "")).resolve()
            target_root = self._workspace_package_target(package)
            declared_roots = {
                str(item or "").strip()
                for item in raw.get("roots") or []
                if str(item or "").strip()
            }
            if not declared_roots.issubset(_DEVELOPMENT_SOURCE_ROOTS):
                raise PublicationError(
                    "development source projection contains an unsafe root"
                )
            checked_roots = []
            for name in _DEVELOPMENT_SOURCE_ROOTS:
                expected = snapshot_root / name
                actual = target_root / name
                if name not in declared_roots:
                    if actual.exists():
                        raise PublicationError(
                            f"Workspace contains undeclared development source for {package.key}: {name}"
                        )
                    continue
                if not expected.is_dir() or not actual.is_dir():
                    raise PublicationError(
                        f"Workspace development source is missing for {package.key}: {name}"
                    )
                expected_digest = self._development_source_manifest(expected)["digest"]
                actual_digest = self._development_source_manifest(actual)["digest"]
                if actual_digest != expected_digest:
                    raise PublicationError(
                        f"Workspace development source differs for {package.key}: {name}"
                    )
                checked_roots.append({"name": name, "digest": actual_digest})
            checked_packages.append(
                {"package": package.key, "roots": checked_roots}
            )

        checked_project: dict[str, Any] | None = None
        raw_project = projection.get("project")
        if isinstance(raw_project, Mapping):
            project_ref = str(raw_project.get("project_ref") or "").strip()
            prefix, separator, project_id = project_ref.partition(":")
            if separator != ":" or prefix != "project" or not project_id:
                raise PublicationError(
                    "development source projection has an invalid Project ref"
                )
            expected = Path(str(raw_project.get("snapshot_path") or "")).resolve()
            actual = self.workspace_root / "projects" / project_id / "project.yaml"
            expected_digest = str(raw_project.get("sha256") or "").strip().lower()
            if (
                not expected.is_file()
                or not actual.is_file()
                or hashlib.sha256(expected.read_bytes()).hexdigest() != expected_digest
                or hashlib.sha256(actual.read_bytes()).hexdigest() != expected_digest
            ):
                raise PublicationError(
                    "Workspace development Project source differs from retained projection"
                )
            for document in raw_project.get("public_documents") or []:
                if not isinstance(document, Mapping):
                    raise PublicationError("invalid public Project document projection")
                name = str(document.get("name") or "")
                expected_raw = _read_public_project_document(expected.parent, name)
                actual_raw = _read_public_project_document(actual.parent, name)
                digest = str(document.get("sha256") or "").strip().lower()
                if (
                    expected_raw is None
                    or actual_raw is None
                    or hashlib.sha256(expected_raw).hexdigest() != digest
                    or hashlib.sha256(actual_raw).hexdigest() != digest
                ):
                    raise PublicationError(
                        f"Workspace public Project document differs: {name}"
                    )
            checked_project = {
                "project_ref": project_ref,
                "sha256": expected_digest,
            }
        return {
            "status": "passed",
            "packages": checked_packages,
            "project": checked_project,
        }

    def _record_builder_repair(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from adaos.services.builder.repair import BuilderRepairService

        return BuilderRepairService(state_dir=self.state_root).report(
            project_id=str(payload.get("project_id") or "unknown"),
            signal_type=str(payload.get("signal_type") or "post_activation"),
            summary=str(payload.get("summary") or "Post-activation verification failed"),
            source_refs=tuple(
                dict(item)
                for item in payload.get("source_refs") or []
                if isinstance(item, Mapping)
            ),
            context=(
                dict(payload.get("context"))
                if isinstance(payload.get("context"), Mapping)
                else {}
            ),
        )

    def get_candidate_release(self, candidate_id: str) -> ReleasePlan:
        """Return the immutable release plan bound to one candidate.

        Runtime activation callers use this read-only projection to constrain
        reload and health checks to the candidate dependency closure.  A
        merged WorkspaceLock may contain unrelated, independently managed
        projects whose runtime versions are intentionally newer than their
        last package-lock projection.
        """

        candidate = self.candidate_store.load(str(candidate_id or "").strip())
        return self.release_cache.get_release(
            candidate.project_id,
            candidate.release_digest,
        )

    def prepare_candidate_public_source(self, candidate_id: str) -> None:
        """Finalize's technical checkpoint step, before any local data adoption."""
        with mutation_lock(self.promotion_lock_path(candidate_id)):
            self._prepare_candidate_public_source_under_lease(candidate_id)

    def preflight_candidate_publication(self, candidate_id: str) -> None:
        """Reject a stale base or Workspace conflict before tests or publication.

        Finalize revalidates these conditions after qualification under its
        existing lease; this admission grants no publication or data authority.
        """
        with mutation_lock(self.promotion_lock_path(candidate_id)):
            candidate = self.candidate_store.load(candidate_id)
            plan = self.get_candidate_release(candidate_id)
            stable = self.current_stable(candidate.project_id)
            promotion = self.load_promotion(candidate_id) or {}
            receipts = promotion.get("receipts") or {}
            pointer = (receipts.get("channel_moved") or {}).get("pointer") or {}
            recorded_pointer = (
                pointer.get("project_id") == candidate.project_id
                and pointer.get("release_digest") == candidate.release_digest
                and pointer.get("channel") == "stable"
            )
            pending_pointer = "channel_moved" not in receipts and promotion.get("stable_cutover_started") is True
            resumable = (
                promotion.get("status") in {"running", "paused"}
                and promotion.get("phase") != "completed"
                and isinstance(receipts.get("admitted"), Mapping)
                and (recorded_pointer or pending_pointer)
            )
            completed = (
                recorded_pointer
                and promotion.get("status") == promotion.get("phase") == "completed"
                and (receipts.get("workspace_activated") or {}).get("lock_digest")
                and (receipts.get("subscription_saved") or {}).get("subscription")
            )
            # A lost acknowledgement can leave the remote Stable pointer at
            # this release before the Workspace adoption receipt exists.
            # The retained promotion still owns that exact continuation.
            if (candidate.status == "accepted" and stable is not None
                    and stable.release.release_digest == candidate.release_digest
                    and promotion.get("project_id") == candidate.project_id
                    and promotion.get("release_digest") == candidate.release_digest
                    and (resumable or completed)):
                return
            candidate, _receipt = self._admit_candidate_base(candidate, plan, stable)
            for package in plan.packages:
                if not self.package_store.has(package.digest):
                    self.package_store.restore_quarantined(package.digest)
            self._admit_candidate_workspace(candidate, plan)

    def publish_candidate_package(self, candidate_id: str, *, release_digest: str) -> str:
        """Publish the exact immutable package to the release store for testing."""
        with mutation_lock(self.promotion_lock_path(candidate_id)):
            candidate = self.candidate_store.load(candidate_id)
            if candidate.status not in {"trial", "accepted"} or candidate.release_digest != release_digest:
                raise PublicationError("Package publication requires the exact admitted Trial or accepted Candidate")
            self._publish_exact_release(self.get_candidate_release(candidate_id))
            return release_digest

    def _publish_exact_release(self, plan: ReleasePlan) -> None:
        project_id = plan.release.project_id
        release_digest = str(plan.release.release_digest)
        try:
            remote_plan = self.remote.get_release(project_id, release_digest)
        except Exception as exc:
            if not isinstance(exc, FileNotFoundError) and getattr(exc, "status_code", None) != 404:
                raise
            archives = {package.digest: self.package_store.read(package.digest) for package in plan.packages}
            self.remote.put_release(plan, archives)
            remote_plan = self.remote.get_release(project_id, release_digest)
        if remote_plan != plan:
            raise PublicationError("remote release differs from the Candidate")

    def prepare_candidate_distribution(self, candidate_id: str) -> None:
        """Prepare an accepted Beta for distribution without accepting it as Stable."""
        with mutation_lock(self.promotion_lock_path(candidate_id)):
            candidate = self.candidate_store.load(candidate_id)
            plan = self.get_candidate_release(candidate_id)
            stable = self.current_stable(candidate.project_id)
            assert_promotable(candidate, plan.release, stable.release if stable else None)
            source = candidate.verification_source_ref or candidate.source_ref
            if source.forge == "content-addressed-dev":
                self.source_checkpoints.ensure(candidate, plan)
                candidate = self.candidate_store.load(candidate_id)
            self._verify_candidate_public_source(candidate, plan)
            if self.attestation_publisher is None or self.attestation_admission is None:
                raise PublicationError("distribution requires the configured artifact signer and trust policy")
            self._publish_exact_release(plan)
            try:
                self.attestation_publisher.publish_bound(plan,
                    idempotency_key=f"stable-attestations:{candidate.release_digest}", release_sets=self.remote)
            except AttestationPublicationUncertain as exc:
                self.attestation_publisher.reconcile(exc.operation_id)
                self.attestation_publisher.publish_bound(plan,
                    idempotency_key=f"stable-attestations:{candidate.release_digest}", release_sets=self.remote)
            self.attestation_admission.verify_release_plan(plan)

    def _prepare_candidate_public_source_under_lease(self, candidate_id: str) -> None:
        candidate = self.candidate_store.load(candidate_id)
        plan = self.get_candidate_release(candidate_id)
        for package in plan.packages:
            if not self.package_store.has(package.digest):
                self.package_store.restore_quarantined(package.digest)
        if self.load_promotion(candidate_id) is not None:
            return
        stable = self.current_stable(candidate.project_id)
        candidate, _base_receipt = self._admit_candidate_base(candidate, plan, stable)
        source = candidate.verification_source_ref or candidate.source_ref
        if source.forge == "content-addressed-dev":
            self.source_checkpoints.ensure(candidate, plan)
        self.verify_candidate_public_source(candidate_id)
        # Check deterministic Workspace conflicts before fencing the selected
        # Beta or adopting any data. Publication revalidates under its lease.
        self._admit_candidate_workspace(candidate, plan)

    def _admit_candidate_workspace(self, candidate, plan):
        manager = WorkspaceActivationManager(workspace_root=self.workspace_root,
            package_store=self.package_store, state_root=self.state_root / "activation",
            attestation_admission=self.attestation_admission)
        try:
            manager.admit_release_candidate(plan,
                slot_id=self._workspace_slot_id(candidate.project_id, activation_manager=manager),
                fetch_package=self.remote.fetch_package)
        except ActivationError as exc:
            raise PublicationError(f"workflow publication admission failed: {exc}") from exc

    def _admit_candidate_base(self, candidate, plan, stable):
        current = stable.release if stable is not None else None
        receipt = self._reviewed_base_receipt(candidate, current)
        if receipt:
            # Keep the reviewed identity, source, release and Trial receipts.
            # Only the derived stale classification can be reconciled here.
            restored = replace(candidate, status='accepted', stale_reason=None, updated_at=_now()) if candidate.status == 'stale' else candidate
            assert_promotable(restored, plan.release, None)
            if restored != candidate:
                self.candidate_store.save(restored)
            return restored, dict(receipt)
        if candidate.status != 'accepted':
            raise PublicationError('Finalize requires the exact accepted Beta')
        assert_promotable(candidate, plan.release, current)
        return candidate, None

    def _reviewed_base_receipt(self, candidate, current):
        receipt = self.reviewed_base_admission(candidate, current) if self.reviewed_base_admission else None
        if not receipt:
            return None
        from .candidates import GENESIS_RELEASE_DIGEST
        expected = {'schema': 'adaos.artifact.reviewed_genesis_base_admission.v1',
            'candidate_digest': candidate.digest, 'release_digest': candidate.release_digest,
            'original_base_digest': GENESIS_RELEASE_DIGEST,
            'reviewed_base_digest': current.release_digest or current.computed_digest() if current else None,
            'reviewed_base_source_revision': current.source_ref.revision if current else None}
        if (current is None or candidate.base_release_digest != GENESIS_RELEASE_DIGEST
                or any(receipt.get(k) != value for k, value in expected.items())
                or not receipt.get('operation_id') or not str(receipt.get('plan_digest', '')).startswith('sha256:')):
            raise PublicationError('Reviewed base admission belongs to another Candidate or baseline')
        return dict(receipt)

    def verify_candidate_public_source(self, candidate_id: str) -> None:
        """Reject unpublishable sources before local data adoption can begin."""

        # A retained promotion has already passed this check before its first
        # durable intent. Recovery must use that journal even if Root is offline.
        if self.load_promotion(candidate_id) is not None:
            return
        candidate = self.candidate_store.load(candidate_id)
        plan = self.get_candidate_release(candidate_id)
        self._verify_candidate_public_source(candidate, plan)

    def _verify_candidate_public_source(self, candidate: CandidateRecord, plan: ReleasePlan) -> ArtifactSourceRef:
        if not candidate.source_tree:
            raise PublicationError("candidate has no verified public source tree identity")
        source_ref = self._candidate_verification_source_ref(candidate, plan)
        if source_ref.forge == "content-addressed-dev":
            raise PublicationError(
                "Finalize must prepare the retained Beta source as a published component checkpoint"
            )
        actual_tree = self.remote.tree_revision(source_ref)
        expected_tree = candidate.source_tree
        checkpoint = self.source_checkpoints.receipt(candidate)
        if checkpoint and checkpoint.get('custody') == 'retained_legacy_project_source':
            expected_components = [{'component_ref': p.key, 'package_digest': p.digest}
                                   for p in plan.release.components]
            if checkpoint.get('components') != expected_components:
                raise PublicationError('Legacy source custody differs from the accepted package closure')
            expected_tree = checkpoint['verified_source_tree']
        if actual_tree != expected_tree:
            raise PublicationError(
                f"candidate public source tree changed: {actual_tree} != {expected_tree}"
            )
        return source_ref

    def candidate_runtime_component_keys(self, candidate_id: str) -> frozenset[str]:
        """Scope convergence to changed or unverified release runtimes."""

        from adaos.services.applications.runtime_integrity import runtime_slot_observation

        plan = self.get_candidate_release(candidate_id)
        activation_manager = WorkspaceActivationManager(
            workspace_root=self.workspace_root,
            package_store=self.package_store,
            state_root=self.state_root / "activation",
            attestation_admission=self.attestation_admission,
        )
        active_lock = activation_manager.load_lock()
        active = {
            item.key: item.digest
            for item in (active_lock.components if active_lock is not None else ())
        }
        affected: set[str] = set()
        for package in plan.packages:
            if active.get(package.key) != package.digest:
                affected.add(package.key)
                continue
            try:
                activation_manager._verify_materialized_component(package)
            except (ActivationError, PackageVerificationError, FileNotFoundError):
                affected.add(package.key)
                continue
            if package.kind == "skill":
                observed = runtime_slot_observation(self.workspace_root / "skills", package.artifact_id)
                if (observed.get("version") != package.version
                        or observed.get("package_digest") != package.digest
                        or observed.get("package_manifest_digest") != package.manifest_digest
                        or not observed.get("ready") or not observed.get("active")):
                    affected.add(package.key)
        return frozenset(affected)

    def verify_promoted_workspace_source(self, candidate_id: str, *, workspace_root: Path | None = None) -> dict[str, Any]:
        """Prove that Workspace source still matches the promoted candidate.

        Runtime files are checked by rebuilding each owned component with the
        candidate's exact SourceRef. Development-only tests and Project files
        are checked against the source snapshot retained before Trial.
        """

        token = str(candidate_id or "").strip()
        candidate = self.candidate_store.load(token)
        plan = self.release_cache.get_release(
            candidate.project_id,
            candidate.release_digest,
        )
        operation = self.load_promotion(token)
        if not isinstance(operation, Mapping) or operation.get("status") != "completed":
            raise PublicationError(
                "candidate must complete Workspace promotion before source publication"
            )

        checked_components: list[dict[str, Any]] = []
        workspace = Path(workspace_root).resolve() if workspace_root is not None else self.workspace_root
        candidate_source = self._candidate_development_source_root(token)
        for package in plan.release.components:
            source_root = (workspace / (package.materialization_path or f"{package.kind}s/{package.artifact_id}")).resolve()
            if not source_root.is_relative_to(workspace):
                raise PublicationError("Source package target escapes publication Workspace")
            rebuilt = build_artifact_package(
                source_root,
                kind=package.kind,
                source_ref=package.source_ref,
                accept_compiler_outputs=True,
            )
            if rebuilt.ref.digest != package.digest:
                raise PublicationError(
                    "Workspace source differs from promoted candidate package: "
                    f"{package.key}"
                )

            expected_tests = candidate_source / package.kind / package.artifact_id / "tests"
            actual_tests = source_root / "tests"
            if expected_tests.is_dir():
                if not actual_tests.is_dir():
                    raise PublicationError(
                        f"Workspace development tests are missing for {package.key}"
                    )
                expected_test_digest = self._development_source_manifest(expected_tests)[
                    "digest"
                ]
                actual_test_digest = self._development_source_manifest(actual_tests)[
                    "digest"
                ]
                if actual_test_digest != expected_test_digest:
                    raise PublicationError(
                        "Workspace development tests differ from promoted candidate: "
                        f"{package.key}"
                    )
            elif actual_tests.exists():
                raise PublicationError(
                    "Workspace contains tests absent from promoted candidate: "
                    f"{package.key}"
                )
            else:
                actual_test_digest = None

            checked_components.append(
                {
                    "component_ref": package.key,
                    "package_digest": package.digest,
                    "test_source_digest": actual_test_digest,
                }
            )

        expected_project = (
            candidate_source / "project" / candidate.project_id / "project.yaml"
        )
        actual_project = workspace / "projects" / candidate.project_id / "project.yaml"
        if not expected_project.is_file() or not actual_project.is_file():
            raise PublicationError("promoted Project source manifest is unavailable")
        expected_project_digest = hashlib.sha256(expected_project.read_bytes()).hexdigest()
        actual_project_digest = hashlib.sha256(actual_project.read_bytes()).hexdigest()
        if actual_project_digest != expected_project_digest:
            raise PublicationError(
                "Workspace project.yaml differs from the promoted candidate"
            )
        documents = []
        for name in _PROJECT_PUBLIC_DOCUMENTS:
            expected = _read_public_project_document(expected_project.parent, name)
            if expected is None:
                continue  # Legacy candidates did not retain public documents.
            if _read_public_project_document(actual_project.parent, name) != expected:
                raise PublicationError("Workspace public Project document differs from promoted candidate")
            documents.append({"name": name, "sha256": hashlib.sha256(expected).hexdigest()})

        return {
            "schema": "adaos.artifact.promoted_workspace_source_verification.v1",
            "status": "passed",
            "candidate_id": token,
            "project_id": candidate.project_id,
            "release_digest": candidate.release_digest,
            "project_manifest_sha256": actual_project_digest,
            "public_documents": documents,
            "components": checked_components,
        }

    def record_source_registry_publication(
        self,
        candidate_id: str,
        *,
        repository: str,
        branch: str,
        commit: str,
        paths: tuple[str, ...],
    ) -> dict[str, Any]:
        """Attach an idempotent source-registry publication receipt."""

        token = str(candidate_id or "").strip()
        with mutation_lock(self.promotion_lock_path(token)):
            operation = self.load_promotion(token)
            if not isinstance(operation, dict) or operation.get("status") != "completed":
                raise PublicationError(
                    "candidate must complete Workspace promotion before source publication"
                )
            receipt = {
                "status": "completed",
                "candidate_id": token,
                "repository": str(repository or "").strip(),
                "branch": str(branch or "").strip(),
                "commit": str(commit or "").strip(),
                "paths": list(dict.fromkeys(str(item) for item in paths if str(item))),
                "published_at": _now(),
            }
            if not receipt["repository"] or not receipt["branch"] or not receipt["commit"]:
                raise PublicationError(
                    "source registry receipt requires repository, branch, and commit"
                )
            receipts = operation.setdefault("receipts", {})
            existing = receipts.get("source_registry_published")
            if isinstance(existing, Mapping):
                comparable = ("repository", "branch", "commit", "paths")
                if any(existing.get(key) != receipt.get(key) for key in comparable):
                    raise PublicationError(
                        "candidate already has a different source registry publication receipt"
                    )
                return dict(existing)
            stamped = {**receipt, "recorded_at": _now()}
            receipts["source_registry_published"] = stamped
            operation.setdefault("events", []).append(
                {"phase": "source_registry_published", "at": stamped["recorded_at"]}
            )
            operation["source_registry_published_at"] = stamped["recorded_at"]
            self._write_promotion(operation)
            return stamped

    def _workspace_slot_id(
        self,
        project_id: str,
        *,
        activation_manager: WorkspaceActivationManager | None = None,
    ) -> str:
        """Keep each installed project in a stable Workspace slot.

        Older activations used the single ``primary`` slot. Preserve that slot
        for its existing project, but never replace it when another subscribed
        project is promoted or updated.
        """

        manager = activation_manager or WorkspaceActivationManager(
            workspace_root=self.workspace_root,
            package_store=self.package_store,
            state_root=self.state_root / "activation",
            attestation_admission=self.attestation_admission,
        )
        return manager.project_slot_id(project_id)

    def reconcile_attestation_publication(
        self,
        operation_id: str,
    ) -> AttestationPublicationResult:
        if self.attestation_publisher is None:
            raise PublicationError("artifact attestation publication is not configured")
        return self.attestation_publisher.reconcile(operation_id)

    def authorize_absent_attestation_retry(
        self,
        operation_id: str,
        *,
        item_id: str,
    ) -> AttestationPublicationResult:
        if self.attestation_publisher is None:
            raise PublicationError("artifact attestation publication is not configured")
        return self.attestation_publisher.authorize_absent_retry(
            operation_id,
            item_id=item_id,
        )

    def reconcile_release_attestation_binding(
        self,
        candidate_id: str,
    ) -> ReleaseAttestationSet:
        try:
            with mutation_lock(self.promotion_lock_path(candidate_id)):
                operation = self.load_promotion(candidate_id)
                if operation is None:
                    raise PublicationError("candidate promotion has no binding operation")
                state = operation.get("attestation_binding")
                if not isinstance(state, dict):
                    raise PublicationError("candidate promotion has no attestation binding intent")
                if state.get("status") == "completed":
                    receipt = operation.get("receipts", {}).get("attestations_bound")
                    if not isinstance(receipt, Mapping):
                        raise PublicationError("completed attestation binding has no receipt")
                    return ReleaseAttestationSet.from_mapping(
                        receipt["attestation_set"]
                    )
                if state.get("status") not in {"dispatching", "uncertain"}:
                    raise PublicationError("attestation binding is not reconcilable")
                state["status"] = "uncertain"
                state["updated_at"] = _now()
                self._write_promotion(operation)
                raw_set = state.get("attestation_set")
                if not isinstance(raw_set, Mapping):
                    raise PublicationError("attestation binding intent has no exact set")
                expected = ReleaseAttestationSet.from_mapping(raw_set)
                observed = self.remote.get_release_attestation_set(
                    expected.project_id,
                    expected.release_digest,
                )
                if observed != expected:
                    raise PublicationError(
                        "remote release attestation binding differs from dispatch intent"
                    )
                state["status"] = "completed"
                state["completed_via"] = "reconciliation"
                state["updated_at"] = _now()
                state.pop("last_error", None)
                self._promotion_receipt(
                    operation,
                    "attestations_bound",
                    {"attestation_set": observed.to_dict()},
                )
                return observed
        except MutationLockTimeout as exc:
            raise PublicationError("candidate promotion is already running") from exc

    def recover_promotion_activation(
        self,
        candidate_id: str,
        operation_id: str,
    ) -> dict[str, Any]:
        """Reconcile one failed, rolled-back activation without replaying it."""

        try:
            with mutation_lock(self.promotion_lock_path(candidate_id)):
                promotion = self.load_promotion(candidate_id)
                if promotion is None:
                    raise PublicationError("candidate promotion has no durable operation")
                if promotion.get("status") != "paused":
                    raise PublicationError("candidate promotion is not paused")
                receipts = promotion.setdefault("receipts", {})
                if isinstance(receipts.get("workspace_activated"), Mapping):
                    raise PublicationError("candidate Workspace activation is already complete")
                release_digest = str(promotion.get("release_digest") or "").strip()
                if not release_digest:
                    raise PublicationError("candidate promotion has no immutable release digest")
                manager = WorkspaceActivationManager(
                    workspace_root=self.workspace_root,
                    package_store=self.package_store,
                    state_root=self.state_root / "activation",
                    attestation_admission=self.attestation_admission,
                )
                previous_recovery = receipts.get("activation_recovered")
                expected_key = f"stable:{release_digest}"
                if isinstance(previous_recovery, Mapping):
                    expected_key = str(
                        previous_recovery.get("new_idempotency_key") or ""
                    ).strip()
                expected_operation_id = manager.operation_id(expected_key)
                operation_token = str(operation_id or "").strip()
                if operation_token != expected_operation_id:
                    raise PublicationError(
                        "failed activation does not match the current promotion attempt"
                    )
                operation_path = manager.operation_path(operation_token)
                try:
                    activation_operation = json.loads(
                        operation_path.read_text(encoding="utf-8")
                    )
                except (OSError, ValueError) as exc:
                    raise PublicationError(
                        f"cannot read failed activation operation {operation_token}: {exc}"
                    ) from exc
                if (
                    activation_operation.get("release_digest") != release_digest
                    or activation_operation.get("status") != "failed"
                    or activation_operation.get("rolled_back") is not True
                ):
                    raise PublicationError(
                        "activation recovery requires the exact failed and rolled-back release operation"
                    )
                recovered = manager.recover_interrupted(operation_token)
                new_key = f"stable-recovery:{release_digest}:{operation_token}"
                self._promotion_receipt(
                    promotion,
                    "activation_recovered",
                    {
                        "operation_id": operation_token,
                        "operation_status": recovered.get("status"),
                        "new_idempotency_key": new_key,
                    },
                )
                promotion["status"] = "paused"
                promotion["phase"] = "activation_recovered"
                promotion["paused_at"] = _now()
                self._write_promotion(promotion)
                return {
                    "status": "recovered",
                    "candidate_id": candidate_id,
                    "release_digest": release_digest,
                    "operation_id": operation_token,
                    "next_operation_id": manager.operation_id(new_key),
                }
        except MutationLockTimeout as exc:
            raise PublicationError("candidate promotion is already running") from exc

    def plan_registry_reconciliation(
        self,
        project_id: str,
        *,
        kind: str,
        channel: str = "stable",
    ) -> RegistryReconciliationPlan:
        if kind not in {"skill", "scenario"}:
            raise PublicationError("artifact kind must be skill or scenario")
        return self.registry_reconciler.plan(
            project_id,
            kind=kind,
            channel=channel,
        )

    def apply_registry_reconciliation(
        self,
        project_id: str,
        *,
        kind: str,
        reviewed_plan_digest: str,
        channel: str = "stable",
    ) -> dict[str, Any]:
        if kind not in {"skill", "scenario"}:
            raise PublicationError("artifact kind must be skill or scenario")
        return self.registry_reconciler.apply(
            project_id,
            kind=kind,
            channel=channel,
            reviewed_plan_digest=reviewed_plan_digest,
        )

    def plan_remote_registry_recovery(
        self,
        project_id: str,
        *,
        kind: str,
        channel: str = "stable",
    ) -> RemoteRegistryRecoveryPlan:
        if kind not in {"skill", "scenario"}:
            raise PublicationError("artifact kind must be skill or scenario")
        return self.remote_registry_recovery.plan(
            project_id,
            kind=kind,
            channel=channel,
        )

    def revalidate_remote_registry_recovery(
        self,
        project_id: str,
        *,
        kind: str,
        channel: str = "stable",
    ) -> dict[str, Any]:
        if kind not in {"skill", "scenario"}:
            raise PublicationError("artifact kind must be skill or scenario")
        return self.remote_registry_recovery.revalidate(
            project_id,
            kind=kind,
            channel=channel,
        )

    def apply_remote_registry_recovery(
        self,
        project_id: str,
        *,
        kind: str,
        reviewed_plan_digest: str,
        channel: str = "stable",
    ) -> dict[str, Any]:
        if kind not in {"skill", "scenario"}:
            raise PublicationError("artifact kind must be skill or scenario")
        return self.remote_registry_recovery.apply(
            project_id,
            kind=kind,
            channel=channel,
            reviewed_plan_digest=reviewed_plan_digest,
        )

    def pushed_source_path(self, kind: str, artifact_id: str) -> Path:
        plural = "skills" if kind == "skill" else "scenarios"
        return self.state_root / "pushed-sources" / plural / f"{artifact_id}.json"

    def rebase_plan_path(self, candidate_id: str) -> Path:
        return self.state_root / "rebase-plans" / f"{self.candidate_store.path(candidate_id).stem}.json"

    def promotion_path(self, candidate_id: str) -> Path:
        return self.state_root / "promotions" / f"{self.candidate_store.path(candidate_id).stem}.json"

    def promotion_lock_path(self, candidate_id: str) -> Path:
        return self.state_root / "promotions" / f"{self.candidate_store.path(candidate_id).stem}.lock"

    def load_promotion(self, candidate_id: str) -> dict[str, Any] | None:
        return read_candidate_promotion(self.promotion_path(candidate_id), candidate_id)

    def _write_promotion(self, operation: dict[str, Any]) -> None:
        operation["updated_at"] = _now()
        atomic_write_json(self.promotion_path(str(operation["candidate_id"])), operation)

    def _promotion_receipt(
        self,
        operation: dict[str, Any],
        phase: str,
        receipt: Mapping[str, Any],
    ) -> None:
        stamped = {**dict(receipt), "recorded_at": _now()}
        operation.setdefault("receipts", {})[phase] = stamped
        operation.setdefault("events", []).append({"phase": phase, "at": stamped["recorded_at"]})
        operation["phase"] = phase
        operation["status"] = "running"
        operation.pop("error", None)
        operation.pop("paused_at", None)
        self._write_promotion(operation)

    def load_rebase_plan(self, candidate_id: str) -> CandidateRebasePlan:
        payload = json.loads(self.rebase_plan_path(candidate_id).read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping) or payload.get("schema") != REBASE_PLAN_SCHEMA:
            raise PublicationError("unsupported candidate rebase plan")
        return CandidateRebasePlan.from_mapping(payload)

    def check_subscription(self, project_id: str) -> SubscriptionUpdateNotice:
        try:
            subscription = self.subscriptions.load()[project_id]
        except KeyError as exc:
            raise PublicationError(f"project has no stable subscription: {project_id}") from exc
        pointer = self.remote.get_channel(project_id, subscription.channel)
        channel_moved = pointer.release_digest != subscription.installed_digest
        activation_manager = WorkspaceActivationManager(
            workspace_root=self.workspace_root,
            package_store=self.package_store,
            state_root=self.state_root / "activation",
            attestation_admission=self.attestation_admission,
        )
        lock = activation_manager.load_lock()
        installed_slot = next(
            (
                item
                for item in (lock.slots if lock is not None else ())
                if item.project_id == subscription.project_id
                and item.release == subscription.installed_release
                and item.release_digest == subscription.installed_digest
            ),
            None,
        )
        workspace_slot_missing = bool(subscription.installed_digest and installed_slot is None)
        available = channel_moved or workspace_slot_missing
        allowed = workspace_slot_missing and not channel_moved
        if channel_moved:
            allowed = subscription.policy == "notify"
        reason = "up_to_date"
        if channel_moved and subscription.policy == "pinned":
            reason = "pinned"
        elif channel_moved:
            reason = "channel_moved"
        elif workspace_slot_missing:
            reason = "workspace_slot_missing"
        return SubscriptionUpdateNotice(subscription, pointer, available, allowed, reason)

    def plan_subscription_update(
        self,
        project_id: str,
        *,
        notice: SubscriptionUpdateNotice | None = None,
    ) -> SubscriptionUpdatePlan:
        notice = notice or self.check_subscription(project_id)
        if notice.subscription.project_id != project_id:
            raise PublicationError("subscription update notice belongs to another project")
        if not notice.available:
            raise PublicationError("subscription is already up to date")
        release_plan = self.remote.get_release(project_id, notice.pointer.release_digest)
        if (
            release_plan.release.project_id != project_id
            or (release_plan.release.release_digest or release_plan.release.computed_digest())
            != notice.pointer.release_digest
        ):
            raise PublicationError("stable channel resolved to a different ProjectRelease identity")
        activation_manager = WorkspaceActivationManager(
            workspace_root=self.workspace_root,
            package_store=self.package_store,
            state_root=self.state_root / "activation",
            attestation_admission=self.attestation_admission,
        )
        activation_plan = activation_manager.plan_activation(
            release_plan,
            slot_id=self._workspace_slot_id(
                project_id,
                activation_manager=activation_manager,
            ),
        )
        return SubscriptionUpdatePlan(notice, release_plan, activation_plan)

    def activate_subscription_update(
        self,
        project_id: str,
        *,
        idempotency_key: str | None = None,
        expected_plan_digest: str | None = None,
        health_check=None,
        reload_runtime=None,
        health_policy=None,
        reload_policy=None,
        permission_decision=None,
        migration_executor=None,
        migration_rollback=None,
    ) -> SubscriptionUpdateResult:
        prepared = self.plan_subscription_update(project_id)
        notice = prepared.notice
        if not notice.activation_allowed:
            raise PublicationError("pinned subscription cannot be activated")
        if expected_plan_digest is not None and str(expected_plan_digest).strip().lower() != prepared.plan_digest:
            raise PublicationError("subscription update plan changed; review the new plan before activation")
        plan = prepared.release_plan
        activation_manager = WorkspaceActivationManager(
            workspace_root=self.workspace_root,
            package_store=self.package_store,
            state_root=self.state_root / "activation",
            attestation_admission=self.attestation_admission,
        )
        activation = activation_manager.activate(
            plan,
            idempotency_key=(
                str(idempotency_key or "").strip()
                or f"subscription:{project_id}:{notice.pointer.release_digest}"
            ),
            slot_id=str(prepared.activation_plan.get("slot_id") or "primary"),
            fetch_package=self.remote.fetch_package,
            reload_runtime=reload_runtime,
            health_check=health_check,
            reload_policy=reload_policy,
            health_policy=health_policy,
            permission_decision=permission_decision,
            migration_executor=migration_executor,
            migration_rollback=migration_rollback,
            repair_reporter=self._record_builder_repair,
            expected_lock_digest=prepared.activation_plan.get("observed_lock_digest"),
        )
        self.release_cache.put_release(plan)
        self._record_workspace_projection(plan)
        updated = StableSubscription(
            project_id=notice.subscription.project_id,
            channel=notice.subscription.channel,
            policy=notice.subscription.policy,
            installed_release=notice.pointer.release,
            installed_digest=notice.pointer.release_digest,
        )
        self.subscriptions.save(updated)
        return SubscriptionUpdateResult(updated, notice.pointer, plan, activation)

    def record_push(
        self,
        *,
        kind: str,
        artifact_id: str,
        artifact_dir: Path,
        source_ref: ArtifactSourceRef,
        change_ids: tuple[str, ...] = (),
        source_tree: str | None = None,
    ) -> PushedSourceRecord:
        built = build_artifact_package(
            artifact_dir,
            kind=kind,  # type: ignore[arg-type]
            source_ref=source_ref,
        )
        self.package_store.put(built.archive_bytes, expected_digest=built.ref.digest)
        record = PushedSourceRecord(
            kind=kind,
            artifact_id=artifact_id,
            source_ref=source_ref,
            package=built.ref,
            pushed_at=_now(),
            change_ids=tuple(sorted({str(item).strip() for item in change_ids if str(item).strip()})),
            source_tree=_source_tree(source_tree),
        )
        atomic_write_json(self.pushed_source_path(kind, artifact_id), record.to_dict())
        return record

    def load_pushed_source(self, kind: str, artifact_id: str) -> PushedSourceRecord:
        path = self.pushed_source_path(kind, artifact_id)
        if not path.is_file():
            raise PublicationError(
                f"{kind} {artifact_id} has no exact Forge checkpoint; push it before candidate creation"
            )
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise PublicationError("pushed source record must contain an object")
        return PushedSourceRecord.from_mapping(payload)

    def _verify_current_source(
        self,
        record: PushedSourceRecord,
        artifact_dir: Path,
    ) -> BuiltArtifactPackage:
        current = build_artifact_package(
            artifact_dir,
            kind=record.kind,  # type: ignore[arg-type]
            source_ref=record.source_ref,
        )
        if current.ref == record.package:
            return current

        try:
            checkpoint_bytes, checkpoint = self.package_store.read_verified(
                record.package.digest
            )
        except (FileNotFoundError, RuntimeError, ValueError) as exc:
            raise PublicationError(
                "exact Forge checkpoint package is unavailable or invalid"
            ) from exc
        if checkpoint.ref != record.package:
            raise PublicationError(
                "exact Forge checkpoint package does not match its pushed source receipt"
            )

        # A core update may change only the package build-policy digest (for
        # example, by adding a reserved transient directory to the exclusion
        # set). That changes deterministic archive bytes even when every
        # publishable source byte is unchanged. Compare the signed file
        # inventory and all other package semantics, then keep using the
        # immutable checkpoint archive. Any policy change that affects the
        # selected files still changes this projection and is rejected.
        def _source_projection(manifest: Mapping[str, Any]) -> dict[str, Any]:
            projected = dict(manifest)
            projected.pop("build_policy_digest", None)
            return projected

        if _source_projection(current.package_manifest) != _source_projection(
            checkpoint.package_manifest
        ):
            raise PublicationError(
                "DEV content changed after the exact Forge checkpoint; push a new checkpoint"
            )
        return BuiltArtifactPackage(
            ref=checkpoint.ref,
            archive_bytes=checkpoint_bytes,
            package_manifest=checkpoint.package_manifest,
            binding_deliveries=checkpoint.binding_deliveries,
        )

    def verify_pushed_source(
        self,
        record: PushedSourceRecord,
        artifact_dir: Path,
    ) -> BuiltArtifactPackage:
        """Verify that a recorded checkpoint still matches its DEV source."""

        return self._verify_current_source(record, artifact_dir)

    def verify_pushed_source_content(
        self,
        record: PushedSourceRecord,
        artifact_dir: Path,
    ) -> BuiltArtifactPackage:
        """Verify exact source bytes without recompiling an existing checkpoint.

        This is the narrow idempotency check used when the same checkpoint
        change id is replayed. Semantic validation remains a separate preflight;
        candidate preparation continues to rebuild the complete package.
        """

        try:
            checkpoint_bytes, checkpoint = self.package_store.read_verified(
                record.package.digest
            )
        except (FileNotFoundError, RuntimeError, ValueError) as exc:
            raise PublicationError(
                "exact Forge checkpoint package is unavailable or invalid"
            ) from exc
        if checkpoint.ref != record.package:
            raise PublicationError(
                "exact Forge checkpoint package does not match its pushed source receipt"
            )
        current = artifact_source_snapshot(artifact_dir)
        expected_files = checkpoint.package_manifest.get("files") or []
        if current.get("files") != expected_files:
            raise PublicationError(
                "DEV content changed after the exact Forge checkpoint; push a new checkpoint"
            )
        return BuiltArtifactPackage(
            ref=checkpoint.ref,
            archive_bytes=checkpoint_bytes,
            package_manifest=checkpoint.package_manifest,
            binding_deliveries=checkpoint.binding_deliveries,
        )

    @staticmethod
    def _manifest(artifact_dir: Path, kind: str) -> Mapping[str, Any]:
        path = artifact_dir / ("skill.yaml" if kind == "skill" else "scenario.yaml")
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise PublicationError(f"cannot read canonical manifest {path}: {exc}") from exc
        if not isinstance(payload, Mapping):
            raise PublicationError(f"canonical manifest {path} must contain an object")
        return payload

    def _installed_dependency_package(
        self,
        requirement: DependencyRequirement,
    ) -> tuple[BuiltArtifactPackage, Path] | None:
        """Synthesize an immutable package identity for a legacy Workspace install.

        This is the AP0 compatibility boundary for an installed dependency that
        predates independent stable release channels.  It never reads mutable
        DEV and labels the provenance explicitly as a Workspace migration.
        """

        dependency_dir = (
            self.workspace_root
            / ("skills" if requirement.kind == "skill" else "scenarios")
            / requirement.artifact_id
        )
        if not dependency_dir.is_dir():
            return None
        path_scope = (
            f"skills/{requirement.artifact_id}/"
            if requirement.kind == "skill"
            else f"scenarios/{requirement.artifact_id}/"
        )
        provisional_ref = ArtifactSourceRef(
            forge="workspace-migration",
            repository="installed-workspace",
            revision="workspace:bootstrap",
            path_scope=(path_scope,),
        )
        provisional = build_artifact_package(
            dependency_dir,
            kind=requirement.kind,
            source_ref=provisional_ref,
        )
        if provisional.ref.key != requirement.key:
            raise PublicationError(
                "installed Workspace dependency identity does not match its path: "
                f"expected {requirement.key}, found {provisional.ref.key}"
            )
        source_ref = ArtifactSourceRef(
            forge="workspace-migration",
            repository="installed-workspace",
            revision=f"sha256:{provisional.ref.digest.removeprefix('sha256:')}",
            path_scope=(path_scope,),
        )
        return (
            build_artifact_package(
                dependency_dir,
                kind=requirement.kind,
                source_ref=source_ref,
            ),
            dependency_dir,
        )

    def _dependency_inputs(
        self,
        *,
        kind: str,
        artifact_dir: Path,
        own_package: ArtifactPackageRef,
        checkpoint_change_ids: tuple[str, ...],
        base_release: ReleasePlan | None = None,
    ) -> tuple[
        PackageCatalog,
        dict[str, tuple[DependencyRequirement, ...]],
        dict[str, bytes],
    ]:
        requirements = parse_artifact_requirements(
            self._manifest(artifact_dir, kind),
            kind=kind,  # type: ignore[arg-type]
        )
        catalog = PackageCatalog()
        requirements_by_package: dict[str, list[DependencyRequirement]] = {
            own_package.digest: list(requirements)
        }
        archives: dict[str, bytes] = {}
        loaded_releases: set[str] = set()
        base_packages = (
            {item.key: item for item in base_release.packages}
            if base_release is not None
            else {}
        )

        pending_requirements = list(requirements)
        processed_requirements: set[tuple[str, str, str]] = set()
        dev_root = artifact_dir.parent.parent
        checkpoint_group = {item for item in checkpoint_change_ids if item}

        while pending_requirements:
            requirement = pending_requirements.pop(0)
            requirement_token = (
                requirement.kind,
                requirement.artifact_id,
                requirement.version_spec,
            )
            if requirement_token in processed_requirements:
                continue
            processed_requirements.add(requirement_token)

            local_record: PushedSourceRecord | None = None
            local_built: BuiltArtifactPackage | None = None
            dependency_dir = (
                dev_root
                / ("skills" if requirement.kind == "skill" else "scenarios")
                / requirement.artifact_id
            )
            if checkpoint_group and dependency_dir.is_dir():
                try:
                    candidate_record = self.load_pushed_source(
                        requirement.kind,
                        requirement.artifact_id,
                    )
                except PublicationError:
                    candidate_record = None
                if (
                    candidate_record is not None
                    and checkpoint_group.intersection(candidate_record.change_ids)
                ):
                    local_record = candidate_record
                    local_built = self._verify_current_source(local_record, dependency_dir)

            if local_built is not None:
                catalog.add(local_built.ref)
                archives[local_built.ref.digest] = local_built.archive_bytes
                local_requirements = parse_artifact_requirements(
                    self._manifest(dependency_dir, requirement.kind),
                    kind=requirement.kind,  # type: ignore[arg-type]
                )
                requirements_by_package.setdefault(local_built.ref.digest, []).extend(
                    local_requirements
                )
                pending_requirements.extend(local_requirements)
                continue

            # A channel belongs to a project release set, not necessarily to
            # every component in that set.  Preserve the dependency selected
            # by the current stable project release unless the same change set
            # checkpoints a replacement above.  Only projects without such a
            # component fall back to an independently published dependency.
            if requirement.key in base_packages and base_release is not None:
                dependency_plan = base_release
            else:
                try:
                    pointer = self.remote.get_channel(requirement.artifact_id, "stable")
                    dependency_plan = self.remote.get_release(
                        requirement.artifact_id,
                        pointer.release_digest,
                    )
                except Exception as exc:
                    status = getattr(exc, "status_code", None)
                    code = str(getattr(exc, "error_code", "") or "")
                    missing = status == 404 or code in {"channel_not_found", "release_not_found"} or isinstance(
                        exc, FileNotFoundError
                    )
                    if missing:
                        installed = self._installed_dependency_package(requirement)
                        if installed is None:
                            if requirement.optional:
                                continue
                            raise PublicationError(
                                f"required stable dependency is unavailable: {requirement.key}"
                            ) from exc
                        installed_built, installed_dir = installed
                        catalog.add(installed_built.ref)
                        archives[installed_built.ref.digest] = installed_built.archive_bytes
                        installed_requirements = parse_artifact_requirements(
                            self._manifest(installed_dir, requirement.kind),
                            kind=requirement.kind,  # type: ignore[arg-type]
                        )
                        requirements_by_package.setdefault(
                            installed_built.ref.digest,
                            [],
                        ).extend(installed_requirements)
                        pending_requirements.extend(installed_requirements)
                        continue
                    raise

            release_digest = (
                dependency_plan.release.release_digest
                or dependency_plan.release.computed_digest()
            )
            if release_digest in loaded_releases:
                continue
            loaded_releases.add(release_digest)
            package_by_key = {item.key: item for item in dependency_plan.packages}
            component = package_by_key.get(requirement.key)
            if component is None:
                raise PublicationError(
                    f"stable release for {requirement.key} does not own the requested component"
                )
            for package in dependency_plan.packages:
                catalog.add(package)
                archives.setdefault(package.digest, self.remote.fetch_package(package))
            for binding in dependency_plan.bindings:
                consumer = package_by_key.get(binding.consumer)
                dependency = package_by_key.get(binding.dependency)
                if consumer is None or dependency is None:
                    raise PublicationError(
                        f"dependency release has an incomplete binding: {binding.consumer} -> {binding.dependency}"
                    )
                requirements_by_package.setdefault(consumer.digest, []).append(
                    DependencyRequirement(
                        kind=dependency.kind,
                        artifact_id=dependency.artifact_id,
                        version_spec=f"=={dependency.version}",
                    )
                )

        return (
            catalog,
            {
                digest: tuple(values)
                for digest, values in requirements_by_package.items()
            },
            archives,
        )

    def current_stable(self, project_id: str) -> ReleasePlan | None:
        try:
            pointer = self.remote.get_channel(project_id, "stable")
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            code = str(getattr(exc, "error_code", "") or "")
            if status == 404 or code in {"channel_not_found", "release_not_found"} or isinstance(exc, FileNotFoundError):
                return None
            raise
        return self.remote.get_release(project_id, pointer.release_digest)

    def _channel_or_none(
        self,
        project_id: str,
        channel: str = "stable",
    ) -> ChannelPointer | None:
        try:
            return self.remote.get_channel(project_id, channel)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            code = str(getattr(exc, "error_code", "") or "")
            if (
                status == 404
                or code in {"channel_not_found", "release_not_found"}
                or isinstance(exc, (FileNotFoundError, KeyError))
            ):
                return None
            raise

    def _installed_workspace_version(self, kind: str, artifact_id: str) -> str | None:
        plural = "skills" if kind == "skill" else "scenarios"
        manifest_name = "skill.yaml" if kind == "skill" else "scenario.yaml"
        manifest_path = self.workspace_root / plural / artifact_id / manifest_name
        if not manifest_path.is_file():
            return None
        try:
            payload = yaml.safe_load(manifest_path.read_text(encoding="utf-8-sig")) or {}
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise PublicationError(
                f"installed workspace manifest is unreadable: {manifest_path}"
            ) from exc
        if not isinstance(payload, Mapping):
            raise PublicationError(
                f"installed workspace manifest must contain an object: {manifest_path}"
            )
        return str(payload.get("version") or "").strip() or None

    @staticmethod
    def _require_forward_version(candidate: str, base: str, *, source: str) -> None:
        try:
            candidate_version = Version(candidate)
            base_version = Version(base)
        except InvalidVersion as exc:
            raise PublicationError(
                f"candidate and {source} versions must be valid: {candidate!r}, {base!r}"
            ) from exc
        if candidate_version <= base_version:
            raise PublicationError(
                f"candidate version {candidate} must be newer than {source} version {base}; "
                "rebase DEV on the installed/stable release before creating a trial"
            )

    @staticmethod
    def _trial_workflow_metrics(
        artifact_dir: Path,
        *,
        kind: str,
        validation_evidence: Mapping[str, Any],
        generated_at: str,
    ) -> dict[str, Any] | None:
        manifest_name = "skill.yaml" if kind == "skill" else "scenario.yaml"
        workflow = load_manifest_bound_workflow(
            artifact_dir,
            manifest_name=manifest_name,
            allow_legacy_inline=False,
        )
        if workflow is None:
            return None
        manifest = yaml.safe_load(
            (Path(artifact_dir) / manifest_name).read_text(encoding="utf-8")
        ) or {}
        story_reports: tuple[Mapping[str, Any], ...] = tuple(
            dict(item)
            for item in validation_evidence.get("story_reports") or []
            if isinstance(item, Mapping)
        )
        if isinstance(manifest, Mapping) and isinstance(
            manifest.get("conversational"), Mapping
        ):
            conversational = compile_conversational_package(
                artifact_dir,
                manifest_name=manifest_name,
                run_stories=True,
                build_static_report=False,
                require_operation_catalog=False,
            )
            story_reports = tuple(
                dict(item)
                for item in conversational.validation.report.get("story_reports") or []
                if isinstance(item, Mapping)
            )
        context_packet = (
            dict(validation_evidence["context_packet"])
            if isinstance(validation_evidence.get("context_packet"), Mapping)
            else None
        )
        measurement = (
            dict(validation_evidence["workflow_measurement"])
            if isinstance(validation_evidence.get("workflow_measurement"), Mapping)
            else None
        )
        return workflow_metrics_evidence(
            workflow_metrics_report(
                workflow.compiled,
                story_reports=story_reports,
                context_packet=context_packet,
                measurement=measurement,
                report_id=(
                    f"workflow-metrics:trial:{kind}:{workflow.definition_digest[-24:]}"
                ),
                generated_at=generated_at,
            )
        )

    def prepare_candidate(
        self,
        *,
        kind: str,
        artifact_id: str,
        artifact_dir: Path,
        change_ids: tuple[str, ...],
        validation_evidence: Mapping[str, Any],
        current_stable: ReleasePlan | None = None,
        audience: str = "owner",
        data_mode: str = "empty",
        data_ref: str | None = None,
        data_isolation_evidence: Mapping[str, Any] | None = None,
        target_webspace_id: str = "desktop",
        target_space_kind: str = "development",
        target_zone: str | None = None,
        target_subnet_id: str | None = None,
        idempotency_key: str | None = None,
        permission_decision: bool | Mapping[str, Any] | None = None,
    ) -> PreparedCandidate:
        effective_validation_evidence = dict(validation_evidence)
        if kind == "skill":
            effective_validation_evidence["setup_publication_gate"] = publication_setup_evidence(
                artifact_dir,
                validation_evidence=validation_evidence,
            )
        record = self.load_pushed_source(kind, artifact_id)
        built = self._verify_current_source(record, artifact_dir)
        if not record.source_tree:
            verified_tree = _source_tree(
                self.remote.tree_revision(record.source_ref),
                required=True,
            )
            record = replace(record, source_tree=verified_tree)
            atomic_write_json(
                self.pushed_source_path(kind, artifact_id),
                record.to_dict(),
            )
        stable = current_stable if current_stable is not None else self.current_stable(artifact_id)
        if stable is not None:
            self._require_forward_version(
                built.ref.version,
                stable.release.version,
                source="stable",
            )
        else:
            installed_version = self._installed_workspace_version(kind, artifact_id)
            if installed_version:
                self._require_forward_version(
                    built.ref.version,
                    installed_version,
                    source="installed Workspace",
                )
        catalog, requirements_by_package, dependency_archives = self._dependency_inputs(
            kind=kind,
            artifact_dir=artifact_dir,
            own_package=built.ref,
            checkpoint_change_ids=change_ids,
            base_release=stable,
        )
        from adaos.services.contract_evolution.usage import package_usage_evidence

        contract_usage = package_usage_evidence((built,), project_id=artifact_id)
        plan = build_project_release(
            source_branch=self.release_cache.source_branch,
            project_id=artifact_id,
            version=built.ref.version,
            source_ref=record.source_ref,
            components=(built.ref,),
            catalog=catalog,
            requirements_by_package=requirements_by_package,
            validation_evidence=(effective_validation_evidence, *contract_usage),
        )
        # The CAS is non-authoritative and may safely receive verified bytes
        # before Candidate admission. Contract-preserving rebinding evidence
        # must be computed from the exact candidate and active package bytes.
        self.package_store.put(
            built.archive_bytes, expected_digest=built.ref.digest
        )
        for dependency_digest, archive in dependency_archives.items():
            self.package_store.put(archive, expected_digest=dependency_digest)
        try:
            active_lock = load_workspace_lock(
                self.workspace_root / ".adaos" / "workspace.lock.json"
            )
            conflicts, shared_rebinding_evidence = (
                unresolved_shared_skill_conflicts(
                    plan,
                    active_lock,
                    self.package_store,
                    replaced_release=_active_project_release(
                        active_lock,
                        plan.release.project_id,
                        self.release_cache,
                    ),
                )
            )
        except TrialActivationError as exc:
            raise PublicationError(str(exc)) from exc
        if conflicts:
            summary = "; ".join(
                f"{item['skill']} used by {', '.join(item['active_consumers'])}"
                for item in conflicts
            )
            raise PublicationError(
                "Trial activation would replace a shared active skill version: "
                + summary
            )
        self.release_cache.put_release(plan)
        self.remote.put_release(
            plan,
            {built.ref.digest: built.archive_bytes, **dependency_archives},
        )
        candidate_id = f"{artifact_id}-{built.ref.version.replace('.', '-')}-{built.ref.digest[-12:]}"
        candidate = candidate_from_release(
            candidate_id=candidate_id,
            release=plan.release,
            base_release=stable.release if stable is not None else None,
            package_digest=built.ref.digest,
            change_ids=change_ids,
            source_tree=record.source_tree,
        )
        candidate = record_validation(candidate, effective_validation_evidence, now=_now())

        trial_workspace = self._trial_workspace(candidate_id, release=plan.release)
        ensure_trial_workspace_shape(trial_workspace)
        trial_manager = WorkspaceActivationManager(
            workspace_root=trial_workspace,
            package_store=self.package_store,
            state_root=self.state_root / "trials" / candidate_id / "state",
            workspace_local_staging=True,
        )
        trial_idempotency_key = str(
            idempotency_key or f"candidate-trial:{candidate.digest}"
        )
        trial_activation = trial_manager.activate(
            plan,
            idempotency_key=trial_idempotency_key,
            permission_decision=permission_decision,
            audience=audience,
            data_mode=data_mode,
            data_ref=data_ref,
            fetch_package=self.remote.fetch_package,
            reload_policy={
                "mode": "skip",
                "approved_by": "artifact_pipeline.isolated_trial",
                "reason": "isolated trial Workspace is not attached to a live runtime",
            },
            health_check=lambda lock: {
                "status": "passed",
                "check": "verified_package_materialization",
                "lock_digest": lock.to_dict()["lock_digest"],
            },
        )
        trial_operation = json.loads(
            trial_manager.operation_path(trial_activation.operation_id).read_text(
                encoding="utf-8"
            )
        )
        isolation_evidence = data_isolation_evidence
        if data_mode == "empty" and isolation_evidence is None:
            isolation_evidence = {
                "status": "verified",
                "mode": "empty",
                "reason": "isolated trial Workspace has no seeded data",
            }
        trial_started_at = _now()
        candidate = begin_trial(
            candidate,
            trial_id=f"trial-{candidate_id}",
            audience=audience,
            data_mode=data_mode,  # type: ignore[arg-type]
            lock_digest=trial_activation.workspace_lock.to_dict()["lock_digest"],
            now=trial_started_at,
            data_ref=data_ref,
            isolation_evidence=isolation_evidence,
            reload_receipt=trial_operation.get("reload_receipt"),
            health_receipt=trial_operation.get("health_receipt"),
            workflow_metrics=self._trial_workflow_metrics(
                artifact_dir,
                kind=kind,
                validation_evidence=effective_validation_evidence,
                generated_at=trial_started_at,
            ),
        )
        target = {
            "zone": str(target_zone or "").strip() or None,
            "subnet_id": str(target_subnet_id or "").strip() or None,
            "webspace_id": str(target_webspace_id or "desktop").strip() or "desktop",
            "space_kind": str(target_space_kind or "development").strip()
            or "development",
            "scenario_id": artifact_id if kind == "scenario" else None,
        }
        try:
            activation_record = build_trial_activation(
                candidate=candidate.to_dict(),
                plan=plan,
                trial_id=f"trial-{candidate_id}",
                activation_operation_id=trial_activation.operation_id,
                workspace_root=self.workspace_root,
                workspace_lock=trial_activation.workspace_lock,
                target=target,
                audience=audience,
                data_mode=data_mode,
                data_ref=data_ref,
                isolation_evidence=isolation_evidence,
                health_evidence=trial_operation.get("health_receipt"),
                previous_bindings=(
                    [item.to_dict() for item in active_lock.bindings]
                    if active_lock is not None
                    else []
                ),
                shared_rebinding_evidence=shared_rebinding_evidence,
                idempotency_key=trial_idempotency_key,
                started_at=trial_started_at,
            )
            activation_record = self.trial_activations.save(activation_record)
        except TrialActivationError as exc:
            raise PublicationError(str(exc)) from exc
        self._snapshot_candidate_development_sources(candidate_id, artifact_dir)
        self.candidate_store.save(candidate)
        return PreparedCandidate(
            candidate,
            plan,
            trial_workspace,
            activation_record,
        )

    def prepare_project_candidate(
        self,
        *,
        project_id: str,
        project_dir: Path,
        source_workspace_root: Path,
        source_ref: ArtifactSourceRef,
        release_source_ref: ArtifactSourceRef | None = None,
        release_validation_evidence: tuple[Mapping[str, Any], ...] | None = None,
        change_ids: tuple[str, ...],
        validation_evidence: Mapping[str, Any],
        source_tree: str | None = None,
        current_stable: ReleasePlan | None = None,
        audience: str = "owner",
        data_mode: str = "empty",
        data_ref: str | None = None,
        data_isolation_evidence: Mapping[str, Any] | None = None,
        target_webspace_id: str = "desktop",
        target_space_kind: str = "development",
        target_zone: str | None = None,
        target_subnet_id: str | None = None,
        idempotency_key: str | None = None,
        permission_decision: bool | Mapping[str, Any] | None = None,
        isolated_shared_versions: bool = False,
    ) -> PreparedCandidate:
        """Prepare one immutable Trial from a declarative Project closure."""

        try:
            active_lock = load_workspace_lock(
                self.workspace_root / ".adaos" / "workspace.lock.json"
            )
        except TrialActivationError as exc:
            raise PublicationError(str(exc)) from exc
        composition_review = review_project_composition(project_dir=project_dir,
            workspace_root=source_workspace_root, active_workspace_lock=active_lock)
        if composition_review['requires_review'] and not isolated_shared_versions:
            summary = '; '.join(
                f"{item['ref']} declares {item['declared_version']}, active {item['active_version']}"
                + ('; not referenced by owned component manifests' if not item['source_required'] else '')
                for item in composition_review['findings'])
            raise PublicationError('Project composition requires reconciliation before Candidate preparation: ' + summary)
        built = build_workspace_project_release(
            project_dir=project_dir,
            workspace_root=source_workspace_root,
            source_ref=release_source_ref or source_ref,
            package_store=self.package_store,
            release_repository=self.release_cache,
            validation_evidence=(
                tuple(dict(item) for item in release_validation_evidence)
                if release_validation_evidence is not None
                else (dict(validation_evidence),)
            ),
            active_workspace_lock=active_lock,
        )
        plan = built.plan
        if plan.release.project_id != str(project_id or "").strip():
            raise PublicationError("Project release identity differs from requested Project")
        if self.preflight_portable_contracts is not None:
            self.preflight_portable_contracts(plan, self.package_store)
        verified_source_tree = _source_tree(source_tree)
        if not verified_source_tree:
            verified_source_tree = _source_tree(
                self.remote.tree_revision(source_ref),
                required=True,
            )
        stable = current_stable if current_stable is not None else self.current_stable(project_id)
        if stable is not None:
            self._require_forward_version(
                plan.release.version,
                stable.release.version,
                source="stable",
            )
        conflicts, shared_rebinding_evidence = unresolved_shared_skill_conflicts(
            plan,
            active_lock,
            self.package_store,
            replaced_release=_active_project_release(
                active_lock,
                plan.release.project_id,
                self.release_cache,
            ),
        )
        if conflicts and not isolated_shared_versions:
            summary = "; ".join(
                f"{item['skill']} used by {', '.join(item['active_consumers'])}"
                for item in conflicts
            )
            raise PublicationError(
                "Trial activation would replace a shared active skill version: "
                + summary
            )

        # Resolve isolated Trial admission before making a release remotely
        # visible. Authorization failure must not consume a remote version.
        release_digest = plan.release.release_digest or plan.release.computed_digest()
        candidate_id = f"{project_id}-{plan.release.version.replace('.', '-')}-{release_digest[-12:]}"
        composition = plan.release.composition_lock
        primary_ref = next(
            (member.ref for member in (composition.members if composition is not None else ()) if member.role == "primary"),
            plan.release.components[0].key,
        )
        primary_package = next((package for package in plan.release.components if package.key == primary_ref),
                               plan.release.components[0])
        trial_workspace = self._trial_workspace(candidate_id, release=plan.release)
        trial_manager = WorkspaceActivationManager(
            workspace_root=trial_workspace,
            package_store=self.package_store,
            state_root=self.state_root / "trials" / candidate_id / "state",
            workspace_local_staging=True,
        )
        permission_plan = trial_manager.plan_activation(
            plan, audience=audience, data_mode=data_mode, data_ref=data_ref,
        )["permissions"]
        if permission_plan["introduced"]:
            decision = permission_decision(dict(permission_plan)) if callable(permission_decision) else permission_decision
            if isinstance(decision, Mapping):
                approved = decision.get("approved") is True or decision.get("allowed") is True
                if "reviewed_release_digest" in decision:
                    approved = (approved and decision["reviewed_release_digest"] == release_digest
                                and decision.get("package_digest") == primary_package.digest
                                and decision.get("reviewed_permissions") == sorted(permission_plan["introduced"]))
            else:
                approved = decision is True
            if not approved:
                from adaos.domain.application_access import ApplicationPermissionProfile

                composition = plan.release.composition_lock
                profile = ApplicationPermissionProfile.from_mapping(composition.permission_profile if composition else None)
                introduced = set(permission_plan["introduced"])
                raise TrialPermissionReviewRequired(permission_plan["introduced"], review={
                    "project_id": project_id, "version": plan.release.version, "candidate_id": candidate_id,
                    "release_digest": release_digest, "component_type": primary_package.kind,
                    "component_id": primary_package.artifact_id, "package_digest": primary_package.digest,
                    "package_version": primary_package.version,
                    "permission_purposes": {item.permission_id: item.purpose for item in (*profile.required, *profile.optional)
                                           if item.permission_id in introduced},
                })
            permission_decision = decision

        archives: dict[str, bytes] = {}
        for package in plan.packages:
            try:
                archive = self.package_store.read(package.digest)
            except FileNotFoundError:
                archive = self.remote.fetch_package(package)
                self.package_store.put(archive, expected_digest=package.digest)
            archives[package.digest] = archive
        self.remote.put_release(plan, archives)
        try:
            existing_candidate = self.candidate_store.load(candidate_id)
        except FileNotFoundError:
            existing_candidate = None
        if existing_candidate is not None:
            activation_record = self.trial_activations.load(candidate_id)
            expected_identity = {
                "project_id": project_id,
                "version": plan.release.version,
                "release_digest": release_digest,
                "package_digest": primary_package.digest,
                "source_ref": plan.release.source_ref,
                "verification_source_ref": source_ref,
                "source_tree": verified_source_tree,
                "change_ids": tuple(sorted(change_ids)),
            }
            observed_identity = {
                "project_id": existing_candidate.project_id,
                "version": existing_candidate.version,
                "release_digest": existing_candidate.release_digest,
                "package_digest": existing_candidate.package_digest,
                "source_ref": existing_candidate.source_ref,
                "verification_source_ref": (
                    existing_candidate.verification_source_ref
                    or self._candidate_verification_source_ref(existing_candidate, plan)
                ),
                "source_tree": existing_candidate.source_tree,
                "change_ids": tuple(sorted(existing_candidate.change_ids)),
            }
            expected_change_ids = set(expected_identity.pop("change_ids"))
            observed_change_ids = set(observed_identity.pop("change_ids"))
            compatible_change_ids = bool(observed_change_ids) and (
                observed_change_ids <= expected_change_ids
                or expected_change_ids <= observed_change_ids
            )
            if observed_identity != expected_identity or not compatible_change_ids:
                raise PublicationError(
                    "existing Project candidate identity differs from the prepared release"
                )
            candidate_ref = (
                activation_record.get("candidate_ref")
                if isinstance(activation_record, Mapping)
                and isinstance(activation_record.get("candidate_ref"), Mapping)
                else {}
            )
            exact_activation = bool(
                activation_record
                and str(activation_record.get("status") or "")
                in {"active", "completed"}
                and str(candidate_ref.get("candidate_id") or "") == candidate_id
                and str(candidate_ref.get("release_digest") or "") == release_digest
                and str(candidate_ref.get("package_digest") or "")
                == primary_package.digest
            )
            if existing_candidate.status in {"trial", "accepted"} and exact_activation:
                self._snapshot_project_candidate_development_sources(
                    candidate_id,
                    project_id=project_id,
                    project_dir=project_dir,
                    source_workspace_root=source_workspace_root,
                    plan=plan,
                )
                trial_workspace = self._trial_workspace(candidate_id)
                ensure_trial_workspace_shape(trial_workspace)
                return PreparedCandidate(
                    existing_candidate,
                    plan,
                    trial_workspace,
                    dict(activation_record),
                )
            raise PublicationError(
                "existing Project candidate has no exact resumable Trial activation"
            )
        candidate = candidate_from_release(
            candidate_id=candidate_id,
            release=plan.release,
            base_release=stable.release if stable is not None else None,
            package_digest=primary_package.digest,
            change_ids=change_ids,
            source_tree=verified_source_tree,
            verification_source_ref=source_ref,
        )
        candidate = record_validation(candidate, validation_evidence, now=_now())

        ensure_trial_workspace_shape(trial_workspace)
        trial_idempotency_key = str(
            idempotency_key or f"candidate-trial:{candidate.digest}"
        )
        trial_activation = trial_manager.activate(
            plan,
            idempotency_key=trial_idempotency_key,
            permission_decision=permission_decision,
            audience=audience,
            data_mode=data_mode,
            data_ref=data_ref,
            fetch_package=self.remote.fetch_package,
            reload_policy={
                "mode": "skip",
                "approved_by": "artifact_pipeline.isolated_trial",
                "reason": "isolated trial Workspace is not attached to a live runtime",
            },
            health_check=lambda lock: {
                "status": "passed",
                "check": "verified_package_materialization",
                "lock_digest": lock.to_dict()["lock_digest"],
            },
        )
        trial_operation = json.loads(
            trial_manager.operation_path(trial_activation.operation_id).read_text(
                encoding="utf-8"
            )
        )
        isolation_evidence = data_isolation_evidence
        if data_mode == "empty" and isolation_evidence is None:
            isolation_evidence = {
                "status": "verified",
                "mode": "empty",
                "reason": "isolated trial Workspace has no seeded data",
            }
        if conflicts and isolated_shared_versions:
            # This opt-in changes no active Workspace binding. The exact
            # closure below is materialized under the Candidate's Trial root;
            # global publication still requires its normal shared-skill checks.
            isolation_evidence = {
                **dict(isolation_evidence or {}),
                "shared_versions": {
                    "mode": "isolated_trial_only",
                    "workspace_rebinding_authorized": False,
                    "conflicts": conflicts,
                },
            }
        trial_started_at = _now()
        primary_kind, _, primary_id = primary_ref.partition(":")
        primary_collection = "skills" if primary_kind == "skill" else "scenarios"
        primary_dir = Path(source_workspace_root) / primary_collection / primary_id
        workflow_metrics = self._trial_workflow_metrics(
            primary_dir,
            kind=primary_kind,
            validation_evidence=validation_evidence,
            generated_at=trial_started_at,
        )
        candidate = begin_trial(
            candidate,
            trial_id=f"trial-{candidate_id}",
            audience=audience,
            data_mode=data_mode,  # type: ignore[arg-type]
            lock_digest=trial_activation.workspace_lock.to_dict()["lock_digest"],
            now=trial_started_at,
            data_ref=data_ref,
            isolation_evidence=isolation_evidence,
            reload_receipt=trial_operation.get("reload_receipt"),
            health_receipt=trial_operation.get("health_receipt"),
            workflow_metrics=workflow_metrics,
        )
        scenario_id = (
            primary_id
            if primary_kind == "scenario"
            else next(
                (
                    package.artifact_id
                    for package in plan.release.components
                    if package.kind == "scenario"
                ),
                None,
            )
        )
        target = {
            "zone": str(target_zone or "").strip() or None,
            "subnet_id": str(target_subnet_id or "").strip() or None,
            "webspace_id": str(target_webspace_id or "desktop").strip() or "desktop",
            "space_kind": str(target_space_kind or "development").strip()
            or "development",
            "scenario_id": scenario_id,
        }
        try:
            activation_record = build_trial_activation(
                candidate=candidate.to_dict(),
                plan=plan,
                trial_id=f"trial-{candidate_id}",
                activation_operation_id=trial_activation.operation_id,
                workspace_root=self.workspace_root,
                workspace_lock=trial_activation.workspace_lock,
                target=target,
                audience=audience,
                data_mode=data_mode,
                data_ref=data_ref,
                isolation_evidence=isolation_evidence,
                health_evidence=trial_operation.get("health_receipt"),
                previous_bindings=(
                    [item.to_dict() for item in active_lock.bindings]
                    if active_lock is not None
                    else []
                ),
                shared_rebinding_evidence=shared_rebinding_evidence,
                idempotency_key=trial_idempotency_key,
                started_at=trial_started_at,
            )
            activation_record = self.trial_activations.save(activation_record)
        except TrialActivationError as exc:
            raise PublicationError(str(exc)) from exc
        self._snapshot_project_candidate_development_sources(
            candidate_id,
            project_id=project_id,
            project_dir=project_dir,
            source_workspace_root=source_workspace_root,
            plan=plan,
        )
        self.candidate_store.save(candidate)
        return PreparedCandidate(
            candidate,
            plan,
            trial_workspace,
            activation_record,
        )

    def decide_candidate(
        self, candidate_id: str, *, accepted: bool,
        observations: tuple[Mapping[str, Any], ...] = (),
    ) -> CandidateRecord:
        from .candidate_decisions import LocalCandidateDecisionService, LocalCandidateDecisionError
        try:
            return LocalCandidateDecisionService(state_root=self.state_root, workspace_root=self.workspace_root,
                trial_workspace=self._trial_workspace, candidate_store=self.candidate_store,
                trial_activations=self.trial_activations, workspace_switch=replace_with_retry).decide_candidate(candidate_id,
                    accepted=accepted, observations=observations)
        except LocalCandidateDecisionError as exc:
            raise PublicationError(str(exc)) from exc

    def get_trial_activation(self, candidate_id: str) -> dict[str, Any] | None:
        try:
            return self.trial_activations.load(str(candidate_id or "").strip())
        except TrialActivationError as exc:
            raise PublicationError(str(exc)) from exc

    def reconcile_trial_activation(self, candidate_id: str) -> dict[str, Any]:
        """Rebuild missing derived Trial runtime state from the exact release."""

        token = str(candidate_id or "").strip()
        record = self.get_trial_activation(token)
        if record is None:
            raise PublicationError("TrialActivation record is missing")
        if str(record.get("status") or "") not in {"active", "reconciling"}:
            raise PublicationError("TrialActivation is not active")
        runtime_binding = (
            dict(record.get("runtime_binding") or {})
            if isinstance(record.get("runtime_binding"), Mapping)
            else {}
        )
        target = self._trial_workspace(token)
        if target.is_dir():
            ensure_trial_workspace_shape(target)
            if (target / ".adaos" / "workspace.lock.json").is_file():
                return record
        candidate = self.candidate_store.load(token)
        plan = self.release_cache.get_release(
            candidate.project_id,
            candidate.release_digest,
        )
        try:
            active_lock = load_workspace_lock(
                self.workspace_root / ".adaos" / "workspace.lock.json"
            )
            conflicts, shared_rebinding_evidence = (
                unresolved_shared_skill_conflicts(
                    plan,
                    active_lock,
                    self.package_store,
                    replaced_release=_active_project_release(
                        active_lock,
                        plan.release.project_id,
                        self.release_cache,
                    ),
                )
            )
        except TrialActivationError as exc:
            raise PublicationError(str(exc)) from exc
        if conflicts:
            raise PublicationError("TrialActivation reconciliation found a shared-skill conflict")
        started = _now()
        self.trial_activations.update(token, status="reconciling")
        ensure_trial_workspace_shape(target)
        manager = WorkspaceActivationManager(
            workspace_root=target,
            package_store=self.package_store,
            state_root=self.state_root / "trials" / token / "state",
            workspace_local_staging=True,
        )
        generation = int(runtime_binding.get("reconciliation_generation") or 0) + 1
        activation = manager.activate(
            plan,
            idempotency_key=f"candidate-trial-reconcile:{candidate.digest}:{generation}",
            audience=str(record.get("audience") or "owner"),
            data_mode=str(record.get("data_mode") or "empty"),
            data_ref=str(record.get("data_ref") or "").strip() or None,
            fetch_package=self.remote.fetch_package,
            reload_policy={
                "mode": "skip",
                "approved_by": "artifact_pipeline.runtime_trial_reconcile",
                "reason": "rebuilding isolated Trial Workspace state",
            },
            health_check=lambda lock: {
                "status": "passed",
                "check": "verified_trial_reconstruction",
                "lock_digest": lock.to_dict()["lock_digest"],
            },
        )
        next_binding = {
            **runtime_binding,
            "path": str(target),
            "activation_operation_id": activation.operation_id,
            "workspace_lock_digest": activation.workspace_lock.to_dict()["lock_digest"],
            "reconciliation_generation": generation,
        }
        return self.trial_activations.update(
            token,
            status="active",
            runtime_binding=next_binding,
            reconciled_at=started,
            health_evidence={
                "status": "passed",
                "check": "verified_trial_reconstruction",
            },
            shared_rebinding_evidence=shared_rebinding_evidence,
        )

    def get_candidate(self, candidate_id: str) -> CandidateRecord:
        """Return one immutable-identity candidate without changing its trial."""

        token = str(candidate_id or "").strip()
        if not token:
            raise PublicationError("candidate_id is required")
        return self.candidate_store.load(token)

    def prepare_rebased_candidate(
        self,
        stale_candidate_id: str,
        *,
        kind: str,
        artifact_id: str,
        artifact_dir: Path,
        validation_evidence: Mapping[str, Any],
        audience: str = "owner",
        data_mode: str = "empty",
        data_ref: str | None = None,
        data_isolation_evidence: Mapping[str, Any] | None = None,
        target_webspace_id: str = "desktop",
        target_space_kind: str = "development",
        target_zone: str | None = None,
        target_subnet_id: str | None = None,
        idempotency_key: str | None = None,
        permission_decision: bool | Mapping[str, Any] | None = None,
    ) -> PreparedCandidate:
        stale = self.candidate_store.load(stale_candidate_id)
        if stale.status != "stale":
            raise PublicationError("candidate must be stale before it can be reapplied")
        plan = self.load_rebase_plan(stale_candidate_id)
        current = self.current_stable(stale.project_id)
        if current is None:
            raise PublicationError("rebase target stable release is no longer available")
        current_digest = current.release.release_digest or current.release.computed_digest()
        if current_digest != plan.target_base_digest:
            raise PublicationError("rebase target moved again; create a new rebase plan")
        evidence = {
            **dict(validation_evidence),
            "rebase": {
                "replaces_candidate_id": stale_candidate_id,
                "target_base_release": plan.target_base_release,
                "target_base_digest": plan.target_base_digest,
                "change_ids": list(plan.change_ids),
            },
        }
        return self.prepare_candidate(
            kind=kind,
            artifact_id=artifact_id,
            artifact_dir=artifact_dir,
            change_ids=plan.change_ids,
            validation_evidence=evidence,
            current_stable=current,
            audience=audience,
            data_mode=data_mode,
            data_ref=data_ref,
            data_isolation_evidence=data_isolation_evidence,
            target_webspace_id=target_webspace_id,
            target_space_kind=target_space_kind,
            target_zone=target_zone,
            target_subnet_id=target_subnet_id,
            idempotency_key=idempotency_key,
            permission_decision=permission_decision,
        )

    def prepare_candidate_promotion(self, candidate_id: str) -> None:
        """Stage immutable release facts and development sources ahead of data cutover."""
        try:
            with mutation_lock(self.promotion_lock_path(candidate_id)):
                self._promote_under_lease(candidate_id, prepare_only=True)
        except MutationLockTimeout as exc:
            raise PublicationError("candidate promotion is already running") from exc

    def promote(
        self,
        candidate_id: str,
        *,
        health_check=None,
        reload_runtime=None,
        health_policy=None,
        reload_policy=None,
        permission_decision=None,
        migration_executor=None,
        migration_rollback=None,
    ) -> PromotionResult:
        try:
            with mutation_lock(self.promotion_lock_path(candidate_id)):
                result = self._promote_under_lease(
                    candidate_id,
                    health_check=health_check,
                    reload_runtime=reload_runtime,
                    health_policy=health_policy,
                    reload_policy=reload_policy,
                    permission_decision=permission_decision,
                    migration_executor=migration_executor,
                    migration_rollback=migration_rollback,
                )
                assert result is not None  # Only the preparation path stops before cutover.
                return result
        except MutationLockTimeout as exc:
            raise PublicationError("candidate promotion is already running") from exc

    def _promote_under_lease(
        self,
        candidate_id: str,
        *,
        health_check=None,
        reload_runtime=None,
        health_policy=None,
        reload_policy=None,
        permission_decision=None,
        migration_executor=None,
        migration_rollback=None,
        prepare_only: bool = False,
    ) -> PromotionResult | None:
        candidate = self.candidate_store.load(candidate_id)
        plan = self.release_cache.get_release(candidate.project_id, candidate.release_digest)
        operation = self.load_promotion(candidate_id)
        if operation is not None and operation.get("release_digest") != candidate.release_digest:
            raise PublicationError("promotion operation is bound to another release digest")
        if prepare_only and operation is not None and not promotion_is_only_preparation(operation, candidate.release_digest):
            return None  # An existing cutover resumes under its original effect boundary.
        terminal_receipts = {
            "channel_moved",
            "development_sources_projected",
            "workspace_activated",
            "projection_recorded",
            "subscription_saved",
        }
        operation_receipts = (
            operation.get("receipts")
            if isinstance(operation, Mapping)
            and isinstance(operation.get("receipts"), Mapping)
            else {}
        )
        terminal_receipts_complete = terminal_receipts.issubset(operation_receipts)
        legacy_terminal_receipts = terminal_receipts - {"development_sources_projected"}
        legacy_completed = (
            operation is not None
            and (
                operation.get("status") == "completed"
                or (
                    operation.get("phase") == "completed"
                    and bool(operation.get("completed_at"))
                )
            )
            and legacy_terminal_receipts.issubset(operation_receipts)
        )
        if legacy_completed and not terminal_receipts_complete:
            source_preparation = operation_receipts.get("development_sources_prepared")
            if not isinstance(source_preparation, Mapping):
                source_preparation = self._prepare_development_source_projection(
                    candidate=candidate,
                    plan=plan,
                )
                self._promotion_receipt(
                    operation,
                    "development_sources_prepared",
                    source_preparation,
                )
            projected_sources = self._project_development_sources(
                source_preparation,
                plan=plan,
            )
            self._promotion_receipt(
                operation,
                "development_sources_projected",
                projected_sources,
            )
            operation["status"] = "completed"
            operation["phase"] = "completed"
            operation["source_projection_reconciled_at"] = _now()
            self._write_promotion(operation)
            return self._completed_promotion_result(
                candidate,
                plan,
                operation,
                reload_runtime=reload_runtime,
                health_check=health_check,
                reload_policy=reload_policy,
                health_policy=health_policy,
            )
        if operation is not None and terminal_receipts_complete and (
            operation.get("status") == "completed"
            or (
                operation.get("phase") == "completed"
                and bool(operation.get("completed_at"))
            )
        ):
            if operation.get("status") != "completed":
                operation["status"] = "completed"
                operation["reconciled_at"] = _now()
                operation.pop("error", None)
                operation.pop("paused_at", None)
                self._write_promotion(operation)
            return self._completed_promotion_result(
                candidate,
                plan,
                operation,
                reload_runtime=reload_runtime,
                health_check=health_check,
                reload_policy=reload_policy,
                health_policy=health_policy,
            )

        if operation is None:
            stable = self.current_stable(candidate.project_id)
            base_receipt = self._reviewed_base_receipt(candidate, stable.release if stable else None)
            fresh, stale_reason = assess_freshness(
                candidate,
                stable.release if stable is not None else None,
            )
            if not fresh and not base_receipt:
                if stable is None:
                    raise PublicationError(
                        f"candidate is stale but no target stable release is available: {stale_reason}"
                    )
                reason = stale_reason or "base_release_moved"
                candidate = mark_stale(candidate, reason=reason, now=_now())
                self.candidate_store.save(candidate)
                rebase_plan = CandidateRebasePlan(
                    candidate_id=candidate.candidate_id,
                    project_id=candidate.project_id,
                    stale_reason=reason,
                    change_ids=candidate.change_ids,
                    previous_base_release=candidate.base_release,
                    previous_base_digest=candidate.base_release_digest,
                    target_base_release=f"{stable.release.project_id}@{stable.release.version}",
                    target_base_digest=(
                        stable.release.release_digest or stable.release.computed_digest()
                    ),
                    target_source_ref=stable.release.source_ref,
                    path_scope=candidate.source_ref.path_scope,
                    created_at=_now(),
                )
                atomic_write_json(self.rebase_plan_path(candidate.candidate_id), rebase_plan.to_dict())
                raise PublicationStaleError(rebase_plan)
            assert_promotable(
                candidate,
                plan.release,
                None if base_receipt else stable.release if stable is not None else None,
            )
            verification_source_ref = self._verify_candidate_public_source(candidate, plan)
            expected_base_digest = (
                stable.release.release_digest or stable.release.computed_digest()
                if stable is not None
                else None
            )
            operation = {
                "schema": PROMOTION_OPERATION_SCHEMA,
                "candidate_id": candidate_id,
                "project_id": candidate.project_id,
                "release_digest": candidate.release_digest,
                "expected_base_digest": expected_base_digest,
                "status": "running",
                "phase": "admitted",
                "stable_cutover_started": False,
                "created_at": _now(),
                "updated_at": _now(),
                "events": [],
                "receipts": {},
            }
            if base_receipt:
                operation['receipts']['reviewed_genesis_base_admission'] = dict(base_receipt)
            self._promotion_receipt(
                operation,
                "admitted",
                {
                    "base_release": candidate.base_release,
                    "base_release_digest": candidate.base_release_digest,
                    "source_revision": candidate.source_ref.revision,
                    "verification_source_ref": verification_source_ref.to_dict(),
                    "source_tree": candidate.source_tree,
                    "source_checkpoint": self.source_checkpoints.receipt(candidate),
                },
            )

        operation["status"] = "running"
        operation.pop("error", None)
        operation.pop("paused_at", None)
        self._write_promotion(operation)
        receipts = operation.setdefault("receipts", {})
        try:
            activation_manager = WorkspaceActivationManager(
                workspace_root=self.workspace_root,
                package_store=self.package_store,
                state_root=self.state_root / "activation",
                attestation_admission=self.attestation_admission,
            )
            slot_id = self._workspace_slot_id(
                candidate.project_id,
                activation_manager=activation_manager,
            )
            workflow_receipt = receipts.get("workflow_admitted")
            workflow_admission: Mapping[str, Any]
            try:
                if isinstance(workflow_receipt, Mapping):
                    raw_admission = workflow_receipt.get("admission")
                    if not isinstance(raw_admission, Mapping):
                        raise PublicationError(
                            "promotion workflow admission receipt has no admission record"
                        )
                    try:
                        activation_manager.validate_release_admission(plan, raw_admission, slot_id=slot_id)
                    except ActivationError:
                        recovered = receipts.get('activation_recovered') or {}
                        recovered_operation = activation_manager._read_operation(str(recovered.get('operation_id') or '')) if recovered.get('operation_id') else None
                        proof = (recovered_operation or {}).get('recovery_receipt') or {}
                        verified_rollback = (recovered_operation and recovered_operation.get('status') == 'recovered'
                            and proof.get('mode') == 'already_rolled_back_unrelated_lock_advance'
                            and proof.get('observed_lock_digest') == activation_manager._lock_digest(activation_manager.load_lock()))
                        if not (verified_rollback or promotion_is_only_preparation(operation, candidate.release_digest)):
                            raise
                        # Recheck the whole Workspace after unrelated changes.
                        # A started cutover can do this only after a verified rollback.
                        fresh = activation_manager.admit_release_candidate(plan, slot_id=slot_id,
                            fetch_package=self.remote.fetch_package)
                        if verified_rollback:
                            self._promotion_receipt(operation, 'workflow_admission_reconciled', {
                                'previous_admission': dict(raw_admission), 'admission': fresh,
                                'activation_recovery_operation_id': recovered['operation_id']})
                        self._promotion_receipt(operation, 'workflow_admitted', {'admission': fresh})
                        raw_admission = fresh
                    workflow_admission = raw_admission
                else:
                    admission = activation_manager.admit_release_candidate(
                        plan,
                        slot_id=slot_id,
                        fetch_package=self.remote.fetch_package,
                    )
                    self._promotion_receipt(
                        operation,
                        "workflow_admitted",
                        {"admission": admission},
                    )
                    workflow_admission = admission
            except ActivationError as exc:
                raise PublicationError(
                    f"workflow publication admission failed: {exc}"
                ) from exc

            published_result: AttestationPublicationResult | None = None
            attestation_receipt = receipts.get("attestations_published")
            if isinstance(attestation_receipt, Mapping):
                if self.attestation_publisher is None:
                    raise PublicationError(
                        "promotion requires its configured attestation publisher to resume"
                    )
                raw_publication = attestation_receipt.get("publication")
                if not isinstance(raw_publication, Mapping):
                    raise PublicationError(
                        "promotion attestation receipt has no publication result"
                    )
                published_result = self.attestation_publisher.load(
                    str(raw_publication.get("operation_id") or "")
                )
                persisted = published_result.to_dict()
                if persisted != dict(raw_publication) or published_result.status != "completed":
                    raise PublicationError(
                        "promotion attestation receipt does not match completed publisher state"
                    )
            elif self.attestation_publisher is not None:
                published_result = self.attestation_publisher.publish(
                    plan,
                    idempotency_key=f"stable-attestations:{candidate.release_digest}",
                )
                if published_result.status != "completed":
                    raise PublicationError("release attestations are not fully published")
                self._promotion_receipt(
                    operation,
                    "attestations_published",
                    {"publication": published_result.to_dict()},
                )

            if published_result is not None:
                exact_set = published_result.release_attestation_set(plan)
                binding_receipt = receipts.get("attestations_bound")
                if isinstance(binding_receipt, Mapping):
                    raw_set = binding_receipt.get("attestation_set")
                    if not isinstance(raw_set, Mapping):
                        raise PublicationError(
                            "promotion attestation binding receipt has no exact set"
                        )
                    expected_set = ReleaseAttestationSet.from_mapping(raw_set).validate_plan(plan)
                    observed_set = self.remote.get_release_attestation_set(
                        candidate.project_id,
                        candidate.release_digest,
                    ).validate_plan(plan)
                    if observed_set != expected_set or observed_set != exact_set:
                        raise PublicationError(
                            "remote release attestation binding differs from promotion receipt"
                        )
                else:
                    binding_state = operation.get("attestation_binding")
                    if isinstance(binding_state, dict):
                        if binding_state.get("status") in {"dispatching", "uncertain"}:
                            if binding_state.get("status") == "dispatching":
                                binding_state["status"] = "uncertain"
                                binding_state["last_error"] = (
                                    "promotion interrupted after binding dispatch intent"
                                )
                                binding_state["updated_at"] = _now()
                                self._write_promotion(operation)
                            raise PublicationError(
                                "release attestation binding outcome is uncertain; "
                                "reconcile it explicitly before resuming promotion"
                            )
                        raise PublicationError(
                            "promotion has an invalid attestation binding state"
                        )
                    binding_state = {
                        "status": "dispatching",
                        "attestation_set": exact_set.to_dict(),
                        "updated_at": _now(),
                    }
                    operation["attestation_binding"] = binding_state
                    self._write_promotion(operation)
                    try:
                        bound = self.remote.put_release_attestation_set(exact_set).validate_plan(plan)
                    except Exception as exc:
                        binding_state["status"] = "uncertain"
                        binding_state["last_error"] = f"{type(exc).__name__}: {exc}"[:1024]
                        binding_state["updated_at"] = _now()
                        self._write_promotion(operation)
                        raise
                    if bound != exact_set:
                        raise PublicationError(
                            "remote registry bound a different release attestation set"
                        )
                    binding_state["status"] = "completed"
                    binding_state["completed_via"] = "write_acknowledgement"
                    binding_state["updated_at"] = _now()
                    self._promotion_receipt(
                        operation,
                        "attestations_bound",
                        {"attestation_set": bound.to_dict()},
                    )

            source_preparation = receipts.get("development_sources_prepared")
            if not isinstance(source_preparation, Mapping):
                source_preparation = self._prepare_development_source_projection(
                    candidate=candidate,
                    plan=plan,
                )
                self._promotion_receipt(
                    operation,
                    "development_sources_prepared",
                    source_preparation,
                )

            if prepare_only:
                operation["status"] = "prepared"
                operation["phase"] = "cutover_prepared"
                self._write_promotion(operation)
                return None
            if operation.get("stable_cutover_started") is False:
                # A crash while changing the remote pointer needs reconciliation,
                # even if its acknowledgement never reached this journal.
                operation["stable_cutover_started"] = True
                self._write_promotion(operation)

            channel_receipt = receipts.get("channel_moved")
            if isinstance(channel_receipt, Mapping):
                pointer = ChannelPointer.from_mapping(channel_receipt["pointer"])
                observed_pointer = self.remote.get_channel(candidate.project_id, "stable")
                if observed_pointer.release_digest != candidate.release_digest:
                    raise PublicationError(
                        "stable moved again after candidate promotion; local continuation is blocked"
                    )
                pointer = observed_pointer
            else:
                observed_pointer = self._channel_or_none(candidate.project_id, "stable")
                if (
                    observed_pointer is not None
                    and observed_pointer.release_digest == candidate.release_digest
                ):
                    pointer = observed_pointer
                else:
                    expected = operation.get("expected_base_digest")
                    observed_digest = (
                        observed_pointer.release_digest if observed_pointer is not None else None
                    )
                    if observed_digest != expected:
                        raise PublicationError(
                            "stable changed after promotion admission: "
                            f"expected {expected or '<absent>'}, "
                            f"observed {observed_digest or '<absent>'}"
                        )
                    pointer = self.remote.set_channel(
                        plan,
                        "stable",
                        expected_release_digest=expected,
                    )
                self._promotion_receipt(
                    operation,
                    "channel_moved",
                    {"pointer": pointer.to_dict()},
                )

            activation_receipt = receipts.get("workspace_activated")
            if isinstance(activation_receipt, Mapping):
                raw_lock = activation_receipt.get("workspace_lock")
                if not isinstance(raw_lock, Mapping):
                    raise PublicationError("promotion activation receipt has no WorkspaceLock")
                if not isinstance(activation_receipt.get("reload_receipt"), Mapping) or not isinstance(
                    activation_receipt.get("health_receipt"), Mapping
                ):
                    raise PublicationError(
                        "promotion activation predates mandatory reload/health receipts"
                    )
                activation = ActivationResult(
                    operation_id=str(activation_receipt.get("operation_id") or ""),
                    status="completed",
                    workspace_lock=WorkspaceLock.from_mapping(raw_lock),
                    release_digest=candidate.release_digest,
                    idempotent_replay=True,
                )
            else:
                activation_key = f"stable:{candidate.release_digest}"
                recovery_receipt = receipts.get("activation_recovered")
                if isinstance(recovery_receipt, Mapping):
                    activation_key = str(
                        recovery_receipt.get("new_idempotency_key") or ""
                    ).strip()
                    if not activation_key:
                        raise PublicationError(
                            "promotion activation recovery receipt has no next idempotency key"
                        )
                activation = activation_manager.activate(
                    plan,
                    idempotency_key=activation_key,
                    slot_id=slot_id,
                    fetch_package=self.remote.fetch_package,
                    reload_runtime=reload_runtime,
                    health_check=health_check,
                    reload_policy=reload_policy,
                    health_policy=health_policy,
                    permission_decision=permission_decision,
                    migration_executor=migration_executor,
                    migration_rollback=migration_rollback,
                    repair_reporter=self._record_builder_repair,
                    desired_lock_updated_at=str(
                        workflow_admission["desired_lock_updated_at"]
                    ),
                )
                activation_operation = json.loads(
                    activation_manager.operation_path(activation.operation_id).read_text(
                        encoding="utf-8"
                    )
                )
                self._promotion_receipt(
                    operation,
                    "workspace_activated",
                    {
                        "operation_id": activation.operation_id,
                        "lock_digest": activation.workspace_lock.to_dict()["lock_digest"],
                        "workspace_lock": activation.workspace_lock.to_dict(),
                        "reload_receipt": activation_operation["reload_receipt"],
                        "health_receipt": activation_operation["health_receipt"],
                        "superseded_slots": list(
                            (
                                activation_operation.get("slot_plan")
                                if isinstance(activation_operation.get("slot_plan"), Mapping)
                                else {}
                            ).get("removed")
                            or []
                        ),
                    },
                )

            if not isinstance(receipts.get("development_sources_projected"), Mapping):
                projected_sources = self._project_development_sources(
                    source_preparation,
                    plan=plan,
                )
                self._promotion_receipt(
                    operation,
                    "development_sources_projected",
                    projected_sources,
                )

            if not isinstance(receipts.get("projection_recorded"), Mapping):
                self.release_cache.put_release(plan)
                self._record_workspace_projection(plan)
                self._promotion_receipt(
                    operation,
                    "projection_recorded",
                    {"release_digest": candidate.release_digest},
                )

            subscription_receipt = receipts.get("subscription_saved")
            if isinstance(subscription_receipt, Mapping):
                raw_subscription = subscription_receipt.get("subscription")
                if not isinstance(raw_subscription, Mapping):
                    raise PublicationError("promotion receipt has no stable subscription")
                subscription = StableSubscription.from_mapping(raw_subscription)
            else:
                subscription = StableSubscription(
                    project_id=candidate.project_id,
                    installed_release=pointer.release,
                    installed_digest=pointer.release_digest,
                )
                activation_receipt = receipts.get("workspace_activated")
                superseded_slots = (
                    activation_receipt.get("superseded_slots")
                    if isinstance(activation_receipt, Mapping)
                    and isinstance(activation_receipt.get("superseded_slots"), list)
                    else []
                )
                superseded_project_ids = tuple(
                    str(item.get("project_id") or "").strip()
                    for item in superseded_slots
                    if isinstance(item, Mapping)
                    and str(item.get("project_id") or "").strip()
                )
                removed_subscriptions = self.subscriptions.reconcile(
                    subscription,
                    remove_project_ids=superseded_project_ids,
                )
                self._promotion_receipt(
                    operation,
                    "subscription_saved",
                    {
                        "subscription": subscription.to_dict(),
                        "removed_subscriptions": [
                            item.to_dict() for item in removed_subscriptions
                        ],
                    },
                )

            operation["status"] = "completed"
            operation["phase"] = "completed"
            operation["completed_at"] = _now()
            self._write_promotion(operation)
            return PromotionResult(candidate, plan, pointer, activation, subscription)
        except Exception as exc:
            operation["status"] = "paused"
            operation["error"] = f"{type(exc).__name__}: {exc}"
            operation["paused_at"] = _now()
            self._write_promotion(operation)
            raise

    def _completed_promotion_result(
        self,
        candidate: CandidateRecord,
        plan: ReleasePlan,
        operation: dict[str, Any],
        *,
        reload_runtime=None,
        health_check=None,
        reload_policy: Mapping[str, Any] | None = None,
        health_policy: Mapping[str, Any] | None = None,
    ) -> PromotionResult:
        """Materialize a terminal promotion exclusively from durable receipts.

        A completed promotion is immutable.  Revalidating its pre-activation
        admission against a later merged WorkspaceLock can manufacture drift
        (notably after an explicit activation recovery) and must never cause a
        second registry write or activation.  We instead verify that the
        currently installed lock still contains the exact promoted dependency
        closure and return the recorded terminal result.
        """

        receipts = operation.get("receipts")
        if not isinstance(receipts, Mapping):
            raise PublicationError("completed promotion has no durable receipts")
        channel_receipt = receipts.get("channel_moved")
        activation_receipt = receipts.get("workspace_activated")
        subscription_receipt = receipts.get("subscription_saved")
        if not isinstance(channel_receipt, Mapping):
            raise PublicationError("completed promotion has no channel receipt")
        if not isinstance(activation_receipt, Mapping):
            raise PublicationError("completed promotion has no activation receipt")
        if not isinstance(subscription_receipt, Mapping):
            raise PublicationError("completed promotion has no subscription receipt")
        raw_lock = activation_receipt.get("workspace_lock")
        raw_subscription = subscription_receipt.get("subscription")
        if not isinstance(raw_lock, Mapping):
            raise PublicationError("completed promotion activation receipt has no WorkspaceLock")
        if not isinstance(raw_subscription, Mapping):
            raise PublicationError("completed promotion receipt has no stable subscription")
        recorded_lock = WorkspaceLock.from_mapping(raw_lock)
        manager = WorkspaceActivationManager(
            workspace_root=self.workspace_root,
            package_store=self.package_store,
            state_root=self.state_root / "activation",
            attestation_admission=self.attestation_admission,
        )
        active_lock = manager.load_lock()
        active_components = {
            item.key: item for item in (active_lock.components if active_lock else ())
        }
        missing_or_changed = [
            package.key
            for package in plan.packages
            if package.key not in active_components
            or active_components[package.key].digest != package.digest
        ]
        if missing_or_changed:
            raise PublicationError(
                "completed promotion dependency closure is no longer active: "
                + ", ".join(sorted(missing_or_changed))
            )
        self._reconcile_completed_promotion_workspace_source(
            candidate,
            plan,
            operation,
            manager=manager,
            active_lock=active_lock,
            reload_runtime=reload_runtime,
            health_check=health_check,
            reload_policy=reload_policy,
            health_policy=health_policy,
        )
        return PromotionResult(
            candidate,
            plan,
            ChannelPointer.from_mapping(channel_receipt["pointer"]),
            ActivationResult(
                operation_id=str(activation_receipt.get("operation_id") or ""),
                status="completed",
                workspace_lock=recorded_lock,
                release_digest=candidate.release_digest,
                idempotent_replay=True,
            ),
            StableSubscription.from_mapping(raw_subscription),
        )

    def _reconcile_completed_promotion_workspace_source(
        self,
        candidate: CandidateRecord,
        plan: ReleasePlan,
        operation: dict[str, Any],
        *,
        manager: WorkspaceActivationManager,
        active_lock: WorkspaceLock,
        reload_runtime=None,
        health_check=None,
        reload_policy: Mapping[str, Any] | None = None,
        health_policy: Mapping[str, Any] | None = None,
    ) -> None:
        """Repair exact immutable Workspace materialization on terminal replay.

        A WorkspaceLock is not sufficient evidence that its package directories
        still exist.  A crash, interrupted filesystem operation, or legacy
        maintenance may leave a completed promotion with a missing source tree.
        Replaying the terminal promotion must restore the exact CAS artifacts and
        retained development projection before reporting success.
        """

        reconciliation = operation.get("workspace_source_reconciliation")
        pending_reconciliation = isinstance(reconciliation, Mapping) and str(
            reconciliation.get("status") or ""
        ).strip().lower() in {"dispatching", "failed"}
        drifted: list[ArtifactPackageRef] = []
        for package in plan.packages:
            try:
                manager._verify_materialized_component(package)
            except (ActivationError, PackageVerificationError, FileNotFoundError):
                drifted.append(package)

        receipts = operation.setdefault("receipts", {})
        source_preparation = receipts.get("development_sources_prepared")
        source_error: Exception | None = None
        if not isinstance(source_preparation, Mapping):
            source_error = PublicationError(
                "completed promotion has no retained development source projection"
            )
        else:
            try:
                self._verify_development_source_projection(
                    source_preparation,
                    plan=plan,
                )
            except Exception as exc:  # exact verification below remains authoritative
                source_error = exc

        if not drifted and source_error is None and not pending_reconciliation:
            try:
                manager._health_receipt(health_check, health_policy, active_lock)
            except Exception:
                # Files and WorkspaceLock may survive while an active slot
                # loses its package identity. Reuse the existing exact runtime
                # convergence callback on terminal replay, without publication
                # or migration replay.
                pending_reconciliation = True
            else:
                return

        started_at = _now()
        operation["workspace_source_reconciliation"] = {
            "status": "dispatching",
            "started_at": started_at,
            "drifted_components": [item.key for item in drifted],
            "reason": (
                f"{type(source_error).__name__}: {source_error}"[:1024]
                if source_error is not None
                else "incomplete_previous_reconciliation"
            ),
        }
        self._write_promotion(operation)
        try:
            with mutation_lock(manager.writer_lock_path, timeout_s=30.0):
                observed_lock = manager.load_lock()
                if (
                    observed_lock is None
                    or observed_lock.to_dict()["lock_digest"]
                    != active_lock.to_dict()["lock_digest"]
                ):
                    raise PublicationError(
                        "WorkspaceLock changed during source reconciliation"
                    )

                repair_packages = {item.key: item for item in drifted}
                if source_error is not None:
                    repair_packages.update(
                        {item.key: item for item in plan.release.components}
                    )
                repaired = []
                for package in sorted(repair_packages.values(), key=lambda item: item.key):
                    verified = self.package_store.materialize(
                        package.digest,
                        self._workspace_package_target(package),
                    )
                    if verified.ref != package:
                        raise PublicationError(
                            "reconciled package differs from promoted release: "
                            f"{package.key}"
                        )
                    repaired.append(package.key)

                source_preparation = receipts.get("development_sources_prepared")
                if not isinstance(source_preparation, Mapping):
                    source_preparation = self._prepare_development_source_projection(
                        candidate=candidate,
                        plan=plan,
                    )
                    receipts["development_sources_prepared"] = {
                        **dict(source_preparation),
                        "recorded_at": _now(),
                    }
                projected_sources = self._project_development_sources(
                    source_preparation,
                    plan=plan,
                )
                verification = self._verify_development_source_projection(
                    source_preparation,
                    plan=plan,
                )
                reload_receipt = manager._reload_receipt(
                    reload_runtime,
                    reload_policy,
                    active_lock,
                )
                health_receipt = manager._health_receipt(
                    health_check,
                    health_policy,
                    active_lock,
                )

            operation["workspace_source_reconciliation"] = {
                "status": "completed",
                "started_at": started_at,
                "completed_at": _now(),
                "repaired_components": repaired,
                "development_sources": projected_sources,
                "verification": verification,
                "reload_receipt": reload_receipt,
                "health_receipt": health_receipt,
                "lock_digest": active_lock.to_dict()["lock_digest"],
            }
            operation.setdefault("events", []).append(
                {"phase": "workspace_source_reconciled", "at": _now()}
            )
            operation["status"] = "completed"
            operation["phase"] = "completed"
            self._write_promotion(operation)
        except Exception as exc:
            operation["workspace_source_reconciliation"] = {
                "status": "failed",
                "started_at": started_at,
                "failed_at": _now(),
                "error": f"{type(exc).__name__}: {exc}"[:1024],
            }
            operation["status"] = "completed"
            operation["phase"] = "completed"
            self._write_promotion(operation)
            if isinstance(exc, PublicationError):
                raise
            raise PublicationError(
                f"completed promotion Workspace source reconciliation failed: {exc}"
            ) from exc

    def _record_workspace_projection(self, plan: ReleasePlan) -> None:
        component = next(
            (
                item
                for item in plan.release.components
                if item.artifact_id == plan.release.project_id
            ),
            None,
        )
        composition = plan.release.composition_lock
        if component is None and composition is not None:
            primary_ref = next(
                (member.ref for member in composition.members if member.role == "primary"),
                "",
            )
            component = next(
                (item for item in plan.release.components if item.key == primary_ref),
                None,
            )
        if component is None:
            raise PublicationError("release does not contain a primary Project component")
        release_digest = plan.release.release_digest or plan.release.computed_digest()
        for package in plan.packages:
            package_plural = "skills" if package.kind == "skill" else "scenarios"
            package_dir = self.workspace_root / package_plural / package.artifact_id
            upsert_workspace_registry_entry(
                self.workspace_root,
                package_plural,  # type: ignore[arg-type]
                package_dir,
                extra={
                    "activation": {
                        "mode": "package_lock",
                        "project_id": plan.release.project_id,
                        "release": f"{plan.release.project_id}@{plan.release.version}",
                        "release_digest": release_digest,
                        "package_digest": package.digest,
                    }
                },
            )
        project_dir = self.workspace_root / "projects" / plan.release.project_id
        if (project_dir / "project.yaml").is_file():
            upsert_workspace_registry_entry(
                self.workspace_root,
                "projects",
                project_dir,
                version=plan.release.version,
                extra={
                    "activation": {
                        "mode": "package_lock",
                        "project_id": plan.release.project_id,
                        "release": f"{plan.release.project_id}@{plan.release.version}",
                        "release_digest": release_digest,
                        "primary_component": component.key,
                        "package_digest": component.digest,
                    },
                    "channels": {
                        "stable": {
                            "release": f"{plan.release.project_id}@{plan.release.version}",
                            "release_digest": release_digest,
                            "source_revision": plan.release.source_ref.revision,
                            "package_digest": component.digest,
                            "version": plan.release.version,
                        }
                    },
                },
            )
        plural = "skills" if component.kind == "skill" else "scenarios"
        set_workspace_registry_channel(
            self.workspace_root,
            plural,  # type: ignore[arg-type]
            component.artifact_id,
            channel="stable",
            release=plan.release,
        )


__all__ = [
    "PUSHED_SOURCE_SCHEMA",
    "PROMOTION_OPERATION_SCHEMA",
    "REBASE_PLAN_SCHEMA",
    "ArtifactPublicationService",
    "CandidateRebasePlan",
    "PreparedCandidate",
    "PromotionResult",
    "PublicationError",
    "PublicationStaleError",
    "PublicationRemote",
    "PushedSourceRecord",
    "SubscriptionUpdateNotice",
    "SubscriptionUpdateResult",
]
