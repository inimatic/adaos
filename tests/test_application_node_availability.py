from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
import pytest

from adaos.sdk import applications as sdk
from adaos.sdk.data import root_mcp as sdk_root_mcp
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications import node_availability as availability
from adaos.services.applications.store import ApplicationStore
from adaos.services.root_mcp import opaque_cursor, service as mcp_service
from adaos.services.applications.federated_node_availability import (
    import_node_availability, observe_signed_node_availability, sign_node_availability,
)
from adaos.services.applications.trusted_metadata import MetadataSigner, TrustedMetadataAuthority, TrustedMetadataError
from test_application_invocation_authority import add_selected


@pytest.fixture
def node_cut(tmp_path):
    store = ApplicationStore(tmp_path / "state")
    app, release = add_selected(store, "recipes", presentation="recipes", supporting=("skill:timer",))
    store.set_channel(app.application_id, "stable", release.release_digest, expected_release_digest=None)
    ApplicationRegistryProjection(store.state_dir).navigation.rebuild(store)
    ctx = SimpleNamespace(
        config=SimpleNamespace(node_id="node-one", subnet_id="subnet-one", role="hub"),
        paths=SimpleNamespace(state_dir=lambda: store.state_dir),
        skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="operator")),
    )
    return SimpleNamespace(ctx=ctx, store=store, release=release)


def test_native_availability_reads_the_exact_node_and_application(node_cut, monkeypatch):
    def forbid_inventory(*args, **kwargs):
        pytest.fail("addressed availability read used a native inventory")

    monkeypatch.setattr(ApplicationStore, "_list_current", forbid_inventory)
    fact = availability.observe_node_application_availability(node_cut.ctx, "recipes", "hub:node-one")
    assert fact.installed.release_digest == fact.selected.release_digest == node_cut.release.release_digest
    assert fact.admission == "admitted"
    assert fact.declared_delivery.skills == fact.declared_delivery.scenarios == 1
    assert fact.node_id == "node-one" and fact.subnet_id == "subnet-one"
    assert fact.expires_at > fact.observed_at
    # A current empty result is distinct from an unavailable member route.
    absent = availability.observe_node_application_availability(node_cut.ctx, "absent")
    assert absent.installed is None and absent.selected is None and absent.admission == "not_selected"


def test_native_availability_rejects_an_installation_change_during_the_read(node_cut, monkeypatch):
    read = ApplicationStore._verified_release_record

    def change(store, application_id, release_digest):
        current = read(store, application_id, release_digest)
        installed = store.get_installation(application_id)
        store.save_installation(replace(installed, status="degraded", revision=2), expected_revision=1)
        return current

    with monkeypatch.context() as concurrent:
        concurrent.setattr(ApplicationStore, "_verified_release_record", change)
        with pytest.raises(availability.NodeAvailabilityUnavailable, match="application_edition_changing"):
            availability.observe_node_application_availability(node_cut.ctx, "recipes")
    fact = availability.observe_node_application_availability(node_cut.ctx, "recipes")
    assert fact.installed.status == "degraded"
    assert fact.admission == "unavailable"


def test_member_reply_requires_current_address_challenge_and_freshness(node_cut):
    node_cut.ctx.config.role = "member"
    request = availability.NodeAvailabilityRequest(
        application_id="recipes", subnet_id="subnet-one", node_id="node-one", issuer_node_id="hub-one",
        challenge="a" * 32,
    )
    with pytest.raises(PermissionError, match="application_availability_scope_mismatch"):
        availability.observe_application_availability_for_hub(
            node_cut.ctx, request.model_dump(), authenticated_issuer_node_id="other-hub",
        )
    reply = availability.observe_application_availability_for_hub(
        node_cut.ctx, request.model_dump(), authenticated_issuer_node_id="hub-one",
    )
    fact = availability._validate_member_fact(reply, request)
    assert fact.selected.release_digest == node_cut.release.release_digest
    with pytest.raises(availability.NodeAvailabilityUnavailable, match="reply_mismatch"):
        availability._validate_member_fact(reply, request.model_copy(update={"challenge": "b" * 32}))
    with pytest.raises(availability.NodeAvailabilityUnavailable, match="reply_mismatch"):
        availability._validate_member_fact(reply, request.model_copy(update={"node_id": "other-node"}))
    old_times = {"observed_at": fact.observed_at - 31, "expires_at": fact.expires_at - 31}
    with pytest.raises(availability.NodeAvailabilityUnavailable, match="reply_stale"):
        availability._validate_member_fact(reply | {"fact": reply["fact"] | old_times}, request)
    with pytest.raises(availability.NodeAvailabilityUnavailable, match="reply_invalid"):
        availability._validate_member_fact(reply | {"fact": reply["fact"] | {"runtime_root_ref": "private"}}, request)


def test_signed_node_availability_keeps_the_accepted_root_and_observation_order(node_cut, tmp_path):
    from copy import deepcopy

    producer = TrustedMetadataAuthority(tmp_path / "producer", publisher_ref="subnet:subnet-one")
    bundle = producer.publish(())
    pin = producer.signers["root"].key_id
    receiver = ApplicationRegistryProjection(tmp_path / "receiver").federation
    fact = availability.observe_node_application_availability(node_cut.ctx, "recipes")
    now = datetime.fromtimestamp(fact.observed_at, tz=timezone.utc)
    signed = sign_node_availability(producer, fact, now=now)
    address = availability.NodeAvailabilityAddress(application_id="recipes", node_id="node-one", metadata_root_key_id=pin)
    with pytest.raises(TrustedMetadataError, match="root has not been admitted"):
        import_node_availability(receiver, pin, signed, now=now)
    assert receiver.import_catalog(pin, bundle, now=now) == 0
    assert import_node_availability(receiver, pin, signed, now=now) == fact
    assert observe_signed_node_availability(receiver, pin, address, now=now).fact == fact
    assert import_node_availability(receiver, pin, signed, now=now) == fact
    assert receiver.catalog_diagnostics(pin, now=now)["public_release_count"] == 0
    assert receiver.observe_release(pin, "recipes", node_cut.release.release_digest, now=now)["state"] == "not_observed"

    tampered = deepcopy(signed)
    tampered["signed"]["observation"]["node_id"] = "other-node"
    with pytest.raises(TrustedMetadataError, match="signature threshold"):
        import_node_availability(receiver, pin, tampered, now=now)
    wrong_subnet = fact.model_copy(update={"subnet_id": "other-subnet"})
    with pytest.raises(TrustedMetadataError, match="another subnet"):
        sign_node_availability(producer, wrong_subnet, now=now)

    fresh = fact.model_copy(update={"observed_at": fact.observed_at + 1, "expires_at": fact.expires_at + 1})
    later = now + timedelta(seconds=1)
    new = sign_node_availability(producer, fresh, now=later)
    assert import_node_availability(receiver, pin, new, now=later) == fresh
    with pytest.raises(TrustedMetadataError, match="rollback or conflict"):
        import_node_availability(receiver, pin, signed, now=later)
    with pytest.raises(availability.NodeAvailabilityUnavailable, match="signed_node_availability_stale"):
        observe_signed_node_availability(receiver, pin, address, now=later + timedelta(seconds=31))

    keys = {role: MetadataSigner.generate(role) for role in producer.signers}
    producer.rotate_keys(keys, now=later)
    receiver.import_catalog(pin, producer.publish((), now=later), now=later)
    with pytest.raises(TrustedMetadataError, match="signature threshold|accepted metadata root"):
        observe_signed_node_availability(receiver, pin, address, now=later)
    renewed = fresh.model_copy(update={"observed_at": fresh.observed_at + 1, "expires_at": fresh.expires_at + 1})
    after_rotation = later + timedelta(seconds=1)
    assert import_node_availability(receiver, pin, sign_node_availability(producer, renewed, now=after_rotation),
                                    now=after_rotation) == renewed


def test_application_operator_rest_mcp_and_sdk_share_the_same_availability_cut(node_cut, monkeypatch):
    from adaos.apps.api import application_registry_projection as registry_api, server
    from adaos.services import agent_context, runtime_executor
    from adaos.services.root_mcp.applications_plane import contracts

    signer = MetadataSigner.generate("root")
    monkeypatch.setattr(opaque_cursor, "_signer", lambda: signer)
    monkeypatch.setattr(mcp_service, "append_audit_event", lambda *_: None)
    monkeypatch.setattr(agent_context, "get_ctx", lambda: node_cut.ctx)
    monkeypatch.setattr(server, "get_ctx", lambda: node_cut.ctx)
    monkeypatch.setattr(server, "invoke_root_mcp_tool", mcp_service.invoke_tool)
    monkeypatch.setattr(sdk, "_local_subnet_ref", lambda: "subnet:subnet-one")
    monkeypatch.setattr(sdk, "require_ctx", lambda *_: node_cut.ctx)
    capability_checks = []
    monkeypatch.setattr(sdk, "require_skill_capability", lambda _ctx, capability: capability_checks.append(capability))
    monkeypatch.setenv("ADAOS_TOKEN", "fixture-owner-only")

    async def dispatch(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(runtime_executor, "run_runtime_interactive", dispatch)
    client = TestClient(server.app)
    rest_api = FastAPI()
    rest_api.include_router(registry_api.router, prefix="/api/application-registry")
    rest_api.dependency_overrides[registry_api.get_ctx] = lambda: node_cut.ctx
    rest = TestClient(rest_api)
    headers = {"X-AdaOS-Token": "fixture-owner-only"}
    route = "/api/application-registry/applications/recipes/availability"
    tool = availability.NODE_AVAILABILITY_TOOL
    arguments = {"application_id": "recipes", "node_id": "node-one"}

    def call_http(tool_id, *, arguments, capability_profile, actor, **_kwargs):
        return client.post("/api/admin/root_mcp/call", headers=headers, json={
            "tool_id": tool_id, "arguments": arguments, "capability_profile": capability_profile, "actor": actor,
        })

    def sdk_transport(*args, **kwargs):
        reply = call_http(*args, **kwargs)
        assert reply.status_code == 200 and reply.headers["Cache-Control"] == "no-store"
        return reply.json()

    monkeypatch.setattr(sdk_root_mcp, "call_local_root_mcp_tool", sdk_transport)
    assert rest.get(route).status_code == 401
    http = rest.get(route, headers=headers)
    assert http.status_code == 200 and http.headers["Cache-Control"] == "no-store"
    assert call_http(tool, arguments=arguments, capability_profile="ApplicationsCatalogReader",
                     actor="skill:operator").status_code == 403
    issued = mcp_service.invoke_tool(tool, arguments=arguments, scope={"subnet_id": "wrong"}, actor="owner:fixture",
        auth_method="owner_token", auth_context={"method": "owner_token", "actor": "owner:fixture", "owner_id": "fixture"})
    assert issued.error.code == "forbidden" and issued.result is None
    observed = sdk.read_node_application_availability(**arguments)
    assert observed["ok"], observed
    assert capability_checks == [availability.NODE_AVAILABILITY_CAPABILITY]
    assert observed["result"]["observation"]["declared_delivery"] == http.json()["declared_delivery"]
    contract = next(contract for contract in contracts() if contract.id == tool)
    Draft202012Validator(contract.output_schema).validate(observed)
    cut = observed["result"]["registry"]["cut"]
    exact = sdk.read_node_application_availability(**arguments, read={"mode": "exact", "cut": cut})
    assert exact["result"]["registry"]["cut"] == cut
    installation = node_cut.store.get_installation("recipes")
    node_cut.store.save_installation(replace(installation, revision=2), expected_revision=1)
    changed = sdk.read_node_application_availability(**arguments, read={"mode": "exact", "cut": cut})
    assert changed["error"]["code"] == "registry_resync_required"

    opposite = "another-subnet"
    remote = availability.observe_node_application_availability(node_cut.ctx, "recipes").model_copy(
        update={"subnet_id": opposite, "node_id": "remote-node"},
    )
    remote_authority = TrustedMetadataAuthority(node_cut.store.state_dir.parent / "remote-issuer", publisher_ref="subnet:" + opposite)
    provider = ApplicationRegistryProjection(node_cut.store.state_dir).federation
    pin = remote_authority.signers["root"].key_id
    provider.import_catalog(pin, remote_authority.publish(()))
    import_node_availability(provider, pin, sign_node_availability(remote_authority, remote))
    portal_query = {"node_id": "remote-node", "metadata_root_key_id": pin}
    signed_http = rest.get(route, params=portal_query, headers=headers)
    assert signed_http.status_code == 200 and signed_http.json() == remote.model_dump(by_alias=True)
    signed_sdk = sdk.read_node_application_availability("recipes", **portal_query)
    assert signed_sdk["ok"], signed_sdk
    assert signed_sdk["result"]["observation"] == signed_http.json()
    Draft202012Validator(contract.output_schema).validate(signed_sdk)
