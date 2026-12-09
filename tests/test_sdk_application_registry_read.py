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
