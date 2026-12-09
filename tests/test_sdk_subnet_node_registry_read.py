from types import SimpleNamespace

import pytest

from adaos.ports.resource_registry import (
    DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS,
    DEFAULT_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CUT_REF_LENGTH,
    MAX_REGISTRY_CUT_TOKEN_LENGTH,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_PAGE_ITEMS,
)
from adaos.services.policy.skill_capabilities import SkillCapabilityAdmissionError
from adaos.sdk import subnet_nodes
from adaos.sdk.core.exporter import export
from adaos.sdk.data import root_mcp


@pytest.fixture
def registry_sdk(monkeypatch):
    calls = []
    capabilities = []
    ctx = SimpleNamespace(
        skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="node_reader"))
    )
    monkeypatch.setattr(subnet_nodes, "require_ctx", lambda *_args: ctx)
    monkeypatch.setattr(
        subnet_nodes,
        "require_skill_capability",
        lambda _ctx, capability: capabilities.append(capability),
    )

    def call(tool_id, *, arguments, capability_profile, actor, **_kwargs):
        calls.append((tool_id, dict(arguments), capability_profile, actor))
        if tool_id == "subnet.nodes.list":
            return {
                "response": {
                    "ok": True,
                    "result": {
                        "nodes": [{"node_id": "member-a", "subnet_id": "alpha"}],
                        "page": {
                            "read_mode": arguments["read"]["mode"],
                            "cut": arguments["read"].get("cut")
                            or {
                                "authority_ref": "subnet:alpha",
                                "collection_ref": "subnet.nodes",
                                "token": "page-cut",
                            },
                        },
                    },
                }
            }
        if tool_id == "subnet.nodes.show":
            return {
                "response": {
                    "ok": False,
                    "error": {
                        "code": "registry_resync_required",
                        "message": "The node registry changed.",
                        "details": {
                            "read_status": "resync_required",
                            "reason_code": "registry_cut_mismatch",
                            "retryable": False,
                        },
                    },
                }
            }
        return {
            "response": {
                "ok": True,
                "result": {
                    "after": arguments["after"],
                    "next_cut": arguments["after"],
                    "changes": [],
                    "has_more": False,
                },
            }
        }

    monkeypatch.setattr(root_mcp, "call_local_root_mcp_tool", call)
    return calls, capabilities


def test_sdk_node_page_uses_subnet_profile_and_returns_owner_cut(registry_sdk):
    calls, capabilities = registry_sdk
    cut = {
        "authority_ref": "subnet:alpha",
        "collection_ref": "subnet.nodes",
        "token": "signed-subnet-cut",
    }

    response = subnet_nodes.read_subnet_node_catalog_page(
        limit=10,
        cursor="opaque-next-page",
        read={"mode": "at_least", "cut": cut},
    )

    assert response["ok"] is True
    assert response["result"]["page"]["cut"] == cut
    assert calls == [
        (
            "subnet.nodes.list",
            {"read": {"mode": "at_least", "cut": cut}, "limit": 10, "cursor": "opaque-next-page"},
            "SubnetObserver",
            "skill:node_reader",
        )
    ]
    assert capabilities == ["subnet.nodes.read"]


def test_sdk_node_entry_preserves_root_resync_error(registry_sdk):
    calls, capabilities = registry_sdk

    response = subnet_nodes.read_subnet_node_catalog_entry(
        "member-a",
        read={
            "mode": "exact",
            "cut": {
                "authority_ref": "subnet:alpha",
                "collection_ref": "subnet.nodes",
                "token": "old-cut",
            },
        },
    )

    assert response["ok"] is False
    assert response["error"]["code"] == "registry_resync_required"
    assert response["error"]["details"] == {
        "read_status": "resync_required",
        "reason_code": "registry_cut_mismatch",
        "retryable": False,
    }
    assert calls[0][0] == "subnet.nodes.show"
    assert calls[0][2:] == ("SubnetObserver", "skill:node_reader")
    assert capabilities == ["subnet.nodes.read"]


def test_sdk_node_changes_validates_and_forwards_opaque_after_cut(registry_sdk):
    calls, capabilities = registry_sdk
    cut = {
        "authority_ref": "subnet:alpha",
        "collection_ref": "subnet.nodes",
        "token": "current-cut",
    }

    response = subnet_nodes.read_subnet_node_changes(cut, limit=50)

    assert response["ok"] is True
    assert response["result"]["after"] == cut
    assert calls[0][:3] == (
        "subnet.nodes.changes",
        {"after": cut, "limit": 50},
        "SubnetObserver",
    )
    assert capabilities == ["subnet.nodes.read"]


@pytest.mark.parametrize(
    ("reader", "kwargs", "message"),
    [
        (subnet_nodes.read_subnet_node_catalog_page, {"limit": 0}, "limit"),
        (
            subnet_nodes.read_subnet_node_catalog_page,
            {"cursor": "x" * (MAX_REGISTRY_CURSOR_LENGTH + 1)},
            "cursor",
        ),
        (subnet_nodes.read_subnet_node_catalog_entry, {"node_id": " "}, "node_id"),
        (
            subnet_nodes.read_subnet_node_changes,
            {
                "after": {
                    "authority_ref": "subnet:alpha",
                    "collection_ref": "subnet.nodes",
                    "token": "cut",
                },
                "limit": 1001,
            },
            "limit",
        ),
    ],
)
def test_sdk_node_registry_rejects_invalid_bounds_before_bridge(
    registry_sdk, reader, kwargs, message
):
    calls, _capabilities = registry_sdk
    kwargs = dict(kwargs)

    with pytest.raises(ValueError, match=message):
        if reader is subnet_nodes.read_subnet_node_catalog_entry:
            reader(kwargs.pop("node_id"))
        elif reader is subnet_nodes.read_subnet_node_changes:
            after = kwargs.pop("after")
            reader(after, **kwargs)
        else:
            reader(**kwargs)

    assert calls == []


def test_sdk_node_registry_rejects_undeclared_skill_capability_before_bridge(
    monkeypatch, tmp_path
):
    skill_root = tmp_path / "node_reader"
    skill_root.mkdir()
    (skill_root / "skill.yaml").write_text(
        "name: node_reader\ncapabilities:\n  - applications.read\n",
        encoding="utf-8",
    )
    context = SimpleNamespace(
        skill_ctx=SimpleNamespace(
            get=lambda: SimpleNamespace(name="node_reader", path=skill_root)
        ),
        paths=SimpleNamespace(state_dir=lambda: tmp_path / "state"),
    )
    calls = []
    monkeypatch.setattr(subnet_nodes, "require_ctx", lambda *_args: context)
    monkeypatch.setattr(
        root_mcp,
        "call_local_root_mcp_tool",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    with pytest.raises(SkillCapabilityAdmissionError, match="subnet.nodes.read"):
        subnet_nodes.read_subnet_node_catalog_page(limit=1)

    assert calls == []


def test_sdk_node_contract_exports_exact_cut_and_bounded_result_shapes():
    metadata = export(level="std", query="subnet node descriptor page", limit=100)
    tools = {
        item["name"]: item
        for item in metadata["tools"]
        if "read_subnet_node" in item["name"]
    }
    page = tools["adaos.sdk.subnet_nodes.read_subnet_node_catalog_page"]
    error_details = page["output_schema"]["properties"]["error"]["properties"][
        "details"
    ]
    reason_schema = error_details["properties"]["reason_code"]
    assert reason_schema["maxLength"] == 100
    assert {variant.get("type") for variant in reason_schema["anyOf"]} == {
        "string", "null"
    }
    assert error_details["properties"]["read_status"]["enum"] == [
        "stale", "partial", "unknown", "unavailable", "invalid", "not_found",
        "denied", "unsupported", "resync_required",
    ]
    assert error_details["properties"]["retryable"]["type"] == "boolean"
    assert page["input_schema"]["properties"]["limit"]["default"] == DEFAULT_REGISTRY_PAGE_ITEMS
    assert page["input_schema"]["properties"]["cursor"]["maxLength"] == MAX_REGISTRY_CURSOR_LENGTH
    read_schema = page["input_schema"]["properties"]["read"]

    assert read_schema["properties"]["cut"]["required"] == [
        "authority_ref",
        "collection_ref",
        "token",
    ]
    assert read_schema["properties"]["cut"]["properties"]["authority_ref"][
        "maxLength"
    ] == MAX_REGISTRY_CUT_REF_LENGTH
    assert read_schema["properties"]["cut"]["properties"]["token"][
        "maxLength"
    ] == MAX_REGISTRY_CUT_TOKEN_LENGTH
    assert page["output_schema"]["properties"]["result"]["properties"][
        "nodes"
    ]["maxItems"] == MAX_REGISTRY_PAGE_ITEMS
    node_schema = page["output_schema"]["properties"]["result"]["properties"][
        "nodes"
    ]["items"]
    assert node_schema["properties"]["node_id"]["maxLength"] == 300
    assert node_schema["properties"]["subnet_id"]["maxLength"] == 128
    page_schema = page["output_schema"]["properties"]["result"]["properties"][
        "page"
    ]["properties"]
    assert page_schema["next_cursor"]["maxLength"] == MAX_REGISTRY_CURSOR_LENGTH
    assert page_schema["limit"]["minimum"] == 1
    assert page_schema["limit"]["maximum"] == MAX_REGISTRY_PAGE_ITEMS
    assert page_schema["returned"]["maximum"] == MAX_REGISTRY_PAGE_ITEMS
    assert page["input_schema"]["properties"]["limit"]["minimum"] == 1
    assert page["input_schema"]["properties"]["limit"]["maximum"] == MAX_REGISTRY_PAGE_ITEMS

    entry = tools["adaos.sdk.subnet_nodes.read_subnet_node_catalog_entry"]
    assert entry["input_schema"]["properties"]["node_id"]["minLength"] == 1
    assert entry["input_schema"]["properties"]["node_id"]["maxLength"] == 300

    changes = tools["adaos.sdk.subnet_nodes.read_subnet_node_changes"]
    assert changes["input_schema"]["properties"]["after"]["required"] == [
        "authority_ref",
        "collection_ref",
        "token",
    ]
    assert changes["output_schema"]["properties"]["result"]["properties"][
        "changes"
    ]["maxItems"] == MAX_REGISTRY_CHANGE_BATCH_ITEMS
    revision_schema = changes["output_schema"]["properties"]["result"]["properties"][
        "changes"
    ]["items"]["properties"]["revision"]
    assert revision_schema["minimum"] == 1
    assert changes["input_schema"]["properties"]["limit"]["minimum"] == 1
    assert changes["input_schema"]["properties"]["limit"]["maximum"] == MAX_REGISTRY_CHANGE_BATCH_ITEMS
    assert changes["input_schema"]["properties"]["limit"]["default"] == DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS
    assert page["contract"]["capabilities"] == ["subnet.nodes.read"]
