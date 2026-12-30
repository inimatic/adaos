"""Admit immutable local Trials to the native skill engine, without source fallback."""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from itertools import chain
from pathlib import Path
from zipfile import ZipFile

from adaos.adapters.db.sqlite_store import SQLite, SQLiteKV
from adaos.adapters.fs.path_provider import PathProvider
from adaos.domain.artifact_release import ArtifactPackageRef, ProjectRelease
from adaos.services.agent_context import AgentContext, use_ctx
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.artifact_pipeline.trial_activation import (
    TrialActivationStore, trial_workspace_root,
)
from adaos.services.artifact_pipeline.workspace_observation import WorkspaceLockObservationError, observe_workspace_lock
from adaos.services.applications.operation_flights import keyed_operation_flight
from adaos.services.applications.read_observation import observe_read, read_phase


_READY_MANAGER_CACHE_LOCK = threading.Lock()
_READY_MANAGER_BUILD_LOCK = threading.Lock()
_READY_MANAGER_VALIDATION_LOCK = threading.Lock()
_READY_MANAGER_FLIGHTS: dict[tuple[str, str, str, str], list] = {}
_READY_MANAGER_CACHE: dict[
    tuple[str, str, str, str],
    tuple[tuple[tuple[str, int, int, int], ...], object],
] = {}
_READY_MANAGER_CACHE_MAX = 64
_READY_MANAGER_VALIDATED_AT: dict[tuple[str, str, str, str], float] = {}
_READY_MANAGER_REVALIDATE_SECONDS = max(
    0.25,
    min(
        60.0,
        float(os.getenv("ADAOS_TRIAL_MANAGER_REVALIDATE_SECONDS") or "5"),
    ),
)


def _runtime_tree_signature(source: Path, manifest_path: Path) -> tuple[tuple[str, int, int, int], ...]:
    rows: list[tuple[str, int, int, int]] = []
    for path in chain((manifest_path,), source.rglob("*")):
        try:
            observed = path.stat()
        except OSError:
            continue
        if not stat.S_ISREG(observed.st_mode):
            continue
        rows.append(
            (
                str(path.relative_to(source)) if path.is_relative_to(source) else str(path),
                int(observed.st_size),
                int(observed.st_mtime_ns),
                int(observed.st_ctime_ns),
            )
        )
    rows.sort(key=lambda item: item[0])
    return tuple(rows)


class TrialRuntimeUnavailable(ValueError):
    pass


class TrialExpired(TrialRuntimeUnavailable):
    """The addressed temporary Trial has passed its execution deadline."""


@dataclass(frozen=True, slots=True)
class _TrialReleaseObservation:
    project_id: str
    version: str
    release_digest: str | None
    components: tuple[ArtifactPackageRef, ...]


def _decode_trial_release(source: bytes) -> _TrialReleaseObservation:
    release = ProjectRelease.from_mapping(json.loads(source.decode("utf-8")))
    return _TrialReleaseObservation(release.project_id, release.version, release.release_digest, release.components)


_decode_identical_trial_release = lru_cache(maxsize=16)(_decode_trial_release)


def _observe_trial_release(path: Path) -> _TrialReleaseObservation:
    # Admission always reads the native manifest. Only the immutable view
    # of identical bytes is reusable, independently of the Trial's lifetime.
    source = path.read_bytes()
    if len(source) <= 1024 * 1024:
        return _decode_identical_trial_release(source)
    return _decode_trial_release(source)


_REVIEWED_BETA = ContextVar("reviewed_beta", default=None)


@contextmanager
def reviewed_beta_runtime(owner, candidate_id: str, release_digest: str):
    """Scope TTL admission to one authorized Core renewal/publication effect.

    This does not bypass package, migration, channel or data checks and grants
    no admission to another request or to a later retry of application code.
    """
    token = _REVIEWED_BETA.set((str(Path(owner.paths.state_dir()).resolve()), candidate_id, release_digest))
    try:
        yield
    finally:
        _REVIEWED_BETA.reset(token)


class TrialPaths(PathProvider):
    def __init__(self, owner: AgentContext, root: Path):
        super().__init__(root / ".runtime")
        self.root = root
        self.detachable_log_root = root
        self.runtime_channel_ref = f"trial:{root.name}"
        self.package_dir = Path(owner.paths.package_path())
        self.subnet_id = owner.paths.subnet_id

    def workspace_dir(self) -> Path:
        return self.root

    def dev_dir(self) -> Path:
        raise TrialRuntimeUnavailable("DEV is unavailable in an immutable Trial")


@dataclass(frozen=True)
class NativeTrialRuntime:
    owner: AgentContext
    candidate_id: str
    release_digest: str
    root: Path
    packages: tuple[ArtifactPackageRef, ...]
    project_id: str = ""
    recovery_only: bool = False
    release_version: str = ""

    @classmethod
    @observe_read("application.trial_executor_authority")
    def resolve(cls, owner: AgentContext, candidate_id: str, release_digest: str, *,
                application_id: str | None = None) -> "NativeTrialRuntime":
        state = Path(owner.paths.state_dir())
        activations = TrialActivationStore(state / "artifact_pipeline/trial-activations")
        with read_phase("trial_activation"):
            observed = activations.load_observed(candidate_id)
        if observed is None:
            raise TrialRuntimeUnavailable("Trial is missing or inactive")
        record, source = observed
        runtime = cls._runtime_from_activation(owner, state, candidate_id, release_digest, record)
        from .registry_navigation import NavigationProjectionUnavailable
        from .runtime_channel import ApplicationRuntimeChannel
        from .runtime_transition import ApplicationRuntimeTransition
        from .store import ApplicationStore, ApplicationStoreError

        with read_phase("trial_migration_owner"):
            store = ApplicationStore(state)
            try:
                if application_id is None:
                    definitions = store.list_source_applications(
                        "project", runtime.project_id,
                        require_addressed=bool(getattr(owner, "application_registry_profile_required", False)),
                    )
                    if len(definitions) > 1:
                        raise TrialRuntimeUnavailable("Trial Project has multiple Application owners")
                    # A standalone artifact Trial still uses its Project's
                    # legacy journal when no Application owns that Project.
                    application_id = definitions[0].application_id if definitions else runtime.project_id
                elif store.get_application(application_id).legacy_project_id != runtime.project_id:
                    raise TrialRuntimeUnavailable("Trial Project differs from the selected Application")
            except (NavigationProjectionUnavailable, ApplicationStoreError, OSError) as exc:
                raise TrialRuntimeUnavailable("Trial Application owner is unavailable") from exc
        operation_id = f"application-beta:{application_id}:{candidate_id}"
        with read_phase("trial_migration_transition"):
            transition = ApplicationRuntimeTransition(ApplicationRuntimeChannel(state, application_id)).get(operation_id)
        if transition and not transition["completed"]:
            raise TrialRuntimeUnavailable("Trial migration is pending or aborted; it cannot be executed as an empty Trial")
        if record.get("data_mode") == "snapshot":
            proof = record.get("safety_evidence", {}).get("data_transition") or {}
            target = (transition or {}).get("intent", {}).get("target", {})
            if (proof.get("operation_id") != operation_id or not transition or not transition["completed"]
                    or target.get("runtime_root_ref") != f"trial:{candidate_id}"
                    or target.get("release_digest") != release_digest
                    or proof.get("contract_digest") != transition["intent"]["contract_digest"]):
                raise TrialRuntimeUnavailable("Trial snapshot migration is not committed; completion or recovery required")
        elif record.get("data_mode") != "empty":
            raise TrialRuntimeUnavailable("Native Trial data mode is not qualified")
        with read_phase("trial_current_activation"):
            if not activations.observation_current(candidate_id, source):
                raise TrialRuntimeUnavailable("Trial activation changed during runtime resolution")
        return runtime

    @classmethod
    def _resolve_immutable(cls, owner: AgentContext, candidate_id: str, release_digest: str,
                           *, for_data_recovery: bool = False) -> "NativeTrialRuntime":
        """Verify Candidate metadata for preparation; this does not admit execution."""
        state = Path(owner.paths.state_dir())
        with read_phase("trial_activation"):
            record = TrialActivationStore(state / "artifact_pipeline/trial-activations").load(candidate_id)
        return cls._runtime_from_activation(owner, state, candidate_id, release_digest, record,
                                            for_data_recovery=for_data_recovery)

    @classmethod
    def _runtime_from_activation(cls, owner: AgentContext, state: Path, candidate_id: str, release_digest: str,
                                 record: dict | None, *, for_data_recovery: bool = False) -> "NativeTrialRuntime":
        if not record or record.get("status") not in {"active", "completed"}:
            raise TrialRuntimeUnavailable("Trial is missing or inactive")
        expiry = record.get("expires_at")
        from .local_beta_admission import read_local_beta_admission

        with read_phase("trial_beta_admission"):
            installed_beta = None if for_data_recovery else read_local_beta_admission(state, candidate_id, release_digest, record)
            review = _REVIEWED_BETA.get()
            reviewed = review is not None and review == (str(state.resolve()), candidate_id, release_digest)
        identity = record.get("candidate_ref") or {}
        binding = record.get("runtime_binding") or {}
        with read_phase("trial_workspace_root"):
            root = trial_workspace_root(Path(owner.paths.workspace_dir()), candidate_id)
            if (identity.get("candidate_id") != candidate_id or identity.get("release_digest") != release_digest
                    or binding.get("authority") != "immutable_candidate"
                    or binding.get("kind") != "isolated_trial_workspace"
                    or Path(binding.get("path") or "").resolve() != root):
                raise TrialRuntimeUnavailable("Trial binding does not match the exact Candidate")
        if expiry and datetime.fromisoformat(expiry) <= datetime.now(timezone.utc) and not for_data_recovery and not installed_beta and not reviewed:
            raise TrialExpired("Trial has expired")
        try:
            with read_phase("trial_workspace_lock"):
                lock = observe_workspace_lock(root / ".adaos/workspace.lock.json")
        except WorkspaceLockObservationError as exc:
            raise TrialRuntimeUnavailable("Trial WorkspaceLock is unavailable") from exc
        if lock is None or lock.lock_digest != binding.get("workspace_lock_digest"):
            raise TrialRuntimeUnavailable("Trial WorkspaceLock is missing or changed")
        packages = tuple(ArtifactPackageRef.from_mapping(item) for item in record.get("package_refs", ()))
        if not packages:
            raise TrialRuntimeUnavailable("Trial has no packages")
        packages_by_key = {item.key: item for item in packages}
        if len(packages_by_key) != len(packages) or packages_by_key != lock.packages:
            raise TrialRuntimeUnavailable("Trial package references differ from WorkspaceLock")
        release_path = root / ".adaos/releases" / f"{release_digest.split(':')[-1]}.json"
        with read_phase("trial_release_manifest"):
            release = _observe_trial_release(release_path)
        if release.release_digest != release_digest or any(packages_by_key.get(item.key) != item for item in release.components):
            raise TrialRuntimeUnavailable("Trial release differs from its locked packages")
        return cls(owner, candidate_id, release_digest, root, packages,
                   project_id=release.project_id, recovery_only=for_data_recovery,
                   release_version=release.version)

    def component(self, kind: str, name: str) -> ArtifactPackageRef:
        matches = [item for item in self.packages if item.kind == kind and item.artifact_id == name]
        if len(matches) != 1:
            raise TrialRuntimeUnavailable(f"Trial does not own exactly one {kind}:{name}")
        return matches[0]

    def verified_source(self, package: ArtifactPackageRef, *, root: Path | None = None) -> Path:
        store = ContentAddressedPackageStore(Path(self.owner.paths.state_dir()) / "artifact_pipeline/packages")
        archive, verified = store.read_verified(package.digest)
        if verified.ref != package:
            raise TrialRuntimeUnavailable("Trial package identity mismatch")
        source = root or self.root / f"{package.kind}s" / package.artifact_id
        with ZipFile(BytesIO(archive)) as bundle:
            for name in verified.file_names:
                target = source / name
                if not target.resolve().is_relative_to(source.resolve()) or target.is_symlink():
                    raise TrialRuntimeUnavailable("Trial source escaped its package root")
                if not target.is_file() or target.read_bytes() != bundle.read(name):
                    raise TrialRuntimeUnavailable(f"Trial source differs from its package: {name}")
        return source

    def context(self) -> AgentContext:
        if self.recovery_only:
            raise TrialRuntimeUnavailable("Data-recovery Trial cannot execute code")
        paths = TrialPaths(self.owner, self.root)
        sql = SQLite(paths)
        log_identity = (self.project_id, self.release_version) if self.project_id and self.release_version else None
        ctx = replace(self.owner, paths=paths, sql=sql, kv=SQLiteKV(sql),
                      settings=self.owner.settings.with_overrides(base_dir=paths.base_dir()),
                      authority_state_dir=self.owner.paths.state_dir(),
                      authority_context=self.owner,
                      application_log_identity=log_identity,
                      relational_storage=None, blob_storage=None, execution_provider=None)
        ctx.config = self.owner.config
        paths.ctx = ctx
        return ctx

    def manager(self, *, prepare: bool = False):
        if self.recovery_only:
            raise TrialRuntimeUnavailable("Data-recovery Trial cannot execute code")
        from adaos.services.skill.manager import SkillManager

        ctx = self.context()
        with use_ctx(ctx):
            manager = SkillManager(git=ctx.git, paths=ctx.paths, repo=ctx.skills_repo,
                                   bus=ctx.bus, caps=ctx.caps, settings=ctx.settings)
            if prepare:
                for package in self.packages:
                    if package.kind != "skill":
                        continue
                    source = self.verified_source(package)
                    manager.prepare_runtime(
                        package.artifact_id,
                        path=source,
                        version_override=package.version,
                        run_tests=True,
                        package_digest=package.digest,
                        package_manifest_digest=package.manifest_digest,
                    )
                    manager.activate_runtime(
                        package.artifact_id,
                        version=package.version,
                        package_digest=package.digest,
                        package_manifest_digest=package.manifest_digest,
                    )
            return manager

    def ready_manager(self, skill: str):
        if self.recovery_only:
            raise TrialRuntimeUnavailable("Data-recovery Trial cannot execute code")
        package = self.component("skill", skill)
        cache_key = (str(self.root), self.release_digest, skill, package.digest)
        authority = (str(self.root), self.release_digest, package.digest)
        with keyed_operation_flight(cache_key, guard=_READY_MANAGER_CACHE_LOCK, entries=_READY_MANAGER_FLIGHTS):
            with _READY_MANAGER_CACHE_LOCK:
                cached = _READY_MANAGER_CACHE.get(cache_key)
                last_validated = float(_READY_MANAGER_VALIDATED_AT.get(cache_key) or 0.0)
                if cached is not None:
                    # Recently used verified managers should survive unrelated
                    # cold entries within the same bounded owner cache.
                    _READY_MANAGER_CACHE[cache_key] = _READY_MANAGER_CACHE.pop(cache_key)
            if cached is not None:
                manager = cached[1]
                setattr(manager, "_adaos_immutable_trial_authority", authority)
                # Trial workspaces are immutable and were content-verified
                # before entering this cache. A page mounts several read
                # sources concurrently; recursively hashing the complete
                # runtime tree for every waiter turned the integrity check
                # into 5-10 seconds of first-paint latency on Windows. Retain
                # fail-closed periodic revalidation without repeating it for
                # the whole first-paint burst.
                if time.monotonic() - last_validated <= _READY_MANAGER_REVALIDATE_SECONDS:
                    return manager
                # Retain one expensive revalidation lane, but hold neither
                # the cache map nor an unrelated key across runtime/file I/O.
                with _READY_MANAGER_VALIDATION_LOCK:
                    status = manager.runtime_status(skill)
                    manifest_path = Path(status.get("resolved_manifest") or "")
                    try:
                        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                        source = Path(manifest.get("source") or "").resolve()
                    except (OSError, ValueError, TypeError, json.JSONDecodeError):
                        source = Path()
                    valid = (
                        status.get("ready")
                        and status.get("version") == package.version
                        and source.is_relative_to(self.root / "skills/.runtime")
                        and cached[0] == _runtime_tree_signature(source, manifest_path)
                    )
                with _READY_MANAGER_CACHE_LOCK:
                    if _READY_MANAGER_CACHE.get(cache_key) is cached:
                        if valid:
                            _READY_MANAGER_VALIDATED_AT[cache_key] = time.monotonic()
                            _READY_MANAGER_CACHE[cache_key] = _READY_MANAGER_CACHE.pop(cache_key)
                        else:
                            # Failed exact witnesses cannot be returned after
                            # the validation interval. Rebuild below without
                            # recursively entering either work lane.
                            _READY_MANAGER_CACHE.pop(cache_key, None)
                            _READY_MANAGER_VALIDATED_AT.pop(cache_key, None)
                if valid:
                    return manager
            # A single cold build lane protects the existing resource budget.
            # Same-key callers wait at their flight, then reuse its result.
            with _READY_MANAGER_BUILD_LOCK:
                manager = self.manager()
                setattr(manager, "_adaos_immutable_trial_authority", authority)
                status = manager.runtime_status(skill)
                if not status.get("ready") or status.get("version") != package.version:
                    raise TrialRuntimeUnavailable("Trial native runtime is not prepared")
                manifest = json.loads(Path(status["resolved_manifest"]).read_text(encoding="utf-8"))
                source = Path(manifest.get("source") or "").resolve()
                if not source.is_relative_to(self.root / "skills/.runtime"):
                    raise TrialRuntimeUnavailable("Trial executable source escaped its runtime")
                self.verified_source(package, root=source)
                signature = _runtime_tree_signature(source, Path(status["resolved_manifest"]))
                with _READY_MANAGER_CACHE_LOCK:
                    if _READY_MANAGER_CACHE_MAX > 0:
                        while len(_READY_MANAGER_CACHE) >= _READY_MANAGER_CACHE_MAX:
                            evicted = next(iter(_READY_MANAGER_CACHE))
                            _READY_MANAGER_CACHE.pop(evicted)
                            _READY_MANAGER_VALIDATED_AT.pop(evicted, None)
                        _READY_MANAGER_CACHE[cache_key] = (signature, manager)
                        _READY_MANAGER_VALIDATED_AT[cache_key] = time.monotonic()
                return manager

    def identity(self, skill: str) -> dict[str, str]:
        package = self.component("skill", skill)
        return {"candidate_id": self.candidate_id, "release_digest": self.release_digest,
                "package_digest": package.digest, "runtime_root": str(self.root)}
