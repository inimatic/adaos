"""Bounded local observations for the Application switcher.

This is a consumer of the existing release/selection, materialization and
service owners. It does not grant navigation, warm a runtime, load a disk
cache, or treat history as evidence of execution.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Callable, Literal, Mapping, TypedDict
import sqlite3
import time

if TYPE_CHECKING:
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.desktop_access import DesktopPrincipal


SCHEMA = "adaos.webspace.application_switches.v1"
LAUNCHER_SCHEMA = "adaos.webspace.application_launcher.v1"
MAX_ENTRIES = 16


class _QueuedOwnerSwitchRead:
    def __init__(self, observe: Callable, previous: _QueuedOwnerSwitchRead | None):
        self.started = False
        self.waiters = 0
        self.shared = False
        self.task = asyncio.create_task(self._run(observe, previous))

    async def _run(self, observe, previous):
        from adaos.services.runtime_executor import run_runtime_interactive_observation

        if previous is not None:
            await asyncio.wait((previous.task,))
        self.started = True
        if self.waiters == 0:
            raise asyncio.CancelledError()
        return await run_runtime_interactive_observation(observe, shared_owner_read=self.shared)


class OwnerApplicationSwitchReads:
    """Share queued requests for the same owner and Workspace before observing its current facts."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self._queued: dict[tuple[str, DesktopPrincipal], _QueuedOwnerSwitchRead] = {}

    async def run(self, webspace_id: str, principal: DesktopPrincipal, observe: Callable):
        key = (webspace_id, principal)
        read = self._queued.get(key)
        shared = read is not None and not read.started
        if not shared:
            read = _QueuedOwnerSwitchRead(observe, read)
            self._queued[key] = read

            def retire(task):
                if self._queued.get(key) is read:
                    del self._queued[key]
                if not task.cancelled():
                    task.exception()

            read.task.add_done_callback(retire)
        else:
            # The first caller can cancel while another caller still waits.
            # The observation must still read a new common attachment.
            read.shared = True
        read.waiters += 1
        try:
            return await asyncio.shield(read.task), shared
        finally:
            read.waiters -= 1


class _ApplicationLauncherObservation(TypedDict):
    schema: Literal["adaos.webspace.application_launcher.v1"]
    webspace_id: str
    scenario_id: str
    observed_at: float


class ApplicationLauncherReady(_ApplicationLauncherObservation):
    state: Literal["ready"]
    open_precondition: Literal["application_runtime_authority.v1"]
    application_id: Annotated[str, {"pattern": "^[a-z0-9][a-z0-9_.-]{0,127}$"}]
    release_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    runtime_authority_digest: Annotated[str, {"pattern": "^sha256:[0-9a-f]{64}$"}]
    placement_state: Literal["logical", "placed", "installed"]


class ApplicationLauncherNotReady(_ApplicationLauncherObservation):
    state: Literal["changing", "unavailable"]
    reason: str


ApplicationLauncherObservation = ApplicationLauncherReady | ApplicationLauncherNotReady


def unavailable_application_launcher(webspace_id: str, scenario_id: str, reason: str, *,
                                     state: Literal["changing", "unavailable"] = "unavailable",
                                     ) -> ApplicationLauncherNotReady:
    return {"schema": LAUNCHER_SCHEMA, "webspace_id": webspace_id, "scenario_id": scenario_id,
            "state": state, "reason": reason, "observed_at": time.time()}


def observe_application_launcher(webspace_id: str, scenario_id: str,
                                 expectation: ApplicationReleaseExpectation,
                                 principal: DesktopPrincipal) -> ApplicationLauncherObservation:
    """Read one exact current local launcher, without a runtime placement or Open.

    The caller already knows the immutable release from its desktop catalog.
    A changed or unavailable selection returns no substituted release/owner
    identity. The ordinary Open still verifies the actual current precondition.
    """
    from adaos.domain.application import RuntimeSelection, SelectedRuntimeEdition
    from adaos.services.agent_context import get_ctx
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.lifecycle import trial_launcher_blocker
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict
    from adaos.services.applications.runtime_selection import addressed_scenario_release_observation
    from adaos.services.applications.store import ApplicationStore, ApplicationStoreError
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.desktop_applications import application_launcher_access_allowed
    from adaos.services.policy.caller import CallerAccessDenied

    def status(state: Literal["changing", "unavailable"], reason: str) -> ApplicationLauncherNotReady:
        return unavailable_application_launcher(webspace_id, scenario_id, reason, state=state)

    ctx = get_ctx()
    state_dir = Path(ctx.paths.state_dir())
    store = ApplicationStore(state_dir)
    policy = DesktopAccessService()
    release = None
    release_bytes = None
    # Authorize the exact requested release before discovering its active
    # channel for a delegated subject. Unknown/missing/denied releases are
    # indistinguishable to an unentitled caller.
    with policy.access.read_batch():
        row = policy.require_attachment_manifest(principal, webspace_id)
        subjects = policy._subjects(principal)
        if row.is_dev or row.effective_source_mode != "workspace":
            return status("unavailable", "launcher_profile_unavailable")
        if policy.access.owner not in subjects:
            try:
                release, release_bytes = store._verified_release_record(
                    expectation.application_id, expectation.release_digest)
            except (OSError, ValueError, ApplicationStoreError) as exc:
                raise CallerAccessDenied("desktop_application_unavailable") from exc
            try:
                allowed = application_launcher_access_allowed(store, release, principal, policy, webspace_id,
                                                              require_addressed=True)
            except (NavigationProjectionUnavailable, ApplicationStoreError, OSError, ValueError) as exc:
                raise CallerAccessDenied("desktop_application_unavailable") from exc
            if not allowed:
                raise CallerAccessDenied("desktop_application_unavailable")
    cuts: list[tuple[int, str | None]] = []
    try:
        observed = addressed_scenario_release_observation(
            ctx, webspace_id, scenario_id, workspace_is_dev=False, discovery_cut_sink=cuts,
        )
    except (NavigationProjectionUnavailable, RuntimeChannelConflict, TrialRuntimeUnavailable,
            ApplicationStoreError, OSError, ValueError):
        return status("changing", "launcher_authority_unavailable")
    if observed is None or not expectation.matches(observed.authority.application_id,
                                                   observed.authority.release_digest):
        return status("changing", "launcher_release_changed")
    if release_bytes is not None and observed.release.source_bytes_digest != release_bytes:
        return status("changing", "launcher_release_changed")
    # The Desktop subject/session/device and per-Application read law are
    # current again before disclosure, not a grant cached from another room.
    with policy.access.read_batch():
        current = policy.require_attachment_manifest(principal, webspace_id)
        if current.workspace_id != row.workspace_id or current.is_dev or current.effective_source_mode != "workspace":
            return status("changing", "workspace_scope_changed")
        if policy._subjects(principal) != subjects:
            raise CallerAccessDenied("desktop_application_unavailable")
        if release is not None:
            try:
                allowed = application_launcher_access_allowed(store, release, principal, policy, webspace_id,
                                                              require_addressed=True)
            except (NavigationProjectionUnavailable, ApplicationStoreError, OSError, ValueError):
                return status("unavailable", "launcher_access_unavailable")
            if not allowed:
                raise CallerAccessDenied("desktop_application_unavailable")
    try:
        if trial_launcher_blocker(observed.admission(state_dir, store)):
            return status("unavailable", "launcher_admission_unavailable")
        navigation = ApplicationRegistryProjection(state_dir).navigation
        if len(cuts) != 1 or not navigation.component_cut_current(cuts[0][0], epoch_id=cuts[0][1], webspace_id=webspace_id):
            return status("changing", "launcher_cut_changed")
    except (NavigationProjectionUnavailable, RuntimeChannelConflict, TrialRuntimeUnavailable,
            ApplicationStoreError, OSError, ValueError):
        return status("changing", "launcher_authority_unavailable")
    placement = ("placed" if isinstance(observed.authority, RuntimeSelection) else
                 "logical" if isinstance(observed.authority, SelectedRuntimeEdition) else "installed")
    return {"schema": LAUNCHER_SCHEMA, "webspace_id": webspace_id, "scenario_id": scenario_id,
            "state": "ready", "observed_at": time.time(),
            "open_precondition": "application_runtime_authority.v1",
            "application_id": expectation.application_id, "release_digest": expectation.release_digest,
            "runtime_authority_digest": observed.digest, "placement_state": placement}


SwitchObservationCondition = Literal[
    "workspace_scope_changed", "registry_cut_changed", "desktop_overlay_changed",
    "navigation_fence_changed", "projection_changed", "rebuild_changed",
    "recent_targets_changed", "residency_changed", "candidate_cut_unavailable",
    "owner_observation_unavailable",
]


def unavailable_application_switches(
    webspace_id: str, reason: str, *, state: str = "unavailable",
    condition: SwitchObservationCondition | None = None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA, "webspace_id": webspace_id, "state": state, "reason": reason,
        **({"condition": condition} if condition is not None else {}),
        "observed_at": time.time(), "entries": [],
    }


def _ready_application_switches(webspace_id: str, entries: list[dict[str, Any]], *,
                                truncated: bool, unqualified: int = 0) -> dict[str, Any]:
    witnessed = [bool(entry.get("runtime_authority_digest")) for entry in entries]
    if any(witnessed) and not all(witnessed):
        return unavailable_application_switches(webspace_id, "runtime_authority_observation_incomplete", state="changing")
    return {
        "schema": SCHEMA, "webspace_id": webspace_id, "state": "ready",
        "open_precondition": "application_release.v1",
        **({"runtime_authority_precondition": "application_runtime_authority.v1"} if all(witnessed) else {}),
        "observed_at": time.time(), "entries": entries,
        "truncated": truncated, "unqualified_total": unqualified,
    }


def _guest_shared(identity: Any, webspace_id: str) -> bool:
    return bool(
        isinstance(identity, Mapping)
        and identity.get("schema") == "adaos.materialization.identity.v1"
        and identity.get("webspace_id") == webspace_id
        and identity.get("user_id") == "guest" and not identity.get("roles")
        and not identity.get("data_binding")
        and identity.get("application_id") and identity.get("application_release_digest")
    )


def observe_delegated_application_switches(
    webspace_id: str, principal: DesktopPrincipal, *, workspace_row: Any, timing_sink: dict[str, float],
) -> dict[str, Any]:
    """Disclose the current exact shared views allowed by both native owners."""
    from adaos.services.desktop_applications import (
        observe_desktop_navigation_applications, require_desktop_navigation_policy,
    )
    from adaos.services.scenario import webspace_runtime as runtime
    from adaos.services.yjs import projection_convergence as convergence

    unavailable = unavailable_application_switches(webspace_id, "visibility_profile_unqualified")
    projected = convergence.snapshot(webspace_id)
    resident = runtime._RUNTIME.cache.resident_payload_identities(webspace_id, limit=MAX_ENTRIES)
    identities = [item.identity for item in resident]
    if projected.get("complete") is True:
        identities.append(projected.get("identity"))
    scopes = set()
    for identity in identities:
        if _guest_shared(identity, webspace_id):
            scope = (identity.get("scenario_id"), identity["application_id"], identity["application_release_digest"])
            if all(isinstance(part, str) and part for part in scope):
                scopes.add(scope)
    if not scopes:
        return unavailable
    started = time.perf_counter()
    bound, current_releases = observe_desktop_navigation_applications(
        webspace_id, principal, ((application_id, release) for _, application_id, release in scopes),
    )
    timing_sink["delegated_access_candidates"] = round((time.perf_counter() - started) * 1000, 3)
    eligible = frozenset(scope for scope in scopes if scope[1:] in current_releases)
    if not eligible:
        return unavailable
    result = observe_application_switches(webspace_id, workspace_row=workspace_row, timing_sink=timing_sink,
                                          eligible_placements=eligible)
    if result["state"] == "changing":
        require_desktop_navigation_policy(webspace_id, principal, bound=bound)
        return unavailable_application_switches(webspace_id, "observation_changed", state="changing")
    if result["state"] != "ready":
        return unavailable
    entries = [entry for entry in result["entries"]
               if entry["view_state"] in {"foreground", "retained", "warm_view"}
               and (entry["scenario_id"], entry["application_id"], entry["release_digest"]) in eligible]
    started = time.perf_counter()
    if entries:
        _, current_releases = observe_desktop_navigation_applications(
            webspace_id, principal, ((entry["application_id"], entry["release_digest"]) for entry in entries), bound=bound,
        )
        entries = [entry for entry in entries if (entry["application_id"], entry["release_digest"]) in current_releases]
    require_desktop_navigation_policy(webspace_id, principal, bound=bound)
    timing_sink["delegated_access_disclosure"] = round((time.perf_counter() - started) * 1000, 3)
    return _ready_application_switches(webspace_id, entries, truncated=False) if entries else unavailable


def _status_marker(status: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(status.get(key) for key in ("request_id", "scenario_id", "status", "pending"))


def _navigation_change_condition(
    webspace_id: str, *, fence: str | None, projected: Mapping[str, Any], status: Mapping[str, Any],
) -> SwitchObservationCondition | None:
    from adaos.services.scenario import webspace_runtime as runtime
    from adaos.services.yjs import projection_convergence as convergence

    # Same short-circuit current checks as the original boolean conjunction.
    # Report only the first failed witness, never owner records or extra reads.
    if convergence.current_navigation_fence(webspace_id) != fence:
        return "navigation_fence_changed"
    if not convergence.projection_matches_observation(webspace_id, projected):
        return "projection_changed"
    if _status_marker(runtime.describe_webspace_rebuild_state(webspace_id)) != _status_marker(status):
        return "rebuild_changed"
    return None


def observe_application_switches(
    webspace_id: str, *, timing_sink: dict[str, float] | None = None,
    workspace_row: Any = None,
    eligible_placements: frozenset[tuple[str, str, str]] | None = None,
) -> dict[str, Any]:
    """Observe only currently admitted primary launchers in a verified desktop.

    The ingress is responsible for the caller's Webspace/subject visibility.
    Delegated reads supply the already authorized exact shared placements.
    Private, DEV and user-bound materializations cannot become candidates.
    """
    from adaos.services.scenario import webspace_runtime as runtime
    from adaos.services.workspaces import index as workspaces
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
    from adaos.services.applications.lifecycle import observe_runtime_admission, trial_launcher_blocker
    from adaos.services.applications.runtime_selection import RuntimeAuthorityObservation
    from adaos.services.applications.store import ApplicationStore
    from adaos.domain.application import RuntimeSelection, SelectedRuntimeEdition
    from adaos.services.skill.service_supervisor import observe_application_service_execution
    from adaos.services.yjs import projection_convergence as convergence

    timings = timing_sink if timing_sink is not None else {}

    def mark(name: str, started: float) -> None:
        timings[name] = round(timings.get(name, 0.0) + (time.perf_counter() - started) * 1000, 3)

    stage_started = time.perf_counter()
    webspace_id = str(webspace_id or "").strip()
    try:
        row = workspace_row if workspace_row is not None else workspaces.observe_workspace_manifest(webspace_id)
    except (sqlite3.Error, OSError, RuntimeError, ValueError):
        row = None
    mark("workspace", stage_started)
    if (row is None or row.is_dev
            or (workspace_row is not None and row.workspace_id != webspace_id)):
        return unavailable_application_switches(webspace_id, "workspace_profile_unavailable")
    ctx = runtime.get_ctx()
    state_dir = Path(ctx.paths.state_dir())
    application_store = ApplicationStore(state_dir)
    registry = ApplicationRegistryProjection(state_dir).navigation
    if runtime._scenario_loader_space(row.effective_source_mode) == "dev":
        return unavailable_application_switches(webspace_id, "addressed_launcher_cut_unavailable")

    # Residency/recent/committed-navigation facts are already bounded
    # observations, not a reason to load a materialization or source tree.
    stage_started = time.perf_counter()
    projected = convergence.snapshot(webspace_id)
    navigation = convergence.current_navigation_projection(webspace_id)
    fence = convergence.current_navigation_fence(webspace_id)
    status = runtime.describe_webspace_rebuild_state(webspace_id)
    pending_scenario = (status.get("scenario_id") if status.get("pending")
                        and status.get("request_id") == fence else None)
    cache = runtime._RUNTIME.cache
    resident = cache.resident_payload_identities(webspace_id, limit=MAX_ENTRIES)
    recent = convergence.recent_confirmed_navigation_targets(webspace_id, limit=8)
    mark("projection_and_residency", stage_started)

    def superseded_observation() -> dict[str, Any] | None:
        started = time.perf_counter()
        try:
            changed = _navigation_change_condition(webspace_id, fence=fence, projected=projected, status=status)
        except (sqlite3.Error, OSError, RuntimeError, ValueError):
            changed = "owner_observation_unavailable"
        finally:
            mark("candidate_navigation_recheck", started)
        if changed is None:
            return None
        return unavailable_application_switches(webspace_id, "observation_changed", state="changing", condition=changed)

    services = None if eligible_placements is None else ()
    service_truncated = False
    local_evidence = (
        (projected.get("complete") is True and _guest_shared(projected.get("identity"), webspace_id))
        or bool(pending_scenario) or bool(recent)
        or any(_guest_shared(item.identity, webspace_id) for item in resident)
    )
    if not local_evidence:
        if eligible_placements is not None:
            return _ready_application_switches(webspace_id, [], truncated=False)
        # A newly opened or restarted desktop may have no possible switch
        # targets at all. Require a current launcher cut before observing
        # service owners, but do not reconstruct an entire shared content
        # identity merely to prove that an empty candidate set is empty.
        stage_started = time.perf_counter()
        try:
            empty_cut = registry.desktop_catalog_cut(space=row.effective_source_mode, webspace_id=webspace_id)
        except (NavigationProjectionUnavailable, OSError, RuntimeError, ValueError):
            empty_cut = None
        mark("empty_candidate_cut", stage_started)
        if empty_cut is None:
            return unavailable_application_switches(webspace_id, "addressed_launcher_cut_unavailable")
        stage_started = time.perf_counter()
        services, service_truncated = observe_application_service_execution(state_dir)
        mark("service_execution", stage_started)
        if not any(item.state in {"running", "listener_ready"} for item in services):
            stage_started = time.perf_counter()
            changed: SwitchObservationCondition | None
            try:
                current_workspace = workspaces.observe_workspace_manifest(webspace_id)
                if (current_workspace is None or current_workspace.is_dev
                        or current_workspace.effective_source_mode != row.effective_source_mode):
                    changed = "workspace_scope_changed"
                elif registry.desktop_catalog_cut(space=row.effective_source_mode, webspace_id=webspace_id) != empty_cut:
                    changed = "registry_cut_changed"
                else:
                    changed = _navigation_change_condition(
                        webspace_id, fence=fence, projected=projected, status=status,
                    )
                    if changed is None:
                        if convergence.recent_confirmed_navigation_targets(webspace_id, limit=8) != recent:
                            changed = "recent_targets_changed"
                        elif any(_guest_shared(item.identity, webspace_id) for item in
                                 cache.resident_payload_identities(webspace_id, limit=MAX_ENTRIES)):
                            changed = "residency_changed"
            except (NavigationProjectionUnavailable, sqlite3.Error, OSError, RuntimeError, ValueError):
                changed = "owner_observation_unavailable"
            mark("current_cut_recheck", stage_started)
            timings["shared_basis"] = 0.0
            if changed is not None:
                return unavailable_application_switches(
                    webspace_id, "observation_changed", state="changing", condition=changed,
                )
            return _ready_application_switches(webspace_id, [],
                truncated=bool(service_truncated or len(resident) == MAX_ENTRIES))

    stage_started = time.perf_counter()
    try:
        basis = runtime.prepare_scenario_switch_identity_basis(
            webspace_id, row.effective_source_mode, workspace_row=row, timing_sink=timings,
        )
    except (NavigationProjectionUnavailable, OSError, RuntimeError, ValueError):
        basis = None
    mark("shared_basis", stage_started)
    if basis is None:
        return unavailable_application_switches(webspace_id, "addressed_launcher_cut_unavailable")

    # primary desktop entries are the existing admitted launcher projection;
    # never enumerate Application definitions or infer a launcher from a
    # cached page name alone.
    visible = {item[0]: item for item in basis.desktop_scenarios if len(item) >= 5 and item[4]}
    by_application = {item[4]: item[0] for item in visible.values()}
    if services is None:
        stage_started = time.perf_counter()
        services, service_truncated = observe_application_service_execution(state_dir)
        mark("service_execution", stage_started)
    execution_by_identity = defaultdict(list)
    for service in services:
        execution_by_identity[(service.application_id, service.release_digest, service.runtime_root_ref)].append(service.state)

    candidates: list[str] = []
    candidate_truncated = False
    eligible_scenarios = None if eligible_placements is None else {scope[0] for scope in eligible_placements}

    def add(scenario: Any) -> None:
        nonlocal candidate_truncated
        if not isinstance(scenario, str) or (eligible_scenarios is not None and scenario not in eligible_scenarios):
            return
        if scenario in visible and scenario not in candidates:
            if len(candidates) < MAX_ENTRIES:
                candidates.append(scenario)
            else:
                candidate_truncated = True

    if projected.get("complete") is True and _guest_shared(projected.get("identity"), webspace_id):
        add(projected.get("scenario_id"))
    add(pending_scenario)
    for item in resident:
        if _guest_shared(item.identity, webspace_id):
            add(item.identity.get("scenario_id"))
    for (application_id, _, _), states in execution_by_identity.items():
        if any(state in {"running", "listener_ready"} for state in states):
            add(by_application.get(application_id))
    for scenario in recent:
        add(scenario)

    entries = []
    warm_witnesses = {}
    candidate_reads = {}
    if candidates:
        stage_started = time.perf_counter()
        try:
            batch = registry.scenario_open_candidates(
                tuple(f"scenario:{scenario}" for scenario in candidates),
                webspace_id=webspace_id, expected_cut=basis.registry_cut,
            )
            candidate_reads = {item.component_ref: item for item in batch.records}
        except (NavigationProjectionUnavailable, OSError, RuntimeError, ValueError):
            return unavailable_application_switches(
                webspace_id, "observation_changed", state="changing", condition="candidate_cut_unavailable",
            )
        finally:
            mark("candidate_discovery_batch", stage_started)
    unqualified = 0
    for scenario in candidates:
        # Native candidate reads can overlap a new navigation. Stop before
        # expanding another release once this read can no longer be used.
        if superseded := superseded_observation():
            return superseded
        candidate = candidate_reads.get(f"scenario:{scenario}")
        if candidate is None:
            unqualified += 1
            continue
        if eligible_placements is not None:
            if len(candidate.selections) != 1:
                continue
            indexed = candidate.selections[0]
            if (indexed.webspace_id != webspace_id or
                    (scenario, indexed.application_id, indexed.release_digest) not in eligible_placements):
                continue
        authority: dict[str, Any] = {}
        identity_timings: dict[str, float] = {}
        stage_started = time.perf_counter()
        try:
            identity = runtime._scenario_switch_materialization_identity(
                webspace_id=webspace_id, scenario_id=scenario,
                source_mode=basis.source_mode, basis=basis, require_addressed=True,
                authority_sink=authority, timing_sink=identity_timings,
                candidate_observation=candidate,
            )
        except (NavigationProjectionUnavailable, TrialRuntimeUnavailable, RuntimeChannelConflict, OSError, RuntimeError, ValueError):
            identity = None
        finally:
            mark("candidate_identity", stage_started)
            open_ms = identity_timings.get("open_authority", 0.0)
            if open_ms:
                timings["candidate_identity"] = round(max(0.0, timings["candidate_identity"] - open_ms), 3)
                timings["candidate_open_authority"] = round(timings.get("candidate_open_authority", 0.0) + open_ms, 3)
            for key, value in identity_timings.items():
                if key != "open_authority":
                    phase = f"candidate_identity.{key}"
                    timings[phase] = round(timings.get(phase, 0.0) + value, 3)
        item = visible[scenario]
        if (not _guest_shared(identity, webspace_id) or identity["application_id"] != item[4]):
            unqualified += 1
            continue
        release = str(identity["application_release_digest"])
        runtime_root = authority.get("runtime_root_ref")
        open_runtime_authority_digest = None
        placement_needed = False
        if authority.get("selected_placement") is True:
            stage_started = time.perf_counter()
            try:
                observed = authority.get("authority_observation")
                if observed is not None:
                    if trial_launcher_blocker(observed.admission(state_dir, application_store)):
                        unqualified += 1
                        continue
                    if isinstance(observed, RuntimeAuthorityObservation):
                        open_runtime_authority_digest = observed.digest
                        if identity.get("runtime_authority_digest") != open_runtime_authority_digest:
                            unqualified += 1
                            continue
                elif identity.get("runtime_authority_digest"):
                    unqualified += 1
                    continue
            except (NavigationProjectionUnavailable, TrialRuntimeUnavailable, RuntimeChannelConflict, OSError, RuntimeError, ValueError):
                unqualified += 1
                continue
            finally:
                mark("candidate_admission", stage_started)
        if authority.get("selected_placement") is not True:
            # The observed/materialized release and the explicit Open
            # destination differ for an installed Stable whose Beta channel
            # is selected in another desktop. The same placement owner that
            # Open uses supplies the intended release, without attaching it.
            stage_started = time.perf_counter()
            try:
                # Identity resolution already verified the materialized
                # owner and the explicit Open destination in this same cut.
                intended = authority.get("open_authority")
                if intended is None or intended.application_id != item[4]:
                    unqualified += 1
                    continue
                observed = authority.get("open_authority_observation")
                if observed is not None:
                    if trial_launcher_blocker(observed.admission(state_dir, application_store)):
                        unqualified += 1
                        continue
                    if isinstance(observed, RuntimeAuthorityObservation):
                        open_runtime_authority_digest = observed.digest
                elif identity.get("runtime_authority_digest"):
                    unqualified += 1
                    continue
                elif isinstance(intended, (RuntimeSelection, SelectedRuntimeEdition)):
                    if trial_launcher_blocker(observe_runtime_admission(state_dir, intended)):
                        unqualified += 1
                        continue
                if isinstance(intended, (RuntimeSelection, SelectedRuntimeEdition)):
                    placement_needed = (getattr(intended, "webspace_id", None) != webspace_id)
                release, runtime_root = intended.release_digest, intended.runtime_root_ref
            except (NavigationProjectionUnavailable, TrialRuntimeUnavailable, RuntimeChannelConflict, OSError, RuntimeError, ValueError):
                unqualified += 1
                continue
            finally:
                mark("candidate_open_authority", stage_started)
        payload_qualifies = (not placement_needed and identity["application_release_digest"] == release
                             and (open_runtime_authority_digest is None
                                  or identity.get("runtime_authority_digest") == open_runtime_authority_digest))
        if eligible_placements is not None and (
            authority.get("selected_placement") is not True or not open_runtime_authority_digest or not payload_qualifies
            or (scenario, item[4], release) not in eligible_placements
        ):
            continue
        key = runtime._materialized_webspace_cache_key(identity, cache_mode="payload_only")
        in_memory = bool(payload_qualifies and key and cache.resident_payload_matches(key, identity))
        exact_projected = (
            payload_qualifies and projected.get("complete") is True and projected.get("scenario_id") == scenario
            and projected.get("identity") == identity
        )
        if pending_scenario == scenario:
            view_state = "preparing"
        elif exact_projected:
            view_state = ("foreground" if navigation.get("ready") and navigation.get("scenario_id") == scenario
                          else "retained")
        elif in_memory:
            view_state = "warm_view"
            warm_witnesses[scenario] = (key, identity)
        else:
            view_state = "cold"
        states = execution_by_identity.get((item[4], release, runtime_root), [])
        if "running" in states:
            execution_state = "running"
        elif "listener_ready" in states:
            execution_state = "listener_ready"
        elif states and all(state == "not_running" for state in states):
            execution_state = "not_running"
        else:
            execution_state = "unknown"
        if view_state == "cold" and scenario not in recent and execution_state not in {"running", "listener_ready"}:
            # An obsolete unconfirmed cache entry is not a recent launch and
            # must not acquire either a warm or historical presentation.
            continue
        entries.append({
            "application_id": item[4], "scenario_id": scenario, "title": item[1],
            "icon": item[2], "release_digest": release,
            **({"runtime_authority_digest": open_runtime_authority_digest} if open_runtime_authority_digest else {}),
            "view_state": view_state, "execution_state": execution_state,
            "observed_service_count": len(states), "recent": scenario in recent,
            "selectable": view_state not in {"foreground", "preparing"},
        })

    if candidates and (superseded := superseded_observation()):
        return superseded

    # A read spanning a changed authority or intent is not a coherent switch
    # observation. Actual Open still goes through normal admission.
    stage_started = time.perf_counter()
    try:
        current_workspace = workspaces.observe_workspace_manifest(webspace_id)
        if (current_workspace is None or current_workspace.is_dev
                or current_workspace.effective_source_mode != basis.source_mode):
            changed = "workspace_scope_changed"
        elif not registry.materialization_cut_current(basis.registry_cut, space=basis.source_mode, webspace_id=webspace_id):
            changed = "registry_cut_changed"
        elif runtime._scenario_identity_desktop_overlay(
            webspace_id, workspace_row=current_workspace,
        ) != basis.desktop_overlay:
            changed = "desktop_overlay_changed"
        else:
            changed = _navigation_change_condition(
                webspace_id, fence=fence, projected=projected, status=status,
            )
    except (sqlite3.Error, OSError, RuntimeError, ValueError):
        changed = "owner_observation_unavailable"
    mark("current_cut_recheck", stage_started)
    if changed is not None:
        return unavailable_application_switches(
            webspace_id, "observation_changed", state="changing", condition=changed,
        )

    for entry in entries[:]:
        witness = warm_witnesses.get(entry["scenario_id"])
        if witness and not cache.resident_payload_matches(*witness):
            entry["view_state"] = "cold"
            if not entry["recent"] and entry["execution_state"] not in {"running", "listener_ready"}:
                entries.remove(entry)
    rank = {"foreground": 0, "retained": 1, "preparing": 2, "warm_view": 3, "cold": 4}
    entries.sort(key=lambda entry: (rank[entry["view_state"]],
                                   entry["execution_state"] not in {"running", "listener_ready"}))
    return _ready_application_switches(webspace_id, entries,
        truncated=bool(candidate_truncated or service_truncated or len(resident) == MAX_ENTRIES),
        unqualified=unqualified)
