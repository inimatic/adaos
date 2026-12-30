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
            collection = "applications:catalog"
            if arguments.get("aggregate_only"):
                if arguments.get("installed_only"):
                    collection = "applications:installed_aggregate_catalog"
                elif arguments.get("catalog_only"):
                    collection = "applications:public_aggregate_catalog"
                else:
                    collection = "applications:aggregate_catalog"
            return {
                "response": {
                    "ok": True,
                    "result": {
                        "applications": [{"application": {"application_id": "one"}}],
                        "page": {
                            "read_mode": arguments["read"]["mode"],
                            "cut": arguments["read"].get("cut")
                            or {
                                "authority_ref": "subnet:local",
                                "collection_ref": collection,
                                "token": "current-cut-token",
                            },
                        },
                    },
                }
            }
        if tool_id == "applications.changes":
            after = dict(arguments["after"])
            return {
                "response": {
                    "ok": True,
                    "result": {
                        "after": after,
                        "next_cut": after,
                        "changes": [
                            {
                                "event_ref": "sha256:" + "e" * 64,
                                "resource_ref": "application:one",
                                "kind": "upsert",
                                "revision": 2,
                            }
                        ],
                        "has_more": False,
                    },
                }
            }
        return {
            "response": {
                "ok": False,
                "error": {
                    "code": "registry_resync_required",
                    "details": {
                        "read_status": "resync_required",
                        "reason_code": "registry_cut_mismatch",
                        "retryable": False,
                    },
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
    assert response["error"]["details"] == {
        "read_status": "resync_required",
        "reason_code": "registry_cut_mismatch",
        "retryable": False,
    }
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


@pytest.mark.parametrize(("installed_only", "catalog_only", "collection"), [
    (False, False, "applications:aggregate_catalog"),
    (True, False, "applications:installed_aggregate_catalog"),
    (False, True, "applications:public_aggregate_catalog"),
])
def test_sdk_catalog_change_snapshot_uses_the_owner_change_profile(registry_sdk, installed_only, catalog_only, collection):
    calls, capabilities = registry_sdk

    response = applications.read_application_catalog_change_snapshot(limit=25, installed_only=installed_only,
                                                                     catalog_only=catalog_only)

    assert response["ok"] is True
    assert response["result"]["page"]["cut"]["collection_ref"] == collection
    assert calls == [
        (
            "applications.list",
            {
                "view": "summary",
                "read": {"mode": "current"},
                "installed_only": installed_only,
                "catalog_only": catalog_only,
                "available_only": False,
                "include_projects": True,
                "limit": 25,
                "offset": 0,
                "cursor": "",
                "aggregate_only": True,
            },
            "ApplicationsCatalogReader",
            "skill:mail_reader",
        )
    ]
    assert capabilities == ["applications.read"]


def test_sdk_catalog_changes_forwards_the_owner_cut_and_typed_batch(registry_sdk):
    calls, capabilities = registry_sdk
    cut = {
        "authority_ref": "subnet:local",
        "collection_ref": "applications:aggregate_catalog",
        "token": "signed-change-cut",
    }

    response = applications.read_application_catalog_changes(cut, limit=50)

    assert response["ok"] is True
    assert response["result"]["after"] == cut
    assert response["result"]["changes"][0] == {
        "event_ref": "sha256:" + "e" * 64,
        "resource_ref": "application:one",
        "kind": "upsert",
        "revision": 2,
    }
    assert calls == [
        (
            "applications.changes",
            {"after": cut, "limit": 50},
            "ApplicationsCatalogReader",
            "skill:mail_reader",
        )
    ]
    assert capabilities == ["applications.read"]


@pytest.mark.parametrize(
    ("reader", "kwargs", "message"),
    [
        (applications.read_application_catalog_change_snapshot, {"limit": 0}, "limit"),
        (applications.read_application_catalog_change_snapshot, {"limit": 101}, "limit"),
        (applications.read_application_catalog_change_snapshot, {"cursor": "x" * 4097}, "cursor"),
        (
            applications.read_application_catalog_changes,
            {
                "after": {
                    "authority_ref": "subnet:local",
                    "collection_ref": "applications:aggregate_catalog",
                    "token": "x" * 4097,
                }
            },
            "registry cut",
        ),
        (
            applications.read_application_catalog_changes,
            {
                "after": {
                    "authority_ref": "subnet:local",
                    "collection_ref": "applications:aggregate_catalog",
                    "token": "cut",
                },
                "limit": 1001,
            },
            "limit",
        ),
    ],
)
def test_sdk_catalog_change_reads_reject_invalid_bounds_before_bridge(
    registry_sdk, reader, kwargs, message
):
    calls, _capabilities = registry_sdk

    with pytest.raises(ValueError, match=message):
        reader(**kwargs)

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
    from jsonschema import Draft202012Validator
    from adaos.services.root_mcp.applications_plane import contracts
    from adaos.services.root_mcp.registry_read_schema import registry_read_profile_schema

    metadata = export(level="std", query="application catalog registry page", limit=100)
    tools = {
        item["name"]: item
        for item in metadata["tools"]
        if "read_application_catalog" in item["name"]
    }
    page = tools["adaos.sdk.applications.read_application_catalog_page"]
    assert page["input_schema"]["properties"]["limit"]["default"] == DEFAULT_REGISTRY_PAGE_ITEMS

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
    error_details = error_schema["properties"]["details"]
    reason_schema = error_details["properties"]["reason_code"]
    assert reason_schema["maxLength"] == 100
    assert reason_schema["type"] == "string"
    assert error_details["properties"]["read_status"]["enum"] == [
        "stale", "partial", "unknown", "unavailable", "invalid", "not_found",
        "denied", "unsupported", "resync_required",
    ]
    assert error_details["properties"]["retryable"]["type"] == "boolean"
    assert set(page["contract"]["errors"]) >= {
        "invalid_request",
        "application_registry_unavailable",
        "registry_resync_required",
    }
    changes = tools["adaos.sdk.applications.read_application_catalog_changes"]
    profile = changes["contract"]["runtime_support"]["registry_read_profile"]
    mcp = next(tool for tool in contracts() if tool.id == "applications.changes")
    assert profile == mcp.metadata["registry_read_profile"]
    Draft202012Validator(registry_read_profile_schema()).validate(profile)
    assert profile["public_catalog_changes"]["snapshot_query"]["catalog_only"] is True
    assert profile["public_catalog_changes"]["collection_ref"] == "applications:public_aggregate_catalog"


def test_federated_release_sdk_describes_the_same_exact_read_as_mcp():
    from jsonschema import Draft202012Validator
    from adaos.services.root_mcp.applications_plane import contracts
    from adaos.services.root_mcp.registry_read_schema import registry_read_profile_schema
    from test_application_trusted_metadata import _component_disclosure

    name = "adaos.sdk.applications.read_federated_application_release"
    tool = next(item for item in export(level="std", query="read_federated_application_release", limit=20)["tools"]
                if item["name"] == name)
    mcp = next(item for item in contracts() if item.id == "applications.observe_federated_release")
    profile = tool["contract"]["runtime_support"]["registry_read_profile"]
    assert profile == mcp.metadata["registry_read_profile"]
    Draft202012Validator(registry_read_profile_schema()).validate(profile)
    assert profile["read_modes"] == ["current", "exact"]
    assert profile["page"]["supported"] is False
    for field in ("metadata_root_key_id", "release_digest", "application_id"):
        assert tool["input_schema"]["properties"][field]["pattern"] == mcp.input_schema["properties"][field]["pattern"]
    summary = _component_disclosure()
    for output in (tool["output_schema"], mcp.output_schema):
        result = output["properties"]["result"]["properties"]
        release = result["observation"]["properties"]["release"]["properties"]
        schema = release["component_summary"]
        validator = Draft202012Validator(schema)
        assert validator.is_valid(summary)
        assert not validator.is_valid({"items": [dict(summary["items"][0], exposure="project_only")], "count": 1})
        assert not validator.is_valid({"items": [dict(summary["items"][0], local_path="fixture")], "count": 1})


def test_cbs_summary_sdk_exports_the_same_bounded_stages_as_mcp():
    from adaos.services.root_mcp.applications_plane import contracts

    name = "adaos.sdk.applications.read_application_cbs_summary"
    tool = next(item for item in export(level="std", query="read_application_cbs_summary", limit=20)["tools"]
                if item["name"] == name)
    mcp = next(item for item in contracts() if item.id == "applications.observe_cbs")
    assert tool["contract"]["runtime_support"]["registry_read_profile"] == mcp.metadata["registry_read_profile"]
    assert (tool["output_schema"]["properties"]["result"]["properties"]["summary"] ==
            mcp.output_schema["properties"]["result"]["properties"]["summary"])


def test_cbs_requirement_sdk_exports_the_same_bounded_page_as_mcp():
    from adaos.services.root_mcp.applications_plane import contracts

    name = "adaos.sdk.applications.list_application_cbs_requirements"
    tool = next(item for item in export(level="std", query="list_application_cbs_requirements", limit=20)["tools"]
                if item["name"] == name)
    mcp = next(item for item in contracts() if item.id == "applications.list_cbs_requirements")
    assert tool["contract"]["runtime_support"]["registry_read_profile"] == mcp.metadata["registry_read_profile"]
    requirement_page = tool["output_schema"]["properties"]["result"]["properties"]["requirements"]
    assert requirement_page == mcp.output_schema["properties"]["result"]["properties"]["requirements"]
    item = requirement_page["items"]
    assert item["properties"]["selected_capability_contract"]["required"] == ["capability_ref", "version", "digest"]
    assert "selected_capability_contract" not in item["required"]


def test_cbs_requirement_contract_sdk_exports_the_same_bounded_page_as_mcp():
    from adaos.services.root_mcp.applications_plane import contracts

    name = "adaos.sdk.applications.list_application_cbs_requirement_contracts"
    tool = next(item for item in export(level="std", query="list_application_cbs_requirement_contracts", limit=20)["tools"]
                if item["name"] == name)
    mcp = next(item for item in contracts() if item.id == "applications.list_cbs_requirement_contracts")
    assert tool["contract"]["runtime_support"]["registry_read_profile"] == mcp.metadata["registry_read_profile"]
    for key in ("application_id", "release_digest", "requirement_digest"):
        assert tool["input_schema"]["properties"][key] == mcp.input_schema["properties"][key]
    sdk_page = tool["output_schema"]["properties"]["result"]["properties"]["contracts"]
    assert sdk_page == mcp.output_schema["properties"]["result"]["properties"]["contracts"]


def test_cbs_dependency_impact_exports_the_same_addresses_and_row_bounds(registry_sdk):
    from adaos.services.root_mcp.applications_plane import contracts

    name = "adaos.sdk.applications.list_application_cbs_dependency_impact"
    tool = next(item for item in export(level="std", query="list_application_cbs_dependency_impact", limit=20)["tools"]
                if item["name"] == name)
    mcp = next(item for item in contracts() if item.id == "applications.list_cbs_dependency_impact")
    assert tool["contract"]["runtime_support"]["registry_read_profile"] == mcp.metadata["registry_read_profile"]
    for field in ("dependency_kind", "dependency_digest"):
        sdk_field = tool["input_schema"]["properties"][field]
        root_field = mcp.input_schema["properties"][field]
        assert all(sdk_field[key] == root_field[key] for key in root_field)
    sdk_rows = tool["output_schema"]["properties"]["result"]["properties"]["applications"]
    root_rows = mcp.output_schema["properties"]["result"]["properties"]["applications"]
    assert sdk_rows["maxItems"] == root_rows["maxItems"] == MAX_REGISTRY_PAGE_ITEMS
    assert sdk_rows["items"]["properties"] == root_rows["items"]["properties"]
    calls, capabilities = registry_sdk
    digest = "sha256:" + "a" * 64
    applications.list_application_cbs_dependency_impact("binding_instance", digest, limit=3)
    assert capabilities == ["applications.read"]
    assert calls == [("applications.list_cbs_dependency_impact", {"dependency_kind": "binding_instance",
                     "dependency_digest": digest, "limit": 3, "read": {"mode": "current"}},
                     "ApplicationsCatalogReader", "skill:mail_reader")]
    reference = "evidence-assessment:application-release/example"
    applications.list_application_cbs_dependency_impact("evidence_assessment", digest, assessment_ref=reference, limit=3)
    assert calls[-1] == ("applications.list_cbs_dependency_impact", {"dependency_kind": "evidence_assessment",
                         "dependency_digest": digest, "assessment_ref": reference, "limit": 3, "read": {"mode": "current"}},
                         "ApplicationsCatalogReader", "skill:mail_reader")
    sdk_ref = tool["input_schema"]["properties"]["assessment_ref"]
    sdk_ref = next(item for item in sdk_ref.get("anyOf", (sdk_ref,)) if item.get("type") == "string")
    root_ref = mcp.input_schema["properties"]["assessment_ref"]
    assert all(sdk_ref[key] == root_ref[key] for key in ("pattern", "maxLength"))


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
    assert sdk_page_result["applications"]["maxItems"] == root_page_result["applications"]["maxItems"] == MAX_REGISTRY_PAGE_ITEMS
    for field in ("offset", "limit", "returned"):
        assert sdk_page_result["page"]["properties"][field] == root_page_result["page"]["properties"][field]
    assert string_constraints(sdk_page_result["page"]["properties"]["next_cursor"]) == (
        string_constraints(root_page_result["page"]["properties"]["next_cursor"])
    )


def test_sdk_application_change_contracts_match_root_mcp_bounds():
    from adaos.services.root_mcp.applications_plane import contracts as root_contracts

    sdk_tools = {
        item["name"]: item
        for item in export(level="std", query="read_application_catalog_change", limit=100)["tools"]
        if "read_application_catalog_change" in item["name"]
    }
    root = {item.id: item for item in root_contracts()}
    snapshot = sdk_tools[
        "adaos.sdk.applications.read_application_catalog_change_snapshot"
    ]
    changes = sdk_tools["adaos.sdk.applications.read_application_catalog_changes"]
    snapshot_input = snapshot["input_schema"]["properties"]
    root_list_input = root["applications.list"].input_schema["properties"]
    assert snapshot_input["limit"]["minimum"] == root_list_input["limit"]["minimum"] == 1
    assert snapshot_input["limit"]["maximum"] == root_list_input["limit"]["maximum"] == MAX_REGISTRY_PAGE_ITEMS
    assert snapshot_input["limit"]["default"] == DEFAULT_REGISTRY_PAGE_ITEMS
    assert snapshot_input["cursor"]["maxLength"] == root_list_input["cursor"]["maxLength"] == MAX_REGISTRY_CURSOR_LENGTH
    assert snapshot_input["read"]["default"] == {"mode": "current"}
    assert snapshot_input["installed_only"]["type"] == root_list_input["installed_only"]["type"] == "boolean"

    root_change = root["applications.changes"]
    changes_input = changes["input_schema"]["properties"]
    root_change_input = root_change.input_schema["properties"]
    assert changes_input["after"] == root_change_input["after"]
    assert changes_input["limit"]["minimum"] == root_change_input["limit"]["minimum"] == 1
    assert changes_input["limit"]["maximum"] == root_change_input["limit"]["maximum"] == MAX_REGISTRY_CHANGE_BATCH_ITEMS
    assert changes_input["limit"]["default"] == root_change_input["limit"]["default"] == DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS
    sdk_result = changes["output_schema"]["properties"]["result"]["properties"]
    root_result = root_change.output_schema["properties"]["result"]["properties"]
    assert sdk_result["changes"]["maxItems"] == root_result["changes"]["maxItems"] == MAX_REGISTRY_CHANGE_BATCH_ITEMS
    for field in ("event_ref", "resource_ref", "kind", "revision"):
        assert sdk_result["changes"]["items"]["properties"][field] == (
            root_result["changes"]["items"]["properties"][field]
        )
    assert changes["contract"]["stability"] == "experimental"
