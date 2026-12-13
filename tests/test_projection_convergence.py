import asyncio
import threading

import pytest

from adaos.services.yjs import projection_convergence as convergence


@pytest.fixture(autouse=True)
def isolated_receipts(monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(convergence, "_projections", OrderedDict())
    monkeypatch.setattr(convergence, "_repairs", OrderedDict())
    monkeypatch.setattr(convergence, "_navigations", OrderedDict())
    monkeypatch.setattr(convergence, "_navigation_requests", OrderedDict())
    monkeypatch.setattr(convergence, "_selector_commits", OrderedDict())
    monkeypatch.setattr(convergence, "_browser_navigation_sequences", OrderedDict())


def contract(generation="g1"):
    return {"generation": generation, "scenario_id": "applications", "payload_hash": "hash", "complete": True}


@pytest.mark.asyncio
async def test_selector_writer_does_not_park_room_loop_or_release_its_fence(monkeypatch):
    from adaos.services.workspaces import index

    desk, old, new = "contested-room", "nav:old", "nav:new"
    assert convergence.claim_navigation(desk, old, target=convergence.NavigationTarget("applications"))
    receipt = convergence.confirm_navigation_selection(desk, old, "applications")
    entered, release = threading.Event(), threading.Event()
    writes = []

    def held_writer(webspace, scenario, **_):
        entered.set()
        assert release.wait(5), "room loop did not make progress while the selector writer was held"
        writes.append((webspace, scenario))

    monkeypatch.setattr(index, "_set_workspace_current_scenario_overlay", held_writer)
    writer = asyncio.create_task(asyncio.to_thread(index.apply_navigation_selector_receipt, receipt))
    contender = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        contender = asyncio.create_task(convergence.navigation_fenced_call(
            desk, convergence.claim_navigation, desk, new,
            target=convergence.NavigationTarget("context_chat"),
        ))
        # This barrier is on the room loop itself. It must run while the
        # actual synchronous selector owner still has its original gate.
        await asyncio.sleep(0.03)
        assert not contender.done()
        assert not writes
        assert convergence.navigation_is_current(desk, old)
        assert await convergence.navigation_fenced_call(
            "other-room", convergence.claim_navigation, "other-room", "nav:other",
        )
    finally:
        release.set()
        observation = await writer
        if contender is not None:
            assert await contender
    assert observation["state"] == "ready"
    assert writes == [(desk, "applications")]
    with pytest.raises(convergence.NavigationSuperseded):
        async with convergence.navigation_commit_async(desk, old):
            pytest.fail("stale asynchronous commit acquired permission")
    async with convergence.navigation_commit_async(desk, new):
        assert convergence.navigation_can_commit(desk, new)


@pytest.mark.asyncio
async def test_cancelled_async_waiter_never_owns_gate_and_refresh_rechecks_after_wait():
    desk, old, new = "refresh-room", "nav:old", "nav:new"
    assert convergence.claim_navigation(desk, old)
    entered, release = threading.Event(), threading.Event()

    def held_owner():
        with convergence.navigation_commit(desk, old):
            entered.set()
            assert release.wait(5)
            assert convergence.claim_navigation(desk, new)

    writer = asyncio.create_task(asyncio.to_thread(held_owner))
    cancelled = None
    refresh = None

    async def observe_refresh():
        async with convergence.runtime_refresh_status_write_async(desk, old) as current:
            return current

    try:
        assert await asyncio.to_thread(entered.wait, 5)
        cancelled = asyncio.create_task(convergence.navigation_fenced_call(
            desk, convergence.claim_navigation, desk, "nav:cancelled",
        ))
        refresh = asyncio.create_task(observe_refresh())
        await asyncio.sleep(0.03)
        assert not cancelled.done() and not refresh.done()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert convergence.navigation_is_current(desk, old)
    finally:
        release.set()
        await writer
        if cancelled is not None and not cancelled.done():
            cancelled.cancel()
            await asyncio.gather(cancelled, return_exceptions=True)
    assert refresh is not None and await refresh is False
    assert convergence.navigation_is_current(desk, new)
    assert not convergence.navigation_request_known(desk, "nav:cancelled")
    async with convergence.navigation_commit_async(desk, new):
        assert convergence.navigation_can_commit(desk, new)


def test_delayed_durable_navigation_cannot_restore_the_older_scenario(monkeypatch):
    from adaos.services.workspaces import index
    writes = []
    monkeypatch.setattr(index, '_set_workspace_current_scenario_overlay',
                        lambda desktop, scenario, **_: writes.append((desktop, scenario)))
    assert convergence.claim_navigation('b', 'old')
    assert convergence.claim_navigation('b', 'new')
    with pytest.raises(RuntimeError, match='navigation_superseded'):
        index.set_workspace_current_scenario_overlay('b', 'old-scenario', navigation_id='old')
    index.set_workspace_current_scenario_overlay('b', 'new-scenario', navigation_id='new')
    assert writes == [('b', 'new-scenario')]


def test_browser_navigation_rejects_an_earlier_intent_that_first_arrives_late():
    stream = f"nav:browser:{'a' * 32}"
    latest = f"{stream}:3"
    delayed = f"{stream}:2"
    independent = f"nav:browser:{'b' * 32}:1"

    assert convergence.claim_navigation('desktop', latest)
    assert not convergence.claim_navigation('desktop', delayed)
    assert convergence.claim_navigation('desktop', latest)  # same intent can use another transport
    assert convergence.navigation_is_current('desktop', latest)

    assert convergence.claim_navigation('other-desktop', delayed)
    assert convergence.claim_navigation('desktop', independent)
    assert not convergence.claim_navigation('desktop', delayed)
    assert convergence.navigation_is_current('desktop', independent)


def test_navigation_admission_never_uses_missing_or_evicted_history_as_write_permission(monkeypatch):
    monkeypatch.setattr(convergence, "_MAX_WEBSPACES", 2)
    monkeypatch.setattr(convergence, "_MAX_NAVIGATION_REQUESTS", 3)
    assert not convergence.navigation_can_commit("unknown", "nav:never-admitted")
    assert convergence.claim_navigation("a", "nav:a")
    assert convergence.claim_navigation("b", "nav:b")
    assert not convergence.claim_navigation("c", "nav:c")  # both current intents are unfinished
    assert convergence.navigation_can_commit("a", "nav:a")
    convergence.publish("a", contract() | {"navigation_id": "nav:a"})
    # An unrelated projection can evict the completed page before claim
    # capacity is needed. Completion belongs to the admitted request.
    convergence.publish("unrelated-one", contract())
    convergence.publish("unrelated-two", contract())
    assert convergence.snapshot("a")["state"] == "unpublished"
    assert convergence.claim_navigation("c", "nav:c")
    assert not convergence.navigation_can_commit("a", "nav:a")
    assert not convergence.claim_navigation("a", "nav:a")
    for sequence in range(8):
        assert convergence.claim_navigation("b", f"nav:b-{sequence}")
    assert len(convergence._navigation_requests) <= 3
    assert convergence.navigation_can_commit("c", "nav:c")
    assert not convergence.navigation_can_commit("a", "nav:a")


def test_navigation_target_and_last_committed_selector_have_distinct_fences():
    target = convergence.NavigationTarget("editor", set_home=True)
    assert convergence.claim_navigation("desk", "nav:first")  # Home preflight can bind later
    assert convergence.claim_navigation("desk", "nav:first", target=target)
    with pytest.raises(ValueError, match="navigation_request_identity_conflict"):
        convergence.claim_navigation("desk", "nav:first", target=convergence.NavigationTarget("other"))
    with pytest.raises(ValueError, match="navigation_request_identity_conflict"):
        convergence.confirm_navigation_selection("desk", "nav:first", "other")
    receipt = convergence.confirm_navigation_selection("desk", "nav:first", "editor")
    assert receipt.target == target and receipt.overlay_scenario_id == "editor"
    assert convergence.claim_navigation("desk", "nav:rejected", target=convergence.NavigationTarget("missing"))
    with convergence.navigation_selector_write(receipt):
        pass  # the newer intent has not changed the confirmed selection
    assert convergence.reject_navigation_before_materialization("desk", "nav:rejected")
    with convergence.navigation_selector_write(receipt):
        pass
    with pytest.raises(convergence.NavigationSuperseded):
        convergence.confirm_navigation_selection("desk", "nav:rejected", "missing")
    home = convergence.NavigationTarget("desktop", home_navigation=True)
    assert convergence.claim_navigation("desk", "nav:home", target=home)
    new_receipt = convergence.confirm_navigation_selection("desk", "nav:home", "desktop")
    assert new_receipt.overlay_scenario_id is None
    with pytest.raises(convergence.NavigationSuperseded):
        with convergence.navigation_selector_write(receipt):
            pytest.fail("old confirmed selector cannot overwrite a newer actual selection")
    with convergence.navigation_selector_write(new_receipt):
        pass


def test_release_bound_navigation_cannot_change_release_or_publish_wrong_target():
    from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation

    first = ApplicationReleaseExpectation("applications", "sha256:" + "a" * 64)
    second = ApplicationReleaseExpectation("applications", "sha256:" + "b" * 64)
    target = convergence.NavigationTarget("applications", release_expectation=first)
    assert convergence.claim_navigation("desk", "nav:bound", target=target)
    assert convergence.claim_navigation("desk", "nav:bound", target=target)
    with pytest.raises(ValueError, match="navigation_request_identity_conflict"):
        convergence.claim_navigation("desk", "nav:bound",
            target=convergence.NavigationTarget("applications", release_expectation=second))
    with pytest.raises(ValueError, match="navigation_request_identity_conflict"):
        convergence.claim_navigation("desk", "nav:bound", target=convergence.NavigationTarget("applications"))

    def publication(expectation):
        return contract() | {"navigation_id": "nav:bound", "identity": {
            "schema": "adaos.materialization.identity.v1", "webspace_id": "desk", "scenario_id": "applications",
            "application_id": expectation.application_id, "application_release_digest": expectation.release_digest,
        }}

    with pytest.raises(ApplicationReleaseChanged):
        convergence.publish("desk", publication(second))
    assert convergence.snapshot("desk")["state"] == "unpublished"
    assert not convergence.current_navigation_projection("desk")["ready"]
    convergence.publish("desk", publication(first))
    assert convergence.current_navigation_projection("desk")["ready"]
    # The Open precondition is not an update-follow pin. A later owner-driven
    # refresh of the successfully committed view can follow a new release.
    convergence.publish("desk", publication(second) | {"generation": "g2"})
    assert convergence.snapshot("desk")["identity"]["application_release_digest"] == second.release_digest


def test_navigation_runtime_witness_binds_post_effect_without_changing_request_identity():
    from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation

    release = "sha256:" + "a"*64
    logical = "sha256:" + "b"*64
    placed = "sha256:" + "c"*64
    expectation = ApplicationReleaseExpectation("applications", release, logical)
    target = convergence.NavigationTarget("applications", release_expectation=expectation)
    assert convergence.claim_navigation("desk", "nav:exact", target=target)
    def identity(digest):
        return {"schema": "adaos.materialization.identity.v1", "webspace_id": "desk",
                "scenario_id": "applications", "application_id": "applications",
                "application_release_digest": release, "runtime_authority_digest": digest}
    with pytest.raises(ApplicationReleaseChanged):
        convergence.require_navigation_release_identity("desk", "nav:exact", "applications", identity(logical))
    assert convergence.bind_navigation_runtime_authority("desk", "nav:exact", "applications", placed) == placed
    assert convergence.navigation_target("desk", "nav:exact") == target
    assert convergence.claim_navigation("desk", "nav:exact", target=target)
    assert convergence.navigation_runtime_authority_digest("desk", "nav:exact") == placed
    convergence.require_navigation_release_identity("desk", "nav:exact", "applications", identity(placed))
    with pytest.raises(ApplicationReleaseChanged):
        convergence.require_navigation_release_identity("desk", "nav:exact", "applications", identity(logical))
    with pytest.raises(ApplicationReleaseChanged):
        convergence.bind_navigation_runtime_authority("desk", "nav:exact", "applications", logical)
    with pytest.raises(ValueError, match="navigation_request_identity_conflict"):
        convergence.claim_navigation("desk", "nav:exact", target=convergence.NavigationTarget("applications",
            release_expectation=ApplicationReleaseExpectation("applications", release, placed)))
    assert convergence.claim_navigation("desk", "nav:new", target=convergence.NavigationTarget("other"))
    with pytest.raises(convergence.NavigationSuperseded):
        convergence.bind_navigation_runtime_authority("desk", "nav:exact", "applications", placed)


@pytest.mark.parametrize("application_id,release", [
    (None, "sha256:" + "a" * 64), ("app", None), ("", "sha256:" + "a" * 64),
    ("app", "sha256:invalid"), ("APP", "sha256:" + "a" * 64), ([], "sha256:" + "a" * 64),
])
def test_malformed_release_expectations_are_not_normalized_to_unbound_launch(application_id, release):
    from adaos.domain.application import ApplicationContractError, ApplicationReleaseExpectation

    with pytest.raises(ApplicationContractError, match="invalid_application_release_expectation"):
        ApplicationReleaseExpectation.optional(application_id, release)


def test_a_durable_commit_does_not_serialize_other_desktops():
    import threading
    from concurrent.futures import ThreadPoolExecutor
    entered, release = threading.Event(), threading.Event()
    convergence.claim_navigation('a', 'first')
    def hold_commit():
        with convergence.navigation_commit('a', 'first'):
            entered.set()
            assert release.wait(3)
    with ThreadPoolExecutor(max_workers=2) as executor:
        holder = executor.submit(hold_commit)
        assert entered.wait(1)
        try:
            assert executor.submit(convergence.claim_navigation, 'b', 'independent').result(timeout=1)
            assert convergence.navigation_is_current('b', 'independent')
        finally:
            release.set()
            holder.result(timeout=1)


def test_send_or_incomplete_receipt_cannot_establish_application():
    convergence.publish("desktop", contract())
    assert convergence.snapshot("desktop")["state"] == "awaiting_client"
    assert not convergence.acknowledge("desktop", "browser", contract() | {"complete": False})["ok"]
    assert convergence.snapshot("desktop")["state"] == "awaiting_client"
    assert convergence.acknowledge("desktop", "browser", contract())["state"] == "applied"


def test_persisted_yjs_identity_is_detached_before_leaving_document_owner():
    import json
    import y_py as Y

    doc = Y.YDoc()
    root = doc.get_map('materialization')
    with doc.begin_transaction() as txn:
        for key, value in contract().items():
            root.set(txn, key, value)
        root.set(txn, 'identity', Y.YMap({'application_id': 'builder',
            'nested': Y.YMap({'release': 'sha256:exact'}), 'components': Y.YArray(['one'])}))
    # This is the real gateway's retained-bootstrap shallow extraction.
    convergence.publish('persisted', dict(root.items()))
    with doc.begin_transaction() as txn:
        root.get('identity').get('nested').set(txn, 'release', 'sha256:changed')
        root.get('identity').get('components').append(txn, 'two')
    observed = convergence.snapshot('persisted')
    assert observed['identity'] == {'application_id': 'builder',
        'nested': {'release': 'sha256:exact'}, 'components': ['one']}
    json.dumps(observed, allow_nan=False)
    observed['identity']['components'].append('caller-change')
    assert convergence.snapshot('persisted')['identity']['components'] == ['one']
    assert convergence.acknowledge('persisted', 'browser', contract())['ok']


def test_plain_projection_identity_does_not_alias_its_publisher():
    identity = {'application_id': 'builder', 'components': ['one']}
    convergence.publish('plain', contract() | {'identity': identity})
    identity['components'].append('changed')
    assert convergence.snapshot('plain')['identity']['components'] == ['one']


@pytest.mark.parametrize('invalid', [object(), float('nan'), float('inf')])
def test_invalid_identity_cannot_replace_the_previous_projection(invalid):
    convergence.publish('guarded', contract())
    with pytest.raises((ValueError, TypeError)):
        convergence.publish('guarded', contract('g2') | {'identity': {'invalid': invalid}})
    assert convergence.snapshot('guarded')['generation'] == 'g1'


def test_stale_generation_cannot_acknowledge_a_new_projection():
    convergence.publish("desktop", contract())
    convergence.acknowledge("desktop", "browser", contract())
    convergence.publish("desktop", contract("g2"))
    assert convergence.snapshot("desktop")["state"] == "awaiting_client"
    assert convergence.acknowledge("desktop", "browser", contract())["error"] == "projection_identity_mismatch"
    assert convergence.acknowledge("desktop", "browser", contract("g2"))["ok"]


@pytest.mark.parametrize("settlement", ["committed", "refused", "superseded"])
def test_acknowledgement_of_an_exact_staged_navigation_waits_for_publication(settlement):
    from adaos.domain.application import ApplicationReleaseExpectation

    room, request = "desktop", "nav:staged"
    expectation = ApplicationReleaseExpectation("applications", "sha256:" + "a" * 64)
    target = convergence.NavigationTarget("applications", release_expectation=expectation)
    convergence.publish(room, contract())
    assert convergence.claim_navigation(room, request, target=target)
    staged = contract("g2") | {"navigation_id": request, "identity": {
        "schema": "adaos.materialization.identity.v1", "webspace_id": room, "scenario_id": target.scenario_id,
        "application_id": expectation.application_id, "application_release_digest": expectation.release_digest,
    }}
    assert convergence.stage_navigation_generation(room, request, staged)

    def acknowledge(receipt):
        return convergence.acknowledge(room, "browser", receipt)

    assert acknowledge(staged) == {"ok": False, "error": "materialization_rebuilding", "generation": "g2"}
    for changed in ({"payload_hash": "different"}, {"scenario_id": "other"}, {"generation": "g3"},
                    {"navigation_id": "nav:other"}, {"complete": False}):
        assert acknowledge(staged | changed)["error"] == "projection_identity_mismatch"
    assert convergence.acknowledge("other", "browser", staged)["error"] == "projection_not_published"
    assert convergence.snapshot(room)["generation"] == "g1"
    assert not convergence.snapshot(room)["clients"]

    if settlement == "committed":
        convergence.publish(room, staged, launch_surfaces=[])
        assert acknowledge(staged) == {"ok": True, "state": "applied", "generation": "g2"}
        assert convergence.snapshot(room)["state"] == "applied"
    else:
        if settlement == "refused":
            assert convergence.fail_navigation_commit(room, request)
        else:
            assert convergence.claim_navigation(room, "nav:latest", target=target)
        assert acknowledge(staged)["error"] == "projection_identity_mismatch"
        assert not convergence.snapshot(room)["clients"]


def test_idempotent_publish_keeps_ack_and_storage_is_bounded():
    convergence.publish("desktop", contract())
    convergence.acknowledge("desktop", "browser", contract())
    convergence.publish("desktop", contract())
    assert convergence.snapshot("desktop")["state"] == "applied"
    for i in range(300):
        convergence.publish(str(i), contract())
    assert len(convergence._projections) == convergence._MAX_WEBSPACES


def test_repair_circuit_is_scoped_to_client_and_generation():
    assert convergence.admit_repair("desktop", "a", "g1")
    assert not convergence.admit_repair("desktop", "a", "g1")
    assert convergence.admit_repair("desktop", "b", "g1")
    assert convergence.admit_repair("desktop", "a", "g2")


def test_new_navigation_fences_the_old_one_before_rebuild_status_changes():
    from adaos.services.scenario.webspace_runtime import _raise_if_rebuild_request_superseded, _StaleRebuildRequestError

    convergence.claim_navigation("isolated", "nav:first")
    convergence.claim_navigation("isolated", "nav:second")
    assert convergence.claim_navigation("isolated", "nav:first") is False
    with pytest.raises(_StaleRebuildRequestError):
        _raise_if_rebuild_request_superseded("isolated", "nav:first")
    assert convergence.navigation_is_current("isolated", "nav:second")


def test_nonprefixed_navigation_receipt_cannot_write_late_ready_status():
    from adaos.services.scenario import webspace_runtime as runtime

    key = "navigation-nonprefixed-status"
    assert convergence.claim_navigation(key, "legacy-first", target=convergence.NavigationTarget("first"))
    runtime._set_webspace_rebuild_status(
        key, request_id="legacy-first", scenario_id="first", action="scenario_switch_rebuild",
        status="running", pending=True,
    )
    assert convergence.claim_navigation(key, "legacy-second", target=convergence.NavigationTarget("second"))
    # No new rebuild record has been written yet: the admission fence alone
    # must prevent the old worker from marking even its own status ready.
    runtime._set_webspace_rebuild_status_if_current(key, "legacy-first", status="ready", pending=False)
    assert runtime.describe_webspace_rebuild_state(key)["status"] == "running"
    assert not convergence.navigation_can_commit(key, "legacy-first")
    with pytest.raises(runtime._StaleRebuildRequestError):
        runtime._raise_if_rebuild_request_superseded(key, "legacy-first")


@pytest.mark.parametrize("request_id", ["nav:prepared", "legacy-prepared"])
def test_prepared_payload_does_not_establish_effective_navigation_readiness(request_id):
    from types import SimpleNamespace
    from adaos.services.scenario import webspace_runtime as runtime
    from adaos.services.scenario.webspace_components.materialization_runtime import _observe_resolved_payload

    webspace = f"prepared-observation-{request_id}"
    assert convergence.claim_navigation(webspace, request_id, target=convergence.NavigationTarget("editor"))
    pending = runtime._pending_materialization_snapshot(webspace, scenario_id="editor", snapshot_source="fixture")
    runtime._set_webspace_rebuild_status(
        webspace, action="scenario_switch_rebuild", request_id=request_id, status="running",
        pending=True, scenario_id="editor", materialization=pending,
    )
    _observe_resolved_payload(
        runtime._materialization_operations(), webspace, request_id,
        SimpleNamespace(scenario_id="editor"), None, snapshot_source="semantic_rebuild:cache",
    )
    status = runtime.describe_webspace_rebuild_state(webspace)
    assert status["materialization"]["ready"] is False
    assert status["payload_preparation"] == {
        "state": "resolved", "scenario_id": "editor", "source": "semantic_rebuild:cache",
    }
    assert convergence.current_navigation_projection(webspace)["ready"] is False
    assert convergence.claim_navigation(webspace, "nav:new")
    runtime._set_webspace_rebuild_status(webspace, request_id="nav:new", status="scheduled", scenario_id="next")
    _observe_resolved_payload(
        runtime._materialization_operations(), webspace, request_id,
        SimpleNamespace(scenario_id="editor"), None, snapshot_source="late",
    )
    assert runtime.describe_webspace_rebuild_state(webspace)["payload_preparation"] is None


def test_background_refresh_fence_prefers_claim_then_published_navigation():
    convergence.publish(
        "isolated",
        contract() | {"navigation_id": "nav:published"},
    )
    assert convergence.current_navigation_fence("isolated") == "nav:published"

    convergence.claim_navigation("isolated", "nav:claimed")
    assert convergence.current_navigation_fence("isolated") == "nav:claimed"
    assert convergence.current_navigation_projection("isolated") == {
        "ready": False,
        "reason": "navigation_in_progress",
        "request_id": "nav:claimed",
        "scenario_id": None,
    }

    convergence.publish(
        "isolated",
        contract("g2") | {
            "navigation_id": "nav:claimed",
            "scenario_id": "site-studio",
        },
    )
    assert convergence.current_navigation_projection("isolated") == {
        "ready": True,
        "reason": "projected_navigation",
        "request_id": "nav:claimed",
        "scenario_id": "site-studio",
    }


def test_retained_navigation_completion_releases_refresh_without_faking_a_projection():
    convergence.publish('retained', contract() | {'navigation_id': 'nav:old'})
    before = convergence.snapshot('retained')
    assert convergence.claim_navigation('retained', 'nav:reopen')
    assert convergence.complete_retained_navigation('retained', 'nav:reopen', 'applications')
    assert convergence.current_navigation_projection('retained') == {
        'ready': True, 'reason': 'retained_projection', 'request_id': 'nav:reopen', 'scenario_id': 'applications'}
    assert convergence.snapshot('retained') == before
    assert not convergence.navigation_is_current('retained', 'nav:old')
    assert convergence.claim_navigation('retained', 'nav:new')
    assert not convergence.complete_retained_navigation('retained', 'nav:reopen', 'applications')
    assert not convergence.current_navigation_projection('retained')['ready']


def test_rejected_preflight_retains_only_the_complete_previous_publication():
    convergence.publish('retained', contract() | {'navigation_id': 'nav:old'})
    before = convergence.snapshot('retained')
    assert convergence.claim_navigation('retained', 'nav:missing')
    assert convergence.reject_navigation_before_materialization(
        'retained', 'nav:missing', previous_scenario='applications')
    assert convergence.snapshot('retained') == before
    assert convergence.current_navigation_projection('retained') == {
        'ready': True, 'reason': 'navigation_rejected_retained',
        'request_id': 'nav:missing', 'scenario_id': 'applications'}
    assert not convergence.navigation_is_current('retained', 'nav:old')
    assert not convergence.complete_retained_navigation('retained', 'nav:missing', 'missing')

    # A newer successful publication to the retained scenario may refresh it.
    convergence.publish('retained', contract('g2') | {'navigation_id': 'nav:missing'})
    assert convergence.current_navigation_projection('retained')['scenario_id'] == 'applications'
    assert convergence.claim_navigation('retained', 'nav:new')
    assert not convergence.reject_navigation_before_materialization(
        'retained', 'nav:missing', previous_scenario='applications')
    assert convergence.current_navigation_projection('retained')['reason'] == 'navigation_in_progress'


@pytest.mark.parametrize('previous,publication', [
    ('applications', None),
    ('applications', {'complete': False}),
    ('different', {'complete': True}),
    (None, {'complete': True}),
])
def test_rejected_preflight_without_verified_previous_is_terminal_but_not_ready(previous, publication):
    if publication is not None:
        convergence.publish('unverified', contract() | publication | {'navigation_id': 'nav:old'})
    convergence.claim_navigation('unverified', 'nav:missing')
    assert convergence.reject_navigation_before_materialization(
        'unverified', 'nav:missing', previous_scenario=previous)
    assert convergence.current_navigation_projection('unverified') == {
        'ready': False, 'reason': 'navigation_rejected',
        'request_id': 'nav:missing', 'scenario_id': None}


def test_failed_commit_is_terminal_and_never_certifies_a_previous_or_late_projection():
    convergence.publish("failed", contract() | {"navigation_id": "nav:old"})
    assert convergence.claim_navigation("failed", "nav:attempt")
    assert convergence.fail_navigation_commit("failed", "nav:attempt")
    assert convergence.navigation_is_current("failed", "nav:attempt")
    assert not convergence.navigation_can_commit("failed", "nav:attempt")
    assert not convergence.claim_navigation("failed", "nav:attempt")
    assert not convergence.complete_retained_navigation("failed", "nav:attempt", "applications")
    assert not convergence.reject_navigation_before_materialization(
        "failed", "nav:attempt", previous_scenario="applications")
    with pytest.raises(convergence.NavigationSuperseded):
        with convergence.navigation_commit("failed", "nav:attempt"):
            pytest.fail("terminal navigation cannot commit")

    # Even if a prior publication was visible or a worker had published before
    # persistence failed, it cannot establish readiness for this intent.
    convergence.publish("failed", contract("g2") | {"navigation_id": "nav:attempt"})
    assert convergence.current_navigation_projection("failed") == {
        "ready": False, "reason": "navigation_commit_failed",
        "request_id": "nav:attempt", "scenario_id": None,
    }
    assert convergence.claim_navigation("failed", "nav:new")
    assert not convergence.fail_navigation_commit("failed", "nav:attempt")
    assert convergence.navigation_can_commit("failed", "nav:new")
    assert convergence.current_navigation_projection("failed")["reason"] == "navigation_in_progress"


def test_registry_preflight_failure_cannot_retire_a_pending_native_selector():
    webspace, previous, rejected = "cold", "nav:previous", "nav:startup"
    assert convergence.claim_navigation(webspace, previous, target=convergence.NavigationTarget("applications"))
    receipt = convergence.confirm_navigation_selection(webspace, previous, "applications")
    assert convergence.mark_navigation_selector_persistence(receipt, "deferred", reason="sqlite_locked")
    assert convergence.claim_navigation(webspace, rejected, target=convergence.NavigationTarget("web_desktop"))
    assert convergence.reject_navigation_before_materialization(webspace, rejected, registry_unavailable=True)
    assert not convergence.navigation_can_commit(webspace, rejected)
    assert not convergence.workspace_selection_can_retire_navigation(webspace, rejected)


def test_persisted_ready_navigation_can_complete_after_core_restart():
    assert convergence.claim_navigation('cold', 'nav:reopen')
    assert convergence.complete_retained_navigation('cold', 'nav:reopen', 'site-studio')
    assert convergence.current_navigation_projection('cold')['scenario_id'] == 'site-studio'
    assert convergence.snapshot('cold')['state'] == 'unpublished'


def test_restored_projection_origin_wait_is_exact_and_does_not_grant_launch():
    from adaos.domain.invocation import InvocationAdmissionError

    webspace, scenario = "cold-origin", "applications"
    restored = contract("restored") | {
        "navigation_id": "nav:before-restart",
        "identity": {"schema": "adaos.materialization.identity.v1", "webspace_id": webspace,
                     "scenario_id": scenario, "user_id": "guest"},
    }

    def assert_refused(generation, reason):
        with pytest.raises(InvocationAdmissionError) as failure:
            convergence.invocation_surface(webspace, generation, scenario)
        assert failure.value.reason == reason

    convergence.publish(webspace, restored)
    assert_refused("restored", "materialization_origin_unqualified")
    with convergence.restore_projection_origin(webspace, scenario) as basis:
        assert basis == convergence.runtime_refresh_basis(webspace)
        assert_refused("restored", "materialization_rebuilding")
        # A concurrent attach shares the same resolver observation.
        with convergence.restore_projection_origin(webspace, scenario) as concurrent:
            assert concurrent is None
        convergence.publish(webspace, restored)
        assert_refused("restored", "materialization_rebuilding")
        convergence.publish(webspace, {**restored, "generation": "other", "payload_hash": "different"})
        assert_refused("other", "materialization_origin_unqualified")
    assert_refused("other", "materialization_origin_unqualified")

    convergence.publish(webspace, restored)
    with convergence.restore_projection_origin(webspace, scenario) as basis:
        assert basis["navigation_fence"] == "nav:before-restart"
        convergence.publish(webspace, restored, launch_surfaces=[])
        observed = convergence.invocation_surface(webspace, "restored", scenario)
        assert observed.generation == "restored"
        assert convergence.current_navigation_fence(webspace) == "nav:before-restart"
    with convergence.restore_projection_origin(webspace, scenario) as unnecessary:
        assert unnecessary is None


def test_obsolete_read_is_fenced_without_cancelling_a_business_operation():
    from fastapi import HTTPException
    from adaos.apps.api.tool_bridge import ToolCall, _reject_obsolete_projection_read

    convergence.publish("desktop", contract("new"))
    body = ToolCall(tool="example:read", context={"webspace_id": "desktop", "projection_generation": "old"})
    with pytest.raises(HTTPException) as failure:
        _reject_obsolete_projection_read(body, mutating=False)
    assert failure.value.status_code == 409
    assert failure.value.detail["code"] == "obsolete_projection_read"
    _reject_obsolete_projection_read(body, mutating=True)


def test_partial_branch_failure_cannot_publish_a_complete_generation(monkeypatch):
    import traceback
    import y_py as Y
    from types import SimpleNamespace
    from adaos.services.scenario import webspace_runtime as runtime_module
    from adaos.services.scenario.webspace_components import resolution

    resolved = runtime_module.WebspaceResolverOutputs(
        webspace_id="isolated-apply-failure", scenario_id="applications", source_mode="workspace",
        application={"desktop": {"pageSchema": {"id": "applications", "widgets": []}}},
        catalog={"apps": [], "widgets": []}, registry={}, installed={"apps": [], "widgets": []},
        desktop={}, webio={}, routing={}, skill_decls=[])
    payload = runtime_module._resolved_outputs_to_materialized_payload(resolved)
    replace = resolution.write_projection_branch

    def fail_catalog(y_map, txn, key, value):
        if key == "data.catalog":
            raise ValueError("injected_branch_failure")
        return replace(y_map, txn, key, value)

    monkeypatch.setattr(resolution, "write_projection_branch", fail_catalog)
    doc = Y.YDoc()
    runtime = runtime_module.WebspaceScenarioRuntime(SimpleNamespace())
    with pytest.raises(ValueError, match="injected_branch_failure") as failure:
        runtime.apply_materialized_payload_to_doc(doc, "isolated-apply-failure", payload)
    traceback.clear_frames(failure.value.__traceback__)
    failure.value.__traceback__ = None
    assert doc.get_map("runtime").get("materialization")["complete"] is False
    assert convergence.snapshot("isolated-apply-failure")["state"] == "unpublished"


def test_default_reconciliation_publishes_selector_and_complete_projection_atomically():
    import y_py as Y
    from types import SimpleNamespace
    from adaos.services.scenario import webspace_runtime as runtime_module
    from adaos.services.yjs.scenario_projection import active_projection

    resolved = runtime_module.WebspaceResolverOutputs(
        webspace_id="isolated-phased", scenario_id="applications", source_mode="workspace",
        application={"desktop": {"pageSchema": {"id": "applications", "widgets": []}}},
        catalog={"apps": [], "widgets": []}, registry={}, installed={"apps": [], "widgets": []},
        desktop={}, webio={}, routing={}, skill_decls=[])
    doc, browser = Y.YDoc(), Y.YDoc()
    updates = []
    doc.observe_after_transaction(lambda event: updates.append(bytes(event.get_update())))
    runtime_module.WebspaceScenarioRuntime(SimpleNamespace())._apply_resolved_state_in_doc(doc, "isolated-phased", resolved)
    nonempty = [update for update in updates if len(update) > 2]
    assert len(nonempty) == 1
    Y.apply_update(browser, nonempty[0])
    ui = browser.get_map("ui")
    materialization = browser.get_map("runtime").get("materialization")
    _, node = active_projection(ui)
    assert ui.get("current_scenario") == "applications"
    assert materialization["complete"] is True
    assert node.get("payload_hash") == materialization["payload_hash"]
