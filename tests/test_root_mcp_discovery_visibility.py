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
