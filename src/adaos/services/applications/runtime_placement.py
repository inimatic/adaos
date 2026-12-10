"""Attach a desktop to an admitted Application channel on explicit open."""

from dataclasses import replace
from pathlib import Path

from adaos.domain.application import ApplicationReleaseExpectation, utc_now
from adaos.services.agent_context import use_ctx
from adaos.services.workspaces.index import WebspaceManifest, get_workspace

from .lifecycle import observe_runtime_admission, trial_launcher_blocker
from .runtime_channel import RuntimeChannelConflict
from .store import ApplicationRevisionConflict, ApplicationStore
from .trial_runtime import TrialRuntimeUnavailable


def scenario_runtime_channel(store: ApplicationStore, scenario_id: str, *, require_addressed: bool = False):
    """Observe the exact channel that explicit Open can attach; no placement write."""
    from .registry_navigation import NavigationProjectionUnavailable

    owners = []
    for application_id in store.runtime_application_ids_for_entrypoint(
        f"scenario:{scenario_id}", **({"require_addressed": True} if require_addressed else {}),
    ):
        try:
            placements = store.list_application_runtime_selections(
                application_id, **({"require_addressed": True} if require_addressed else {}),
            )
        except NavigationProjectionUnavailable as exc:
            raise RuntimeChannelConflict(str(exc)) from exc
        if placements and store.release_has_runtime_entrypoint(
            application_id, placements[0].release_digest, f"scenario:{scenario_id}",
        ):
            owners.append(placements)
    if len(owners) > 1:
        raise RuntimeChannelConflict("Ambiguous Application owner for scenario")
    return owners[0] if owners else ()


def attach_scenario_runtime(
    ctx,
    webspace_id: str,
    scenario_id: str,
    *,
    home_navigation: bool = False,
    workspace: WebspaceManifest | None = None,
    release_expectation: ApplicationReleaseExpectation | None = None,
) -> bool:
    """Join the same admitted Beta; never select another edition or copy data.

    Home pinning is a presentation operation. Opening its launcher is the point
    at which a previously unused desktop needs an exact runtime placement.
    Both temporary and installed local Betas use the same placement rule;
    a temporary Trial's original expiry and security grants remain unchanged.
    """
    if workspace is None:
        with use_ctx(ctx):
            workspace = get_workspace(webspace_id)
    if workspace is None or workspace.is_dev:
        return False
    home_ref = getattr(workspace, "home_scenario_ref_overlay", {})
    if (scenario_id == "web_desktop"
            and getattr(workspace, "effective_home_scenario", None) == "web_desktop"
            and ((isinstance(home_ref, dict) and home_ref.get("application_id") == "core:desktop")
                 or (home_navigation and not home_ref))):
        # Older manifests name the built-in Home by scenario ID alone. The
        # compatibility rule applies to Home navigation. Existing placements
        # still undergo normal scenario admission.
        return False
    state = Path(ctx.paths.state_dir())
    store = ApplicationStore(state)
    selections = scenario_runtime_channel(store, scenario_id, require_addressed=release_expectation is not None)
    if not selections:
        return False
    selected = selections[0]
    if release_expectation is not None:
        # A stale observation may not attach a desktop to a different release
        # even if the channel cutover occurred after navigation preflight.
        release_expectation.require(selected.application_id, selected.release_digest)
    if selected.runtime_root_ref == "workspace":
        return False
    if any(item.webspace_id == webspace_id for item in selections):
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
    target = replace(selected, webspace_id=webspace_id, revision=1, updated_at=utc_now())
    try:
        # The channel's transaction rejects a concurrent cutover: joining a
        # desktop must never switch the edition selected by another desktop.
        store.save_runtime_selection(target, expected_revision=0, join_existing=True)
    except ApplicationRevisionConflict:
        current = store.get_runtime_selection(webspace_id, selected.application_id)
        if ((current.source, current.release_digest, current.runtime_root_ref)
                != (target.source, target.release_digest, target.runtime_root_ref)):
            raise RuntimeChannelConflict("Application channel changed while opening the desktop")
        # Both callers observed a previously unbound desktop. Its old page
        # still needs rebuilding even when the other opener won the CAS.
    from .runtime_selection import invalidate_placement_observation

    invalidate_placement_observation(state, webspace_id, selected.application_id)
    return True
