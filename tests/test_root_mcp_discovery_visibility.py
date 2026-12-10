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
