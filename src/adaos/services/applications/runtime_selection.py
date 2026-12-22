"""Resolve product execution and launcher identity from persisted selections."""

from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Mapping, TYPE_CHECKING

from adaos.domain.application import ApplicationInstallation, RuntimeSelection, SelectedRuntimeEdition
from adaos.domain.application_access import canonical_payload_digest
from adaos.services.agent_context import AgentContext
from adaos.services.applications.store import ApplicationStore, ReleaseComponentObservation
from adaos.services.applications.trial_runtime import NativeTrialRuntime, TrialRuntimeUnavailable
from adaos.services.applications.operation_flights import keyed_operation_flight
from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelObservation, RuntimePlacementReceipt
from .read_observation import observe_read, read_phase

if TYPE_CHECKING:
    from .registry_navigation import ComponentCandidates


_SELECTED_TRIAL_CACHE_LOCK = threading.Lock()
_PLACEMENT_OBSERVATION_GENERATION = 0
_SELECTED_TRIAL_CACHE: dict[
    tuple[object, ...],
    tuple[tuple[tuple[str, int, int], ...], NativeTrialRuntime | None, float | None],
] = {}
_SELECTED_TRIAL_CACHE_MAX = 128
_TRIAL_SELECTION_FINGERPRINT_TTL_SECONDS = 1.0
_TRIAL_SELECTION_FINGERPRINT_CACHE: dict[
    str, tuple[float, tuple[tuple[str, int, int], ...]]
] = {}
_EXACT_TRIAL_SELECTION_EXPIRES_AT: dict[tuple[object, ...], float | None] = {}
_EXACT_TRIAL_SELECTION_FINGERPRINT_CACHE: dict[
    tuple[object, ...], tuple[float, tuple[tuple[str, int, int], ...]]
] = {}
_EXACT_TRIAL_CACHE_LOCK = threading.Lock()
_EXACT_TRIAL_CACHE: dict[tuple[object, ...], tuple[object, object]] = {}
_EXACT_TRIAL_FLIGHTS: dict[tuple[object, ...], list] = {}


def _exact_trial_flight(key):
    return keyed_operation_flight(key, guard=_EXACT_TRIAL_CACHE_LOCK, entries=_EXACT_TRIAL_FLIGHTS)
_SELECTED_APPLICATION_CACHE: dict[
    tuple[object, ...],
    tuple[tuple[tuple[str, int, int], ...], object | None],
] = {}
_APPLICATION_AUTHORITY_INDEX_CACHE: dict[
    tuple[object, ...],
    tuple[
        tuple[tuple[str, int, int], ...],
        dict[tuple[str, str, str], tuple[object, ...]],
        dict[tuple[str, str], tuple[tuple[str, str], ...]],
    ],
] = {}
_APPLICATION_AUTHORITY_INDEX_CACHE_MAX = 16
_TRIAL_LAUNCHER_ICON_CACHE_LOCK = threading.Lock()
_TRIAL_LAUNCHER_ICON_CACHE: dict[str, dict] = {}
_TRIAL_LAUNCHER_ICON_CACHE_MAX = 64


def invalidate_placement_observation(state_dir: Path, webspace_id: str, application_id: str) -> None:
    """A committed lazy placement must be visible to the immediately following open.

    Do not wait for the short first-paint fingerprint collapse window to
    expire: a previously unplaced desktop may have cached the old Stable
    compatibility result (or absence of a Trial).
    """
    global _PLACEMENT_OBSERVATION_GENERATION
    state_key = str(Path(os.path.abspath(os.fspath(Path(state_dir).expanduser()))))
    with _SELECTED_TRIAL_CACHE_LOCK:
        _PLACEMENT_OBSERVATION_GENERATION += 1
        _TRIAL_SELECTION_FINGERPRINT_CACHE.pop(state_key, None)
        for cache in (_SELECTED_APPLICATION_CACHE, _SELECTED_TRIAL_CACHE):
            for key in [key for key in cache if key[2:4] == (state_key, webspace_id)]:
                cache.pop(key, None)
        for key in [key for key in _APPLICATION_AUTHORITY_INDEX_CACHE if key[2] == state_key]:
            _APPLICATION_AUTHORITY_INDEX_CACHE.pop(key, None)
    with _EXACT_TRIAL_CACHE_LOCK:
        for cache in (_EXACT_TRIAL_CACHE, _EXACT_TRIAL_SELECTION_FINGERPRINT_CACHE, _EXACT_TRIAL_SELECTION_EXPIRES_AT):
            for key in [key for key in cache if key[3:6] == (state_key, webspace_id, application_id)]:
                cache.pop(key, None)


def _trial_selection_fingerprint(state_dir: Path) -> tuple[tuple[str, int, int], ...]:
    """Return a cheap invalidation token for the mutable runtime authority.

    Releases and Trial packages are immutable. Runtime-channel SQLite files and
    legacy RuntimeSelection JSON records are the only mutable inputs needed to
    resolve which Trial owns a component. Statting them avoids repeatedly
    deserializing the complete Application catalog on every WebUI read.
    """

    root = Path(state_dir) / "applications"
    rows: list[tuple[str, int, int]] = []

    def add(path: str, get_stat) -> None:
        try:
            stat = get_stat()
        except OSError:
            return
        rows.append((str(path), int(stat.st_mtime_ns), int(stat.st_size)))

    def scan(directory):
        try:
            with os.scandir(directory) as entries:
                return list(entries)
        except OSError:
            return []

    # Directory iteration on Windows supplies metadata for regular files.
    # Preserve the stamp without a second per-file pathname walk.
    for name, suffix in (("runtime_channels", ".sqlite3"), ("local_beta_admissions", ".json")):
        for entry in scan(root / name):
            if entry.name.endswith(suffix):
                add(entry.path, entry.stat)
    for name in ("runtime_selections", "installations"):
        for child in scan(root / name):
            if child.is_dir():
                for entry in scan(child.path):
                    if entry.name == "current.json":
                        add(entry.path, entry.stat)
    return tuple(sorted(rows))


def _selection_observation_is_current_locked(state_key, fingerprint, generation) -> bool:
    entry = _TRIAL_SELECTION_FINGERPRINT_CACHE.get(state_key)
    return (_PLACEMENT_OBSERVATION_GENERATION == generation
            and entry is not None and entry[1] == fingerprint)


def _observe_selection_fingerprint(state_dir: Path, *, refresh: bool = False):
    """Collapse one authority read without holding a cache map lock over I/O."""
    state_key = str(state_dir)
    with _exact_trial_flight(("selection-fingerprint", state_key)):
        while True:
            with _SELECTED_TRIAL_CACHE_LOCK:
                generation = _PLACEMENT_OBSERVATION_GENERATION
                entry = _TRIAL_SELECTION_FINGERPRINT_CACHE.get(state_key)
                now = time.monotonic()
                if not refresh and entry is not None and now - entry[0] <= _TRIAL_SELECTION_FINGERPRINT_TTL_SECONDS:
                    return entry[1], generation
            fingerprint = _trial_selection_fingerprint(state_dir)
            with _SELECTED_TRIAL_CACHE_LOCK:
                if generation != _PLACEMENT_OBSERVATION_GENERATION:
                    continue
                _TRIAL_SELECTION_FINGERPRINT_CACHE[state_key] = (time.monotonic(), fingerprint)
                return fingerprint, generation


def runtime_authority_fingerprint(state_dir: Path) -> str:
    """Fingerprint mutable selections for standalone compatibility materialization."""
    from .registry_navigation import record_application_inventory_fallback

    state = Path(os.path.abspath(os.fspath(Path(state_dir).expanduser())))
    record_application_inventory_fallback(state, "materialization_runtime_authority")
    # Materialization always takes a fresh observation, and its subsequent
    # authority lookups can reuse this just-observed token.
    rows, _generation = _observe_selection_fingerprint(state, refresh=True)
    return hashlib.sha256(
        json.dumps(rows, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def addressed_runtime_authority_fingerprint(
    state_dir: Path, application, trial, *, trial_authority=None,
    prepared_generation: int | None = None,
    observation: RuntimeAuthorityObservation | None = None,
) -> str | None:
    """Current materialization authority, not a collection-wide TTL stamp.

    APREG supplies the selected identity. Keep exact owner witnesses for the
    matching channel, release, installation and Trial admission/activation;
    these dynamic fences are not grants copied into the registry. A caller
    with an unprepared profile retains the explicit compatibility path.
    """
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from .runtime_channel import ApplicationRuntimeChannel
    from .local_beta_admission import admission_path
    from adaos.services.artifact_pipeline.candidates import CandidateStore
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    state = Path(os.path.abspath(os.fspath(Path(state_dir).expanduser())))
    # A caller holding a current read basis rechecks that basis at the end of
    # its observation. Do not open another registry snapshot for every exact
    # file witness in that bounded read.
    if prepared_generation is None and ApplicationRegistryProjection(state).navigation.current_generation() is None:
        return None
    authority = trial_authority or application
    facts: dict[str, Any] = {"profile": "addressed-runtime-authority.v1", "authority": None, "witnesses": {}}
    witnesses = facts["witnesses"]

    def observe(name: str, path: Path) -> None:
        try:
            stat = path.stat()
        except FileNotFoundError:
            witnesses[name] = None
        else:
            witnesses[name] = [int(stat.st_mtime_ns), int(stat.st_ctime_ns), int(stat.st_size)]

    if authority is not None:
        app_id = str(authority.application_id)
        release_digest = str(authority.release_digest)
        store = ApplicationStore(state)
        authority_room = getattr(authority, "webspace_id", None)
        facts["authority"] = {
            "application_id": app_id, "release_digest": release_digest,
            "runtime_root_ref": authority.runtime_root_ref,
            "webspace_id": authority_room, "revision": getattr(authority, "revision", None),
        }
        if isinstance(authority, SelectedRuntimeEdition):
            facts["authority"]["scope"] = "application_edition"
        if observation is not None:
            if observation.authority != authority:
                raise TrialRuntimeUnavailable("Materialized runtime authority observation changed")
            # A native semantic witness is stronger than file timestamps.
            # It includes the addressed placement incarnation or the
            # exact edition awaiting its first attachment in this room.
            facts["native_authority_digest"] = observation.digest
        else:
            channel = ApplicationRuntimeChannel(state, app_id).path
            observe("channel", channel)
            observe("channel_wal", channel.with_name(channel.name + "-wal"))
            observe("installation", store._current_path("installations", app_id))
            observe("release", store._release_path(app_id, release_digest))
            if authority_room:
                observe("legacy_selection", store._current_path(
                    "runtime_selections", store._selection_identity(authority_room, app_id),
                ))
    if trial is not None:
        candidate_id = str(trial.candidate_id)
        facts["trial"] = {"candidate_id": candidate_id, "release_digest": trial.release_digest}
        observe("activation", TrialActivationStore(state / "artifact_pipeline/trial-activations").path(candidate_id))
        observe("candidate", CandidateStore(state / "artifact_pipeline/candidates").path(candidate_id))
        observe("admission", admission_path(state, candidate_id))
    return hashlib.sha256(
        json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class InstalledApplicationAuthority:
    """Exact stable installation authority for one materialized component."""

    application_id: str
    release_digest: str
    webspace_id: str
    runtime_root_ref: str = "workspace"


@dataclass(frozen=True, slots=True)
class RuntimeAuthorityObservation:
    """Exact addressed component authority; not an execution or access lease."""

    authority: RuntimeSelection | SelectedRuntimeEdition | InstalledApplicationAuthority
    channel: RuntimeChannelObservation
    release: ReleaseComponentObservation
    installation: ApplicationInstallation | None
    webspace_id: str
    admission_fact: Mapping[str, Any] | None = None
    # Private evidence of addressed component discovery at the current APREG
    # epoch/generation. Not part of the runtime identity, nor an access lease.
    # Only an exact native placement can use it at a later owner boundary.
    component_cut: tuple[int, str] | None = None

    def _has_unplaced_edition(self) -> bool:
        snapshot = self.channel.snapshot
        return (isinstance(self.authority, SelectedRuntimeEdition)
                and snapshot is not None and not snapshot.legacy
                and snapshot.selected_edition == self.authority
                and snapshot.placement(self.webspace_id) is None)

    def matches_legacy_logical_digest(self, digest: str) -> bool:
        """Qualify a previously issued whole-cut hint against the current owner."""
        return self._has_unplaced_edition() and self._digest(scope_logical=False) == digest

    def matches_attachment(self, after: RuntimeAuthorityObservation, receipt: RuntimePlacementReceipt) -> bool:
        """Verify this Open's native placement against the current authority."""
        before_channel, after_channel = self.channel.snapshot, after.channel.snapshot
        return (isinstance(self.authority, SelectedRuntimeEdition)
                and isinstance(after.authority, RuntimeSelection)
                and self.webspace_id == after.webspace_id == receipt.selection.webspace_id
                and before_channel is not None and after_channel is not None and not after_channel.legacy
                and before_channel.selected_edition == after_channel.selected_edition == self.authority
                and before_channel.placement(self.webspace_id) is None
                and receipt.generation > before_channel.placements_revision
                and after_channel.placement(self.webspace_id) == after.authority == receipt.selection
                and after_channel.placement_generation(self.webspace_id) == receipt.generation
                and self.authority.matches(after.authority)
                and not (self.channel.transition_pending or after.channel.transition_pending)
                and self.installation == after.installation
                and replace(self.release, runtime_entrypoint=None) == replace(after.release, runtime_entrypoint=None))

    @property
    def digest(self) -> str:
        return self._digest(scope_logical=True)

    def _digest(self, *, scope_logical: bool) -> str:
        snapshot = self.channel.snapshot
        authority = self.authority
        installation = self.installation
        room_generation = (
            snapshot.placement_generation(self.webspace_id)
            if (snapshot is not None and not snapshot.legacy and isinstance(authority, RuntimeSelection)
                and authority.webspace_id == self.webspace_id
                and snapshot.placement(self.webspace_id) == authority)
            else None
        )
        scope_version = 1
        placement_cut: dict[str, int | str] = {"placements_revision": snapshot.placements_revision} if snapshot is not None else {}
        if room_generation is not None:
            scope_version = 2
            placement_cut = {"placement_generation": room_generation}
        elif scope_logical and self._has_unplaced_edition():
            scope_version = 3
            placement_cut = {"placement_state": "unplaced"}
        return canonical_payload_digest({
            "schema": f"adaos.application.runtime_authority_observation.v{scope_version}",
            "webspace_id": self.webspace_id,
            "component_ref": self.release.component_ref,
            "source_bytes_digest": self.release.source_bytes_digest,
            "authority": (authority.to_dict() if isinstance(authority, (RuntimeSelection, SelectedRuntimeEdition))
                          else {"source": "implicit_installation", "application_id": authority.application_id,
                                "release_digest": authority.release_digest, "runtime_root_ref": authority.runtime_root_ref}),
            "channel": ({"edition_revision": snapshot.edition_revision,
                         **placement_cut,
                         "selected_edition": snapshot.selected_edition.to_dict() if snapshot.selected_edition else None}
                        if snapshot is not None else None),
            "installation": ({"installation_id": installation.installation_id,
                              "revision": installation.revision, "status": installation.status,
                              "release_digest": installation.installed_release_digest}
                             if installation is not None else None),
            "pending": sorted(str(item["operation_id"]) for item in self.channel.pending_transitions),
        })

    def admission(self, state: Path, store: ApplicationStore) -> dict[str, Any]:
        """Recheck current dynamic admission using this native read cut."""
        from .lifecycle import observe_effective_runtime_admission, observe_runtime_admission, workspace_release_kind

        authority = self.authority
        workspace_kind = (workspace_release_kind(store, authority.application_id, authority.release_digest,
                                                 verified_lifecycle=self.release.lifecycle)
                          if authority.runtime_root_ref == "workspace" else None)
        if isinstance(authority, InstalledApplicationAuthority):
            snapshot = self.channel.snapshot
            placed = snapshot.placement(self.webspace_id) if snapshot is not None else None
            if placed is not None:
                # An implicit installation is not a substitute for a real
                # selected placement omitted from component discovery.
                return {"admission": "unavailable", "reason": "SelectedRuntimeChanged"}
            return observe_effective_runtime_admission(state, authority.application_id, None, self.installation,
                store=store, baseline_kind=workspace_kind, transition_pending=self.channel.transition_pending)
        return observe_runtime_admission(state, authority, store=store, installation=self.installation,
            workspace_kind=workspace_kind, transition_pending=self.channel.transition_pending)

    def launcher_blocker(self, state: Path, store: ApplicationStore) -> str | None:
        """Use the native selection for availability without classifying a release channel."""
        from .lifecycle import matches_active_installation, trial_launcher_blocker

        if self.authority.runtime_root_ref != "workspace" or isinstance(self.authority, InstalledApplicationAuthority):
            return trial_launcher_blocker(self.admission(state, store))
        if self.channel.transition_pending:
            return "RuntimeTransitionPending"
        if not matches_active_installation(self.installation, self.authority.release_digest):
            return "SelectedInstallationChanged"
        return None


def _runtime_authority_observation(store, authority, channel, release, webspace_id, *, installation=None):
    if not release.member or (release.application_id, release.release_digest) != (
            authority.application_id, authority.release_digest):
        raise TrialRuntimeUnavailable("Selected Application release membership changed")
    if authority.runtime_root_ref != "workspace" and authority.runtime_root_ref != f"trial:{release.accepted_candidate_id}":
        raise TrialRuntimeUnavailable("Selected Application release Candidate changed")
    if authority.runtime_root_ref == "workspace" and installation is None:
        with read_phase("authority_installation"):
            try:
                installation = store.get_installation(authority.application_id)
            except FileNotFoundError:
                installation = None
    return RuntimeAuthorityObservation(authority, channel, release, installation, webspace_id)


def _observe_implicit_installation_channel(store, candidate, webspace_id):
    """A native fence or actual compatibility-scope absence, never a fake channel."""
    channel = ApplicationRuntimeChannel(store.state_dir, candidate.application_id)
    with read_phase("native_channel"):
        observed = channel.observe_snapshot()
        if observed.snapshot is None and webspace_id:
            try:
                placed = store.get_runtime_selection(webspace_id, candidate.application_id)
            except FileNotFoundError:
                placed = None
            # A native initializer may have won during the compatibility
            # lookup. Observe that actual cut (including its recovery fence).
            observed = channel.observe_snapshot()
            if observed.snapshot is None and placed is not None:
                raise TrialRuntimeUnavailable("Application runtime placement changed during lookup")
        return observed


def presentation_metadata(ctx: AgentContext, webspace_id: str, kind: str,
                          component_id: str, *, source_mode: str) -> dict | None:
    """Display the owning Application version, independently of component versions.

    This is a read-only observation for the existing UI materialization. It is
    neither runtime admission nor a second delivery channel.
    """
    if str(source_mode).lower() == "dev":
        from adaos.sdk.developer import compositions
        from adaos.services.agent_context import use_ctx

        component_ref = f"{kind}:{component_id}"
        try:
            with use_ctx(ctx):
                project = compositions.project_for_component(component_ref)
        except compositions.ProjectOwnershipAmbiguous as exc:
            # Presentation metadata is an observation, not ownership
            # admission.  Keep the DEV page readable and carry the conflict
            # forward for Builder to explain.  Mutating commands still use
            # the strict resolver and therefore require an explicit Project.
            return {
                "stage": "alpha",
                "ownership": {
                    "status": "ambiguous",
                    "component_ref": component_ref,
                    "project_ids": list(exc.project_ids),
                },
            }
        if not project:
            return None
        return {"id": project["id"], "version": project["version"], "stage": "alpha"}
    authority = selected_application(ctx, webspace_id, kind, component_id)
    if authority is None:
        return None
    store = ApplicationStore(Path(ctx.paths.state_dir()))
    release = store.get_verified_release_projection(authority.application_id, authority.release_digest)
    from .lifecycle import workspace_release_kind

    stage = ("beta" if authority.runtime_root_ref.startswith("trial:") else
             workspace_release_kind(store, authority.application_id, authority.release_digest))
    return {"id": authority.application_id, "version": release["version"],
            "stage": "beta" if stage == "prerelease" else stage,
            "release_digest": authority.release_digest}


def selection_snapshot(ctx: AgentContext, webspace_id: str) -> list[dict]:
    store = ApplicationStore(Path(ctx.paths.state_dir()))
    return [item.to_dict() for item in store.list_webspace_runtime_selections(webspace_id)]


def application_workspace_is_dev(ctx: AgentContext, webspace_id: str) -> bool | None:
    """Read the host classification once for a batch of Application lookups."""
    from adaos.services.agent_context import use_ctx
    from adaos.services.workspaces.index import KIND_DEV, get_workspace_kind

    target_webspace = str(webspace_id or "").strip()
    if not target_webspace:
        return False
    try:
        with use_ctx(ctx):
            kind = get_workspace_kind(target_webspace)
    except (AttributeError, RuntimeError, sqlite3.Error):
        # Bounded recovery and materialization tests may have no SQL catalog.
        return None
    return kind == KIND_DEV if kind is not None else None


def _indexed_component_candidates(
    state_dir: Path, kind: str, component_id: str, *,
    webspace_id: str = "", installed_compatibility: bool, trial_only: bool = False,
    include_runtime_entrypoints: bool = False,
    include_placements: bool = True,
):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from .registry_navigation import NavigationProjectionUnavailable

    try:
        return ApplicationRegistryProjection(state_dir).navigation.component_candidates(
            f"{str(kind or '').strip()}:{str(component_id or '').strip()}",
            webspace_id=webspace_id, installed_compatibility=installed_compatibility,
            trial_only=trial_only, include_runtime_entrypoints=include_runtime_entrypoints,
            include_placements=include_placements,
        )
    except NavigationProjectionUnavailable as exc:
        # A dirty or unresolved current observation is not absence, and must
        # not trigger an installation/Workspace fallback.
        raise TrialRuntimeUnavailable(str(exc)) from exc


def _verify_indexed_channel(store: ApplicationStore, candidate, *, expected_edition=None,
                            include_pending: bool = False) -> RuntimeChannelObservation:
    with read_phase("native_channel"):
        observed = store.observe_application_runtime_channel(candidate.application_id,
            require_addressed=True, include_pending=include_pending)
    snapshot = observed.snapshot
    actual = snapshot.placement(candidate.webspace_id) if isinstance(candidate, RuntimeSelection) else snapshot.selected_edition
    if actual != candidate or (expected_edition is not None and snapshot.selected_edition != expected_edition):
        raise TrialRuntimeUnavailable("Application runtime selection or edition changed during lookup")
    return observed


def selected_application(
    ctx: AgentContext,
    webspace_id: str,
    kind: str,
    component_id: str,
    *, installed_compatibility: bool = True,
    workspace_is_dev: bool | None = None,
    require_addressed: bool = False,
    component_observation: list[Any] | None = None,
    authority_observation: list[RuntimeAuthorityObservation] | None = None,
    candidate_observation: ComponentCandidates | None = None,
):
    """Resolve one selected Application which delivers a materialized component."""

    target_webspace = str(webspace_id or "").strip()
    if component_observation is not None:
        component_observation.clear()
    if authority_observation is not None:
        authority_observation.clear()
    if workspace_is_dev is None:
        workspace_is_dev = application_workspace_is_dev(ctx, target_webspace)
    if workspace_is_dev:
        return None
    state_dir = Path(os.path.abspath(os.fspath(Path(ctx.paths.state_dir()).expanduser())))
    if candidate_observation is not None:
        from .registry_navigation import ComponentCandidates

        if (not require_addressed or component_observation is None or authority_observation is None
                or not isinstance(candidate_observation, ComponentCandidates)
                or candidate_observation.component_ref != f"{kind}:{component_id}"
                or candidate_observation.webspace_id != target_webspace
                or candidate_observation.installed_compatibility != installed_compatibility
                or candidate_observation.trial_only
                or candidate_observation.include_placements != bool(target_webspace)
                or candidate_observation.runtime_entrypoint_ids is None):
            raise TrialRuntimeUnavailable("Application candidate observation scope changed")
        indexed = candidate_observation
    else:
        with read_phase("component_candidates"):
            indexed = _indexed_component_candidates(
                state_dir, kind, component_id, webspace_id=target_webspace,
                installed_compatibility=installed_compatibility,
                include_runtime_entrypoints=component_observation is not None,
                include_placements=bool(target_webspace),
            )
    if indexed is not None:
        if component_observation is not None:
            component_observation.append(indexed)
        store = ApplicationStore(state_dir)
        candidates = indexed.selections if target_webspace else indexed.selected_editions
        if len(candidates) > 1:
            raise TrialRuntimeUnavailable("Ambiguous Application runtime selection for component")
        if candidates:
            selection = candidates[0]
            expected_edition = next((item for item in indexed.selected_editions
                                     if item.application_id == selection.application_id), None)
            observed = _verify_indexed_channel(store, selection, expected_edition=expected_edition,
                                               include_pending=authority_observation is not None)
            with read_phase("exact_release"):
                if authority_observation is not None:
                    fact = store.observe_release_component(selection.application_id, selection.release_digest,
                                                           kind=kind, artifact_id=component_id)
                elif not store.release_has_component(selection.application_id, selection.release_digest,
                                                     kind=kind, artifact_id=component_id):
                    raise TrialRuntimeUnavailable("Selected Application release membership changed")
            if authority_observation is not None:
                authority_observation.append(_runtime_authority_observation(
                    store, selection, observed, fact, target_webspace))
            return selection
        if len(indexed.installations) > 1:
            raise TrialRuntimeUnavailable("Ambiguous installed Application authority for component")
        if indexed.installations:
            candidate = indexed.installations[0]
            with read_phase("authority_installation"):
                try:
                    installation = store.get_installation(candidate.application_id)
                except FileNotFoundError as exc:
                    raise TrialRuntimeUnavailable("Application installation changed during lookup") from exc
            if (installation.status != "active" or installation.revision != candidate.revision
                    or installation.installed_release_digest != candidate.release_digest
                    or not any(item.get("component_ref") == f"{kind}:{component_id}"
                               for item in installation.component_refs)):
                raise TrialRuntimeUnavailable("Application installation changed during lookup")
            authority = InstalledApplicationAuthority(
                application_id=candidate.application_id,
                release_digest=candidate.release_digest,
                webspace_id=target_webspace,
            )
            if authority_observation is not None:
                observed = _observe_implicit_installation_channel(store, candidate, target_webspace)
                with read_phase("exact_release"):
                    fact = store.observe_release_component(candidate.application_id, candidate.release_digest,
                                                           kind=kind, artifact_id=component_id)
                authority_observation.append(_runtime_authority_observation(
                    store, authority, observed, fact, target_webspace, installation=installation))
            return authority
        return None
    if require_addressed:
        raise TrialRuntimeUnavailable("Application component projection is not prepared")
    # Transitional compatibility for an unprepared profile. Current indexed
    # reads do not enter this collection fingerprint/rebuild path.
    cache_key = (
        id(ctx),
        id(ApplicationStore),
        str(state_dir),
        target_webspace,
        str(kind or "").strip(),
        str(component_id or "").strip(),
        bool(installed_compatibility),
    )
    state_key = str(state_dir)
    index_key = (id(ctx), id(ApplicationStore), state_key)
    # A cold shared index has one producer per state/context. Exact Trial
    # lookups and legacy component discovery use different flights; they do
    # not hold this navigation behind an unrelated package verification.
    with _exact_trial_flight(("application-authority-index", *index_key)):
        while True:
            fingerprint, generation = _observe_selection_fingerprint(state_dir)
            with _SELECTED_TRIAL_CACHE_LOCK:
                if not _selection_observation_is_current_locked(state_key, fingerprint, generation):
                    continue
                cached = _SELECTED_APPLICATION_CACHE.get(cache_key)
                if cached is not None and cached[0] == fingerprint:
                    return cached[1]
                authority_index = _APPLICATION_AUTHORITY_INDEX_CACHE.get(index_key)

            rebuild_index = authority_index is None or authority_index[0] != fingerprint
            if rebuild_index:
                store = ApplicationStore(state_dir)
                mutable: dict[tuple[str, str, str], list[object]] = {}
                components_by_release = {}
                read_channels = getattr(store, "runtime_channel_catalog_snapshot", None)
                if callable(read_channels):
                    snapshots, _ = read_channels(include_pending=False)
                    authorities = [(item.webspace_id, item) for snapshot in snapshots for item in snapshot.placements]
                    authorities.extend(("", snapshot.selected_edition) for snapshot in snapshots
                                       if snapshot.selected_edition is not None)
                else:
                    # Historical store adapters without the native channel
                    # contract retain their placement-only observation.
                    values = store.list_runtime_selections()
                    authorities = [(str(item.webspace_id or "").strip(), item) for item in values]
                    authorities.extend(("", item) for scope, item in tuple(authorities) if scope)
                for selection_webspace, selection in authorities:
                    release_key = (selection.application_id, selection.release_digest)
                    components = components_by_release.get(release_key)
                    if components is None:
                        component_keys = getattr(store, "release_component_keys", None)
                        components = (component_keys(*release_key) if callable(component_keys) else tuple(
                            (item.kind, item.artifact_id) for item in store.get_release(*release_key).project_release.components))
                        components_by_release[release_key] = components
                    for component_kind, artifact_id in components:
                        component_kind = str(component_kind or "").strip()
                        artifact_id = str(artifact_id or "").strip()
                        if not component_kind or not artifact_id:
                            continue
                        mutable.setdefault(
                            (selection_webspace, component_kind, artifact_id), []
                        ).append(selection)

                installed_mutable: dict[tuple[str, str], list[tuple[str, str]]] = {}
                list_installations = getattr(store, "list_installations", None)
                installations = list_installations() if callable(list_installations) else ()
                for installation in installations:
                    if installation.status != "active":
                        continue
                    for item in installation.component_refs:
                        component_ref = str(item.get("component_ref") or "").strip()
                        component_kind, separator, artifact_id = component_ref.partition(":")
                        if not separator or not component_kind or not artifact_id:
                            continue
                        installed_mutable.setdefault(
                            (component_kind, artifact_id), []
                        ).append(
                            (
                                str(installation.application_id or "").strip(),
                                str(installation.installed_release_digest or "").strip(),
                            )
                        )
                selection_index = {
                    key: tuple(value) for key, value in mutable.items()
                }
                installation_index = {
                    key: tuple(value) for key, value in installed_mutable.items()
                }
                authority_index = (fingerprint, selection_index, installation_index)
            else:
                selection_index = authority_index[1]
                installation_index = authority_index[2]

            matches = list(selection_index.get(
                (target_webspace, str(kind or "").strip(), str(component_id or "").strip()), (),
            ))
            if len(matches) > 1:
                raise TrialRuntimeUnavailable(
                    "Ambiguous Application runtime selection for component"
                )
            if matches:
                resolved: object | None = matches[0]
            elif installed_compatibility:
                # Stable compatibility installs intentionally do not require a
                # per-Webspace RuntimeSelection. They still have exact Application
                # and release authority in ApplicationInstallation.
                installed = [
                        InstalledApplicationAuthority(
                            application_id=application_id,
                            release_digest=release_digest,
                            webspace_id=target_webspace,
                        )
                    for application_id, release_digest in installation_index.get(
                        (str(kind or "").strip(), str(component_id or "").strip()),
                        (),
                    )
                ]
                if len(installed) > 1:
                    raise TrialRuntimeUnavailable(
                        "Ambiguous installed Application authority for component"
                    )
                resolved = installed[0] if installed else None
            else:
                # UI already has the Workspace declaration. Only an explicit
                # host-selected channel may override it; dependencies reused by
                # several legacy installs are not several selected UI providers.
                resolved = None
            with _SELECTED_TRIAL_CACHE_LOCK:
                # A placement may commit while the index was reading files.
                # Never resurrect the prior observation after its invalidation.
                if not _selection_observation_is_current_locked(state_key, fingerprint, generation):
                    continue
                if rebuild_index:
                    if len(_APPLICATION_AUTHORITY_INDEX_CACHE) >= _APPLICATION_AUTHORITY_INDEX_CACHE_MAX:
                        _APPLICATION_AUTHORITY_INDEX_CACHE.pop(next(iter(_APPLICATION_AUTHORITY_INDEX_CACHE)))
                    _APPLICATION_AUTHORITY_INDEX_CACHE[index_key] = authority_index
                if len(_SELECTED_APPLICATION_CACHE) >= _SELECTED_TRIAL_CACHE_MAX:
                    _SELECTED_APPLICATION_CACHE.pop(next(iter(_SELECTED_APPLICATION_CACHE)))
                _SELECTED_APPLICATION_CACHE[cache_key] = (fingerprint, resolved)
                return resolved


def _selected_trial_uncached(ctx: AgentContext, webspace_id: str, kind: str, component_id: str):
    store = ApplicationStore(Path(ctx.paths.state_dir()))
    matches = []
    seen = set()
    read_editions = getattr(store, "list_selected_runtime_editions", None)
    values = read_editions() if callable(read_editions) else store.list_runtime_selections()
    for selection in values:
        identity = (selection.application_id, selection.release_digest)
        if selection.runtime_root_ref == "workspace" or identity in seen:
            continue
        # The same channel is projected into many rooms. Reject unrelated
        # packages using verified membership metadata before cloning a release,
        # and visit each release once even when it does not own this component.
        # The old loop cloned every unrelated release once PER room and held
        # the global selection lock throughout desktop-list validation.
        seen.add(identity)
        membership = getattr(store, 'release_has_component', None)
        if callable(membership) and not membership(selection.application_id,
                selection.release_digest, kind=kind, artifact_id=component_id):
            continue
        release = store.get_release(selection.application_id, selection.release_digest)
        if any(item.kind == kind and item.artifact_id == component_id for item in release.project_release.components):
            candidate = selection.runtime_root_ref.removeprefix("trial:")
            if release.accepted_candidate_id != candidate:
                raise TrialRuntimeUnavailable("RuntimeSelection does not match its release Candidate")
            matches.append((candidate, selection.release_digest))
    if len(matches) > 1:
        raise TrialRuntimeUnavailable("Ambiguous Application runtime selection for component")
    if matches and webspace_id:
        from adaos.services.workspaces.index import get_workspace
        from adaos.services.agent_context import use_ctx

        with use_ctx(ctx):
            workspace = get_workspace(webspace_id)
        if workspace is not None and workspace.is_dev:
            return None
    return NativeTrialRuntime.resolve(ctx, *matches[0]) if matches else None


def _indexed_trial_selection_witness(ctx: AgentContext, webspace_id: str, kind: str, component_id: str, *,
                                     authority_observation: list[RuntimeAuthorityObservation] | None = None):
    """Verify the selected Candidate/release without resolving its executor."""
    state_dir = Path(os.path.abspath(os.fspath(Path(ctx.paths.state_dir()).expanduser())))
    indexed = _indexed_component_candidates(
        state_dir, kind, component_id, installed_compatibility=False, trial_only=True, include_placements=False,
    )
    if indexed is None:
        return None
    candidates = indexed.selected_editions
    if len(candidates) > 1:
        raise TrialRuntimeUnavailable("Ambiguous Application runtime selection for component")
    if not candidates:
        return (None, None)
    if webspace_id:
        from adaos.services.workspaces.index import get_workspace
        from adaos.services.agent_context import use_ctx

        with use_ctx(ctx):
            workspace = get_workspace(webspace_id)
        if workspace is not None and workspace.is_dev:
            return (None, None)
    store = ApplicationStore(state_dir)
    selection = candidates[0]
    observed = _verify_indexed_channel(store, selection, include_pending=authority_observation is not None)
    if authority_observation is not None:
        fact = store.observe_release_component(selection.application_id, selection.release_digest,
                                               kind=kind, artifact_id=component_id)
        authority_observation.append(_runtime_authority_observation(store, selection, observed, fact, webspace_id))
        accepted_candidate_id = fact.accepted_candidate_id
    else:
        release = store.get_release(selection.application_id, selection.release_digest)
        if not any(item.kind == kind and item.artifact_id == component_id
                   for item in release.project_release.components):
            raise TrialRuntimeUnavailable("Selected Application release membership changed")
        accepted_candidate_id = release.accepted_candidate_id
    candidate = selection.runtime_root_ref.removeprefix("trial:")
    if not candidate or accepted_candidate_id != candidate:
        raise TrialRuntimeUnavailable("RuntimeSelection does not match its release Candidate")
    return (selection, candidate)


def indexed_trial_resolution(ctx: AgentContext, webspace_id: str, kind: str, component_id: str, *,
                             authority_observation: list[RuntimeAuthorityObservation] | None = None):
    """Return the verified Trial and its actual Application selection, if prepared."""
    witness = _indexed_trial_selection_witness(ctx, webspace_id, kind, component_id,
                                              authority_observation=authority_observation)
    if witness is None:
        return None
    selection, candidate = witness
    if selection is None:
        return (None, None)
    runtime = NativeTrialRuntime.resolve(ctx, candidate, selection.release_digest, application_id=selection.application_id)
    return runtime, selection


def observed_scenario_open_authority(
    ctx: AgentContext, webspace_id: str, scenario_id: str, authority, *,
    indexed_application_ids: tuple[str, ...] | None = None,
    authority_observation: list[RuntimeAuthorityObservation] | None = None,
):
    """Resolve explicit Open from a materialized authority in one read cut.

    The input must have been verified by the current owner lookup, and the
    caller must recheck its cut. This does not attach a placement or grant
    access. Both the admission and passive switch observation use it.
    """
    if authority is None or isinstance(authority, InstalledApplicationAuthority):
        from .runtime_placement import scenario_runtime_channel

        store = ApplicationStore(Path(ctx.paths.state_dir()))
        observed = [] if authority_observation is not None else None
        snapshot = scenario_runtime_channel(store, scenario_id,
            require_addressed=True, candidate_application_ids=indexed_application_ids, observation_sink=observed)
        if snapshot is not None and snapshot.selected_edition is not None:
            authority = snapshot.placement(webspace_id) or snapshot.selected_edition
            if authority_observation is not None:
                channel, release = observed[0]
                authority_observation[:] = [_runtime_authority_observation(store, authority, channel, release, webspace_id)]
            return authority
    return authority


@observe_read("application.scenario_open_authority")
def addressed_scenario_release_observation(ctx: AgentContext, webspace_id: str, scenario_id: str,
                                           *, workspace_is_dev: bool | None = None,
                                           observe_admission: bool = False,
                                           open_destination: bool = True,
                                           discovery_cut_sink: list[tuple[int, str | None]] | None = None,
                                           ) -> RuntimeAuthorityObservation | None:
    """Read the current selected release witness; do not warm or attach a runtime.

    Explicit Open follows the admitted Application channel even before its
    first placement here. An implicit installed Stable is not the Open
    destination when the existing Trial channel will attach this desktop. A
    passive room rebuild observes the current materialization owner instead.
    An unprepared projection is not permission for compatibility discovery.
    """
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    if workspace_is_dev is None:
        with read_phase("workspace_classification"):
            workspace_is_dev = application_workspace_is_dev(ctx, webspace_id)
    if workspace_is_dev is not False:
        return None
    navigation = ApplicationRegistryProjection(Path(ctx.paths.state_dir())).navigation
    # A placement in this room can advance discovery at intent and commit.
    # Each retry repeats the exact owner and admission checks.
    for _ in range(3):
        observations: list[Any] = []
        authority_observations: list[RuntimeAuthorityObservation] = []
        authority = selected_application(
            ctx, webspace_id, "scenario", scenario_id,
            workspace_is_dev=False, require_addressed=True, component_observation=observations,
            authority_observation=authority_observations,
        )
        if not observations:
            raise TrialRuntimeUnavailable("Application component projection is not prepared")
        cut = observations[0]
        if open_destination:
            with read_phase("open_destination"):
                authority = observed_scenario_open_authority(ctx, webspace_id, scenario_id, authority,
                    indexed_application_ids=cut.runtime_entrypoint_ids, authority_observation=authority_observations)
        result = None
        if authority is not None:
            if len(authority_observations) != 1 or authority_observations[0].authority != authority:
                raise TrialRuntimeUnavailable("Application Open authority observation is incomplete")
            result = authority_observations[0]
            if observe_admission:
                with read_phase("runtime_admission"):
                    state = Path(ctx.paths.state_dir())
                    result = replace(result, admission_fact=result.admission(state, ApplicationStore(state)))
        with read_phase("component_cut_recheck"):
            if navigation.component_cut_current(cut.generation, epoch_id=cut.epoch_id, webspace_id=webspace_id):
                break
    else:
        raise TrialRuntimeUnavailable("Application component projection changed")
    if discovery_cut_sink is not None:
        # A passive caller may recheck this discovery cut before disclosure.
        # Do not retain a logical precondition as the placed fast-path witness.
        discovery_cut_sink.append((cut.generation, cut.epoch_id))
    if (result is not None and isinstance(result.authority, RuntimeSelection)
            and result.channel.snapshot is not None and not result.channel.snapshot.legacy
            and cut.epoch_id):
        result = replace(result, component_cut=(cut.generation, cut.epoch_id))
    return result


@observe_read("application.bound_placed_scenario_authority")
def recheck_bound_placed_scenario_release(
    ctx: AgentContext, webspace_id: str, scenario_id: str,
    application_id: str, release_digest: str, runtime_authority_digest: str,
    component_cut: tuple[int, str],
    *, workspace_is_dev: bool | None = None,
) -> bool | None:
    """Recheck the bound native placement without repeating discovery.

    An unchanged prepared registry cut proves only that the prior addressed
    component discovery (including its ambiguity/dirty fences) still holds.
    The actual Workspace, channel/transition, exact release bytes, installation
    and dynamic admission are read again. A different projection cut requires
    the full ordinary lookup; it is not permission to use an old witness.
    """
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    with read_phase("workspace_classification"):
        if workspace_is_dev is None:
            workspace_is_dev = application_workspace_is_dev(ctx, webspace_id)
        if workspace_is_dev is not False:
            return False
    state = Path(ctx.paths.state_dir())
    store = ApplicationStore(state)
    with read_phase("native_channel"):
        channel = ApplicationRuntimeChannel(state, application_id).observe_snapshot(include_pending=True)
    snapshot = channel.snapshot
    if snapshot is None or snapshot.legacy:
        return False
    placement = snapshot.placement(webspace_id)
    if placement is None or placement.release_digest != release_digest:
        return False
    with read_phase("exact_release"):
        release = store.observe_release_component(application_id, release_digest,
                                                  kind="scenario", artifact_id=scenario_id)
    observed = _runtime_authority_observation(store, placement, channel, release, webspace_id)
    with read_phase("runtime_admission"):
        admitted = observed.launcher_blocker(state, store) is None
    generation, epoch_id = component_cut
    with read_phase("component_cut_recheck"):
        if not ApplicationRegistryProjection(state).navigation.component_cut_current(
            generation, epoch_id=epoch_id, webspace_id=webspace_id,
        ):
            return None
    return admitted and observed.digest == runtime_authority_digest


@observe_read("application.bound_trial_scenario_source")
def verify_bound_trial_scenario_source(
    ctx: AgentContext, webspace_id: str, scenario_id: str, observed: RuntimeAuthorityObservation,
) -> bool:
    """Verify native Trial source after exact Open, or request fresh discovery."""
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    placement = observed.authority
    before = observed.channel.snapshot
    if (not isinstance(placement, RuntimeSelection) or placement.webspace_id != webspace_id
            or observed.webspace_id != webspace_id or not placement.runtime_root_ref.startswith("trial:")
            or observed.release.component_ref != f"scenario:{scenario_id}" or not observed.release.member
            or (observed.release.application_id, observed.release.release_digest)
            != (placement.application_id, placement.release_digest)
            or placement.runtime_root_ref != f"trial:{observed.release.accepted_candidate_id}"):
        raise TrialRuntimeUnavailable("Trial scenario source does not match the Open authority")
    if observed.component_cut is None or before is None or before.legacy:
        return False

    state = Path(ctx.paths.state_dir())
    with read_phase("native_channel"):
        current = ApplicationRuntimeChannel(state, placement.application_id).observe_snapshot(include_pending=True)
    after = current.snapshot
    if (after is None or after.legacy or current.transition_pending
            or after.placement(webspace_id) != placement or after.selected_edition != before.selected_edition
            or after.placement_generation(webspace_id) != before.placement_generation(webspace_id)):
        raise TrialRuntimeUnavailable("Trial placement changed before scenario source verification")
    generation, epoch_id = observed.component_cut
    with read_phase("component_cut_recheck"):
        if not ApplicationRegistryProjection(state).navigation.component_cut_current(
            generation, epoch_id=epoch_id, webspace_id=webspace_id,
        ):
            return False

    # Current activation, lifetime, lock, data transition and package bytes
    # must still qualify. Publication independently rechecks release and ACL.
    with read_phase("trial_activation"):
        runtime = NativeTrialRuntime.resolve(ctx, observed.release.accepted_candidate_id, placement.release_digest,
                                            application_id=placement.application_id)
    with read_phase("scenario_package"):
        runtime.verified_source(runtime.component("scenario", scenario_id))
    return True


def addressed_scenario_release_authority(ctx: AgentContext, webspace_id: str, scenario_id: str,
                                         *, workspace_is_dev: bool | None = None):
    observed = addressed_scenario_release_observation(ctx, webspace_id, scenario_id, workspace_is_dev=workspace_is_dev)
    return observed.authority if observed is not None else None


def selected_trial(ctx: AgentContext, webspace_id: str, kind: str, component_id: str):
    state_dir = Path(os.path.abspath(os.fspath(Path(ctx.paths.state_dir()).expanduser())))
    indexed = indexed_trial_resolution(ctx, webspace_id, kind, component_id)
    if indexed is not None:
        return indexed[0]
    cache_key = (
        id(ctx),
        id(ApplicationStore),
        str(state_dir),
        str(webspace_id or "").strip(),
        str(kind or "").strip(),
        str(component_id or "").strip(),
    )
    state_key = str(state_dir)
    # Coalesce duplicate lookups for the same component, not the entire node.
    # The result can be expensive to verify; other app switches and cache hits
    # must proceed while an unrelated Trial is resolving.
    with _exact_trial_flight(("legacy-trial", *cache_key)):
        while True:
            fingerprint, generation = _observe_selection_fingerprint(state_dir)
            with _SELECTED_TRIAL_CACHE_LOCK:
                if not _selection_observation_is_current_locked(state_key, fingerprint, generation):
                    continue
                cached = _SELECTED_TRIAL_CACHE.get(cache_key)
                if cached is not None:
                    cached_fingerprint, runtime, expires_at = cached
                    if cached_fingerprint == fingerprint and (expires_at is None or time.time() < expires_at):
                        return runtime
            resolved = _selected_trial_uncached(ctx, webspace_id, kind, component_id)
            expires_at = _trial_expiry_timestamp(state_dir, resolved)
            with _SELECTED_TRIAL_CACHE_LOCK:
                if not _selection_observation_is_current_locked(state_key, fingerprint, generation):
                    continue
                if cache_key not in _SELECTED_TRIAL_CACHE and len(_SELECTED_TRIAL_CACHE) >= _SELECTED_TRIAL_CACHE_MAX:
                    _SELECTED_TRIAL_CACHE.pop(next(iter(_SELECTED_TRIAL_CACHE)))
                _SELECTED_TRIAL_CACHE[cache_key] = (fingerprint, resolved, expires_at)
                return resolved


def selected_trial_exact(
    ctx: AgentContext,
    webspace_id: str,
    application_id: str,
    release_digest: str,
    kind: str,
    component_id: str,
    workspace_classified: bool = False,
    *,
    fresh: bool = False,
):
    """Resolve an exact Trial authority without scanning every Application.

    Browser materialization already carries the immutable Application release
    identity.  Reading its one runtime channel is both stricter and much
    cheaper than rediscovering component ownership from the full catalog.
    """

    target_webspace = str(webspace_id or "").strip()
    target_application = str(application_id or "").strip()
    target_release = str(release_digest or "").strip()
    if not target_webspace or not target_application or not target_release:
        raise TrialRuntimeUnavailable("Exact Application runtime identity is incomplete")
    state_dir = Path(os.path.abspath(os.fspath(Path(ctx.paths.state_dir()).expanduser())))
    if fresh:
        # A launch reference is not a cached execution lease. Re-read the
        # actual selected Candidate before resolving its immutable executor.
        return _selected_trial_exact_uncached(
            ctx, state_dir, target_webspace, target_application, target_release,
            kind, component_id, workspace_classified,
        )
    cache_key = (
        "exact",
        id(ctx),
        id(ApplicationStore),
        str(state_dir),
        target_webspace,
        target_application,
        target_release,
        str(kind or "").strip(),
        str(component_id or "").strip(),
        bool(workspace_classified),
    )
    with _exact_trial_flight(cache_key):
        # Collapse the same immutable authority, not unrelated Applications.
        # The legacy resolver can scan its broad catalog without holding up
        # this exact read. Preserve all fingerprint/expiry/execution checks.
        with _EXACT_TRIAL_CACHE_LOCK:
            cached = _EXACT_TRIAL_CACHE.get(cache_key)
            fingerprint_entry = _EXACT_TRIAL_SELECTION_FINGERPRINT_CACHE.get(cache_key)
            expires_at = _EXACT_TRIAL_SELECTION_EXPIRES_AT.get(cache_key)
        cached_runtime = cached[1] if cached is not None else None
        # A page opens several declarative reads for the same immutable
        # Application authority at once. On Windows each stat may itself wait
        # behind antivirus/SQLite activity, so making every waiter repeat the
        # same path walk turned a cheap cache lookup into seconds of serialized
        # pre-tool latency. Collapse only that first-paint burst; the short
        # window keeps runtime-channel/activation changes promptly visible.
        now = time.monotonic()
        fingerprint_reused = (
            fingerprint_entry is not None
            and now - fingerprint_entry[0] <= _TRIAL_SELECTION_FINGERPRINT_TTL_SECONDS
        )
        if fingerprint_reused:
            fingerprint = fingerprint_entry[1]
        else:
            fingerprint = _exact_trial_selection_stat_fingerprint(
                state_dir,
                target_webspace,
                target_application,
                target_release,
                cached_runtime,
            )
        if (
            cached is not None
            and cached[0] == fingerprint
            and (
                expires_at is None
                or time.time() < float(expires_at or 0.0)
            )
        ):
            if not fingerprint_reused:
                # The window begins at a source observation. Repeated reads
                # of the same view cannot prolong that observation.
                with _EXACT_TRIAL_CACHE_LOCK:
                    if cache_key in _EXACT_TRIAL_CACHE:
                        _EXACT_TRIAL_SELECTION_FINGERPRINT_CACHE[cache_key] = (now, fingerprint)
            return cached[1]
        # Revalidate semantic selection and Trial expiry after a channel,
        # release, or activation mutation. The exact stat token makes periodic
        # catalog/SQLite re-reads unnecessary during first paint.
        _exact_trial_selection_fingerprint(
            ctx,
            state_dir,
            target_webspace,
            target_application,
            target_release,
        )
        resolved = _selected_trial_exact_uncached(
            ctx,
            state_dir,
            target_webspace,
            target_application,
            target_release,
            kind,
            component_id,
            workspace_classified,
        )
        stable_fingerprint = _exact_trial_selection_stat_fingerprint(
            state_dir,
            target_webspace,
            target_application,
            target_release,
            resolved,
        )
        expires_at = _trial_expiry_timestamp(state_dir, resolved)
        with _EXACT_TRIAL_CACHE_LOCK:
            if cache_key not in _EXACT_TRIAL_CACHE and len(_EXACT_TRIAL_CACHE) >= _SELECTED_TRIAL_CACHE_MAX:
                retired_key = next(iter(_EXACT_TRIAL_CACHE))
                _EXACT_TRIAL_CACHE.pop(retired_key)
                _EXACT_TRIAL_SELECTION_FINGERPRINT_CACHE.pop(retired_key, None)
                _EXACT_TRIAL_SELECTION_EXPIRES_AT.pop(retired_key, None)
            _EXACT_TRIAL_CACHE[cache_key] = (stable_fingerprint, resolved)
            _EXACT_TRIAL_SELECTION_FINGERPRINT_CACHE[cache_key] = (time.monotonic(), stable_fingerprint)
            _EXACT_TRIAL_SELECTION_EXPIRES_AT[cache_key] = expires_at
        return resolved


def _exact_trial_selection_stat_fingerprint(
    state_dir: Path,
    webspace_id: str,
    application_id: str,
    release_digest: str,
    cached_runtime: NativeTrialRuntime | None,
) -> tuple[tuple[str, int, int], ...]:
    """Cheap immediate invalidation token for an exact Application channel."""

    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    store = ApplicationStore(state_dir)
    paths: list[tuple[str, Path]] = [
        (
            "channel",
            ApplicationRuntimeChannel(state_dir, application_id).path,
        ),
    ]
    current_path = getattr(store, "_current_path", None)
    if callable(current_path):
        paths.append(
            (
                "legacy_selection",
                current_path("runtime_selections", f"{webspace_id}:{application_id}"),
            )
        )
    release_path = getattr(store, "_release_path", None)
    if callable(release_path):
        paths.append(("release", release_path(application_id, release_digest)))
    if cached_runtime is not None and hasattr(cached_runtime, "candidate_id"):
        paths.append(
            (
                "activation",
                TrialActivationStore(
                    state_dir / "artifact_pipeline" / "trial-activations"
                ).path(cached_runtime.candidate_id),
            )
        )
    rows: list[tuple[str, int, int]] = []
    for label, path in paths:
        try:
            stat = path.stat()
        except OSError:
            rows.append((label, 0, 0))
        else:
            rows.append((label, int(stat.st_mtime_ns), int(stat.st_size)))
    return tuple(rows)


def _exact_trial_selection_fingerprint(
    ctx: AgentContext,
    state_dir: Path,
    webspace_id: str,
    application_id: str,
    release_digest: str,
) -> tuple[tuple[str, int, int], ...]:
    """Read only the mutable authority records for one exact Trial.

    The broad fingerprint walks every Application channel. Worse, a channel's
    SQLite mtime changes for ordinary execution leases, so an unrelated tool
    call invalidated every exact Trial cache. The browser already supplied one
    immutable Application identity; a semantic read of that one selection plus
    its release and activation is sufficient and remains cross-process safe.
    """

    from adaos.services.artifact_pipeline.trial_activation import (
        TrialActivationStore,
    )

    store = ApplicationStore(state_dir)
    try:
        selection = store.get_runtime_selection(webspace_id, application_id)
    except FileNotFoundError:
        return (("selection:missing", 0, 0),)
    selection_payload = selection.to_dict()
    selection_digest = hashlib.sha256(
        json.dumps(
            selection_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    runtime_root_ref = str(selection.runtime_root_ref or "").strip()
    # ``workspace`` is the stable runtime root, not a Trial candidate named
    # "workspace".  Treating every non-empty root as a candidate made exact
    # stable Application identities look up a non-existent activation and
    # rejected Builder data sources with ``Trial is missing or inactive``.
    candidate = (
        runtime_root_ref.removeprefix("trial:")
        if runtime_root_ref.startswith("trial:")
        else ""
    )
    rows: list[tuple[str, int, int]] = [
        (f"selection:{selection_digest}", int(selection.revision), 0),
    ]
    if not callable(getattr(store, "_release_path", None)):
        return tuple(rows)

    def append_stat(label: str, path: Path) -> None:
        try:
            stat = path.stat()
        except OSError:
            rows.append((label, 0, 0))
        else:
            rows.append((label, int(stat.st_mtime_ns), int(stat.st_size)))

    append_stat("release", store._release_path(application_id, release_digest))
    if candidate:
        activation_store = TrialActivationStore(
            state_dir / "artifact_pipeline" / "trial-activations"
        )
        activation_path = activation_store.path(candidate)
        append_stat("activation", activation_path)
        activation = activation_store.load(candidate)
        if activation is None or activation.get("status") not in {"active", "completed"}:
            raise TrialRuntimeUnavailable("Trial is missing or inactive")
        from .local_beta_admission import admission_path, read_local_beta_admission

        append_stat("local_beta_admission", admission_path(state_dir, candidate))
        append_stat("candidate", state_dir / "artifact_pipeline/candidates" / f"{candidate}.json")
        installed_beta = read_local_beta_admission(state_dir, candidate, release_digest, activation)
        expiry = str(activation.get("expires_at") or "").strip()
        if expiry and datetime.fromisoformat(expiry) <= datetime.now(timezone.utc) and not installed_beta:
            raise TrialRuntimeUnavailable("Trial has expired")
    return tuple(rows)


def _trial_expiry_timestamp(
    state_dir: Path,
    runtime: NativeTrialRuntime | None,
) -> float | None:
    if runtime is None or not hasattr(runtime, "candidate_id"):
        return None
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    activation = TrialActivationStore(
        state_dir / "artifact_pipeline" / "trial-activations"
    ).load(runtime.candidate_id)
    from .local_beta_admission import read_local_beta_admission

    if activation and read_local_beta_admission(state_dir, runtime.candidate_id, runtime.release_digest, activation):
        return None
    expiry = str((activation or {}).get("expires_at") or "").strip()
    if not expiry:
        return None
    try:
        return datetime.fromisoformat(expiry).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _selected_trial_exact_uncached(
    ctx: AgentContext,
    state_dir: Path,
    target_webspace: str,
    target_application: str,
    target_release: str,
    kind: str,
    component_id: str,
    workspace_classified: bool,
):
    from adaos.services.agent_context import use_ctx
    from adaos.services.workspaces.index import get_workspace

    if not workspace_classified:
        with use_ctx(ctx):
            workspace = get_workspace(target_webspace)
        if workspace is not None and workspace.is_dev:
            return None
    store = ApplicationStore(state_dir)
    try:
        selection = store.get_runtime_selection(target_webspace, target_application)
    except FileNotFoundError:
        return None
    if selection.release_digest != target_release:
        raise TrialRuntimeUnavailable("Application release is not active in this Webspace")
    if selection.runtime_root_ref == "workspace":
        return None
    release = store.get_release(target_application, target_release)
    if not any(
        item.kind == kind and item.artifact_id == component_id
        for item in release.project_release.components
    ):
        return None
    candidate = selection.runtime_root_ref.removeprefix("trial:")
    if not candidate or release.accepted_candidate_id != candidate:
        raise TrialRuntimeUnavailable("RuntimeSelection does not match its release Candidate")
    return NativeTrialRuntime.resolve(ctx, candidate, target_release, application_id=target_application)


@contextmanager
def application_execution(ctx: AgentContext, skill_name: str, *, timings: dict[str, float] | None = None):
    """Fence selected production runtimes for the entire synchronous/awaited call."""
    from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict

    phase_started = time.perf_counter()

    def mark_phase(name: str) -> None:
        nonlocal phase_started
        now = time.perf_counter()
        if timings is not None:
            timings[name] = (now - phase_started) * 1000.0
        phase_started = now

    state_dir = Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir())
    from adaos.services.policy.invocation import current_envelope, current_invocation_attempt

    envelope = current_envelope()
    if envelope is not None:
        from adaos.domain.invocation import (
            ApplicationEditionExecutionIdentity, ApplicationExecutionIdentity,
            InvocationAdmissionError, RuntimeClosureProviderIdentity,
        )
        from .invocation_authority import ApplicationInvocationAuthority
        from adaos.services.mutation_lock import MutationLockTimeout, mutation_lock
        from adaos.services.skill.runtime_env import runtime_mutation_lock_path

        binding = envelope.binding
        if (
            binding.component_ref != f"skill:{skill_name}"
            or str(getattr(ctx.paths, "runtime_channel_ref", "workspace")) != binding.provider.runtime_root_ref
        ):
            raise InvocationAdmissionError("binding_mismatch", "executor_identity_mismatch")
        member_execution = envelope.executor_node_ref != envelope.admitted_by
        if member_execution:
            from adaos.domain.node_identity import node_identity_token
            from .invocation_attempt import MemberInvocationAttempt

            config = getattr(ctx, "config", None)
            node_ref = "node:" + node_identity_token(getattr(config, "node_id", ""))
            if node_ref == envelope.executor_node_ref:
                attempt = current_invocation_attempt()
                if (getattr(config, "role", None) != "member" or not isinstance(attempt, MemberInvocationAttempt)
                        or attempt.envelope != envelope):
                    raise InvocationAdmissionError("not_authorized", "member_execution_identity_required")
                # The Hub leases the consumer/edition channels. The executor
                # holds the actual local slot while checking live authority.
                remaining = envelope.control.deadline_at - time.time()
                if remaining <= 0:
                    raise InvocationAdmissionError("deadline_exceeded", "deadline_before_execution")
                try:
                    with mutation_lock(runtime_mutation_lock_path(Path(ctx.paths.skills_dir()), skill_name),
                                       timeout_s=min(1.0, remaining)):
                        mark_phase("member_slot_lease_ms")
                        yield
                except MutationLockTimeout as exc:
                    raise InvocationAdmissionError("binding_unavailable", "runtime_slot_busy") from exc
                return
            if node_ref != envelope.admitted_by or getattr(config, "role", None) != "hub":
                raise InvocationAdmissionError("not_authorized", "member_execution_issuer_mismatch")
        # Acquire the actual host and provider read leases, in stable order.
        # The caller retains its exact scoped placement; a logical provider
        # carries the selected-edition revision, no synthetic room.
        identities = {envelope.application.application_id: envelope.application}
        provider = binding.provider
        if isinstance(provider, (ApplicationExecutionIdentity, ApplicationEditionExecutionIdentity)):
            other = identities.get(provider.application_id)
            if other is not None and other != provider:
                raise InvocationAdmissionError("binding_mismatch", "provider_selection_conflicts_with_host")
            identities[provider.application_id] = provider
        mark_phase("application_identity_ms")
        authority = ApplicationInvocationAuthority(state_dir)
        try:
            with ExitStack() as stack:
                fence_started = phase_started
                leased_channels = {}
                for application_id, identity in sorted(identities.items()):
                    fence = (
                        {"expected_edition": (identity.edition_revision, identity.runtime_source)}
                        if isinstance(identity, ApplicationEditionExecutionIdentity)
                        else {"expected_selection": (identity.webspace_id, identity.selection_revision, identity.runtime_source)}
                    )
                    channel = ApplicationRuntimeChannel(state_dir, application_id)
                    leased_channels[application_id] = stack.enter_context(
                        channel.execution(identity.runtime_root_ref, identity.release_digest, **fence)
                    )
                mark_phase("application_channel_lease_ms")
                current = {
                    application_id: authority._recheck_for_execution(identity, leased_channels[application_id])
                    for application_id, identity in identities.items()
                }
                mark_phase("application_release_authority_ms")
                if timings is not None:
                    timings["application_channel_fence_ms"] = (phase_started - fence_started) * 1000.0
                if isinstance(provider, RuntimeClosureProviderIdentity) and not member_execution:
                    # This dependency belongs to the committed physical
                    # closure, not to another selected Application channel.
                    # Fence the actual slot using the existing SkillManager
                    # lifecycle lock while the consumer's channel is leased.
                    remaining = (envelope.control.deadline_at - time.time()
                                 if envelope.control.deadline_at is not None else 1.0)
                    if remaining <= 0:
                        raise InvocationAdmissionError("deadline_exceeded", "deadline_before_execution")
                    stack.enter_context(mutation_lock(
                        runtime_mutation_lock_path(Path(ctx.paths.skills_dir()), skill_name),
                        timeout_s=min(1.0, remaining),
                    ))
                if isinstance(provider, RuntimeClosureProviderIdentity) or provider != envelope.application:
                    # Re-observe only the actual binding, not a complete
                    # catalog or an installation owner's unrelated pins.
                    owner = getattr(ctx, "authority_context", None) or ctx
                    requirement = authority.component(
                        current[envelope.application.application_id], binding.component_ref,
                        workspace_root=Path(owner.paths.workspace_dir()),
                    )
                    if (
                        requirement.provider.identity != provider
                        or requirement.package_digest != binding.package_digest
                        or requirement.version != binding.package_version
                        or requirement.package.manifest_digest != binding.package_manifest_digest
                    ):
                        raise InvocationAdmissionError("binding_mismatch", "dependency_binding_changed")
                    mark_phase("dependency_binding_fence_ms")
                if envelope.control.deadline_at is not None and time.time() >= envelope.control.deadline_at:
                    raise InvocationAdmissionError("deadline_exceeded", "deadline_before_execution")
                yield
        except RuntimeChannelConflict as exc:
            raise InvocationAdmissionError("context_stale", "runtime_channel_changed") from exc
        except MutationLockTimeout as exc:
            raise InvocationAdmissionError("binding_unavailable", "runtime_slot_busy") from exc
        return
    # Tool ingress has already resolved and authorized one exact Application
    # release before SkillManager enters this fence.  Reuse that trusted
    # identity instead of scanning every RuntimeSelection and deserializing
    # every ApplicationRelease for every tool invocation.  The exact channel
    # transaction remains authoritative and still fails closed during a
    # pending cutover.  Calls without a verified ingress context (lifecycle
    # hooks, transitions, tests and internal execution) keep the exhaustive
    # discovery path below so newly introduced components are fenced before
    # selection commits.
    try:
        from adaos.services.policy.application import current_application

        verified = current_application() or {}
    except Exception:
        verified = {}
    verified_component = str(verified.get("component_ref") or "").strip()
    verified_application_id = str(verified.get("application_id") or "").strip()
    verified_release_digest = str(verified.get("release_digest") or "").strip()
    verified_runtime_root = str(verified.get("runtime_root_ref") or "").strip()
    mark_phase("application_identity_ms")
    if (
        verified_component == f"skill:{skill_name}"
        and verified_application_id
        and verified_release_digest
        and verified_runtime_root
    ):
        channel = ApplicationRuntimeChannel(state_dir, verified_application_id)
        # Do not create a new empty channel from request context.  Nodes still
        # carrying a legacy JSON-only RuntimeSelection must take the migration
        # compatible discovery path once.
        # An empty channel is an authoritative tombstone for obsolete
        # RuntimeSelection projections, but it is not an active execution
        # selection.  Stable Applications can still be installed through the
        # compatibility lifecycle without a per-Webspace selection.  Treating
        # the empty tombstone as an exact channel fenced those installations
        # forever after a rejected first Beta, even after a later Stable
        # release was installed.
        snapshot = channel.read_snapshot()
        channel_selected = snapshot.selected_edition if snapshot is not None else None
        mark_phase("application_channel_read_ms")
        if channel_selected is not None:
            actual_root = str(getattr(ctx.paths, "runtime_channel_ref", "workspace"))
            if actual_root != verified_runtime_root:
                # The Application identity is also the caller identity for
                # dependency tools. It must not make a shared/stable skill
                # execute inside the caller's Trial channel. Only fence this
                # mismatch when the exact release actually owns the component.
                store = ApplicationStore(state_dir)
                try:
                    verified_release = store.get_release(
                        verified_application_id,
                        verified_release_digest,
                    )
                    release_owns_component = any(
                        item.kind == "skill" and item.artifact_id == skill_name
                        for item in verified_release.project_release.components
                    )
                except Exception:
                    # Fail closed when claimed package authority cannot be
                    # verified; only the explicit non-owner case may fall
                    # through to normal component discovery.
                    release_owns_component = True
                if release_owns_component:
                    raise RuntimeChannelConflict(
                        "This Application runtime is inactive; reopen the selected channel"
                    )
                channel_selected = None
        if channel_selected is not None:
            home_webspace = ""
            if verified.get("_workspace_home_read") is True and verified_runtime_root == "workspace":
                from adaos.services.agent_context import use_ctx
                from adaos.services.workspaces.index import get_workspace

                target = str(verified.get("webspace_id") or "").strip()
                with use_ctx(ctx):
                    room = get_workspace(target) if target else None
                if room and not room.is_dev and room.effective_home_scenario == "web_desktop":
                    home_webspace = target
            with channel.execution(
                verified_runtime_root,
                verified_release_digest,
                unplaced_home_read=home_webspace,
                expected_edition=((channel_selected.revision, channel_selected.source)
                                  if not home_webspace and channel_selected.runtime_root_ref == verified_runtime_root
                                  and channel_selected.release_digest == verified_release_digest else None),
            ):
                if home_webspace:
                    store = ApplicationStore(state_dir)
                    try:
                        installation = store.get_installation(verified_application_id)
                    except FileNotFoundError as exc:
                        raise RuntimeChannelConflict("Installed Home changed; reopen the desktop") from exc
                    if (installation.status != "active"
                            or installation.installed_release_digest != verified_release_digest
                            or store.get_channels(verified_application_id)["channels"].get("stable") != verified_release_digest):
                        raise RuntimeChannelConflict("Installed Home changed; reopen the desktop")
                mark_phase("application_channel_fence_ms")
                yield
            return

    store = ApplicationStore(state_dir)
    selected = {}
    read_channels = getattr(store, "runtime_channel_catalog_snapshot", None)
    if callable(read_channels):
        snapshots, pending_selections = read_channels(include_pending=True)
        selections = tuple(snapshot.selected_edition for snapshot in snapshots if snapshot.selected_edition is not None)
        legacy_by_app = {snapshot.application_id: snapshot.placements for snapshot in snapshots}
    else:
        read_snapshot = getattr(store, "runtime_selection_snapshot", None)
        if callable(read_snapshot):
            selections, pending_selections = read_snapshot(include_pending=True)
        else:
            selections = store.list_runtime_selections()
            pending_selections = ApplicationRuntimeChannel.list_selections(state_dir, include_pending=True)
        legacy_by_app = {}
        for item in selections:
            legacy_by_app.setdefault(item.application_id, []).append(item)
    mark_phase("application_selections_ms")
    # Newly introduced skills are fenced too, before the new release is selected.
    guarded_selections = (*selections, *pending_selections)
    mark_phase("application_pending_selections_ms")
    checked_membership = {}
    for selection in guarded_selections:
        if selection.application_id in selected:
            continue
        check_component = getattr(store, "release_has_component", None)
        membership_key = (selection.application_id, selection.release_digest)
        if membership_key in checked_membership:
            owns_component = checked_membership[membership_key]
        elif callable(check_component):
            owns_component = check_component(
                selection.application_id,
                selection.release_digest,
                kind="skill",
                artifact_id=skill_name,
            )
        else:
            release = store.get_release(selection.application_id, selection.release_digest)
            owns_component = any(
                item.kind == "skill" and item.artifact_id == skill_name
                for item in release.project_release.components
            )
        checked_membership[membership_key] = owns_component
        if owns_component:
            selected[selection.application_id] = selection
    mark_phase("application_component_membership_ms")
    with ExitStack() as stack:
        for application_id, selection in sorted(selected.items()):
            actual_root = str(getattr(ctx.paths, "runtime_channel_ref", "workspace"))
            if actual_root != selection.runtime_root_ref:
                raise RuntimeChannelConflict("This Application runtime is inactive; reopen the selected channel")
            stack.enter_context(ApplicationRuntimeChannel(state_dir, application_id).execution(
                selection.runtime_root_ref, selection.release_digest,
                legacy=legacy_by_app.get(application_id, ())))
        mark_phase("application_channel_fence_ms")
        yield


def _trial_launcher_availability(ctx, store, selection, kind: str, component: str) -> dict:
    """Observe metadata and lease only; never enter the execution resolver."""
    from .lifecycle import observe_runtime_admission

    state = Path(ctx.paths.state_dir())
    try:
        if not store.release_has_component(selection.application_id, selection.release_digest,
                                           kind=kind, artifact_id=component):
            return {"status": "unavailable", "reason": "ApplicationEntrypointMissing"}
        admission = observe_runtime_admission(state, selection, store=store)
        if admission["admission"] not in {"admitted", "expiring"}:
            return {"status": "unavailable", "reason": admission["reason"]}
    except (OSError, ValueError, RuntimeError):
        return {"status": "unavailable", "reason": "TrialAdmissionUnavailable"}
    return {"status": "ready", "source_verification": "on_open"}


def _service_launcher_availability(
    ctx: AgentContext,
    selection,
    component: str,
    catalog: dict,
) -> dict | None:
    bindings = [
        dict(item)
        for item in catalog.get("service_entitlements") or []
        if isinstance(item, dict)
        and item.get("service_id") == "site_studio"
        and item.get("scenario_id") == component
        and item.get("feature") == "authoring"
    ]
    if not bindings:
        return None
    if len(bindings) != 1:
        return {
            "status": "unavailable",
            "reason": "ServiceEntitlementBindingAmbiguous",
            "hide_launcher": True,
        }
    binding = bindings[0]
    try:
        from adaos.services.personalization_runtime import current_subnet_id
        from adaos.services.site_studio_entitlements import (
            site_studio_entitlement_service,
        )

        subnet_id = str(current_subnet_id(ctx) or "").strip()
        if not subnet_id:
            raise ValueError("subnet identity is unavailable")
        status = site_studio_entitlement_service().status(
            scope_refs=("subject:subnet:" + subnet_id,),
            environment=str(binding.get("environment") or "prod"),
            scenario_id=component,
            skill_id=str(binding["skill_id"]),
            application_id=str(selection.application_id),
        )
        feature = dict((status.get("features") or {}).get("authoring") or {})
        feature_status = str(feature.get("status") or "unavailable")
        reason = str(feature.get("reason_code") or "site_studio_entitlement_required")
        projection = {
            "service_id": "site_studio",
            "feature": "authoring",
            "status": feature_status,
            "reason_code": reason,
            "policy_revision": status.get("policy_revision"),
            "usage": status.get("usage"),
            "limits": status.get("limits"),
        }
        if feature_status in {"available", "limited"}:
            return {
                "status": "ready",
                "source_verification": "root_service_entitlement",
                "service_entitlement": projection,
            }
        return {
            "status": "unavailable",
            "reason": reason,
            "hide_launcher": feature_status == "unavailable",
            "service_entitlement": projection,
        }
    except (OSError, RuntimeError, ValueError):
        return {
            "status": "unavailable",
            "reason": "ServiceEntitlementUnavailable",
            "hide_launcher": True,
        }


def trial_launcher_entries(ctx: AgentContext, webspace_id: str) -> list[dict]:
    store = ApplicationStore(Path(ctx.paths.state_dir()))
    entries = []
    for selection in store.list_webspace_runtime_selections(webspace_id):
        if selection.runtime_root_ref == "workspace":
            continue
        application = store.get_application(selection.application_id)
        if application.lifecycle != "active":
            continue
        projection = getattr(store, "get_verified_release_projection", None)
        if callable(projection):
            release = projection(selection.application_id, selection.release_digest)
        else:
            full = store.get_release(selection.application_id, selection.release_digest)
            release = {"catalog": full.project_release.catalog, "version": full.project_release.version,
                       "accepted_candidate_id": full.accepted_candidate_id}
        release_catalog = release["catalog"] or {}
        declared_icon = str(release_catalog.get("icon") or application.display.get("icon") or "").strip()
        icon = declared_icon or "apps-outline"
        from .presentation import effective_release_entrypoints, icon_fallback, primary_scenario_entrypoint
        fallback = icon_fallback(application.display["title"]) if not declared_icon else {}

        primary = primary_scenario_entrypoint(effective_release_entrypoints(
            application.entrypoints, status=release.get("entrypoint_status", "legacy"),
            release_entrypoints=release.get("entrypoints", ()),
        ))
        for entrypoint in (primary,) if primary else ():
            # Logical skill surfaces are valid Application entrypoints too.
            # They are contributed by their skill declarations, not scenario
            # launchers; one such Trial must not break every desktop rebuild.
            kind, separator, component = entrypoint["presentation_ref"].partition(":")
            if kind != "scenario" or not separator or not component:
                continue
            availability = _trial_launcher_availability(ctx, store, selection, kind, component)
            service_availability = (
                _service_launcher_availability(
                    ctx, selection, component, release_catalog
                )
                if availability.get("status") == "ready"
                else None
            )
            if service_availability is not None:
                availability = service_availability
            if availability.get("hide_launcher") or availability.get("status") != "ready":
                continue
            entries.append({"id": f"scenario:{component}", "scenario_id": component,
                            "title": application.display["title"], "icon": icon,
                            **fallback,
                            "release_stage": "beta", "version": release["version"],
                            "application_id": application.application_id,
                            "runtime_selection": selection.to_dict(),
                            "availability": availability,
                            "component_update": {"stage": "beta", "version": release["version"],
                                                 "component": {"type": "scenario", "id": component},
                                                 "candidate": {"id": release["accepted_candidate_id"],
                                                               "release_digest": selection.release_digest}}})
    return entries


def trial_launcher_icon_resources(ctx: AgentContext, entries: list[dict]) -> dict:
    """Publish only declared launcher icons, without mounting an Application UI."""
    from adaos.services.browser_assets import BrowserAssetPublishError, publish_owner_resource_descriptor

    cache_key = ""
    if os.getenv("ADAOS_TESTING", "").strip().lower() not in {"1", "true", "yes", "on"}:
        cache_payload = [
            {
                "icon": str(entry.get("icon") or ""),
                "availability": str((entry.get("availability") or {}).get("status") or ""),
                "application_id": str((entry.get("runtime_selection") or {}).get("application_id") or "").strip(),
                "runtime_root_ref": str((entry.get("runtime_selection") or {}).get("runtime_root_ref") or ""),
                "release_digest": str((entry.get("runtime_selection") or {}).get("release_digest") or ""),
            }
            for entry in entries
        ]
        cache_key = hashlib.sha256(
            json.dumps(
                [str(ctx.paths.state_dir()), cache_payload],
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        with _TRIAL_LAUNCHER_ICON_CACHE_LOCK:
            cached = _TRIAL_LAUNCHER_ICON_CACHE.get(cache_key)
            if cached is not None:
                return json.loads(json.dumps(cached))

    resources = {}
    runtimes: dict[tuple[str, str, str], NativeTrialRuntime] = {}
    package_resources: dict[
        tuple[str, str, str], list[tuple[Any, Path, Mapping[str, Any]]]
    ] = {}
    resolved_resources: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for entry in entries:
        icon = str(entry.get("icon") or "")
        selection = entry.get("runtime_selection") or {}
        if not icon.startswith("resource:") or entry.get("availability", {}).get("status") != "ready":
            continue
        resource_id = icon.removeprefix("resource:")
        root_ref = str(selection.get("runtime_root_ref") or "")
        if not root_ref.startswith("trial:"):
            continue
        candidate_id = root_ref.removeprefix("trial:")
        release_digest = str(selection.get("release_digest") or "")
        application_id = str(selection.get("application_id") or "").strip()
        runtime_key = (application_id, candidate_id, release_digest)
        resource_key = (*runtime_key, resource_id)
        if resource_key in resolved_resources:
            resources[resource_id] = json.loads(
                json.dumps(resolved_resources[resource_key])
            )
            continue
        runtime = runtimes.get(runtime_key)
        if runtime is None:
            runtime = NativeTrialRuntime.resolve(ctx, candidate_id, release_digest, application_id=application_id or None)
            runtimes[runtime_key] = runtime
        declared_packages = package_resources.get(runtime_key)
        if declared_packages is None:
            declared_packages = []
            for package in runtime.packages:
                source = runtime.verified_source(package)
                path = source / "webui.json"
                if not path.is_file():
                    continue
                content = json.loads(path.read_text(encoding="utf-8"))
                declared = (
                    content.get("resources")
                    or (content.get("catalog") or {}).get("resources")
                    or ((content.get("ui") or {}).get("application") or {}).get(
                        "resources"
                    )
                    or {}
                )
                declared_packages.append((package, source, declared))
            package_resources[runtime_key] = declared_packages
        for package, source, declared in declared_packages:
            if resource_id not in declared:
                continue
            try:
                resources[resource_id] = publish_owner_resource_descriptor(
                    resource_id, declared[resource_id], owner_kind=package.kind,
                    owner_id=package.artifact_id, package_dir=source,
                    default_scope=package.kind, ctx=ctx,
                )
            except BrowserAssetPublishError:
                resources[resource_id] = {"kind": "image", "owner": f"{package.kind}:{package.artifact_id}",
                                          "fallback": declared[resource_id].get("fallback") or "apps-outline"}
            resolved_resources[resource_key] = json.loads(
                json.dumps(resources[resource_id])
            )
            break
    if cache_key:
        with _TRIAL_LAUNCHER_ICON_CACHE_LOCK:
            if (
                cache_key not in _TRIAL_LAUNCHER_ICON_CACHE
                and len(_TRIAL_LAUNCHER_ICON_CACHE) >= _TRIAL_LAUNCHER_ICON_CACHE_MAX
            ):
                _TRIAL_LAUNCHER_ICON_CACHE.pop(next(iter(_TRIAL_LAUNCHER_ICON_CACHE)))
            _TRIAL_LAUNCHER_ICON_CACHE[cache_key] = json.loads(json.dumps(resources))
    return resources
