"""A missed transport frame is not a second navigation owner commit."""
from types import SimpleNamespace
import gc

import pytest
import y_py as Y

from adaos.domain.application import ApplicationReleaseExpectation
from adaos.services.scenario import webspace_runtime as runtime
from adaos.services.workspaces import index as workspace_index
from adaos.services.yjs import gateway_ws as gateway, projection_convergence as convergence


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    "delivered", "no_clients", "no_room", "delivery_failed", "superseded",
    "release_changed", "room_mismatch", "room_identity_mismatch", "superseded_during_send",
])
async def test_exact_transport_repair_never_reexecutes_navigation(monkeypatch, outcome):
    key = f"transport-repair-{outcome}"
    scenario = "applications"
    request = f"nav:committed-{outcome}"
    expectation = ApplicationReleaseExpectation(scenario, "sha256:" + "a" * 64)
    identity = runtime.canonical_materialization_identity(
        webspace_id=key, scenario_id=scenario, application_id=scenario,
        application_release_digest=expectation.release_digest,
    )
    workspace_index.ensure_workspace(key)
    workspace_index.set_workspace_manifest(key, home_scenario="web_desktop")
    assert convergence.claim_navigation(key, request, target=convergence.NavigationTarget(
        scenario, release_expectation=expectation,
    ))
    runtime._set_webspace_rebuild_status(
        key, status="running", pending=True, request_id=request, scenario_id=scenario,
        materialization=runtime._pending_materialization_snapshot(
            key, scenario_id=scenario, snapshot_source="fixture:running"),
    )
    resolved = runtime.WebspaceResolverOutputs(
        webspace_id=key, scenario_id=scenario, source_mode="workspace",
        application={
            "desktop": {"pageSchema": {"id": scenario, "widgets": []}},
            "modals": {"apps_catalog": {}, "widgets_catalog": {}},
        },
        catalog={"apps": [], "widgets": []}, registry={"modals": [], "widgets": []},
        installed={"apps": [], "widgets": []}, desktop={}, webio={}, routing={}, skill_decls=[],
    )
    payload = runtime._resolved_outputs_to_materialized_payload(resolved)
    payload["navigation_id"] = request
    payload["metadata"] = {"materialization": {"identity": identity}, "application": {
        "id": scenario, "release_digest": expectation.release_digest,
    }}
    current_release = True
    monkeypatch.setattr(runtime, "_verify_expected_scenario_release", lambda *_: current_release)
    writes = []
    messages = []

    class Store:
        async def write_update(self, update, **kwargs):
            writes.append((update, kwargs))
            return True

    class Client:
        async def send(self, message):
            messages.append(message)
            if outcome == "superseded_during_send":
                assert convergence.claim_navigation(key, "nav:new-during-send", target=convergence.NavigationTarget("other"))
            return outcome != "delivery_failed"

    doc = Y.YDoc()
    store = Store()
    room = SimpleNamespace(ydoc=doc, clients=[], ystore=store)
    try:
        _, committed = await gateway._apply_room_materialized_payload(
            key, store, room, payload, reason="scenario_switch_rebuild", materialization_identity=identity,
        )
        assert committed["ready"] is True and len(writes) == 1
        assert committed["phase_timings_ms"]["projection_encoding.function_wall"] >= 0
        assert "projection_encoding.loop_resume_delay" in committed["phase_timings_ms"]
        receipt = convergence.snapshot(key)
        assert receipt["navigation_id"] == request
        raw_contract = doc.get_map("runtime").get("materialization")
        expected_contract = convergence.detach_projection_contract(receipt)
        actual_contract = convergence.detach_projection_contract({
            field: gateway._room_branch_get(raw_contract, field) for field in expected_contract
        })
        for optional in ("revision", "source_fingerprint", "policy_fingerprint", "dependencies_fingerprint"):
            if expected_contract["identity"].get(optional) is None:
                actual_contract["identity"].setdefault(optional, None)
        assert actual_contract == expected_contract
        assert gateway._room_effective_branch_snapshot(doc)["ready"], gateway._room_effective_branch_snapshot(doc)
        if outcome != "no_clients":
            room.clients = [Client()]
        if outcome == "superseded":
            assert convergence.claim_navigation(key, "nav:new", target=convergence.NavigationTarget("other"))
        if outcome == "release_changed":
            current_release = False
        if outcome == "room_mismatch":
            with doc.begin_transaction() as txn:
                doc.get_map("ui").set(txn, "current_scenario", "other")
        if outcome == "room_identity_mismatch":
            changed = {**expected_contract, "identity": {
                **expected_contract["identity"], "application_release_digest": "sha256:" + "b" * 64,
            }}
            with doc.begin_transaction() as txn:
                doc.get_map("runtime").set(txn, "materialization", changed)

        before = Y.encode_state_as_update(doc)
        vector = Y.encode_state_vector(doc)
        rooms = {} if outcome == "no_room" else {key: room}
        monkeypatch.setattr(gateway, "y_server", SimpleNamespace(rooms=rooms))
        monkeypatch.setattr(runtime.WebspaceScenarioRuntime, "apply_materialized_payload_to_doc",
                            lambda *_a, **_kw: pytest.fail("repair must not rematerialize"))
        monkeypatch.setattr(gateway, "_repair_room_effective_branches_on_owner_loop",
                            lambda *_a, **_kw: pytest.fail("repair must not fall back to semantic rebuild"))
        monkeypatch.setattr(workspace_index, "apply_navigation_selector_receipt",
                            lambda *_a, **_kw: pytest.fail("repair must not re-commit a selector"))

        result = await gateway.apply_materialized_payload_to_live_room(
            key, payload, reason="client_materialization_repair", persist_repair=False,
            force_full_state_update=True,
        )
        assert result["ok"] is (outcome == "delivered")
        assert result["materialized_payload_applied"] is (outcome == "delivered")
        assert result["fallback_repair"] is False
        assert result["repair_persisted"] is False
        assert result["repair_bytes"] == 0
        assert len(writes) == 1
        assert Y.encode_state_vector(doc) == vector
        assert Y.encode_state_as_update(doc) == before
        assert convergence.snapshot(key) == receipt
        if outcome in {"delivered", "delivery_failed", "superseded_during_send"}:
            assert messages == [gateway.create_update_message(before)]
            assert result["materialized_payload"]["full_state_update_bytes"] == len(before)
            assert result["materialized_payload"]["direct_client_broadcast_count"] == int(outcome != "delivery_failed")
        else:
            assert not messages
    finally:
        gateway._AUTHORITATIVE_SCENARIO_LEASES.pop(key, None)
        room = doc = None
        gc.collect()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["superseded", "release"])
async def test_prepared_live_encoding_cannot_cross_changed_owner_boundary(monkeypatch, change):
    key = f"prepared-live-{change}"
    scenario = "applications"
    request = f"nav:prepared-{change}"
    expectation = ApplicationReleaseExpectation(scenario, "sha256:" + "a" * 64)
    identity = runtime.canonical_materialization_identity(
        webspace_id=key, scenario_id=scenario, application_id=scenario,
        application_release_digest=expectation.release_digest,
    )
    workspace_index.ensure_workspace(key)
    assert convergence.claim_navigation(key, request, target=convergence.NavigationTarget(
        scenario, release_expectation=expectation,
    ))
    runtime._set_webspace_rebuild_status(key, status="running", pending=True, request_id=request,
                                         scenario_id=scenario)
    payload = runtime._resolved_outputs_to_materialized_payload(runtime.WebspaceResolverOutputs(
        webspace_id=key, scenario_id=scenario, source_mode="workspace",
        application={"desktop": {"pageSchema": {"id": scenario, "widgets": []}},
                     "modals": {"apps_catalog": {}, "widgets_catalog": {}, "text": "abc" * 20000}},
    ))
    payload["navigation_id"] = request
    payload["metadata"] = {"materialization": {"identity": identity}, "application": {
        "id": scenario, "release_digest": expectation.release_digest,
    }}
    changed = False
    checks = []
    original_prepare = runtime.prepare_live_materialized_projection

    async def prepare(*args):
        nonlocal changed
        result = await original_prepare(*args)
        if change == "superseded":
            assert convergence.claim_navigation(key, "nav:new-while-prepared",
                target=convergence.NavigationTarget("other"))
        changed = True
        return result

    monkeypatch.setattr(runtime, "prepare_live_materialized_projection", prepare)
    def verify(*_):
        checks.append(changed)
        return False
    monkeypatch.setattr(runtime, "_verify_expected_scenario_release", verify)

    class Store:
        async def write_update(self, *_args, **_kwargs):
            pytest.fail("obsolete prepared content was persisted")

    doc = Y.YDoc()
    before = Y.encode_state_vector(doc)
    room = SimpleNamespace(ydoc=doc, clients=[])
    update, result = await gateway._apply_room_materialized_payload(
        key, Store(), room, payload, reason="scenario_switch_rebuild", materialization_identity=identity,
    )
    assert changed and result["ok"] is False and update == b""
    assert Y.encode_state_vector(doc) == before
    assert checks == ([True] if change == "release" else [])
    assert not convergence.navigation_request_projected(key, request)
