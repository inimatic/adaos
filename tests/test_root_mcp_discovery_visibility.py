from __future__ import annotations

import pytest

from adaos.services.root_mcp.service import (
    _handle_get_plane,
    _handle_list_contracts,
    _handle_list_planes,
)


def _arguments(capabilities: list[str]) -> dict:
    return {
        "_mcp_context": {
            "actor": "mcp_access_token:limited",
            "auth_method": "mcp_access_token",
            "auth_context": {"capabilities": capabilities},
            "scope": {},
        }
    }


def bridge_through_fixture_http(client, monkeypatch):
    """Keep real MCP client argument/header adaptation and actual Root ingress."""
    from adaos.services.root_mcp import codex_bridge as bridge
    from adaos.services.root_mcp.client import RootMcpClient

    calls = []
    class FixtureRootHttp:
        def __init__(self, config):
            self.config = config
        def request(self, method, path, **kwargs):
            calls.append((method, path, kwargs.get("json")))
            response = client.request(method, path, headers=self.config.headers(), **kwargs)
            assert response.status_code == 200, response.text
            return response.json()
    def actual_client(instance):
        config = instance.profile.client_config()
        return RootMcpClient(config=config, http=FixtureRootHttp(config))
    monkeypatch.setattr(bridge.CodexRootMcpBridge, "_client", actual_client)
    return calls


def test_contract_discovery_filters_by_current_capability_grants() -> None:
    visible = _handle_list_contracts(
        _arguments(["development.read.contracts"]), dry_run=True
    )
    visible_ids = {item["id"] for item in visible["contracts"]}
    assert "development.list_contracts" in visible_ids
    assert "subnet.nodes.list" not in visible_ids
    assert visible["total_count"] == len(visible_ids)

    with_subnet = _handle_list_contracts(
        _arguments(["development.read.contracts", "subnet.nodes.read"]),
        dry_run=True,
    )
    assert "subnet.nodes.list" in {item["id"] for item in with_subnet["contracts"]}


def test_plane_discovery_hides_planes_without_visible_contracts() -> None:
    visible = _handle_list_planes(
        _arguments(["development.read.descriptors"]), dry_run=True
    )
    assert "subnet_nodes" not in {item["plane_id"] for item in visible["planes"]}

    with_subnet = _handle_list_planes(
        _arguments(["development.read.descriptors", "subnet.nodes.read"]),
        dry_run=True,
    )
    assert "subnet_nodes" in {item["plane_id"] for item in with_subnet["planes"]}


def test_current_target_contract_discovery_reuses_scope_policy_and_one_owner_cut(monkeypatch):
    from dataclasses import replace
    from adaos.services.root_mcp import policy, service
    from adaos.services.root_mcp.model import RootMcpManagedTarget
    from adaos.services.root_mcp_errors import RootMcpToolError

    target = RootMcpManagedTarget(target_id="hub:fixture-a", title="A", kind="hub",
        environment="test", subnet_id="subnet-a", zone="lab-a",
        operational_surface={"published_by": "skill:infra_access_skill", "enabled": True,
            "capabilities": ["hub.get_status", "hub.memory.get_status"], "execution_mode": "reported_only"})
    caps = ["development.read.contracts", "development.read.descriptors",
            "hub.get_status", "hub.memory.get_status", "hub.get_runtime_summary"]
    context = {"capabilities": caps, "allowed_target_ids": [target.target_id]}
    options = {"actor": "mcp:fixture", "auth_method": "mcp_access_token", "auth_context": context,
               "scope": {"subnet_id": "subnet-a", "zone": "lab-a"}}
    reads = []
    def observe(identity):
        reads.append(identity)
        assert identity == target.target_id
        return target
    monkeypatch.setattr(policy, "get_managed_target", observe)
    # Compare with the existing invocation policy on each actual target-
    # addressed contract, not a new visibility permission vocabulary.
    expected = [contract.id for contract in service.list_tool_contracts()
        if policy.evaluate_tool_access(contract, arguments={"target_id": target.target_id}
            if service._target_addressed_contract(contract) else {}, **options).allowed]
    reads.clear()
    actual = service.visible_tool_contracts(target_id=target.target_id, **options)
    assert [contract.id for contract in actual] == expected
    assert reads == [target.target_id, target.target_id]
    reads.clear()
    assert [contract.id for contract in service.visible_tool_contracts(**options)] == expected
    assert reads == [target.target_id, target.target_id]
    assert {"hub.get_status", "hub.memory.get_status"} <= set(expected)
    assert "hub.get_runtime_summary" not in expected
    # More than one allowed target is not a selection, and a future Builder
    # task target is an argument restriction rather than current placement.
    reads.clear()
    for unresolved in ({**context, "allowed_target_ids": [target.target_id, "hub:other"]},
                       {**context, "method": "skill_factory_task_lease"}):
        assert not service.discovery_scope_profile(None, options["scope"], unresolved)
        service.visible_tool_contracts(**{**options, "auth_context": unresolved})
        assert reads == []
    task = {**options, "auth_context": {**context, "method": "skill_factory_task_lease"}}
    assert [contract.id for contract in service.visible_tool_contracts(target_id=target.target_id, **task)] == expected
    reads.clear()
    with pytest.raises(RootMcpToolError) as denied:
        service.visible_tool_contracts(target_id="hub:outside", **options)
    assert denied.value.code == "target_forbidden" and reads == []
    changed = replace(target, operational_surface={**target.operational_surface, "enabled": False})
    def change_after_first(identity):
        reads.append(identity)
        return target if len(reads) == 1 else changed
    monkeypatch.setattr(policy, "get_managed_target", change_after_first)
    with pytest.raises(RootMcpToolError) as stale:
        service.visible_tool_contracts(target_id=target.target_id, **options)
    assert stale.value.code == "target_discovery_changed" and reads == [target.target_id] * 2


def test_actual_root_target_discovery_has_one_visible_plane_and_descriptor_scope(tmp_path, monkeypatch):
    from adaos.services.root_mcp import policy, registry, targets, tokens
    from adaos.services.root_mcp import codex_bridge as bridge
    from adaos.services.root_mcp.service import get_tool_contract
    from adaos.apps.api import root_endpoints
    from jsonschema import Draft202012Validator
    from test_root_mcp_foundation import _make_client

    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-discovery-fixture")
    monkeypatch.setattr(targets, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(tokens, "_tokens_path", lambda: tmp_path / "access_tokens.json")
    client = _make_client()
    owner = {"X-Owner-Token": "owner-discovery-fixture"}
    ids = ("hub:discovery-a", "hub:discovery-b")
    def register(identity, *, memory):
        surface = ["hub.get_status"] + (["hub.memory.get_status"] if memory else [])
        response = client.post("/v1/root/mcp/targets", headers=owner, json={
            "target_id": identity, "title": identity, "kind": "hub", "environment": "test",
            "status": "online", "subnet_id": "subnet:discovery", "zone": "lab",
            "operational_surface": {"published_by": "skill:infra_access_skill", "enabled": True,
                "capabilities": surface, "execution_mode": "reported_only"},
        })
        assert response.status_code == 200, response.text
    register(ids[0], memory=True)
    register(ids[1], memory=False)
    capabilities = ["development.read.foundation", "development.read.contracts", "development.read.descriptors",
                    "operations.read.contracts", "hub.get_status", "hub.memory.get_status"]
    headers = []
    token_ids = []
    for identity in ids:
        issued = client.post("/v1/root/mcp/access-tokens", headers=owner, json={
            "audience": "fixture-discovery", "target_id": identity, "capabilities": capabilities,
        })
        assert issued.status_code == 200, issued.text
        body = issued.json()["token"]
        token_ids.append(body["token_id"])
        headers.append({"Authorization": f"Bearer {body['access_token']}"})
    # Scoped reads must never load/store the portable/global snapshot for
    # their conditional or delta delivery.
    original_store, original_load = registry._store_descriptor_snapshot, registry._load_descriptor_snapshot
    def no_plane_store(descriptor_id, *args, **kwargs):
        assert descriptor_id != "mcp_plane_registry"
        return original_store(descriptor_id, *args, **kwargs)
    def no_plane_load(descriptor_id, *args, **kwargs):
        assert descriptor_id != "mcp_plane_registry"
        return original_load(descriptor_id, *args, **kwargs)
    monkeypatch.setattr(registry, "_store_descriptor_snapshot", no_plane_store)
    monkeypatch.setattr(registry, "_load_descriptor_snapshot", no_plane_load)
    descriptors = []
    contracts_by_target = []
    alias_lists = []
    def list_aliases(auth):
        result = client.post("/v1/root/mcp", headers=auth, json={
            "jsonrpc": "2.0", "id": "fixture-tools", "method": "tools/list", "params": {},
        })
        assert result.status_code == 200 and "result" in result.json(), result.text
        return result.json()["result"]["tools"]
    for identity, auth in zip(ids, headers):
        params = {"target_id": identity}
        contracts = client.get("/v1/root/mcp/contracts", headers=auth, params=params)
        assert contracts.status_code == 200, contracts.text
        payload = contracts.json()
        implicit = client.get("/v1/root/mcp/contracts", headers=auth)
        assert implicit.status_code == 200 and implicit.json()["contracts"] == payload["contracts"]
        assert implicit.json()["discovery_scope"] == payload["discovery_scope"]
        contracts_by_target.append({item["id"] for item in payload["contracts"]})
        assert payload["discovery_scope"]["target_id"] == identity
        assert payload["discovery_scope"]["execution_authority"] is False
        plane_call = client.post("/v1/root/mcp/call", headers=auth, json={
            "tool_id": "development.list_planes", "arguments": params,
        })
        assert plane_call.status_code == 200, plane_call.text
        envelope = plane_call.json()["response"]
        assert envelope["ok"], envelope
        Draft202012Validator(get_tool_contract("development.list_planes").output_schema).validate(envelope)
        assert envelope["result"]["page"]["has_more"] is False
        catalog = {key: value for key, value in envelope["result"].items() if key != "page"}
        ops = client.post("/v1/root/mcp/call", headers=auth, json={
            "tool_id": "operations.list_contracts", "arguments": params,
        }).json()["response"]
        assert ops["ok"] and ops["result"]["page"]["has_more"] is False
        Draft202012Validator(get_tool_contract("operations.list_contracts").output_schema).validate(ops)
        assert ops["result"]["discovery_scope"] == payload["discovery_scope"]
        assert {item["id"] for item in ops["result"]["contracts"]} == {
            item["id"] for item in payload["contracts"] if item["surface"] == "operations"}
        assert "target_surface_capabilities" not in envelope["meta"]
        assert "target_surface_capabilities" not in ops["meta"]
        foundation = client.get("/v1/root/mcp/foundation", headers=auth, params=params)
        assert foundation.status_code == 200, foundation.text
        summary = foundation.json()["foundation"]
        assert summary["planes"] == {plane["plane_id"]: plane for plane in catalog["planes"]}
        assert summary["tool_contract_count"] == len(payload["contracts"])
        descriptor = client.get("/v1/root/mcp/descriptors/mcp_plane_registry", headers=auth, params=params)
        assert descriptor.status_code == 200, descriptor.text
        scoped = descriptor.json()["descriptor"]
        assert scoped["payload"] == catalog
        assert scoped["delivery"]["cache"] == "current-scope" and not scoped["cache"]["enabled"]
        descriptors.append(scoped)
        # The actual LLM-facing JSON-RPC bridge is a projection of the same
        # contract set, not another grant or a portable list of every alias.
        reads = []
        observe = policy.get_managed_target
        with monkeypatch.context() as patch:
            def counted(target):
                reads.append(target)
                return observe(target)
            patch.setattr(policy, "get_managed_target", counted)
            aliases = list_aliases(auth)
        assert reads == [identity, identity]
        names = {item["name"] for item in aliases}
        assert names == {name for name, contract in bridge._ROOT_CONTRACT_ALIASES.items()
                         if contract in contracts_by_target[-1]}
        assert "foundation" in names and "get_status" in names
        assert not {"recent_audit", "run_healthchecks", "get_logs", "get_subnet_info"} & names
        status = next(item for item in aliases if item["name"] == "get_status")
        assert "target_id" not in status["inputSchema"]["required"]
        alias_lists.append(names)
    assert "hub.memory.get_status" in contracts_by_target[0] and "hub.memory.get_status" not in contracts_by_target[1]
    assert "hub.get_status" in contracts_by_target[0] & contracts_by_target[1]
    assert "profile_ops" in {item["plane_id"] for item in descriptors[0]["payload"]["planes"]}
    assert "profile_ops" not in {item["plane_id"] for item in descriptors[1]["payload"]["planes"]}
    assert descriptors[0]["etag"] != descriptors[1]["etag"]
    assert "get_profileops_status" in alias_lists[0] and "get_profileops_status" not in alias_lists[1]
    # Multi-target bearer has a scope restriction, no first-target default.
    multiple = client.post("/v1/root/mcp/access-tokens", headers=owner, json={
        "audience": "fixture-discovery", "target_ids": list(ids), "capabilities": capabilities,
    })
    assert multiple.status_code == 200
    multi_headers = {"Authorization": f"Bearer {multiple.json()['token']['access_token']}"}
    multi_status = next(item for item in list_aliases(multi_headers) if item["name"] == "get_status")
    assert "target_id" in multi_status["inputSchema"]["required"]
    # A known admitted read uses its existing Root client/dispatcher once,
    # with no mandatory discovery. Use in-process HTTP transport to reach the
    # same authenticated endpoints instead of network traffic to a real hub.
    with monkeypatch.context() as patch:
        calls = bridge_through_fixture_http(client, patch)
        patch.setattr(root_endpoints, "visible_tool_contracts",
                      lambda **_: pytest.fail("known admitted operation required discovery"))
        result = client.post("/v1/root/mcp", headers=headers[1], json={
            "jsonrpc": "2.0", "id": "fixture-status", "method": "tools/call",
            "params": {"name": "get_status", "arguments": {}},
        })
        assert result.status_code == 200
        structured = result.json()["result"]["structuredContent"]
        assert structured["response"]["ok"]
        assert structured["response"]["result"]["target"]["target_id"] == ids[1]
    assert len(calls) == 1 and calls[0][1] == "/v1/root/mcp/call"
    assert calls[0][2]["tool_id"] == "hub.get_status"
    assert calls[0][2]["arguments"] == {"target_id": ids[1]}
    # Exact target cross-scope request is refused before native lookup.
    with monkeypatch.context() as patch:
        patch.setattr(policy, "get_managed_target", lambda *_: pytest.fail("forbidden target was hydrated"))
        denied = client.get("/v1/root/mcp/contracts", headers=headers[0], params={"target_id": ids[1]})
        assert denied.status_code == 403 and denied.json()["detail"]["code"] == "target_forbidden"
    same = client.get("/v1/root/mcp/descriptors/mcp_plane_registry", headers=headers[0],
                      params={"target_id": ids[0], "if_none_match": descriptors[0]["etag"]})
    assert same.json()["descriptor"]["delivery"]["mode"] == "not_modified"
    switched = client.get("/v1/root/mcp/descriptors/mcp_plane_registry", headers=headers[1],
                          params={"target_id": ids[1], "since_digest": descriptors[0]["etag"]})
    current = switched.json()["descriptor"]
    assert current["delivery"]["mode"] == "full" and current["delivery"]["reset_required"] is True
    assert current["payload"] == descriptors[1]["payload"]
    register(ids[0], memory=False)
    changed = client.get("/v1/root/mcp/descriptors/mcp_plane_registry", headers=headers[0],
                         params={"target_id": ids[0], "if_none_match": descriptors[0]["etag"]})
    assert changed.json()["descriptor"]["delivery"]["mode"] == "full"
    assert changed.json()["descriptor"]["etag"] != descriptors[0]["etag"]
    assert "profile_ops" not in {item["plane_id"] for item in changed.json()["descriptor"]["payload"]["planes"]}
    assert "get_profileops_status" not in {item["name"] for item in list_aliases(headers[0])}
    revoked = client.post(f"/v1/root/mcp/access-tokens/{token_ids[0]}/revoke", headers=owner, json={"reason": "fixture"})
    assert revoked.status_code == 200
    denied = client.get("/v1/root/mcp/contracts", headers=headers[0], params={"target_id": ids[0]})
    assert denied.status_code in {401, 403}


def test_registry_profile_discovery_is_typed_owner_specific_and_shared_with_sdk() -> None:
    from jsonschema import validate
    from adaos.sdk import applications, subnet_nodes
    from adaos.services.applications.registry_read import application_registry_read_profile
    from adaos.services.registry.subnet_node_registry_read import subnet_node_registry_read_profile
    from adaos.services.root_mcp.registry_read_schema import registry_read_profile_schema
    from adaos.services.root_mcp.service import _mcp_plane_item_schema, _mcp_tool_contract_schema, get_tool_contract

    cases = (
        ("applications", "applications.read", application_registry_read_profile(),
         ("applications.list", "applications.show", "applications.changes"),
         (applications.read_application_catalog_page, applications.read_application_catalog_entry,
          applications.read_application_catalog_change_snapshot, applications.read_application_catalog_changes)),
        ("subnet_nodes", "subnet.nodes.read", subnet_node_registry_read_profile(),
         ("subnet.nodes.list", "subnet.nodes.show", "subnet.nodes.changes"),
         (subnet_nodes.read_subnet_node_catalog_page, subnet_nodes.read_subnet_node_catalog_entry,
          subnet_nodes.read_subnet_node_changes)),
    )
    for plane_id, capability, profile, tool_ids, functions in cases:
        args = {**_arguments(["development.read.descriptors", capability]), "plane_id": plane_id}
        plane = _handle_get_plane(args, dry_run=True)["plane"]
        assert plane["registry_read_profile"] == profile
        validate(plane, _mcp_plane_item_schema())
        validate(profile, registry_read_profile_schema())
        assert profile["required_capability"] == capability and profile["entitlement"] is False
        assert profile["authority_routing"] == "local_only" and profile["retained_snapshots"] is False
        assert profile["changes"]["filtered"] is False and "last_known" not in profile["read_modes"]
        for tool_id in tool_ids:
            contract = get_tool_contract(tool_id).to_dict()
            assert contract["metadata"]["registry_read_profile"] == profile
            validate(contract, _mcp_tool_contract_schema())
        for fn in functions:
            assert fn.__adaos_public_contract__["runtime_support"]["registry_read_profile"] == profile
    assert cases[0][2]["changes"]["collection_ref"] == "applications:aggregate_catalog"
    assert cases[0][2]["page"]["collection_ref"] == "applications:catalog"
    assert cases[1][2]["explicit_subnet_scope"] is True
    assert "capacity" in cases[1][2]["cut_excludes"]


def test_root_contract_http_endpoint_uses_verified_grants(monkeypatch) -> None:
    import asyncio
    import sys
    import types

    sys.modules.setdefault("y_py", types.ModuleType("y_py"))
    from adaos.apps.api import root_endpoints

    auth = {
        "actor": "mcp_access_token:limited",
        "method": "mcp_access_token",
        "capabilities": ["development.read.contracts"],
    }
    monkeypatch.setattr(root_endpoints, "_require_root_access_auth", lambda **_kwargs: auth)
    monkeypatch.setattr(root_endpoints, "_effective_mcp_scope", lambda **_kwargs: {})
    response = asyncio.run(
        root_endpoints.root_mcp_contracts(
            surface=None,
            plane_id=None,
            authorization="Bearer fixture",
            owner_token=None,
            subnet_id=None,
            zone=None,
        )
    )
    ids = {item["id"] for item in response["contracts"]}
    assert "development.list_contracts" in ids
    assert "subnet.nodes.list" not in ids


def test_get_plane_does_not_disclose_a_plane_without_visible_contracts() -> None:
    with pytest.raises(KeyError):
        _handle_get_plane(
            {**_arguments(["development.read.descriptors"]), "plane_id": "subnet_nodes"},
            dry_run=True,
        )


def test_non_hub_target_access_decision_is_evaluable(monkeypatch) -> None:
    from adaos.services.root_mcp import policy
    from adaos.services.root_mcp.model import RootMcpManagedTarget, RootMcpSurface, RootMcpToolContract

    contract = RootMcpToolContract(
        id="target.read",
        title="Target read",
        surface=RootMcpSurface.OPERATIONS,
        summary="Target-scoped fixture.",
        input_schema={"type": "object", "properties": {"target_id": {"type": "string"}}, "required": ["target_id"]},
        required_capability="target.read",
    )
    def target(target_id: str):
        subnet = "subnet-a" if target_id == "target:allowed" else "subnet-b"
        return RootMcpManagedTarget(
            target_id=target_id,
            title=target_id,
            kind="test",
            environment="test",
            subnet_id=subnet,
        )

    monkeypatch.setattr(policy, "get_managed_target", target)
    admitted = policy.evaluate_tool_access(
        contract,
        arguments={"target_id": "target:allowed"},
        actor="mcp_access_token:limited",
        auth_method="mcp_access_token",
        auth_context={"capabilities": ["target.read"], "allowed_target_ids": ["target:allowed"]},
        scope={"subnet_id": "subnet-a"},
    )
    assert admitted.allowed

    denied = policy.evaluate_tool_access(
        contract,
        arguments={"target_id": "target:outside"},
        actor="mcp_access_token:limited",
        auth_method="mcp_access_token",
        auth_context={"capabilities": ["target.read"], "allowed_target_ids": ["target:outside"]},
        scope={"subnet_id": "subnet-a"},
    )
    assert not denied.allowed
