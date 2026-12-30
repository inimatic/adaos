from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from adaos.services.scenario.webspace_components import (
    ScenarioSwitchOperations,
    WebspaceScenarioSwitchingService,
    WebspaceTaskState,
)


@pytest.mark.asyncio
async def test_async_ws_http_retries_share_cold_admission_without_cancelling_it(monkeypatch):
    service = WebspaceScenarioSwitchingService()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def admit(*_args, **kwargs):
        calls.append(kwargs["request_id"])
        entered.set()
        await release.wait()
        return {"accepted": True}

    monkeypatch.setattr(service, "_switch_impl", admit)
    options = dict(wait_for_rebuild=False, request_id="nav:shared-receipt",
                   expected_application_id="chat", expected_release_digest="sha256:" + "a" * 64)
    primary = asyncio.create_task(service.switch(None, "isolated-shared", "chat", **options))
    await asyncio.wait_for(entered.wait(), timeout=10.0)
    retry = asyncio.create_task(service.switch(None, "isolated-shared", "chat", **options))
    await asyncio.sleep(0)
    assert calls == ["nav:shared-receipt"]
    with pytest.raises(ValueError, match="identity_conflict"):
        await service.switch(None, "isolated-shared", "other", **options)
    with pytest.raises(ValueError, match="identity_conflict"):
        await service.switch(None, "isolated-shared", "chat", **(options | {"expected_release_digest": "sha256:" + "b" * 64}))
    primary.cancel()
    with pytest.raises(asyncio.CancelledError):
        await primary
    release.set()
    assert (await retry)["accepted"] is True
    await asyncio.sleep(0)
    assert service._admissions == {}


def _committed_open_fixture(webspace, request_id, *, trial=False):
    from adaos.domain.application import ApplicationReleaseExpectation, SelectedRuntimeEdition
    from adaos.services.applications.runtime_channel import RuntimeChannelObservation, RuntimeChannelSnapshot
    from adaos.services.applications.runtime_selection import RuntimeAuthorityObservation
    from adaos.services.applications.store import ReleaseComponentObservation
    from adaos.services.yjs import projection_convergence as convergence

    release = "sha256:" + "a" * 64
    edition = SelectedRuntimeEdition("chat", "local_trial" if trial else "stable_installation", release,
                                    "trial:chat-candidate" if trial else "workspace", 1)
    placement = edition.place(webspace)
    fact = ReleaseComponentObservation("chat", release, "scenario:chat", "sha256:" + "b" * 64,
                                       "trial" if trial else "stable", "chat-candidate" if trial else "candidate:chat", True, True)
    logical = RuntimeAuthorityObservation(edition, RuntimeChannelObservation(
        RuntimeChannelSnapshot("chat", 1, edition, (), 0)), fact, None, webspace)
    actual = RuntimeAuthorityObservation(placement, RuntimeChannelObservation(
        RuntimeChannelSnapshot("chat", 1, edition, (placement,), 1)), fact, None, webspace)
    expectation = ApplicationReleaseExpectation("chat", release, logical.digest)
    assert convergence.claim_navigation(webspace, request_id,
        target=convergence.NavigationTarget("chat", release_expectation=expectation))
    convergence.bind_navigation_runtime_authority(webspace, request_id, "chat", actual.digest)
    identity = {"schema": "adaos.materialization.identity.v1", "webspace_id": webspace,
        "scenario_id": "chat", "application_id": "chat", "application_release_digest": release,
        "runtime_authority_digest": actual.digest}
    contract = {"generation": "actual-generation", "scenario_id": "chat",
        "payload_hash": "actual-payload", "complete": True, "navigation_id": request_id, "identity": identity}
    row = SimpleNamespace(effective_kind="workspace", effective_source_mode="workspace",
        effective_home_scenario="home", current_scenario_overlay="chat")
    state = SimpleNamespace(current_scenario="chat", effective_home_scenario="home")

    async def snapshot(_):
        return state, row

    operations = SimpleNamespace(
        task_state=WebspaceTaskState(), log=Mock(), home_navigation=False,
        workspace_index=SimpleNamespace(apply_navigation_selector_receipt=Mock()),
        read_switch_snapshot=snapshot, describe_rebuild_state=Mock(return_value={
            "status": "ready", "pending": False, "request_id": request_id, "scenario_id": "chat"}),
        record_timing=lambda *args: None, scenario_switch_mode=lambda: "pointer_only",
        verify_scenario_release=Mock(return_value=actual), prepare_scenario_runtime=Mock(return_value=False),
        materialization_scenario_from_rebuild_state=lambda _: "chat", scenario_exists_for_switch=lambda *a, **k: True,
        finalize_timing_map=lambda timings, **kwargs: dict(timings),
        copy_timing_map=lambda value: dict(value or {}), derive_phase_timings=lambda **kwargs: {},
        set_rebuild_status=Mock(), set_rebuild_status_if_current=Mock(), schedule_scenario_switch_rebuild=Mock(),
        complete_scenario_switch_rebuild=Mock(),
    )
    options = dict(wait_for_rebuild=False, request_id=request_id, expected_application_id="chat",
                   expected_release_digest=release, expected_runtime_authority_digest=logical.digest)

    def publish_once():
        receipt = convergence.confirm_navigation_selection(webspace, request_id, "chat")
        convergence.mark_navigation_selector_persistence(receipt, "ready")
        convergence.publish(webspace, contract)

    return operations, options, actual, contract, publish_once


@pytest.mark.asyncio
@pytest.mark.parametrize("trial_source", ["current", "changed_candidate", "changed_release", "missing", "preparing", "corrupt"])
async def test_bound_trial_open_rechecks_the_current_prepared_package(monkeypatch, tmp_path, trial_source):
    from dataclasses import replace
    from adaos.services.applications import runtime_selection
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
    from adaos.services.scenario import webspace_runtime

    webspace = f"isolated-bound-trial-{trial_source}"
    operations, options, actual, _, _ = _committed_open_fixture(webspace, "nav:bound-trial", trial=True)
    row = SimpleNamespace(effective_kind="workspace", effective_source_mode="workspace",
                          effective_home_scenario="home", current_scenario_overlay="home")
    operations.read_switch_snapshot = lambda _: asyncio.sleep(0, result=(
        SimpleNamespace(current_scenario="home", effective_home_scenario="home"), row))
    operations.describe_rebuild_state.return_value = {"status": "idle", "pending": False}
    operations.materialization_scenario_from_rebuild_state = lambda _: "home"
    operations.scenario_exists_for_switch = webspace_runtime._scenario_switch_operations(webspace).scenario_exists_for_switch
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    compatibility = Mock(side_effect=AssertionError("bound Trial opened the compatibility catalog"))
    monkeypatch.setattr(runtime_selection, "selected_application", compatibility)
    monkeypatch.setattr(runtime_selection, "selected_trial", compatibility)
    monkeypatch.setattr(runtime_selection.ApplicationRuntimeChannel, "observe_snapshot", lambda *_a, **_kw: actual.channel)
    monkeypatch.setattr(ApplicationNavigationProjection, "component_cut_current", lambda *_a, **_kw: True)
    selected = replace(actual, component_cut=(1, "current-epoch"))
    if trial_source == "changed_candidate":
        selected = replace(selected, release=replace(selected.release, accepted_candidate_id="another-candidate"))
    if trial_source == "changed_release":
        selected = replace(selected, release=replace(selected.release, source_bytes_digest="sha256:" + "c" * 64))
    current = Mock(return_value=None if trial_source == "missing" else selected)
    if trial_source == "preparing":
        current.side_effect = TrialRuntimeUnavailable("Application component projection is not prepared")
    monkeypatch.setattr(runtime_selection, "addressed_scenario_release_observation", current)
    component = Mock(return_value=object())
    verify_source = Mock()
    if trial_source == "corrupt":
        verify_source.side_effect = TrialRuntimeUnavailable("Trial source differs from its package")
    trial = Mock(return_value=SimpleNamespace(component=component, verified_source=verify_source))
    monkeypatch.setattr(runtime_selection.NativeTrialRuntime, "resolve", trial)

    result = await WebspaceScenarioSwitchingService().switch(operations, webspace, "chat", **options)

    compatibility.assert_not_called()
    current.assert_called_once_with(ctx, webspace, "chat", workspace_is_dev=False, open_destination=False)
    if trial_source in {"current", "corrupt"}:
        trial.assert_called_once_with(ctx, "chat-candidate", actual.authority.release_digest, application_id="chat")
        component.assert_called_once_with("scenario", "chat")
        verify_source.assert_called_once_with(component.return_value)
    else:
        trial.assert_not_called()
        component.assert_not_called()
        verify_source.assert_not_called()
    if trial_source == "current":
        assert result["accepted"] is True
        operations.schedule_scenario_switch_rebuild.assert_called_once()
    else:
        assert result["error"] == "scenario_runtime_unavailable"
        operations.schedule_scenario_switch_rebuild.assert_not_called()


@pytest.mark.asyncio
async def test_completed_exact_open_retries_observe_current_owner_without_reexecution():
    from dataclasses import replace
    from adaos.services.yjs import projection_convergence as convergence

    webspace, request_id = "isolated-committed-exact-open", "nav:committed"
    operations, options, actual, contract, publish_once = _committed_open_fixture(webspace, request_id)
    publish_once()
    before = convergence.snapshot(webspace)
    assert convergence.navigation_request_projected(webspace, request_id)
    service = WebspaceScenarioSwitchingService()
    for wait in (False, True):
        result = await service.switch(operations, webspace, "chat", **(options | {"wait_for_rebuild": wait}))
        assert result["accepted"] is True and result["committed_request_observed"] is True
        assert result["projection_generation"] == contract["generation"]
        assert result["runtime_authority_digest"] == actual.digest
        assert result["overlay_persistence"]["state"] == "ready"
        assert result["selector_commit_mode"] == "unchanged"
    assert operations.verify_scenario_release.call_count == 2  # no cached allow
    operations.prepare_scenario_runtime.assert_not_called()
    operations.schedule_scenario_switch_rebuild.assert_not_called()
    operations.complete_scenario_switch_rebuild.assert_not_called()
    operations.workspace_index.apply_navigation_selector_receipt.assert_not_called()
    operations.set_rebuild_status.assert_not_called()
    operations.set_rebuild_status_if_current.assert_not_called()
    assert convergence.snapshot(webspace) == before

    # A new unrelated room is not a new identity for the already projected
    # room; the current owner observation still must run, without execution.
    cut = actual.channel.snapshot
    other = cut.selected_edition.place("isolated-other")
    joined = cut.with_edition(cut.selected_edition, (*cut.placements, other))
    assert joined.placements_revision > cut.placements_revision
    operations.verify_scenario_release.return_value = replace(actual, channel=replace(actual.channel, snapshot=joined))
    observed = await service.switch(operations, webspace, "chat", **options)
    assert observed["accepted"] and observed["committed_request_observed"]
    assert observed["runtime_authority_digest"] == actual.digest
    assert convergence.snapshot(webspace) == before
    operations.prepare_scenario_runtime.assert_not_called()
    operations.schedule_scenario_switch_rebuild.assert_not_called()

    # A same-release same-room incarnation change after the original effect refuses the
    # observation without rewriting the committed navigation or trying again.
    detached = joined.with_edition(joined.selected_edition, (other,))
    changed_cut = detached.with_edition(detached.selected_edition, (*detached.placements, actual.authority))
    assert changed_cut.placement(webspace) == cut.placement(webspace)
    operations.verify_scenario_release.return_value = replace(actual, channel=replace(actual.channel, snapshot=changed_cut))
    stale = await service.switch(operations, webspace, "chat", **options)
    assert stale["accepted"] is False and stale["error"] == "application_release_changed"
    assert convergence.snapshot(webspace) == before
    assert convergence.current_navigation_projection(webspace)["ready"] is True
    operations.set_rebuild_status.assert_not_called()

    # An absent current publication is uncertainty, not an instruction to
    # execute the already projected request again.
    operations.verify_scenario_release.return_value = actual
    with convergence._lock:
        convergence._projections.pop(webspace)
    missing = await service.switch(operations, webspace, "chat", **options)
    assert missing["accepted"] is False and missing["error"] == "navigation_observation_unavailable"
    operations.prepare_scenario_runtime.assert_not_called()
    operations.schedule_scenario_switch_rebuild.assert_not_called()

    # A genuinely new intent retains the ordinary exact owner path.
    new_options = options | {"request_id": "nav:new-exact-open", "expected_runtime_authority_digest": actual.digest}
    result = await service.switch(operations, webspace, "chat", **new_options)
    assert result["accepted"] is True and result["background_rebuild"] is True
    operations.prepare_scenario_runtime.assert_called_once()
    operations.schedule_scenario_switch_rebuild.assert_called_once()


@pytest.mark.asyncio
async def test_retry_observes_original_publication_completed_during_preflight():
    from adaos.services.yjs import projection_convergence as convergence

    webspace, request_id = "isolated-racing-exact-open", "nav:racing-receipt"
    operations, options, actual, contract, publish_once = _committed_open_fixture(webspace, request_id)
    assert not convergence.navigation_request_projected(webspace, request_id)

    def original_owner_finishes(*args, **kwargs):
        publish_once()
        return False  # no new placement effect

    operations.prepare_scenario_runtime.side_effect = original_owner_finishes
    result = await WebspaceScenarioSwitchingService().switch(operations, webspace, "chat", **options)
    assert result["accepted"] is True and result["committed_request_observed"] is True
    assert result["projection_generation"] == contract["generation"]
    assert result["runtime_authority_digest"] == actual.digest
    operations.schedule_scenario_switch_rebuild.assert_not_called()
    operations.workspace_index.apply_navigation_selector_receipt.assert_not_called()
    operations.set_rebuild_status.assert_not_called()


@pytest.mark.asyncio
async def test_late_browser_intent_never_preflights_an_older_destination():
    from adaos.services.yjs.projection_convergence import claim_navigation, navigation_is_current

    webspace = 'isolated-browser-order'
    stream = f"nav:browser:{'c' * 32}"
    latest = f'{stream}:2'
    operations = Mock()
    service = WebspaceScenarioSwitchingService()
    assert claim_navigation(webspace, latest)

    with pytest.raises(RuntimeError, match='navigation_superseded'):
        await service.switch(operations, webspace, 'applications', wait_for_rebuild=False,
                             request_id=f'{stream}:1')

    operations.describe_operational_state.assert_not_called()
    assert navigation_is_current(webspace, latest)


def test_same_navigation_retry_joins_pending_atomic_projection_before_selector_changes():
    service = WebspaceScenarioSwitchingService()
    state = {"pending": True, "scenario_id": "chat", "request_id": "nav:one"}
    assert service.decide(current_scenario="builder", target_scenario="chat", rebuild_state=state,
        materialization_matches_target=False, request_id="nav:one").action == "join"
    assert service.decide(current_scenario="builder", target_scenario="chat", rebuild_state=state,
        materialization_matches_target=False, request_id="nav:two").action == "switch"
    # A newer request for the same visible scenario supersedes the old fence.
    # Joining its worker would wait for a projection that can no longer commit.
    assert service.decide(current_scenario="chat", target_scenario="chat", rebuild_state=state,
        materialization_matches_target=True, request_id="nav:two").action == "switch"


@pytest.mark.asyncio
async def test_slow_home_resolution_cannot_supersede_a_newer_navigation(monkeypatch):
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs.projection_convergence import claim_navigation

    entered, finish = asyncio.Event(), asyncio.Event()

    async def describe(_webspace):
        entered.set()
        await finish.wait()
        return SimpleNamespace(effective_home_scenario="desktop", source_mode="workspace")

    switch = Mock()
    monkeypatch.setattr(webspace_runtime, "_describe_webspace_switch_state", describe)
    monkeypatch.setattr(webspace_runtime, "_preflight_validated_scenario",
                        lambda *_args, **_kwargs: ("desktop", "manifest_home", {}))
    monkeypatch.setattr(webspace_runtime, "switch_webspace_scenario", switch)
    home = asyncio.create_task(webspace_runtime.go_home_webspace("isolated-home-fence", request_id="nav:home"))
    await asyncio.wait_for(entered.wait(), timeout=10.0)
    assert claim_navigation("isolated-home-fence", "nav:newer")
    finish.set()
    with pytest.raises(RuntimeError, match="navigation_superseded"):
        await home
    switch.assert_not_called()


@pytest.mark.asyncio
async def test_unresolved_home_rejection_retains_the_previous_published_view(monkeypatch):
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs import projection_convergence as convergence

    webspace = 'isolated-missing-home'
    convergence.publish(webspace, {'generation': 'g1', 'scenario_id': 'applications',
        'payload_hash': 'hash', 'complete': True, 'navigation_id': 'nav:old'})
    monkeypatch.setattr(webspace_runtime, '_describe_webspace_switch_state',
        lambda *_: asyncio.sleep(0, result=SimpleNamespace(current_scenario='applications',
            effective_home_scenario='missing-home', source_mode='workspace')))
    monkeypatch.setattr(webspace_runtime, '_preflight_validated_scenario',
        lambda *args, **kwargs: (None, 'manifest_home', {}))
    monkeypatch.setattr(webspace_runtime, 'describe_webspace_rebuild_state', lambda _: {'pending': False})
    result = await webspace_runtime.go_home_webspace(webspace, request_id='nav:home')
    assert result['accepted'] is False and result['request_id'] == 'nav:home'
    assert convergence.current_navigation_projection(webspace) == {
        'ready': True, 'reason': 'navigation_rejected_retained',
        'request_id': 'nav:home', 'scenario_id': 'applications'}


@pytest.mark.asyncio
async def test_synchronous_navigation_keeps_request_identity_and_rejects_slow_older_admission():
    service = WebspaceScenarioSwitchingService()
    entered, release = asyncio.Event(), asyncio.Event()
    describes = 0
    rebuilt = []
    row = SimpleNamespace(effective_kind="workspace", effective_source_mode="workspace", effective_home_scenario="home")

    async def describe(_webspace):
        nonlocal describes
        describes += 1
        if describes == 1:
            entered.set()
            await release.wait()
        return SimpleNamespace(current_scenario="home", effective_home_scenario="home")

    async def rebuild(_webspace, **kwargs):
        rebuilt.append(kwargs)
        return {"accepted": True}

    operations = SimpleNamespace(
        task_state=WebspaceTaskState(), log=Mock(),
        workspace_index=SimpleNamespace(get_workspace=lambda _: row,
            set_workspace_current_scenario_overlay=lambda *args, **kwargs: None),
        describe_operational_state=describe, describe_rebuild_state=lambda _: {},
        record_timing=lambda *args: None, scenario_switch_mode=lambda: "pointer_only",
        scenario_exists_for_switch=lambda *args, **kwargs: True,
        finalize_timing_map=lambda timings, **kwargs: dict(timings),
        copy_timing_map=lambda value: dict(value or {}), derive_phase_timings=lambda **kwargs: {},
        complete_scenario_switch_rebuild=rebuild,
    )
    old = asyncio.create_task(service.switch(operations, "isolated-atomic-admission", "old", request_id="nav:old"))
    await asyncio.wait_for(entered.wait(), timeout=10.0)
    result = await service.switch(operations, "isolated-atomic-admission", "new", request_id="nav:new")
    release.set()
    with pytest.raises(RuntimeError, match="navigation_superseded"):
        await old
    assert result["accepted"] is True
    assert [item["request_id"] for item in rebuilt] == ["nav:new"]


def test_scenario_switching_service_normalizes_request() -> None:
    request = WebspaceScenarioSwitchingService().normalize_request(
        " ws-1 ",
        " demo ",
        set_home=None,
        wait_for_rebuild=False,
        request_id=" request-1 ",
        request_source=" ",
        request_client=None,
    )

    assert request.webspace_id == "ws-1"
    assert request.scenario_id == "demo"
    assert request.set_home is False
    assert request.wait_for_rebuild is False
    assert request.request_id == "request-1"
    assert request.request_source is None


@pytest.mark.parametrize("field", ["webspace", "scenario"])
def test_scenario_switching_service_requires_identifiers(field: str) -> None:
    webspace_id = "" if field == "webspace" else "ws-1"
    scenario_id = "" if field == "scenario" else "demo"

    with pytest.raises(ValueError):
        WebspaceScenarioSwitchingService().normalize_request(
            webspace_id,
            scenario_id,
            set_home=False,
            wait_for_rebuild=True,
            request_id=None,
            request_source=None,
            request_client=None,
        )


def test_scenario_switching_service_deduplicates_ready_target() -> None:
    decision = WebspaceScenarioSwitchingService().decide(
        current_scenario="demo",
        target_scenario="demo",
        rebuild_state={"pending": False, "status": "ready", "scenario_id": "demo"},
        materialization_matches_target=True,
    )

    assert decision.action == "skip"
    assert decision.reason == "already_current_ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["persisted", "qualified", "changed_during_recheck", "supersedes_deferred"])
async def test_desktop_reopen_retains_only_the_current_resolver_projection(monkeypatch, origin):
    from adaos.services import desktop_applications
    from adaos.services.yjs import projection_convergence as convergence

    webspace = f"desktop-origin-{origin}"
    scenario = "editor"
    request_id = f"nav:reopen-{origin}"
    application_id = "test-editor"
    release_digest = "sha256:" + "a" * 64
    projection = {
        "generation": "previous", "scenario_id": scenario, "complete": True,
        "payload_hash": "previous", "navigation_id": "nav:previous",
        "identity": {"schema": "adaos.materialization.identity.v1", "webspace_id": webspace,
                     "scenario_id": scenario, "application_id": application_id,
                     "application_release_digest": release_digest},
    }
    if origin == "persisted":
        convergence.publish(webspace, projection)
    else:
        convergence.publish(webspace, projection, launch_surfaces=[])
    principal = object()
    access = SimpleNamespace(principal=principal)
    rechecks = []

    def require_access(_webspace, _principal, *, bound=None, **options):
        assert _webspace == webspace and _principal is principal
        if bound is not None:
            rechecks.append((options["application_id"], options["release_digest"]))
            if origin == "changed_during_recheck":
                convergence.publish(webspace, {**projection, "generation": "replacement"})
        return access

    monkeypatch.setattr(desktop_applications, "require_desktop_navigation_access", require_access)
    row = SimpleNamespace(effective_kind="workspace", effective_source_mode="workspace",
                          effective_home_scenario="web_desktop", current_scenario_overlay=scenario)
    read_marker, schedule, persist = Mock(), Mock(), Mock()
    if origin == "supersedes_deferred":
        import sqlite3

        from adaos.services.agent_context import get_ctx
        from adaos.services.workspaces import index
        from adaos.services.workspaces.selection_recovery import read_deferred_selection

        row = index.set_workspace_current_scenario_overlay(webspace, scenario)
        prior = "nav:earlier-deferred"
        assert convergence.claim_navigation(webspace, prior, target=convergence.NavigationTarget("other"))
        pending = convergence.confirm_navigation_selection(webspace, prior, "other")
        monkeypatch.setattr(index, "_enqueue_current_scenario_overlay", Mock())
        monkeypatch.setattr(desktop_applications, "require_desktop_navigation_policy", Mock())
        monkeypatch.setenv("ADAOS_SCENARIO_OVERLAY_BUSY_TIMEOUT_MS", "25")
        with sqlite3.connect(get_ctx().paths.state_dir() / "adaos.db", isolation_level=None) as external:
            external.execute("BEGIN IMMEDIATE")
            assert index.apply_navigation_selector_receipt(pending)["state"] == "deferred"
            external.rollback()
        assert read_deferred_selection(webspace).expected_revision == row.selection_revision
        persist = Mock(wraps=index.apply_navigation_selector_receipt)
    read_marker.side_effect = lambda _: asyncio.sleep(0, result=scenario)
    operations = ScenarioSwitchOperations(
        task_state=WebspaceTaskState(), log=Mock(),
        workspace_index=SimpleNamespace(get_workspace=lambda _: row, apply_navigation_selector_receipt=persist),
        describe_operational_state=lambda _: asyncio.sleep(0, result=SimpleNamespace(
            current_scenario=scenario, effective_home_scenario="web_desktop")),
        describe_rebuild_state=lambda _: {"pending": False, "status": "idle"},
        record_timing=Mock(), materialization_scenario_from_rebuild_state=lambda _: None,
        read_effective_materialization_scenario=read_marker, scenario_switch_mode=lambda: "pointer_only",
        copy_timing_map=lambda _: {}, derive_phase_timings=lambda **_: {},
        finalize_timing_map=lambda value, **_: value, scenario_exists_for_switch=lambda *_, **_options: True,
        set_rebuild_status=Mock(), set_rebuild_status_if_current=Mock(), sync_webspace_listing_target=Mock(),
        schedule_scenario_switch_rebuild=schedule, complete_scenario_switch_rebuild=Mock(),
    )

    result = await WebspaceScenarioSwitchingService().switch(
        operations, webspace, scenario, request_id=request_id, wait_for_rebuild=False, desktop_principal=principal,
    )

    assert result["accepted"] is True
    if origin in {"qualified", "supersedes_deferred"}:
        assert result["skip_reason"] == "already_current_ready"
        schedule.assert_not_called()
        assert convergence.current_navigation_projection(webspace)["reason"] == "retained_projection"
    else:
        assert not result.get("switch_skipped")
        schedule.assert_called_once()
        assert schedule.call_args.kwargs["request_id"] == request_id
        assert convergence.current_navigation_projection(webspace)["reason"] == "navigation_in_progress"
    if origin == "persisted":
        read_marker.assert_not_called()
        assert not rechecks
    else:
        assert rechecks == [(application_id, release_digest)]
    if origin == "supersedes_deferred":
        assert result["overlay_persistence"]["state"] == "ready"
        current = index.observe_workspace_manifest(webspace)
        assert current.current_scenario_overlay == scenario
        assert current.selection_revision != row.selection_revision
        assert read_deferred_selection(webspace) is None
        persist.assert_called_once()
    else:
        persist.assert_not_called()


def test_scenario_switching_service_trusts_persisted_materialization_after_restart() -> None:
    decision = WebspaceScenarioSwitchingService().decide(
        current_scenario="demo",
        target_scenario="demo",
        rebuild_state={"pending": False, "status": "idle"},
        materialization_matches_target=True,
    )

    assert decision.action == "skip"
    assert decision.reason == "already_current_ready"


def test_scenario_switching_service_joins_pending_target() -> None:
    decision = WebspaceScenarioSwitchingService().decide(
        current_scenario="demo",
        target_scenario="demo",
        rebuild_state={"pending": True, "status": "building", "scenario_id": "demo"},
        materialization_matches_target=False,
    )

    assert decision.action == "join"
    assert decision.reason == "already_pending_rebuild"


def test_scenario_switching_service_rebuilds_on_materialization_mismatch() -> None:
    decision = WebspaceScenarioSwitchingService().decide(
        current_scenario="demo",
        target_scenario="demo",
        rebuild_state={"pending": False, "status": "ready", "scenario_id": "demo"},
        materialization_matches_target=False,
    )

    assert decision.action == "switch"


@pytest.mark.asyncio
async def test_scenario_switching_service_owns_task_replacement_and_cleanup() -> None:
    service = WebspaceScenarioSwitchingService()
    state = WebspaceTaskState()
    blocker = asyncio.Event()
    cancelled: list[str] = []

    first = service.schedule_rebuild(
        task_state=state,
        webspace_id="desktop",
        scenario_id="one",
        operation=blocker.wait,
        on_cancel=lambda: cancelled.append("one"),
    )
    await asyncio.sleep(0)

    async def complete() -> None:
        return None

    second = service.schedule_rebuild(
        task_state=state,
        webspace_id="desktop",
        scenario_id="two",
        operation=complete,
    )
    with pytest.raises(asyncio.CancelledError):
        await first
    await second

    assert cancelled == ["one"]
    assert state.task_count(state.SCENARIO_SWITCH) == 0


@pytest.mark.asyncio
async def test_scenario_switching_service_bounds_background_rebuild() -> None:
    service = WebspaceScenarioSwitchingService()
    state = WebspaceTaskState()
    errors: list[Exception] = []

    async def blocked() -> None:
        await asyncio.Event().wait()

    task = service.schedule_rebuild(
        task_state=state,
        webspace_id="desktop",
        scenario_id="blocked",
        operation=blocked,
        timeout_s=0.01,
        on_error=errors.append,
    )
    await task

    assert len(errors) == 1
    assert isinstance(errors[0], asyncio.TimeoutError)
    assert state.task_count(state.SCENARIO_SWITCH) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", [False, True])
async def test_scenario_switching_service_offloads_blocking_source_reads(unavailable) -> None:
    from adaos.services.yjs import projection_convergence as convergence

    main_thread_id = threading.get_ident()
    workspace_thread_ids: list[int] = []
    scenario_thread_ids: list[int] = []
    rejected_statuses = []
    webspace = f'isolated-rejected-preflight-{unavailable}'
    convergence.publish(webspace, {'generation': 'g1', 'scenario_id': 'builder',
        'payload_hash': 'hash', 'complete': True, 'navigation_id': 'nav:previous'})
    row = SimpleNamespace(
        effective_kind="development",
        effective_source_mode="dev",
        effective_home_scenario="builder",
    )

    class WorkspaceIndex:
        @staticmethod
        def get_workspace(_webspace_id: str):
            workspace_thread_ids.append(threading.get_ident())
            return row

        @staticmethod
        def ensure_workspace(_webspace_id: str):
            raise AssertionError("existing workspace should be reused")

    async def describe_state(_webspace_id: str):
        return SimpleNamespace(
            current_scenario="builder",
            effective_home_scenario="builder",
        )

    def scenario_exists(_scenario_id: str, *, space: str) -> bool:
        assert space == "dev"
        scenario_thread_ids.append(threading.get_ident())
        if unavailable:
            from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
            raise TrialRuntimeUnavailable("Trial has expired")
        return False

    operations = ScenarioSwitchOperations(
        task_state=WebspaceTaskState(),
        log=SimpleNamespace(info=lambda *_args, **_kwargs: None, warning=lambda *_args, **_kwargs: None),
        workspace_index=WorkspaceIndex(),
        describe_operational_state=describe_state,
        describe_rebuild_state=lambda _webspace_id: {"pending": False, "status": "idle"},
        record_timing=lambda *_args, **_kwargs: None,
        materialization_scenario_from_rebuild_state=lambda _state: None,
        read_effective_materialization_scenario=lambda _webspace_id: asyncio.sleep(0, result=None),
        scenario_switch_mode=lambda: "pointer_only",
        copy_timing_map=lambda _value: None,
        derive_phase_timings=lambda **_kwargs: None,
        finalize_timing_map=lambda timings, **_kwargs: dict(timings),
        scenario_exists_for_switch=scenario_exists,
        set_rebuild_status=lambda _webspace_id, **fields: rejected_statuses.append(fields),
        set_rebuild_status_if_current=lambda _webspace_id, _request_id, **fields: fields,
        sync_webspace_listing_target=lambda _webspace_id: asyncio.sleep(0),
        schedule_scenario_switch_rebuild=lambda *_args, **_kwargs: None,
        complete_scenario_switch_rebuild=lambda *_args, **_kwargs: asyncio.sleep(0, result={}),
    )

    result = await WebspaceScenarioSwitchingService().switch(
        operations,
        webspace,
        "missing-scenario",
        wait_for_rebuild=False,
        request_id='nav:rejected',
    )

    assert result["accepted"] is False
    assert result["error"] == ("scenario_runtime_unavailable" if unavailable else "scenario_not_found")
    assert result['request_id'] == rejected_statuses[0]['request_id'] == 'nav:rejected'
    assert rejected_statuses[0]['status'] == 'failed' and rejected_statuses[0]['pending'] is False
    assert convergence.current_navigation_projection(webspace) == {
        'ready': True, 'reason': 'navigation_rejected_retained',
        'request_id': 'nav:rejected', 'scenario_id': 'builder'}
    if unavailable:
        assert result["error_detail"] == "TrialRuntimeUnavailable: Trial has expired"
    assert workspace_thread_ids and all(thread_id != main_thread_id for thread_id in workspace_thread_ids)
    assert scenario_thread_ids and all(thread_id != main_thread_id for thread_id in scenario_thread_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["attach", "unchanged", "blocked", "dev"])
async def test_existing_scenario_is_rebuilt_after_runtime_placement_changes(mode):
    owner = threading.get_ident()
    preparations = []

    def prepare(room, scenario, *, workspace):
        assert threading.get_ident() != owner
        assert workspace is row
        preparations.append((room, scenario))
        if mode == "blocked":
            from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
            raise TrialRuntimeUnavailable("TrialExpired")
        return mode == "attach"

    state = SimpleNamespace(current_scenario="editor", effective_home_scenario="web_desktop")
    row = SimpleNamespace(effective_kind="workspace", effective_source_mode="dev" if mode == "dev" else "workspace",
        effective_home_scenario="web_desktop")
    operations = ScenarioSwitchOperations(
        task_state=WebspaceTaskState(), log=Mock(),
        workspace_index=SimpleNamespace(get_workspace=lambda _: row),
        describe_operational_state=lambda _: asyncio.sleep(0, result=state),
        describe_rebuild_state=lambda _: {"pending": False, "status": "ready", "scenario_id": "editor"},
        record_timing=lambda *args: None,
        materialization_scenario_from_rebuild_state=lambda _: "editor",
        read_effective_materialization_scenario=None,
        scenario_switch_mode=lambda: "pointer_only", copy_timing_map=lambda _: {},
        derive_phase_timings=lambda **kwargs: {}, finalize_timing_map=lambda value, **kwargs: value,
        scenario_exists_for_switch=lambda *args, **kwargs: False,
        set_rebuild_status=lambda *args, **kwargs: None, set_rebuild_status_if_current=None,
        sync_webspace_listing_target=None, schedule_scenario_switch_rebuild=None,
        complete_scenario_switch_rebuild=None,
        prepare_scenario_runtime=prepare,
    )
    result = await WebspaceScenarioSwitchingService().switch(operations, "second", "editor")
    assert preparations == ([] if mode == "dev" else [("second", "editor")])
    if mode in {"unchanged", "dev"}:
        assert result["accepted"] and result["switch_skipped"]
        from adaos.services.yjs.projection_convergence import current_navigation_projection
        navigation = current_navigation_projection("second")
        assert navigation["ready"] and navigation["scenario_id"] == "editor"
    else:
        # Even though the old scenario ID is ready, the new placement must
        # reach source validation instead of reusing the old Stable page.
        assert not result["accepted"]
        assert result["error"] == ("scenario_runtime_unavailable" if mode == "blocked" else "scenario_not_found")
        from adaos.services.yjs.projection_convergence import current_navigation_projection
        navigation = current_navigation_projection("second")
        assert navigation['reason'] == 'navigation_rejected' and navigation['ready'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["mismatch", "placement_changed", "same_scenario", "malformed"])
async def test_release_bound_switch_checks_preflight_before_placement_and_rebuild(case):
    from adaos.domain.application import ApplicationReleaseChanged
    from adaos.services.yjs import projection_convergence as convergence

    room = f"isolated-release-{case}"
    current = "editor" if case == "same_scenario" else "home"
    convergence.publish(room, {"generation": "prior", "scenario_id": current, "complete": True,
        "payload_hash": "prior", "navigation_id": "nav:prior"})
    row = SimpleNamespace(effective_kind="workspace", effective_source_mode="workspace", effective_home_scenario="home")
    prepare, verify, schedule, status = Mock(), Mock(return_value=case != "mismatch"), Mock(), Mock()
    if case == "placement_changed":
        prepare.side_effect = ApplicationReleaseChanged()
    else:
        prepare.return_value = False
    operations = ScenarioSwitchOperations(
        task_state=WebspaceTaskState(), log=Mock(), workspace_index=SimpleNamespace(get_workspace=lambda _: row),
        describe_operational_state=lambda _: asyncio.sleep(0, result=SimpleNamespace(current_scenario=current, effective_home_scenario="home")),
        describe_rebuild_state=lambda _: {"pending": False, "status": "ready", "scenario_id": current},
        record_timing=lambda *args: None, materialization_scenario_from_rebuild_state=lambda _: current,
        read_effective_materialization_scenario=None, scenario_switch_mode=lambda: "pointer_only",
        copy_timing_map=lambda _: {}, derive_phase_timings=lambda **kwargs: {}, finalize_timing_map=lambda value, **kwargs: value,
        scenario_exists_for_switch=lambda *args, **kwargs: True, set_rebuild_status=status,
        set_rebuild_status_if_current=Mock(), sync_webspace_listing_target=None, schedule_scenario_switch_rebuild=schedule,
        complete_scenario_switch_rebuild=None, prepare_scenario_runtime=prepare, verify_scenario_release=verify,
    )
    request_id = f"nav:release-{case}"
    result = await WebspaceScenarioSwitchingService().switch(
        operations, room, "editor", request_id=request_id, wait_for_rebuild=False,
        expected_application_id="app", expected_release_digest=None if case == "malformed" else "sha256:" + "a" * 64,
    )
    if case == "same_scenario":
        assert result["accepted"] is True and not result.get("switch_skipped")
        schedule.assert_called_once()
        verify.assert_called_once()
        assert prepare.call_args.kwargs["release_expectation"].application_id == "app"
    else:
        assert result["accepted"] is False
        schedule.assert_not_called()
        if case == "malformed":
            assert result["error"] == "invalid_application_release_expectation"
            assert not convergence.navigation_request_known(room, request_id)
            verify.assert_not_called()
            prepare.assert_not_called()
            status.assert_not_called()
        else:
            assert result["error"] == "application_release_changed"
            assert status.call_args.kwargs["status"] == "failed"
            assert convergence.current_navigation_projection(room)["scenario_id"] == "home"
            verify.assert_called_once()
            if case == "mismatch":
                prepare.assert_not_called()
            else:
                prepare.assert_called_once()
