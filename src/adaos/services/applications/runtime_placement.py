"""Attach a desktop to an admitted Application channel on explicit open."""

import logging
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING

from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation, RuntimeSelection
from adaos.services.agent_context import use_ctx
from adaos.services.workspaces.index import WebspaceManifest, get_workspace, is_workspace_deleted, workspace_lifecycle_lock

from .lifecycle import observe_runtime_admission, trial_launcher_blocker
from .runtime_channel import RuntimeChannelConflict, RuntimePlacementReceipt
from .store import ApplicationRevisionConflict, ApplicationStore
from .trial_runtime import TrialRuntimeUnavailable

if TYPE_CHECKING:
    from .runtime_selection import RuntimeAuthorityObservation
    from adaos.services.desktop_access import DesktopNavigationAccess


_LOG = logging.getLogger(__name__)


def scenario_runtime_channel(
    store: ApplicationStore, scenario_id: str, *, require_addressed: bool = False,
    candidate_application_ids: tuple[str, ...] | None = None,
    observation_sink: list | None = None,
):
    """Observe the exact channel that explicit Open can attach; no placement write."""
    from .registry_navigation import NavigationProjectionUnavailable

    owners = []
    witnesses = []
    if observation_sink is not None:
        observation_sink.clear()
    # An exact Open can supply candidates from its already observed combined
    # component/entrypoint cut. They are only discovery hints: each matching
    # actual channel and immutable entrypoint still has to be verified.
    candidates = (candidate_application_ids if candidate_application_ids is not None
                  else store.runtime_application_ids_for_entrypoint(
                      f"scenario:{scenario_id}", **({"require_addressed": True} if require_addressed else {}),
                  ))
    for application_id in candidates:
        try:
            options = {"require_addressed": True} if require_addressed else {}
            if observation_sink is not None:
                observed = store.observe_application_runtime_channel(application_id, **options)
                snapshot = observed.snapshot
            else:
                snapshot = store.read_application_runtime_channel(application_id, **options)
        except NavigationProjectionUnavailable as exc:
            raise RuntimeChannelConflict(str(exc)) from exc
        edition = snapshot.selected_edition
        if edition is None:
            continue
        if observation_sink is not None:
            fact = store.observe_release_component(application_id, edition.release_digest, kind="scenario",
                                                  artifact_id=scenario_id, runtime_entrypoint=True)
            matches = fact.runtime_entrypoint is True
        else:
            matches = store.release_has_runtime_entrypoint(application_id, edition.release_digest, f"scenario:{scenario_id}")
        if matches:
            owners.append(snapshot)
            if observation_sink is not None:
                witnesses.append((observed, fact))
    if len(owners) > 1:
        raise RuntimeChannelConflict("Ambiguous Application owner for scenario")
    if observation_sink is not None:
        observation_sink.extend(witnesses)
    return owners[0] if owners else None


def attach_scenario_runtime(
    ctx,
    webspace_id: str,
    scenario_id: str,
    *,
    home_navigation: bool = False,
    workspace: WebspaceManifest | None = None,
    release_expectation: ApplicationReleaseExpectation | None = None,
    open_observation: "RuntimeAuthorityObservation | None" = None,
    desktop_access: "DesktopNavigationAccess | None" = None,
    placement_receipts: list[RuntimePlacementReceipt] | None = None,
) -> bool:
    """Join the same admitted edition; never select another or copy data.

    Home pinning is a presentation operation. Opening its launcher is the point
    at which a previously unused desktop needs an exact runtime placement.
    Both temporary and installed local Betas use the same placement rule;
    a temporary Trial's original expiry and security grants remain unchanged.
    A release-bound caller can observe the native incarnation for publication.
    """
    if workspace is None:
        with use_ctx(ctx):
            workspace = get_workspace(webspace_id)
    if workspace is None or workspace.is_dev:
        return False
    home_ref = getattr(workspace, "home_scenario_ref_overlay", {})
    if (scenario_id == "web_desktop"
            and (home_navigation or release_expectation is None)
            and getattr(workspace, "effective_home_scenario", None) == "web_desktop"
            and ((isinstance(home_ref, dict) and home_ref.get("application_id") == "core:desktop")
                 or (home_navigation and not home_ref))):
        # Older manifests name the built-in Home by scenario ID alone. The
        # compatibility rule applies to a Home or unbound navigation. An
        # explicit release-bound Open may select the authorized Application.
        return False
    state = Path(ctx.paths.state_dir())
    store = ApplicationStore(state)
    if release_expectation is not None and release_expectation.runtime_authority_digest is not None and open_observation is None:
        raise ApplicationReleaseChanged()
    if open_observation is not None:
        from .runtime_selection import InstalledApplicationAuthority, RuntimeAuthorityObservation

        if (not isinstance(open_observation, RuntimeAuthorityObservation) or release_expectation is None
                or open_observation.webspace_id != webspace_id
                or open_observation.release.component_ref != f"scenario:{scenario_id}"
                or not open_observation.release.member):
            raise ApplicationReleaseChanged()
        authority = open_observation.authority
        release_expectation.require(authority.application_id, authority.release_digest)
        release_expectation.require_runtime_authority(open_observation.digest)
        if open_observation.admission_fact is None or trial_launcher_blocker(open_observation.admission_fact):
            raise ApplicationReleaseChanged()
        if isinstance(authority, InstalledApplicationAuthority):
            # The implicit installed baseline has no selected placement
            # effect. The later exact materialization rechecks its authority.
            return False
        snapshot = open_observation.channel.snapshot
        if (snapshot is None or snapshot.selected_edition is None
                or not snapshot.selected_edition.matches(authority)):
            raise ApplicationReleaseChanged()
        actual_placement = snapshot.placement(webspace_id)
        expected_placement = authority if isinstance(authority, RuntimeSelection) else None
        if actual_placement != expected_placement:
            raise ApplicationReleaseChanged()
    else:
        snapshot = scenario_runtime_channel(store, scenario_id, require_addressed=release_expectation is not None)
    if snapshot is None or snapshot.selected_edition is None:
        return False
    selected = snapshot.selected_edition
    if release_expectation is not None:
        # A stale observation may not attach a desktop to a different release
        # even if the channel cutover occurred after navigation preflight.
        release_expectation.require(selected.application_id, selected.release_digest)
    def verify_desktop_application_access(*, native_workspace_observed: bool = False) -> None:
        if desktop_access is not None:
            from adaos.services.desktop_applications import require_desktop_navigation_access, require_desktop_navigation_policy

            with use_ctx(ctx):
                verify = require_desktop_navigation_policy if native_workspace_observed else require_desktop_navigation_access
                verify(
                    webspace_id, desktop_access.principal, bound=desktop_access,
                    application_id=selected.application_id, release_digest=selected.release_digest,
                )

    if snapshot.placement(webspace_id) is not None:
        if release_expectation is None:
            verify_desktop_application_access()
        return False
    admission = observe_runtime_admission(state, selected, store=store)
    if (home_navigation and scenario_id == "web_desktop" and selected.application_id == "web_desktop"
            and getattr(workspace, "effective_home_scenario", None) == "web_desktop"
            and isinstance(home_ref, dict) and home_ref.get("scenario_id") == "web_desktop"
            and home_ref.get("application_id") == "web_desktop"
            and home_ref.keys() <= {"application_id", "scenario_id", "title"}
            and admission.get("admission_kind") == "temporary_trial"):
        # The old Management reference has no edition binding. Home can use
        # the built-in desktop here. It is not an explicit Application launch.
        return False
    if blocker := trial_launcher_blocker(admission):
        raise TrialRuntimeUnavailable(blocker)
    target = selected.place(webspace_id)
    def verify_attachment_effect() -> None:
        # The channel writer has already checked its pending-transition fence.
        # Recheck dynamic Trial/installation admission without reopening that
        # exclusively held channel, then the original actor's current policy.
        current_admission = observe_runtime_admission(state, selected, store=store, transition_pending=False)
        if current_blocker := trial_launcher_blocker(current_admission):
            raise TrialRuntimeUnavailable(current_blocker)
        verify_desktop_application_access(native_workspace_observed=True)

    with use_ctx(ctx), workspace_lifecycle_lock(webspace_id):
        # Deletion and placement attachment share the existing Workspace
        # lifecycle fence. A stale caller's earlier row cannot resurrect a
        # placement after the owner has committed a tombstone.
        current_workspace = get_workspace(webspace_id)
        if current_workspace is None or current_workspace.is_dev or is_workspace_deleted(webspace_id):
            raise TrialRuntimeUnavailable("Workspace no longer admits an Application placement")
        try:
            # The channel's transaction rejects a concurrent cutover:
            # join only the observed edition and an empty target room. A
            # placement in another room does not change either precondition.
            store.save_runtime_selection(target, expected_revision=0, join_existing=True,
                                         expected_edition_revision=snapshot.edition_revision,
                                         **({"placement_receipts": placement_receipts}
                                            if placement_receipts is not None else {}),
                                         **({"authorize": verify_attachment_effect}
                                            if desktop_access is not None or open_observation is not None else {}))
        except RuntimeChannelConflict as exc:
            if open_observation is not None:
                raise ApplicationReleaseChanged() from exc
            raise
        except ApplicationRevisionConflict as exc:
            if open_observation is not None:
                raise ApplicationReleaseChanged() from exc
            current = store.read_application_runtime_channel(selected.application_id)
            placed = current.placement(webspace_id)
            if current.selected_edition != selected or placed is None or not selected.matches(placed):
                raise RuntimeChannelConflict("Application channel changed while opening the desktop")
            # Both callers observed a previously unbound desktop. Its old
            # page still needs rebuilding even when the other won the CAS.
    from .runtime_selection import invalidate_placement_observation

    invalidate_placement_observation(state, webspace_id, selected.application_id)
    return True


def reconcile_deleted_workspace_placements(ctx, webspace_id: str, *, apply: bool = False,
                                           lock_timeout_s: float | None = None) -> dict:
    """Scoped maintenance of a tombstoned Workspace's actual placements.

    Deleting a desktop must never accept/revoke an edition or retire the
    Application-wide channel. Removing its last placement retains the
    native edition. An unresolved owner obligation is returned explicitly.
    """
    from adaos.services.workspaces.index import complete_workspace_placement_cleanup
    from .registry_navigation import NavigationProjectionUnavailable
    from .runtime_selection import invalidate_placement_observation

    target = str(webspace_id or "").strip()
    if not target:
        raise ValueError("An exact deleted Workspace id is required")
    state = Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir())
    store = ApplicationStore(state)
    receipts = []
    lock_options = {"timeout_s": lock_timeout_s} if lock_timeout_s is not None else {}
    with use_ctx(ctx), workspace_lifecycle_lock(target, **lock_options):
        if get_workspace(target) is not None or not is_workspace_deleted(target):
            raise ValueError("Workspace is not a committed deletion tombstone")
        candidates = store.list_webspace_runtime_selections(target, require_addressed=True)
        for expected in candidates:
            try:
                if apply:
                    status = store.detach_runtime_placement(expected, **lock_options)
                    if status == "detached":
                        invalidate_placement_observation(state, target, expected.application_id)
                else:
                    snapshot = store.read_application_runtime_channel(expected.application_id, require_addressed=True)
                    actual = snapshot.placement(target)
                    if actual != expected:
                        raise RuntimeChannelConflict("Application placement changed during observation")
                    status = "detachable"
            except (NavigationProjectionUnavailable, RuntimeChannelConflict, OSError, RuntimeError, ValueError):
                status = "reconciliation_required"
            receipts.append({"application_id": expected.application_id, "release_digest": expected.release_digest,
                             "revision": expected.revision, "status": status})
        complete = all(item["status"] in {"detached", "absent"} for item in receipts)
        if apply and complete:
            if candidates:
                complete = not store.list_webspace_runtime_selections(target, require_addressed=True)
            if complete:
                complete_workspace_placement_cleanup(target)
    return {"schema": "adaos.workspace.placement_cleanup.v1", "ok": True, "webspace_id": target,
            "applied": apply, "complete": complete, "placements": receipts}


def reconcile_pending_workspace_placements(owner) -> None:
    """Settle a bounded batch of deletions through the existing placement owner."""
    from adaos.services.runtime_lifecycle import admit_runtime_work, is_draining
    from adaos.services.workspaces.index import defer_workspace_placement_cleanup, pending_workspace_placement_cleanups
    from .registry_navigation import NavigationProjectionUnavailable

    if is_draining():
        return
    with use_ctx(owner):
        for request_id, workspace_id in pending_workspace_placement_cleanups(limit=4):
            with admit_runtime_work("applications.materialization_settlement", f"workspace-placement:{workspace_id}") as admitted:
                if not admitted:
                    return
                try:
                    outcome = reconcile_deleted_workspace_placements(owner, workspace_id, apply=True, lock_timeout_s=0.25)
                    if outcome["complete"]:
                        continue
                except (NavigationProjectionUnavailable, RuntimeChannelConflict, OSError, ValueError, sqlite3.Error):
                    _LOG.debug("Deleted Workspace placement cleanup deferred workspace=%s", workspace_id, exc_info=True)
                defer_workspace_placement_cleanup(request_id)
