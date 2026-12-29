"""Read-only exact executor witness, separate from invocation admission."""
from dataclasses import replace
import json
from pathlib import Path
import time

import pytest

from adaos.services.distributed_runtime.executor_observation import (
    EXECUTOR_OBSERVATION_METHOD,
    ExecutorObservationRequest,
    build_executor_observation_request,
    observe_local_executor,
    observe_member_executor,
    validate_executor_observation,
)
from adaos.services.distributed_runtime.operations import TopologyExecutionError
from adaos.services.distributed_runtime.service_invocation import (
    MemberLinkServiceInvocationTransport,
    observe_registered_service_executor,
    register_service_invocation_receiver,
)
from adaos.services.subnet.link_client import MemberLinkClient
from test_logical_invocation_ingress import (
    CAP, GROUP, REQ, LOCAL, desktop_authority, executor, isolated_projection,
    logical_executor, world,
)
from test_distributed_runtime_service import _principal


def _wire_validator(name):
    from jsonschema import Draft202012Validator

    path = Path(__file__).parents[1] / "src" / "adaos" / "abi" / name
    schema = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def current_route(f):
    return f.runtime.observe_logical_service(
        group_id=GROUP, principal=_principal(), application_ref=f.active.application_ref,
        project_release_digest=f.active.project_release_digest, capability_ref=CAP,
        operation_id="value.read", requirement_ref=REQ,
    )


def test_optional_selected_executor_observation_rechecks_exact_route_without_failover(logical_executor, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from jsonschema import Draft202012Validator
    from adaos.sdk import distributed as sdk
    from adaos.sdk.core.exporter import _public_facade_symbols
    from test_logical_invocation_ingress import drain

    f = logical_executor
    calls = []
    def observer(request):
        calls.append(request.target_node_id)
        return local_observe(f, request)
    f.runtime.logical_executor_observer = observer
    assert current_route(f).executor_observation is None and calls == []
    operator = tmp_path / "executor-observation-operator"
    operator.mkdir()
    (operator / "skill.yaml").write_text("name: operator\ncapabilities: [distributed.topology.inspect]\n", "utf-8")
    operator_context = SimpleNamespace(skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="operator", path=operator)),
                                       paths=SimpleNamespace(state_dir=lambda: f.runtime.store.state_dir))
    monkeypatch.setattr(sdk, "require_ctx", lambda *_: operator_context)
    monkeypatch.setattr(sdk, "get_distributed_runtime", lambda: f.runtime)
    address = dict(application_ref=f.active.application_ref, project_release_digest=f.active.project_release_digest,
                   capability_ref=CAP, operation_id="value.read", requirement_ref=REQ)
    one = sdk.observe_logical_service(**address, include_operation_contract=True, include_executor_observation=True)
    assert one["executor_observation"]["state"] == "ready" and calls == ["local"]
    assert one["execution_contract"]["contract_digest"] == one["executor_observation"]["policy_digest"]
    symbol = next(item for item in _public_facade_symbols("compact")
                  if item["name"] == "adaos.sdk.distributed.observe_logical_service")
    Draft202012Validator(symbol["output_schema"]).validate(one)
    Draft202012Validator(symbol["input_schema"]).validate({**address, "include_executor_observation": True})
    assert not Draft202012Validator(symbol["output_schema"]).is_valid({
        **one, "executor_observation": {
            "schema": "adaos.distributed.executor_observation.v1", "state": "ready", "execution_authority": False,
        },
    })
    def changed(request):
        result = observer(request)
        drain(f)
        return result
    f.runtime.logical_executor_observer = changed
    current = sdk.observe_logical_service(**address, include_executor_observation=True)
    assert current["selected_instance_id"] != LOCAL
    assert current["executor_observation"] == {
        "schema": "adaos.distributed.executor_observation.v1", "state": "unavailable",
        "reason_code": "executor_route_changed", "execution_authority": False,
    }
    # No retry/failover or second probe after the current selected route changed.
    assert calls == ["local", "local"]
    Draft202012Validator(symbol["output_schema"]).validate(current)
    _wire_validator("distributed.executor-observation.v1.schema.json").validate(current["executor_observation"])


def local_observe(f, request, *, issuer="local"):
    return observe_local_executor(
        request, local_node_id="local", authenticated_issuer_node_id=issuer,
        store=f.runtime.deployment_store, manager=f.manager,
    )


def test_executor_probe_keeps_the_remaining_deadline(logical_executor):
    route = current_route(logical_executor)
    request = build_executor_observation_request(route.active_binding, route.selected, issuer_node_id="local")
    request = replace(request, deadline_at=request.issued_at + 0.05)
    budgets = []

    def rpc(_node_id, *, method, params, timeout):
        assert method == EXECUTOR_OBSERVATION_METHOD and params == request.to_dict()
        budgets.append(timeout)
        raise TimeoutError

    result = observe_member_executor(rpc, request, clock=lambda: request.issued_at)
    assert result["reason_code"] == "executor_member_link_unavailable"
    assert budgets == [pytest.approx(0.05, abs=1e-6)]
    expired = observe_member_executor(rpc, request, clock=lambda: request.deadline_at)
    assert expired["reason_code"] == "executor_probe_expired"
    assert len(budgets) == 1


@pytest.mark.parametrize("offset", [-35.0, 35.0])
def test_executor_observes_issuer_time_without_accepting_expired_probes(logical_executor, offset):
    from adaos.services.subnet.peer_clock import PeerClock, use_peer_clock

    route = current_route(logical_executor)
    request = build_executor_observation_request(route.active_binding, route.selected, issuer_node_id="hub",
                                                 now=time.time() + offset)
    sample_at = time.monotonic()
    current = PeerClock(request.issued_at + 0.1, sample_at - 0.02, sample_at)
    assert local_observe(logical_executor, request, issuer="hub")["reason_code"] == "executor_probe_expired"
    with use_peer_clock(current):
        assert local_observe(logical_executor, request, issuer="hub")["state"] == "ready"
    expired = PeerClock(request.deadline_at - 0.01, sample_at - 0.02, sample_at)
    with use_peer_clock(expired):
        assert local_observe(logical_executor, request, issuer="hub")["reason_code"] == "executor_probe_expired"


@pytest.mark.asyncio
async def test_executor_probe_uses_the_current_member_link_protocol_report(logical_executor, monkeypatch):
    import asyncio

    from adaos.services.project_deployment.default_runtime import _call_member_runtime
    from adaos.services.subnet import link_manager

    route = current_route(logical_executor)
    request = build_executor_observation_request(route.active_binding, route.selected, issuer_node_id="hub")
    ready = local_observe(logical_executor, request, issuer="hub")
    hub = link_manager.HubLinkManager()
    hub._owner_loop = asyncio.get_running_loop()
    monkeypatch.setattr(link_manager, "_HUB_MANAGER", hub)
    schema = _wire_validator("distributed.executor-observation.v1.schema.json")
    messages = []

    class FixtureSocket:
        async def send_json(self, message):
            messages.append(message)
            await hub.handle_rpc_response(link, {"id": message["id"], "ok": True, "result": ready})

    for protocols, reason in (
        ({"distributed_runtime": "1", "executor_observation": "1"}, None),
        ({"distributed_runtime": "1", "executor_observation": "2"}, "executor_member_protocol_incompatible"),
        ({"distributed_runtime": "1"}, None),
        (None, "executor_member_link_unavailable"),
    ):
        link = link_manager.HubMemberLink(node_id=request.target_node_id, websocket=FixtureSocket())
        hub._links[link.node_id] = link
        if protocols is not None:
            link_manager._record_deployment_snapshot(link, {
                "node_id": link.node_id, "subnet_id": "fixture", "ready": True, "captured_at": time.time(),
                "deployment": {"capabilities": [], "protocols": protocols},
            })
        messages.clear()
        result = await asyncio.to_thread(observe_member_executor, _call_member_runtime, request)
        schema.validate(result)
        if reason is None:
            assert result == ready
            assert [message["params"] for message in messages] == [request.to_dict()]
        else:
            assert result["reason_code"] == reason
            assert not messages
        assert not link.pending_rpc


def test_exact_executor_witness_uses_native_activation_and_real_slot(logical_executor, monkeypatch):
    f = logical_executor
    route = current_route(f)
    assert route.selected.instance_id == LOCAL
    request = build_executor_observation_request(route.active_binding, route.selected, issuer_node_id="local")
    assert ExecutorObservationRequest.from_mapping(request.to_dict()) == request
    validator = _wire_validator("distributed.executor-observation-request.v1.schema.json")
    validator.validate(request.to_dict())
    unexpected = {**request.to_dict(), "arguments": {}}
    assert not validator.is_valid(unexpected)
    with pytest.raises(TopologyExecutionError, match="observation_invalid"):
        ExecutorObservationRequest.from_mapping(unexpected)
    monkeypatch.setattr(f.manager, "run_tool", lambda *_a, **_kw: pytest.fail("observation executed tool"))
    before = local_observe(f, request)
    assert before["state"] == "ready" and before["execution_authority"] is False
    assert before["policy_digest"] == f.active.operation_policy.digest
    assert before["runtime_slot_ref"] == "slot:1.0.0:A"
    assert validate_executor_observation(request, before) == before
    assert "resolved_manifest" not in before and "grant_ref" not in before
    response_validator = _wire_validator("distributed.executor-observation.v1.schema.json")
    response_validator.validate(before)
    assert not response_validator.is_valid({**before, "execution_authority": True})
    assert not response_validator.is_valid({key: val for key, val in before.items() if key != "runtime_slot_ref"})
    different = replace(request, policy_digest="sha256:" + "b" * 64)
    mismatch = local_observe(f, different)
    assert mismatch["reason_code"] == "executor_runtime_contract_changed"
    response_validator.validate(mismatch)
    assert validate_executor_observation(different, before)["reason_code"] == "executor_response_invalid"
    expired = replace(request, issued_at=time.time() - 20, deadline_at=time.time() - 10)
    assert local_observe(f, expired)["reason_code"] == "executor_probe_expired"
    with pytest.raises(TopologyExecutionError, match="scope_mismatch"):
        local_observe(f, request, issuer="other-hub")
    activation = f.runtime.deployment_store.get_activation(route.selected.activation_id)
    f.runtime.deployment_store.put_activation(replace(activation, status="draining"))
    assert local_observe(f, request)["reason_code"] == "executor_activation_changed"


def test_executor_observation_refuses_changed_activation_during_read(logical_executor, monkeypatch):
    f = logical_executor
    route = current_route(f)
    request = build_executor_observation_request(route.active_binding, route.selected, issuer_node_id="local")
    original = f.manager.observe_active_runtime
    activation = f.runtime.deployment_store.get_activation(route.selected.activation_id)
    calls = []
    def observe(name):
        calls.append(name)
        value = original(name)
        if len(calls) == 2:
            f.runtime.deployment_store.put_activation(replace(activation, status="draining"))
        return value
    monkeypatch.setattr(f.manager, "observe_active_runtime", observe)
    result = local_observe(f, request)
    assert calls == ["worker", "worker"]
    assert result["state"] == "unavailable"
    assert result["reason_code"] == "executor_observation_changed"


@pytest.mark.asyncio
async def test_existing_member_rpc_receiver_binds_authenticated_link_and_retains_no_effect(logical_executor, monkeypatch):
    f = logical_executor
    route = current_route(f)
    request = build_executor_observation_request(route.active_binding, route.selected, issuer_node_id="hub")
    member = MemberLinkClient()
    member._hub_node_id = "hub"
    member._hello_ack_at = member._connected_at = time.time()
    member._hello_ack_ok = True
    member._connected.set()
    messages = []
    async def send(_ws, payload, **_kwargs):
        messages.append(payload)
    monkeypatch.setattr(member, "_send_ws_message", send)
    def never(*_a, **_kw):
        pytest.fail("receiver observation used physical invocation")
    def observe(requested, issuer):
        return local_observe(f, requested, issuer=issuer)
    register_service_invocation_receiver(never, node_id="local", observer=observe)
    try:
        await member._schedule_rpc(object(), {
            "t": "rpc.req", "id": "fixture-executor", "method": EXECUTOR_OBSERVATION_METHOD,
            "params": request.to_dict(),
        })
        import asyncio
        await asyncio.gather(*tuple(member._rpc_tasks))
        assert len(messages) == 1 and messages[0]["ok"] is True
        response = messages[0]["result"]
        assert response["state"] == "ready" and response["execution_authority"] is False
        seen = []
        def rpc(node_id, *, method, params, timeout):
            seen.append((node_id, method, params))
            return response
        transport = MemberLinkServiceInvocationTransport(rpc, source_node_id="hub")
        assert transport.observe_executor(request) == response
        assert seen == [("local", EXECUTOR_OBSERVATION_METHOD, request.to_dict())]
        # The genuine receiver observation cannot be substituted by another
        # target/package witness, nor become an execution authority.
        assert validate_executor_observation(request, {**response, "execution_authority": True})["state"] == "unavailable"
        assert validate_executor_observation(request, {**response, "node_id": "other"})["state"] == "unavailable"
        with pytest.raises(TopologyExecutionError, match="scope_mismatch"):
            observe_registered_service_executor(request.to_dict(), authenticated_issuer_node_id="other-hub")
        # A native link replacement while the (read-only) worker runs does
        # not publish the witness on the stale connection.
        def change_link(requested, issuer):
            value = observe(requested, issuer)
            member._hello_ack_at += 1
            return value
        register_service_invocation_receiver(never, node_id="local", observer=change_link)
        await member._schedule_rpc(object(), {
            "t": "rpc.req", "id": "fixture-replaced", "method": EXECUTOR_OBSERVATION_METHOD,
            "params": request.to_dict(),
        })
        await asyncio.gather(*tuple(member._rpc_tasks))
        assert messages[-1]["ok"] is False
        assert "result" not in messages[-1]
    finally:
        register_service_invocation_receiver(None)
