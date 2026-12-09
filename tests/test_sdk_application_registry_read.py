from types import SimpleNamespace

import pytest

from adaos.ports.resource_registry import (
    MAX_REGISTRY_CUT_REF_LENGTH,
    MAX_REGISTRY_CUT_TOKEN_LENGTH,
)
from adaos.sdk import applications
from adaos.sdk.core.exporter import export
from adaos.sdk.data import root_mcp


@pytest.fixture
def registry_sdk(monkeypatch):
    calls = []
    capabilities = []
    ctx = SimpleNamespace(
        skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="mail_reader"))
    )

    monkeypatch.setattr(applications, "require_ctx", lambda *_args: ctx)
    monkeypatch.setattr(
        applications,
        "require_skill_capability",
        lambda _ctx, capability: capabilities.append(capability),
    )

    def call(tool_id, *, arguments, capability_profile, actor, **_kwargs):
        calls.append((tool_id, arguments, capability_profile, actor))
        if tool_id == "applications.list":
            return {
                "response": {
                    "ok": True,
                    "result": {
                        "applications": [{"application": {"application_id": "one"}}],
                        "page": {"read_mode": "at_least", "cut": arguments["read"]["cut"]},
                    },
                }
            }
        return {
            "response": {
                "ok": False,
                "error": {
                    "code": "registry_resync_required",
                    "details": {"read_status": "resync_required"},
                },
            }
        }

    monkeypatch.setattr(root_mcp, "call_local_root_mcp_tool", call)
    return calls, capabilities


def test_sdk_catalog_page_uses_root_read_contract_and_returns_cut(registry_sdk):
    calls, capabilities = registry_sdk
    cut = {
        "authority_ref": "subnet:local",
        "collection_ref": "applications:catalog",
        "token": "signed-cut-token",
    }

    response = applications.read_application_catalog_page(
        limit=20,
        include_projects=True,
        read={"mode": "at_least", "cut": cut},
    )

    assert response["ok"] is True
    assert response["result"]["page"]["cut"] == cut
    assert calls == [
        (
            "applications.list",
            {
                "view": "summary",
                "read": {"mode": "at_least", "cut": cut},
                "installed_only": False,
                "catalog_only": False,
                "available_only": False,
                "include_projects": True,
                "limit": 20,
                "offset": 0,
            },
            "ApplicationsCatalogReader",
            "skill:mail_reader",
        )
    ]
    assert capabilities == ["applications.read"]


def test_sdk_catalog_entry_preserves_root_resync_error(registry_sdk):
    calls, capabilities = registry_sdk

    response = applications.read_application_catalog_entry(
        "one", read={"mode": "exact", "cut": {
            "authority_ref": "subnet:local",
            "collection_ref": "applications:catalog",
            "token": "old-cut-token",
        }}
    )

    assert response["ok"] is False
    assert response["error"]["code"] == "registry_resync_required"
    assert calls[0][0] == "applications.show"
    assert calls[0][1] == {
        "application_id": "one",
        "view": "summary",
        "read": {
            "mode": "exact",
            "cut": {
                "authority_ref": "subnet:local",
                "collection_ref": "applications:catalog",
                "token": "old-cut-token",
            },
        },
    }
    assert calls[0][2:] == ("ApplicationsCatalogReader", "skill:mail_reader")
    assert capabilities == ["applications.read"]


def test_sdk_registry_rejects_malformed_constraint_before_root_call(registry_sdk):
    calls, _capabilities = registry_sdk

    with pytest.raises(ValueError, match="registry read constraint"):
        applications.read_application_catalog_page(read=[])

    assert calls == []


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"limit": 0}, "limit"),
        ({"limit": 101}, "limit"),
        ({"offset": -1}, "offset"),
        ({"offset": 2**63 - 101}, "offset"),
        ({"owner_application_id": " "}, "owner_application_id"),
        ({"owner_application_id": "a" * 129}, "owner_application_id"),
        ({"query": "q" * 201}, "query"),
        ({"cursor": "c" * 4097}, "cursor"),
    ],
)
def test_sdk_catalog_page_rejects_out_of_range_inputs_before_root_call(
    registry_sdk, kwargs, message
):
    calls, _capabilities = registry_sdk

    with pytest.raises(ValueError, match=message):
        applications.read_application_catalog_page(**kwargs)

    assert calls == []


def test_sdk_catalog_entry_rejects_out_of_range_id_before_root_call(registry_sdk):
    calls, _capabilities = registry_sdk

    with pytest.raises(ValueError, match="application_id"):
        applications.read_application_catalog_entry("a" * 129)

    assert calls == []


def test_sdk_registry_requires_an_active_skill_identity(monkeypatch, registry_sdk):
    calls, _capabilities = registry_sdk
    ctx = SimpleNamespace(
        skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name=""))
    )
    monkeypatch.setattr(applications, "require_ctx", lambda *_args: ctx)

    with pytest.raises(PermissionError, match="active skill caller"):
        applications.read_application_catalog_page()

    assert calls == []


def test_sdk_registry_read_contract_exports_cut_and_resync_shapes():
    metadata = export(level="std", query="application catalog registry page", limit=100)
    tools = {
        item["name"]: item
        for item in metadata["tools"]
        if "read_application_catalog" in item["name"]
    }
    page = tools["adaos.sdk.applications.read_application_catalog_page"]

    read_schema = page["input_schema"]["properties"]["read"]
    assert read_schema["type"] == "object"
    assert read_schema["properties"]["mode"]["enum"] == [
        "current", "at_least", "exact", "last_known"
    ]
    assert read_schema["properties"]["cut"]["required"] == [
        "authority_ref", "collection_ref", "token"
    ]
    assert read_schema["default"] == {"mode": "current"}
    assert read_schema["properties"]["cut"]["properties"]["authority_ref"][
        "maxLength"
    ] == MAX_REGISTRY_CUT_REF_LENGTH
    assert read_schema["properties"]["cut"]["properties"]["token"][
        "maxLength"
    ] == MAX_REGISTRY_CUT_TOKEN_LENGTH
    assert page["output_schema"]["required"] == ["ok"]
    assert {
        "request_id", "trace_id", "tool_id", "surface", "status", "dry_run",
        "audit_event_id", "meta",
    } <= set(page["output_schema"]["properties"])
    result_schema = page["output_schema"]["properties"]["result"]
    page_schema = result_schema["properties"]["page"]
    assert {"read_mode", "cut", "next_cursor"} <= set(page_schema["properties"])
    error_schema = page["output_schema"]["properties"]["error"]
    assert error_schema["required"] == ["code", "message"]
    assert set(page["contract"]["errors"]) >= {
        "invalid_request",
        "application_registry_unavailable",
        "registry_resync_required",
    }


def test_sdk_application_read_bounds_match_root_mcp_contracts():
    from adaos.services.root_mcp.applications_plane import contracts as root_contracts

    def string_constraints(schema):
        if schema.get("type") == "string":
            return {key: schema[key] for key in ("minLength", "maxLength") if key in schema}
        if isinstance(schema.get("type"), list) and "string" in schema["type"]:
            return {key: schema[key] for key in ("minLength", "maxLength") if key in schema}
        for variant in schema.get("anyOf", ()):
            if not isinstance(variant, dict):
                continue
            result = string_constraints(variant)
            if result:
                return result
        return {}

    sdk_tools = {
        item["name"]: item
        for item in export(level="std", query="application catalog registry page", limit=100)["tools"]
    }
    root = {item.id: item for item in root_contracts()}
    sdk_page = sdk_tools["adaos.sdk.applications.read_application_catalog_page"]
    sdk_entry = sdk_tools["adaos.sdk.applications.read_application_catalog_entry"]
    root_list = root["applications.list"]
    root_show = root["applications.show"]

    for field in ("limit", "offset", "cursor", "owner_application_id", "query"):
        sdk_bounds = sdk_page["input_schema"]["properties"].get(field, {})
        root_bounds = root_list.input_schema["properties"].get(field, {})
        for constraint in ("minimum", "maximum"):
            if constraint in root_bounds:
                assert sdk_bounds[constraint] == root_bounds[constraint]
        assert string_constraints(sdk_bounds) == string_constraints(root_bounds)

    assert sdk_entry["input_schema"]["properties"]["application_id"]["maxLength"] == (
        root_show.input_schema["properties"]["application_id"]["maxLength"]
    )
    sdk_page_result = sdk_page["output_schema"]["properties"]["result"]["properties"]
    root_page_result = root_list.output_schema["properties"]["result"]["properties"]
    assert sdk_page_result["applications"]["maxItems"] == root_page_result["applications"]["maxItems"] == 100
    for field in ("offset", "limit", "returned"):
        assert sdk_page_result["page"]["properties"][field] == root_page_result["page"]["properties"][field]
    assert string_constraints(sdk_page_result["page"]["properties"]["next_cursor"]) == (
        string_constraints(root_page_result["page"]["properties"]["next_cursor"])
    )
