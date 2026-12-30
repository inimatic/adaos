from __future__ import annotations

from base64 import b64decode
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
import logging
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest


def _make_client() -> TestClient:
    sys.modules.setdefault("y_py", types.ModuleType("y_py"))
    from adaos.apps.api import root_endpoints

    app = FastAPI()
    app.include_router(root_endpoints.router)
    return TestClient(app)


def test_root_mcp_foundation_and_contracts(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    scoped_headers = {
        "X-Owner-Token": "owner-secret",
        "X-AdaOS-Subnet-Id": "subnet:test-zone",
        "X-AdaOS-Zone": "lab-a",
    }
    owner_headers = {"X-Owner-Token": "owner-secret"}

    foundation = client.get("/v1/root/mcp/foundation", headers=scoped_headers)
    assert foundation.status_code == 200
    foundation_payload = foundation.json()
    assert foundation_payload["ok"] is True
    assert foundation_payload["scope"]["subnet_id"] == "subnet:test-zone"
    assert foundation_payload["foundation"]["id"] == "root-mcp-foundation"
    assert foundation_payload["foundation"]["surfaces"]["development"]["enabled"] is True
    assert foundation_payload["foundation"]["managed_targets"]["preferred_target_surface"] == "infra_access_skill"
    assert foundation_payload["foundation"]["client"]["recommended_client"] == "RootMcpClient"
    assert foundation_payload["foundation"]["registries"]["access_token_registry"]["available"] is True
    assert foundation_payload["foundation"]["registries"]["mcp_session_registry"]["available"] is True
    assert "ProfileOpsRead" in foundation_payload["foundation"]["capability_profiles"]["profiles"]
    assert "NLUTeacherRead" in foundation_payload["foundation"]["capability_profiles"]["profiles"]
    assert foundation_payload["foundation"]["descriptor_cache"]["enabled"] is True
    assert foundation_payload["foundation"]["surfaces"]["development"]["mode"] == "root_descriptor_cache"
    assert foundation_payload["foundation"]["planes"]["adaos_dev"]["enabled"] is True
    assert foundation_payload["foundation"]["planes"]["profile_ops"]["enabled"] is True
    assert foundation_payload["foundation"]["planes"]["context_control"]["enabled"] is True
    assert foundation_payload["foundation"]["preferred_descriptive_surface"] == "adaos_dev"
    assert foundation_payload["foundation"]["plane_registry"]["plane_count"] >= 2
    assert foundation_payload["foundation"]["infra_access_skill"]["state"]["skill_name"] == "infra_access_skill"

    contracts = client.get("/v1/root/mcp/contracts", headers=scoped_headers)
    assert contracts.status_code == 200
    contract_items = contracts.json()["contracts"]
    contract_ids = {item["id"] for item in contract_items}
    assert "development.get_descriptor_set" in contract_ids
    assert "development.search_descriptors" in contract_ids
    assert "development.get_descriptor_item" in contract_ids
    assert "operations.list_contracts" in contract_ids
    assert "operations.list_managed_targets" in contract_ids
    assert "development.export_sdk" not in contract_ids
    assert "hub.get_operational_surface" in contract_ids
    assert "hub.get_activity_log" in contract_ids
    assert "hub.get_capability_usage_summary" in contract_ids
    assert "hub.list_access_tokens" in contract_ids
    assert "hub.revoke_access_token" in contract_ids
    assert "hub.issue_mcp_session" in contract_ids
    assert "hub.list_mcp_sessions" in contract_ids
    assert "hub.revoke_mcp_session" in contract_ids
    assert "adaos_dev.get_architecture_catalog" in contract_ids
    assert "adaos_dev.get_sdk_metadata" in contract_ids
    assert "adaos_dev.get_public_skill_registry" in contract_ids
    assert "builder.get_context" in contract_ids
    assert {
        "context.search",
        "context.get_capsule",
        "context.resolve",
        "context.plan",
        "context.compile",
        "context.inspect",
        "context.record_receipt",
        "context.propose_memory",
    } <= contract_ids
    assert "hub.memory.get_status" in contract_ids
    assert "hub.memory.list_sessions" in contract_ids
    assert "hub.memory.get_artifact" in contract_ids
    assert "hub.memory.start_profile" in contract_ids
    assert "hub.memory.publish_profile" in contract_ids
    profile_plane_contracts = client.get("/v1/root/mcp/contracts", headers=scoped_headers, params={"plane_id": "profile_ops"})
    assert profile_plane_contracts.status_code == 200
    profile_plane_ids = {item["id"] for item in profile_plane_contracts.json()["contracts"]}
    assert "hub.memory.get_status" in profile_plane_ids
    assert "hub.memory.publish_profile" in profile_plane_ids
    assert "hub.get_status" not in profile_plane_ids
    get_logs = next(item for item in contract_items if item["id"] == "hub.get_logs")
    assert get_logs["availability"] == "enabled"
    assert get_logs["metadata"]["published_by"] == "skill:infra_access_skill"
    restart_service = next(item for item in contract_items if item["id"] == "hub.restart_service")
    assert restart_service["availability"] == "enabled"
    run_tests = next(item for item in contract_items if item["id"] == "hub.run_allowed_tests")
    assert run_tests["availability"] == "enabled"
    implemented = next(item for item in contract_items if item["id"] == "hub.get_status")
    assert implemented["availability"] == "enabled"
    assert implemented["metadata"]["published_by"] == "root"
    deploy_ref = next(item for item in contract_items if item["id"] == "hub.deploy_ref")
    assert deploy_ref["availability"] == "enabled"
    assert deploy_ref["metadata"]["published_by"] == "skill:infra_access_skill"
    rollback = next(item for item in contract_items if item["id"] == "hub.rollback_last_test_deploy")
    assert rollback["availability"] == "enabled"

    targets = client.get("/v1/root/mcp/targets", headers=owner_headers)
    assert targets.status_code == 200
    target_items = targets.json()["targets"]
    assert target_items
    first = target_items[0]
    assert first["operational_surface"]["published_by"] == "skill:infra_access_skill"
    assert "access_token" in first["access"]["client_config_fields"]

    descriptors = client.get("/v1/root/mcp/descriptors", headers=scoped_headers)
    assert descriptors.status_code == 200
    descriptor_items = descriptors.json()["descriptors"]
    descriptor_ids = {item["descriptor_id"] for item in descriptor_items}
    assert "capability_registry" in descriptor_ids
    assert "mcp_client_profile" in descriptor_ids
    assert "capability_profiles" in descriptor_ids
    assert "mcp_session_profile" in descriptor_ids
    assert "architecture_catalog" in descriptor_ids
    assert "public_skill_registry_summary" in descriptor_ids
    assert "public_scenario_registry_summary" in descriptor_ids
    assert "descriptor_build_profile" in descriptor_ids
    assert "descriptor_bundle" in descriptor_ids
    assert "mcp_plane_registry" in descriptor_ids
    assert "nlu_teacher_schema" in descriptor_ids
    assert "descriptor_overview_row_schema" in descriptor_ids
    assert "context_capsule_schema" in descriptor_ids
    assert "context_delta_schema" in descriptor_ids
    assert all(item["fingerprint"].startswith("sha256:") for item in descriptor_items)
    assert all(item["drill_down"]["descriptor_id"] == item["descriptor_id"] for item in descriptor_items)

    capability_registry = client.get("/v1/root/mcp/descriptors/capability_registry", headers=scoped_headers)
    assert capability_registry.status_code == 200
    capability_descriptor = capability_registry.json()["descriptor"]
    capability_payload = capability_descriptor["payload"]
    assert capability_payload["classes"]
    assert any(item["capability"] == "development.read.descriptors" for item in capability_payload["classes"])
    assert capability_descriptor["metadata"]["ttl_seconds"] > 0
    assert capability_descriptor["metadata"]["freshness"]["state"] == "fresh"
    assert capability_descriptor["metadata"]["provenance"]["content_hash"]

    session_profile = client.get("/v1/root/mcp/descriptors/mcp_session_profile", headers=scoped_headers)
    assert session_profile.status_code == 200
    session_profile_payload = session_profile.json()["descriptor"]["payload"]
    assert session_profile_payload["session_registry"]["available"] is True
    assert session_profile_payload["client_bootstrap"]["subnet_transport_params_required"] is False

    plane_registry = client.get("/v1/root/mcp/descriptors/mcp_plane_registry", headers=scoped_headers)
    assert plane_registry.status_code == 200
    plane_registry_payload = plane_registry.json()["descriptor"]["payload"]
    assert plane_registry_payload["available"] is True
    plane_ids = {item["plane_id"] for item in plane_registry_payload["planes"]}
    assert {
        "adaos_dev",
        "applications",
        "subnet_nodes",
        "public_sites",
        "site_studio_entitlements",
        "users_access",
        "profile_ops",
        "nlu_authoring",
        "context_control",
    } <= plane_ids
    subnet_nodes_plane = next(
        item
        for item in plane_registry_payload["planes"]
        if item["plane_id"] == "subnet_nodes"
    )
    assert "subnet.nodes." in subnet_nodes_plane["tool_prefixes"]
    assert "SubnetObserver" in subnet_nodes_plane["capability_profiles"]
    from adaos.services.root_mcp.service import list_tool_contracts
    from adaos.services.root_mcp.sessions import DEFAULT_CAPABILITY_PROFILES
    from adaos.services.root_mcp.registry import list_descriptor_sets

    all_contracts = list_tool_contracts()
    descriptor_ids = {
        item["descriptor_id"] for item in list_descriptor_sets()
    }
    contracts_by_id = {contract.id: contract for contract in all_contracts}
    listed_planes_schema = contracts_by_id[
        "development.list_planes"
    ].output_schema["properties"]["result"]
    assert "tool_prefixes" in listed_planes_schema["properties"]["planes"]["items"]["required"]
    get_plane_schema = contracts_by_id["development.get_plane"].output_schema
    assert "plane" in get_plane_schema["properties"]["result"]["required"]
    contract_list_schema = contracts_by_id[
        "development.list_contracts"
    ].output_schema["properties"]["result"]
    contract_item_schema = contract_list_schema["properties"]["contracts"]["items"]
    assert {"input_schema", "output_schema", "required_capability"} <= set(
        contract_item_schema["required"]
    )
    for contract in all_contracts:
        published_by = str((contract.metadata or {}).get("published_by") or "")
        if published_by.startswith("plane:"):
            assert published_by.partition(":")[2] in plane_ids

    for plane in plane_registry_payload["planes"]:
        plane_id = plane["plane_id"]
        assert set(plane["descriptor_ids"]) <= descriptor_ids, plane_id
        plane_contracts_for_owner = list_tool_contracts(plane_id=plane_id)
        if not plane_contracts_for_owner:
            assert plane["enabled"] is False
        for contract in plane_contracts_for_owner:
            assert any(
                contract.id.startswith(prefix)
                for prefix in plane["tool_prefixes"]
            ), (plane_id, contract.id)
        assert all(
            profile in DEFAULT_CAPABILITY_PROFILES
            for profile in plane["capability_profiles"]
        ), plane_id

    assert {
        item.id for item in list_tool_contracts(plane_id="subnet_nodes")
    } == {"subnet.nodes.list", "subnet.nodes.show", "subnet.nodes.changes"}
    assert all(
        item.id.startswith("applications.")
        for item in list_tool_contracts(plane_id="applications")
    )
    listed_planes = client.post(
        "/v1/root/mcp/call",
        headers=scoped_headers,
        json={"tool_id": "development.list_planes", "arguments": {}},
    )
    assert listed_planes.status_code == 200
    listed_planes_result = listed_planes.json()["response"]["result"]
    assert set(listed_planes_schema["required"]) <= set(listed_planes_result)
    assert any(
        item["plane_id"] == "subnet_nodes"
        for item in listed_planes_result["planes"]
    )
    plane_item_schema = listed_planes_schema["properties"]["planes"]["items"]
    assert all(
        set(plane_item_schema["required"]) <= set(item)
        for item in listed_planes_result["planes"]
    )
    selected_plane = client.post(
        "/v1/root/mcp/call",
        headers=scoped_headers,
        json={
            "tool_id": "development.get_plane",
            "arguments": {"plane_id": "subnet_nodes"},
        },
    )
    assert selected_plane.status_code == 200
    selected_plane_result = selected_plane.json()["response"]["result"]
    assert (
        selected_plane_result["plane"]["plane_id"] == "subnet_nodes"
    )
    get_plane_result_schema = get_plane_schema["properties"]["result"]
    assert set(get_plane_result_schema["required"]) <= set(selected_plane_result)
    assert set(plane_item_schema["required"]) <= set(selected_plane_result["plane"])
    plane_contracts = client.post(
        "/v1/root/mcp/call",
        headers=scoped_headers,
        json={
            "tool_id": "development.list_contracts",
            "arguments": {"plane_id": "subnet_nodes", "limit": 64},
        },
    )
    assert plane_contracts.status_code == 200
    plane_contracts_result = plane_contracts.json()["response"]["result"]
    assert set(contract_list_schema["required"]) <= set(plane_contracts_result)
    assert all(
        set(contract_item_schema["required"]) <= set(item)
        for item in plane_contracts_result["contracts"]
    )
    assert {
        item["id"]
        for item in plane_contracts_result["contracts"]
    } == {"subnet.nodes.list", "subnet.nodes.show", "subnet.nodes.changes"}
    nlu_plane = next(
        item
        for item in plane_registry_payload["planes"]
        if item["plane_id"] == "nlu_authoring"
    )
    assert "nlu_teacher_schema" in nlu_plane["descriptor_ids"]
    assert "NLUTeacherRead" in nlu_plane["capability_profiles"]
    context_plane = next(
        item
        for item in plane_registry_payload["planes"]
        if item["plane_id"] == "context_control"
    )
    assert "context_relationship_schema" in context_plane["descriptor_ids"]
    assert "context_delta_schema" in context_plane["descriptor_ids"]
    assert "ContextAgent" in context_plane["capability_profiles"]

    context_schema = client.get("/v1/root/mcp/descriptors/context_capsule_schema", headers=scoped_headers)
    assert context_schema.status_code == 200
    context_descriptor = context_schema.json()["descriptor"]
    assert context_descriptor["payload"]["$id"] == "adaos.context.capsule.v2"
    assert context_descriptor["overview"]["schema"] == "adaos.descriptor.overview_row.v1"

    sdk_descriptor = client.get(
        "/v1/root/mcp/descriptors/sdk_metadata",
        headers=scoped_headers,
        params={"level": "mini"},
    ).json()["descriptor"]
    sdk_rows = sdk_descriptor["payload"]["overview_rows"]
    assert sdk_rows
    assert sdk_rows[0]["schema"] == "adaos.descriptor.overview_row.v1"
    assert sdk_rows[0]["fingerprint"].startswith("sha256:")
    assert sdk_rows[0]["drill_down"]["descriptor_id"] == "sdk_metadata"

    cached_sdk = client.get(
        "/v1/root/mcp/descriptors/sdk_metadata",
        headers=scoped_headers,
        params={"level": "mini", "if_none_match": sdk_descriptor["etag"]},
    )
    assert cached_sdk.status_code == 200
    assert cached_sdk.headers["etag"] == f'"{sdk_descriptor["etag"]}"'
    assert cached_sdk.json()["descriptor"]["delivery"]["mode"] == "not_modified"
    assert cached_sdk.json()["descriptor"]["payload"] is None

    architecture = client.get("/v1/root/mcp/descriptors/architecture_catalog", headers=scoped_headers)
    assert architecture.status_code == 200
    architecture_payload = architecture.json()["descriptor"]["payload"]
    assert architecture_payload["available"] is True
    assert architecture_payload["page_count"] >= 1
    assert architecture_payload["schema"] == "adaos.architecture.graph.v1"
    assert len(architecture_payload["nodes"]) <= architecture_payload["limit"]
    page_ids = {item["id"] for item in architecture_payload["nodes"]}
    assert all(
        edge["source"] in page_ids and edge["target"] in page_ids
        for edge in architecture_payload["edges"]
    )

    skills_registry = client.get("/v1/root/mcp/descriptors/public_skill_registry_summary", headers=scoped_headers)
    assert skills_registry.status_code == 200
    skills_payload = skills_registry.json()["descriptor"]["payload"]
    assert skills_payload["available"] is True
    assert skills_payload["kind"] == "skills"
    assert all(
        set(item) == {"id", "version", "stability", "capabilities", "digest"}
        for item in skills_payload["items"]
    )

    scenarios_registry = client.get("/v1/root/mcp/descriptors/public_scenario_registry_summary", headers=scoped_headers)
    assert scenarios_registry.status_code == 200
    scenarios_payload = scenarios_registry.json()["descriptor"]["payload"]
    assert scenarios_payload["available"] is True
    assert scenarios_payload["kind"] == "scenarios"

    build_profile = client.get("/v1/root/mcp/descriptors/descriptor_build_profile", headers=scoped_headers)
    assert build_profile.status_code == 200
    build_profile_payload = build_profile.json()["descriptor"]["payload"]
    assert build_profile_payload["available"] is True
    assert build_profile_payload["build_pipeline"] == "prototype"
    assert "sdk_metadata" in build_profile_payload["published_descriptor_ids"]
    assert "architecture_catalog" in build_profile_payload["published_descriptor_ids"]
    assert build_profile_payload["lifecycle_hooks"]["publish_refresh_enabled"] is True

    plane_call = client.post(
        "/v1/root/mcp/call",
        headers=scoped_headers,
        json={"tool_id": "adaos_dev.get_architecture_catalog", "arguments": {}},
    )
    assert plane_call.status_code == 200
    plane_result = plane_call.json()["response"]["result"]["descriptor"]["payload"]
    assert plane_result["available"] is True
    assert plane_result["page_count"] >= 1

    builder_context_call = client.post(
        "/v1/root/mcp/call",
        headers=scoped_headers,
        json={"tool_id": "builder.get_context", "arguments": {"webspace_id": "desktop", "level": "mini"}},
    )
    assert builder_context_call.status_code == 200
    builder_context = builder_context_call.json()["response"]["result"]["builder_context"]
    assert builder_context["context_id"] == "builder_context.v1"
    assert builder_context["authoring_boundaries"]["side_effects"] == "none"
    assert builder_context["redaction_policy"]["secrets"] == "never_include_values"
    assert builder_context["runtime_status"]["available"] is False
    assert builder_context["nlu_authoring"]["detail_included"] is False
    assert builder_context["nlu_authoring"]["next_tool"] == "get_nlu_authoring_context"
    assert "architecture_catalog" in builder_context["descriptors"]
    assert "builder_task_schema" in builder_context["descriptors"]
    assert "builder_draft_schema" in builder_context["descriptors"]
    assert "nlu_teacher_schema" in builder_context["descriptors"]
    assert builder_context["descriptors"]["architecture_catalog"]["metadata"]["provenance"]["content_hash"]

    nlu_schema = client.get("/v1/root/mcp/descriptors/nlu_teacher_schema", headers=scoped_headers)
    assert nlu_schema.status_code == 200
    nlu_schema_payload = nlu_schema.json()["descriptor"]["payload"]
    assert nlu_schema_payload["$id"] == "adaos.nlu.teacher.v1"

    plane_list_call = client.post(
        "/v1/root/mcp/call",
        headers=scoped_headers,
        json={"tool_id": "development.list_planes", "arguments": {}},
    )
    assert plane_list_call.status_code == 200
    listed_planes = plane_list_call.json()["response"]["result"]["planes"]
    assert any(item["plane_id"] == "profile_ops" for item in listed_planes)

    plane_get_call = client.post(
        "/v1/root/mcp/call",
        headers=scoped_headers,
        json={"tool_id": "development.get_plane", "arguments": {"plane_id": "adaos_dev"}},
    )
    assert plane_get_call.status_code == 200
    assert plane_get_call.json()["response"]["result"]["plane"]["title"] == "AdaOSDevPlane"

    bundle = client.get("/v1/root/mcp/descriptors/descriptor_bundle", headers=scoped_headers)
    assert bundle.status_code == 200
    bundle_descriptor = bundle.json()["descriptor"]
    assert bundle_descriptor["payload"]["bundle_id"] == "root_descriptor_bundle"
    assert bundle_descriptor["payload"]["descriptor_count"] >= 1
    assert bundle_descriptor["metadata"]["provenance"]["build_version"]
    assert bundle_descriptor["metadata"]["fresh_until"]


def test_root_mcp_accepts_bounded_builder_task_lease(monkeypatch) -> None:
    from adaos.services.skill_factory import SkillFactoryService

    task_id = "task.builder-mcp"

    def _validate(_self, token, *, task_id=None, **_kwargs):
        if token != "sf_task_test-secret" or task_id not in {None, "task.builder-mcp"}:
            raise ValueError("invalid task lease")
        return {
            "ok": True,
            "lease_id": "lease.builder-mcp",
            "task_id": "task.builder-mcp",
            "node_id": "devnode.builder",
            "scopes": ["read_capability_snapshot", "read_requirements"],
            "context_query": "Show token usage and remaining quota",
            "credential_refs": [],
            "allowed_target_ids": ["hub:sn_builder"],
            "subnet_id": "sn_builder",
            "expires_at": "2099-01-01T00:00:00+00:00",
        }

    monkeypatch.setattr(SkillFactoryService, "validate_task_access_token", _validate)
    from adaos.apps.api.root_endpoints import _skill_factory_task_auth

    task_auth = _skill_factory_task_auth("sf_task_test-secret", task_id=task_id)
    assert task_auth is not None
    assert task_auth["allowed_target_ids"] == ["hub:sn_builder"]
    assert task_auth["subnet_id"] == "sn_builder"
    assert task_auth["task_context_query"] == "Show token usage and remaining quota"
    assert "development.read.descriptors" in task_auth["capabilities"]
    client = _make_client()
    headers = {"Authorization": "Bearer sf_task_test-secret"}

    initialize = client.post(
        f"/v1/root/mcp/task/{task_id}",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "initialize",
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
        },
    )
    assert initialize.status_code == 200
    assert initialize.json()["result"]["serverInfo"]["name"] == "adaos-root"
    assert "resources" in initialize.json()["result"]["capabilities"]

    resources = client.post(
        f"/v1/root/mcp/task/{task_id}",
        headers=headers,
        json={"jsonrpc": "2.0", "id": "resources", "method": "resources/list", "params": {}},
    )
    assert resources.status_code == 200
    task_resource = resources.json()["result"]["resources"][0]
    assert task_resource["uri"] == f"adaos://builder/tasks/{task_id}/context"

    resource = client.post(
        f"/v1/root/mcp/task/{task_id}",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "resource",
            "method": "resources/read",
            "params": {"uri": task_resource["uri"]},
        },
    )
    task_context = json.loads(resource.json()["result"]["contents"][0]["text"])
    assert task_context["task_id"] == task_id
    assert task_context["secrets_included"] is False

    tools = client.post(
        f"/v1/root/mcp/task/{task_id}",
        headers=headers,
        json={"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": {}},
    )
    assert tools.status_code == 200
    assert {item["name"] for item in tools.json()["result"]["tools"]} == {
        "foundation",
        "get_architecture_catalog",
        "get_builder_context",
        "get_descriptor_item",
        "get_template_catalog",
        "search_descriptors",
    }

    sdk_metadata = client.post(
        f"/v1/root/mcp/task/{task_id}",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "sdk-metadata",
            "method": "tools/call",
            "params": {"name": "get_sdk_metadata", "arguments": {}},
        },
    )
    assert sdk_metadata.status_code == 200
    assert "forbidden" not in json.dumps(sdk_metadata.json()).lower()

    forbidden = client.post(
        f"/v1/root/mcp/task/{task_id}",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": "forbidden-tool",
            "method": "tools/call",
            "params": {"name": "get_runtime_summary", "arguments": {}},
        },
    )
    assert forbidden.status_code == 200
    assert forbidden.json()["result"]["isError"] is True

    foundation = client.get("/v1/root/mcp/foundation", headers=headers)
    assert foundation.status_code == 200
    assert foundation.json()["foundation"]["discovery_visibility"] == {
        "mode": "capability_only", "execution_authority": False,
    }

    audit = client.get("/v1/root/mcp/audit", headers=headers)
    assert audit.status_code == 403

    wrong_task = client.post(
        "/v1/root/mcp/task/task.other",
        headers=headers,
        json={"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": {}},
    )
    assert wrong_task.status_code == 401


def test_root_mcp_call_records_audit(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    headers = {
        "X-Owner-Token": "owner-secret",
        "X-AdaOS-Subnet-Id": "subnet:test-zone",
        "X-AdaOS-Zone": "lab-a",
    }

    resp = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "development.get_descriptor_set",
            "request_id": "req-root-mcp-1",
            "arguments": {"descriptor_id": "system_model_vocabulary"},
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    envelope = payload["response"]
    assert envelope["request_id"] == "req-root-mcp-1"
    assert envelope["tool_id"] == "development.get_descriptor_set"
    assert envelope["status"] == "ok"
    assert envelope["meta"]["subnet_id"] == "subnet:test-zone"
    assert envelope["meta"]["trace"]["request"]["argument_keys"] == ["descriptor_id"]
    assert envelope["meta"]["trace"]["routing"]["mode"] == "root.descriptor_registry"
    assert "descriptor" in envelope["result"]
    assert envelope["audit_event_id"]

    audit = client.get(
        "/v1/root/mcp/audit",
        headers=headers,
        params={"tool_id": "development.get_descriptor_set", "subnet_filter": "subnet:test-zone"},
    )
    assert audit.status_code == 200
    events = audit.json()["events"]
    assert events
    assert any(item["event_id"] == envelope["audit_event_id"] for item in events)
    assert all(item["meta"]["subnet_id"] == "subnet:test-zone" for item in events)
    event = next(item for item in events if item["event_id"] == envelope["audit_event_id"])
    assert event["execution_adapter"] == "root.descriptor_registry"
    assert event["meta"]["trace"]["request"]["argument_keys"] == ["descriptor_id"]


def test_root_mcp_searches_compact_headers_then_reads_one_item(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    headers = {"X-Owner-Token": "owner-secret"}

    searched = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "development.search_descriptors",
            "arguments": {
                "query": "token quota usage remaining",
                "descriptor_ids": ["sdk_metadata"],
                "limit": 8,
            },
        },
    ).json()

    assert searched["ok"] is True
    search = searched["response"]["result"]["search"]
    assert search["schema"] == "adaos.descriptor.search.v1"
    assert search["count"] <= 8
    selected = next(
        item
        for item in search["items"]
        if item["item_id"] == "adaos.sdk.control_plane.list_quota_objects"
    )
    assert "payload" not in selected
    assert selected["drill_down"] == {
        "descriptor_id": "sdk_metadata",
        "item_id": selected["item_id"],
    }

    detail = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "development.get_descriptor_item",
            "arguments": {
                "descriptor_id": selected["descriptor_id"],
                "item_id": selected["item_id"],
                "level": "std",
            },
        },
    ).json()

    assert detail["ok"] is True
    descriptor_item = detail["response"]["result"]["descriptor_item"]
    assert descriptor_item["item_id"] == selected["item_id"]
    assert descriptor_item["item"]["name"] == selected["item_id"]


def test_root_mcp_searches_ui_capabilities_then_reads_exact_contract(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    headers = {"X-Owner-Token": "owner-secret"}

    searched = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "development.search_descriptors",
            "arguments": {
                "query": "канбан доска задач колонки",
                "descriptor_ids": ["ui_capability_catalog"],
                "limit": 8,
            },
        },
    ).json()

    search = searched["response"]["result"]["search"]
    selected = next(item for item in search["items"] if item["item_id"] == "collection.board")
    assert "manifest" not in selected

    detail = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "development.get_descriptor_item",
            "arguments": {
                "descriptor_id": "ui_capability_catalog",
                "item_id": "collection.board",
                "level": "std",
            },
        },
    ).json()

    contract = detail["response"]["result"]["descriptor_item"]["item"]
    assert contract["manifest"]["widget_type"] == "collection.board"
    assert contract["interactions"]["drag_drop"].startswith("Set inputs.dragDrop=true")


def test_root_mcp_exposes_schema_modal_recipe_to_builder(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    headers = {"X-Owner-Token": "owner-secret"}

    searched = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "development.search_descriptors",
            "arguments": {
                "query": "modal",
                "descriptor_ids": ["ui_capability_catalog"],
                "limit": 2,
            },
        },
    ).json()

    search = searched["response"]["result"]["search"]
    selected = next(
        item for item in search["items"] if item["item_id"] == "recipe.schema_modal"
    )
    detail = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "development.get_descriptor_item",
            "arguments": {
                "descriptor_id": "ui_capability_catalog",
                "item_id": selected["item_id"],
            },
        },
    ).json()

    recipe = detail["response"]["result"]["descriptor_item"]["item"]
    assert recipe["composition"]["opening_action"]["type"] == "navigateModal"
    assert "ui.application.modals" in recipe["composition"]["declaration"]


def test_root_mcp_searches_context_headers_then_reads_one_capsule(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.context_control import ContextControlService
    from adaos.services.root_mcp import service as root_mcp_service

    contexts = ContextControlService(tmp_path)
    target = contexts.register_capsule(
        {
            "kind": "procedural",
            "subject_refs": ["prompt-rule:manifest-contract"],
            "authority_ref": "docs:llm-skill-development",
            "trust_class": "validated",
            "summary": "Public skill tool contract",
            "content": {"rules": ["Keep skill.yaml and webui.json consistent."]},
        }
    )
    contexts.register_capsule(
        {
            "kind": "project",
            "subject_refs": ["project:newer"],
            "authority_ref": "project:newer",
            "summary": "unrelated newest record",
        }
    )
    monkeypatch.setattr(root_mcp_service, "_context_service", lambda: contexts)
    client = _make_client()
    headers = {"X-Owner-Token": "owner-secret"}

    searched = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "context.search",
            "arguments": {"query": "skill.yaml consistent", "limit": 1},
        },
    ).json()

    search = searched["response"]["result"]["search"]
    from jsonschema import Draft202012Validator

    schema_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "adaos"
        / "abi"
        / "context.search.v1.schema.json"
    )
    Draft202012Validator(
        json.loads(schema_path.read_text(encoding="utf-8"))
    ).validate(search)
    assert searched["ok"] is True
    assert search["schema"] == "adaos.context.search.v1"
    assert len(search["items"]) == 1
    selected = search["items"][0]
    assert selected == {
        "schema": "adaos.context.search_item.v1",
        "capsule_id": target["capsule_id"],
        "digest": target["digest"],
        "kind": "procedural",
        "subject_refs": ["prompt-rule:manifest-contract"],
        "authority_ref": "docs:llm-skill-development",
        "trust_class": "validated",
        "tainted": False,
        "sensitivity": "workspace",
        "locale": "und",
        "recorded_at": target["recorded_at"],
        "drill_down": {"capsule_id": target["capsule_id"]},
    }

    detail = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "context.get_capsule",
            "arguments": {"capsule_id": target["capsule_id"]},
        },
    ).json()

    assert detail["ok"] is True
    capsule = detail["response"]["result"]["capsule"]
    assert capsule["capsule_id"] == target["capsule_id"]
    assert capsule["artifact"]["content"]["rules"] == [
        "Keep skill.yaml and webui.json consistent."
    ]


def test_root_mcp_reads_yjs_load_mark_history(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    headers = {
        "X-Owner-Token": "owner-secret",
        "X-AdaOS-Subnet-Id": "subnet:test-zone",
        "X-AdaOS-Zone": "lab-a",
    }

    from adaos.apps.api import root_endpoints

    monkeypatch.setattr(
        root_endpoints,
        "_list_yjs_load_mark_history_rows",
        lambda **kwargs: {
            "path": "/tmp/yjs_load_mark.jsonl",
            "count": 1,
            "items": [{"bucket_id": kwargs.get("bucket_id"), "webspace_id": kwargs.get("webspace_id")}],
        },
    )

    resp = client.get(
        "/v1/root/mcp/yjs/load-mark/history",
        headers=headers,
        params={"limit": 25, "webspace_id": "desktop", "kind": "owner", "bucket_id": "_by_owner/unknown", "status": "high"},
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["scope"]["subnet_id"] == "subnet:test-zone"
    assert payload["history"]["count"] == 1
    assert payload["history"]["items"][0]["bucket_id"] == "_by_owner/unknown"


def test_root_mcp_reads_log_categories(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    headers = {
        "X-Owner-Token": "owner-secret",
        "X-AdaOS-Subnet-Id": "subnet:test-zone",
        "X-AdaOS-Zone": "lab-a",
    }

    from adaos.apps.api import root_endpoints

    (tmp_path / "adaos.log").write_text("line-1\nline-2\n", encoding="utf-8")
    (tmp_path / "events.log").write_text("evt-1\nevt-2\n", encoding="utf-8")
    (tmp_path / "yjs_load_mark.jsonl").write_text('{"ts":1}\n', encoding="utf-8")
    (tmp_path / "service.infra_access_skill.log").write_text("svc-1\nsvc-2\n", encoding="utf-8")
    monkeypatch.setattr(root_endpoints, "_root_logs_dir", lambda: tmp_path)

    adaos_resp = client.get("/v1/root/mcp/logs/adaos", headers=headers, params={"lines": 1})
    assert adaos_resp.status_code == 200
    assert adaos_resp.json()["logs"]["items"][0]["name"] == "adaos.log"
    assert adaos_resp.json()["logs"]["items"][0]["tail"] == ["line-2"]

    skills_resp = client.get(
        "/v1/root/mcp/logs/skills",
        headers=headers,
        params={"skill": "infra_access_skill", "lines": 2},
    )
    assert skills_resp.status_code == 200
    assert skills_resp.json()["logs"]["items"][0]["name"] == "service.infra_access_skill.log"

    yjs_resp = client.get("/v1/root/mcp/logs/yjs", headers=headers)
    assert yjs_resp.status_code == 200
    assert yjs_resp.json()["logs"]["items"][0]["name"] == "yjs_load_mark.jsonl"


def test_root_mcp_reads_subnet_aggregated_logs(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    headers = {
        "X-Owner-Token": "owner-secret",
        "X-AdaOS-Subnet-Id": "subnet:test-zone",
        "X-AdaOS-Zone": "lab-a",
    }

    from adaos.apps.api import root_endpoints

    async def _fake_aggregate(**kwargs):
        return {
            "category": kwargs["category"],
            "source_mode": "hub_active_subnet_nodes",
            "subnet_id": kwargs["subnet_id"],
            "aggregation": {"included_total": 2, "ok_total": 1, "error_total": 1},
            "nodes": [
                {"node_id": "hub", "ok": True, "source": "hub_local_logs_dir"},
                {"node_id": "node-2", "ok": False, "source": "member_http_api", "error": "member_base_url_missing"},
            ],
        }

    monkeypatch.setattr(root_endpoints, "aggregate_subnet_logs", _fake_aggregate)

    resp = client.get(
        "/v1/root/mcp/logs/yjs",
        headers=headers,
        params={"scope": "subnet_active", "include_hub": "false", "lines": 100},
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["scope"]["subnet_id"] == "subnet:test-zone"
    assert payload["logs"]["source_mode"] == "hub_active_subnet_nodes"
    assert payload["logs"]["aggregation"]["included_total"] == 2
    assert payload["logs"]["nodes"][1]["node_id"] == "node-2"


def test_root_mcp_subnet_info_uses_scope_and_known_state(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    headers = {
        "X-Owner-Token": "owner-secret",
        "X-AdaOS-Subnet-Id": "subnet:test-zone",
        "X-AdaOS-Zone": "lab-a",
    }

    from adaos.apps.api import root_endpoints

    class _FakeDirectory:
        def list_known_nodes(self) -> list[dict[str, object]]:
            return [
                {"node_id": "node-1", "subnet_id": "subnet:test-zone", "online": True},
                {"node_id": "node-2", "subnet_id": "subnet:other", "online": False},
            ]

    class _FakeLinks:
        def snapshot(self) -> dict[str, object]:
            return {
                "member_total": 1,
                "connected_total": 1,
                "members": [{"node_id": "node-1", "connected": True}],
            }

    monkeypatch.setattr(root_endpoints, "_get_directory", lambda: _FakeDirectory())
    monkeypatch.setattr(root_endpoints, "_get_hub_link_manager", lambda: _FakeLinks())
    monkeypatch.setattr(
        root_endpoints,
        "list_mcp_session_leases",
        lambda **kwargs: [
            {"session_id": "sess-1", "subnet_id": "subnet:test-zone", "status": "active", "target_ids": ["hub:test-zone"]},
            {"session_id": "sess-2", "subnet_id": "subnet:other", "status": "active", "target_ids": ["hub:other"]},
        ],
    )
    monkeypatch.setattr(
        root_endpoints,
        "get_managed_target",
        lambda target_id: {"target_id": target_id, "subnet_id": "subnet:test-zone"} if target_id == "hub:test-zone" else None,
    )

    resp = client.get("/v1/root/mcp/subnet/info", headers=headers, params={"target_id": "hub:test-zone"})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["scope"]["subnet_id"] == "subnet:test-zone"
    assert payload["subnet"]["target_id"] == "hub:test-zone"
    assert payload["subnet"]["node_summary"]["total_known"] == 1
    assert payload["subnet"]["node_summary"]["active_known"] == 1
    assert payload["subnet"]["node_summary"]["active_node_ids"] == ["node-1"]
    assert payload["subnet"]["hub_link"]["connected_node_ids"] == ["node-1"]
    assert payload["subnet"]["session_summary"]["active_visible"] == 1
    assert payload["subnet"]["session_summary"]["visible_session_ids"] == ["sess-1"]
    assert payload["subnet"]["aggregation"]["logs"]["scopes"] == ["root_local", "subnet_active"]
    assert payload["subnet"]["aggregation"]["logs"]["transport"] == "hub_runtime_local"
    assert payload["subnet"]["aggregation"]["logs"]["admin_route"] == "/api/admin/root_mcp/logs/{category}"


def test_descriptor_cache_refresh_records_publish_lifecycle(monkeypatch, tmp_path) -> None:
    from adaos.services.root_mcp import registry as descriptor_registry

    state_path = tmp_path / "descriptor_cache.json"
    monkeypatch.setattr(descriptor_registry, "_descriptor_cache_state_path", lambda: state_path)

    refreshed = descriptor_registry.record_descriptor_refresh(
        reason="publish_skill",
        descriptor_ids=["descriptor_bundle", "public_skill_registry_summary"],
        source_kind="workspace_registry_publish",
        artifact_kind="skill",
        artifact_name="infra_access_skill",
    )
    summary = descriptor_registry.descriptor_cache_summary()
    build_profile = descriptor_registry.get_descriptor_set("descriptor_build_profile")["payload"]

    assert refreshed["refresh_count"] == 1
    assert summary["refresh_count"] == 1
    assert summary["last_refresh"]["artifact_kind"] == "skill"
    assert summary["last_refresh"]["artifact_name"] == "infra_access_skill"
    assert "public_skill_registry_summary" in summary["last_refresh"]["descriptor_ids"]
    assert build_profile["lifecycle_hooks"]["publish_refresh_enabled"] is True
    assert build_profile["lifecycle_hooks"]["cache_state"]["refresh_count"] == 1


def test_infra_access_skill_surface_reads_config_and_webui(monkeypatch, tmp_path) -> None:
    from adaos.services.root_mcp import infra_access_skill

    skill_dir = tmp_path / "skills" / "infra_access_skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "skill.yaml").write_text(
        "\n".join(
            [
                "name: infra_access_skill",
                "version: 0.2.0",
                "entry: handlers/main.py",
                "description: Infra access surface",
                "dependencies: []",
                "events: {}",
                "tools: []",
                "exports: {}",
            ]
        ),
        encoding="utf-8",
    )
    (skill_dir / "config.json").write_text(
        '{"enabled": true, "execution_mode": "reported_only", "capabilities": ["hub.get_status"], "token_management": {"enabled": true, "issuer_mode": "root_mcp"}, "observability": {"enabled": true, "channels": ["root_mcp.audit"]}}',
        encoding="utf-8",
    )
    (skill_dir / "webui.json").write_text(
        '{"apps":[{"id":"infra_access_app","title":"Infra Access","launchModal":"infra_access_modal"}],"widgets":[{"id":"infra_access_tokens","type":"ui.list","title":"Tokens"}],"registry":{"modals":{"infra_access_modal":{"title":"Infra Access","schema":{"id":"infra_access_modal","layout":{"type":"single","areas":[{"id":"main","role":"main"}]},"widgets":[]}}}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(infra_access_skill, "resolve_skill_dir", lambda: skill_dir)
    monkeypatch.delenv("ADAOS_INFRA_ACCESS_CAPABILITIES", raising=False)
    monkeypatch.delenv("ADAOS_INFRA_ACCESS_SKILL_ENABLED", raising=False)
    monkeypatch.delenv("ADAOS_INFRA_ACCESS_EXECUTION_MODE", raising=False)

    surface = infra_access_skill.build_operational_surface()

    assert surface["enabled"] is True
    assert surface["skill"]["version"] == "0.2.0"
    assert surface["webui"]["available"] is True
    assert "infra_access_app" in surface["webui"]["app_ids"]
    assert surface["token_management"]["enabled"] is True
    assert surface["token_management"]["issuer_mode"] == "root_mcp"
    assert "hub.get_operational_surface" in surface["capabilities"]
    assert "hub.get_activity_log" in surface["capabilities"]
    assert "hub.get_capability_usage_summary" in surface["capabilities"]
    assert "hub.issue_access_token" in surface["capabilities"]
    assert "hub.list_access_tokens" in surface["capabilities"]
    assert "hub.revoke_access_token" in surface["capabilities"]
    assert "hub.issue_mcp_session" in surface["capabilities"]
    assert "hub.list_mcp_sessions" in surface["capabilities"]
    assert "hub.revoke_mcp_session" in surface["capabilities"]
    assert surface["webui"]["data_sources"][0]["tool_id"] == "hub.get_operational_surface"
    assert any(item["tool_id"] == "hub.get_activity_log" for item in surface["webui"]["data_sources"])
    assert any(item["tool_id"] == "hub.list_mcp_sessions" for item in surface["webui"]["data_sources"])
    assert surface["observability"]["activity_tools"] == ["hub.get_activity_log", "hub.get_capability_usage_summary"]
    assert surface["token_management"]["manage_tools"] == [
        "hub.issue_access_token",
        "hub.list_access_tokens",
        "hub.revoke_access_token",
        "hub.issue_mcp_session",
        "hub.list_mcp_sessions",
        "hub.revoke_mcp_session",
    ]
    assert surface["token_management"]["session_capability_profiles"] == ["ProfileOpsRead", "ProfileOpsControl"]
    assert surface["token_management"]["session_tools"] == [
        "hub.issue_mcp_session",
        "hub.list_mcp_sessions",
        "hub.revoke_mcp_session",
    ]
    assert surface["observability"]["channels"] == ["root_mcp.audit"]


def test_root_mcp_targets_support_state_registry_and_scope(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import targets as target_registry

    registry_path = tmp_path / "managed_targets.json"
    monkeypatch.setattr(target_registry, "_registry_path", lambda: registry_path)
    target_registry.upsert_managed_target(
        {
            "target_id": "hub:test-extra",
            "title": "Extra Test Hub",
            "kind": "hub",
            "environment": "test",
            "status": "online",
            "zone": "lab-b",
            "subnet_id": "subnet:extra",
            "operational_surface": {"published_by": "skill:infra_access_skill", "enabled": True},
        }
    )

    client = _make_client()
    headers = {"X-Owner-Token": "owner-secret", "X-AdaOS-Subnet-Id": "subnet:extra", "X-AdaOS-Zone": "lab-b"}

    targets = client.get("/v1/root/mcp/targets", headers=headers)
    assert targets.status_code == 200
    target_items = targets.json()["targets"]
    assert any(item["target_id"] == "hub:test-extra" for item in target_items)
    assert all(item.get("subnet_id") == "subnet:extra" for item in target_items)

    target = client.get("/v1/root/mcp/targets/hub:test-extra", headers=headers)
    assert target.status_code == 200
    assert target.json()["target"]["target_id"] == "hub:test-extra"


def test_root_mcp_owner_can_register_target_and_issue_scoped_access_token(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import targets as target_registry
    from adaos.services.root_mcp import tokens as token_registry

    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(token_registry, "_tokens_path", lambda: tmp_path / "access_tokens.json")

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}

    register = client.post(
        "/v1/root/mcp/targets",
        headers=owner_headers,
        json={
            "target_id": "hub:test-extra",
            "title": "Extra Test Hub",
            "kind": "hub",
            "environment": "test",
            "status": "online",
            "zone": "lab-b",
            "subnet_id": "subnet:extra",
            "operational_surface": {"published_by": "skill:infra_access_skill", "enabled": True},
        },
    )
    assert register.status_code == 200
    assert register.json()["target"]["target_id"] == "hub:test-extra"

    issued = client.post(
        "/v1/root/mcp/access-tokens",
        headers=owner_headers,
        json={
            "audience": "codex-vscode",
            "target_id": "hub:test-extra",
            "note": "scoped external client",
        },
    )
    assert issued.status_code == 200
    token_payload = issued.json()["token"]
    assert token_payload["subnet_id"] == "subnet:extra"
    assert token_payload["zone"] == "lab-b"
    assert token_payload["target_ids"] == ["hub:test-extra"]
    assert "development.read.descriptors" in token_payload["capabilities"]

    token_headers = {"Authorization": f"Bearer {token_payload['access_token']}"}

    descriptors = client.get("/v1/root/mcp/descriptors", headers=token_headers)
    assert descriptors.status_code == 200

    targets = client.get("/v1/root/mcp/targets", headers=token_headers)
    assert targets.status_code == 200
    target_items = targets.json()["targets"]
    assert [item["target_id"] for item in target_items] == ["hub:test-extra"]
    assert targets.json()["scope"]["subnet_id"] == "subnet:extra"
    assert targets.json()["scope"]["zone"] == "lab-b"

    target = client.get("/v1/root/mcp/targets/hub:test-extra", headers=token_headers)
    assert target.status_code == 200
    assert target.json()["target"]["target_id"] == "hub:test-extra"

    call = client.post(
        "/v1/root/mcp/call",
        headers=token_headers,
        json={
            "tool_id": "development.get_descriptor_set",
            "arguments": {"descriptor_id": "mcp_client_profile"},
        },
    )
    assert call.status_code == 200
    assert call.json()["ok"] is True


def test_root_mcp_access_token_lifecycle_management(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import tokens as token_registry

    monkeypatch.setattr(token_registry, "_tokens_path", lambda: tmp_path / "access_tokens.json")

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}

    issued = client.post(
        "/v1/root/mcp/access-tokens",
        headers=owner_headers,
        json={
            "audience": "web-client",
            "subnet_id": "subnet:web",
            "zone": "lab-ui",
            "note": "web management session",
        },
    )
    assert issued.status_code == 200
    token = issued.json()["token"]
    assert issued.json()["audit_event_id"]
    assert token["audience"] == "web-client"

    listed = client.get(
        "/v1/root/mcp/access-tokens",
        headers=owner_headers,
        params={"active_only": "true"},
    )
    assert listed.status_code == 200
    listed_tokens = listed.json()["tokens"]
    assert len(listed_tokens) == 1
    assert listed_tokens[0]["token_id"] == token["token_id"]
    assert "token_hash" not in listed_tokens[0]

    revoked = client.post(
        f"/v1/root/mcp/access-tokens/{token['token_id']}/revoke",
        headers=owner_headers,
        json={"reason": "rotate"},
    )
    assert revoked.status_code == 200
    revoked_payload = revoked.json()
    assert revoked_payload["token"]["status"] == "revoked"
    assert revoked_payload["audit_event_id"]

    denied = client.get(
        "/v1/root/mcp/descriptors",
        headers={"Authorization": f"Bearer {token['access_token']}"},
    )
    assert denied.status_code == 401

    audit = client.get(
        "/v1/root/mcp/audit",
        headers=owner_headers,
        params={"tool_id": "root.access_tokens.revoke"},
    )
    assert audit.status_code == 200
    events = audit.json()["events"]
    assert events
    assert events[0]["tool_id"] == "root.access_tokens.revoke"

    issue_audit = client.get(
        "/v1/root/mcp/audit",
        headers=owner_headers,
        params={"tool_id": "root.access_tokens.issue"},
    )
    assert issue_audit.status_code == 200
    issue_events = issue_audit.json()["events"]
    assert issue_events
    assert issue_events[0]["redactions"] == ["result.access_token"]


def test_root_mcp_session_lease_lifecycle_and_bearer_scope(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import audit as audit_registry
    from adaos.services.root_mcp import registry as descriptor_registry
    from adaos.services.root_mcp import sessions as session_registry
    from adaos.services.root_mcp import targets as target_registry
    from adaos.services.root_mcp import tokens as token_registry

    monkeypatch.setattr(audit_registry, "_audit_path", lambda: tmp_path / "audit.jsonl")
    monkeypatch.setattr(descriptor_registry, "_descriptor_cache_state_path", lambda: tmp_path / "descriptor_cache.json")
    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(session_registry, "_sessions_path", lambda: tmp_path / "mcp_sessions.json")
    monkeypatch.setattr(token_registry, "_tokens_path", lambda: tmp_path / "access_tokens.json")

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}
    target_id = "hub:test-profileops"

    register = client.post(
        "/v1/root/mcp/targets",
        headers=owner_headers,
        json={
            "target_id": target_id,
            "title": "ProfileOps Test Hub",
            "kind": "hub",
            "environment": "test",
            "status": "online",
            "zone": "lab-profile",
            "subnet_id": "subnet:profile",
            "operational_surface": {"published_by": "skill:infra_access_skill", "enabled": True},
        },
    )
    assert register.status_code == 200

    issued = client.post(
        "/v1/root/mcp/sessions",
        headers=owner_headers,
        json={
            "audience": "codex-vscode",
            "target_id": target_id,
            "capability_profile": "ProfileOpsRead",
            "ttl_seconds": 900,
        },
    )
    assert issued.status_code == 200
    payload = issued.json()
    session = payload["session"]
    assert payload["audit_event_id"]
    assert session["capability_profile"] == "ProfileOpsRead"
    assert session["target_id"] == target_id
    assert session["subnet_id"] == "subnet:profile"
    assert session["zone"] == "lab-profile"
    assert session["use_count"] == 0
    assert {
        "hub.get_operational_surface",
        "hub.get_status",
        "hub.get_runtime_summary",
        "hub.get_activity_log",
        "hub.get_capability_usage_summary",
        "hub.get_logs",
    }.issubset(set(session["capabilities"]))

    catalog_read = client.post(
        "/v1/root/mcp/sessions",
        headers=owner_headers,
        json={
            "audience": "codex-vscode",
            "target_id": target_id,
            "capability_profile": "ApplicationsCatalogReader",
            "ttl_seconds": 900,
        },
    )
    assert catalog_read.status_code == 200
    catalog_session = catalog_read.json()["session"]
    assert catalog_session["capability_profile"] == "ApplicationsCatalogReader"
    assert catalog_session["capabilities"] == ["applications.read"]

    listed = client.get(
        "/v1/root/mcp/sessions",
        headers=owner_headers,
        params={"active_only": "true", "capability_profile": "ProfileOpsRead"},
    )
    assert listed.status_code == 200
    listed_sessions = listed.json()["sessions"]
    assert len(listed_sessions) == 1
    assert listed_sessions[0]["session_id"] == session["session_id"]

    fetched = client.get(f"/v1/root/mcp/sessions/{session['session_id']}", headers=owner_headers)
    assert fetched.status_code == 200
    assert fetched.json()["session"]["session_id"] == session["session_id"]

    foundation = client.get(
        "/v1/root/mcp/foundation",
        headers={"Authorization": f"Bearer {session['access_token']}"},
    )
    assert foundation.status_code == 200
    assert foundation.json()["scope"]["subnet_id"] == "subnet:profile"
    assert foundation.json()["scope"]["zone"] == "lab-profile"

    refreshed = client.get(f"/v1/root/mcp/sessions/{session['session_id']}", headers=owner_headers)
    assert refreshed.status_code == 200
    refreshed_session = refreshed.json()["session"]
    assert refreshed_session["use_count"] == 1
    assert refreshed_session["last_used_at"] is not None

    revoked = client.post(
        f"/v1/root/mcp/sessions/{session['session_id']}/revoke",
        headers=owner_headers,
        json={"reason": "rotate"},
    )
    assert revoked.status_code == 200
    revoked_payload = revoked.json()
    assert revoked_payload["session"]["status"] == "revoked"
    assert revoked_payload["audit_event_id"]

    denied = client.get(
        "/v1/root/mcp/foundation",
        headers={"Authorization": f"Bearer {session['access_token']}"},
    )
    assert denied.status_code == 401


def test_root_mcp_http_jsonrpc_endpoint_for_remote_mcp(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.apps.api import root_endpoints
    from adaos.services.root_mcp import audit as audit_registry
    from adaos.services.root_mcp import registry as descriptor_registry
    from adaos.services.root_mcp import sessions as session_registry
    from adaos.services.root_mcp import targets as target_registry
    from adaos.services.root_mcp import tokens as token_registry

    monkeypatch.setattr(audit_registry, "_audit_path", lambda: tmp_path / "audit.jsonl")
    monkeypatch.setattr(descriptor_registry, "_descriptor_cache_state_path", lambda: tmp_path / "descriptor_cache.json")
    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(session_registry, "_sessions_path", lambda: tmp_path / "mcp_sessions.json")
    monkeypatch.setattr(token_registry, "_tokens_path", lambda: tmp_path / "access_tokens.json")

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}
    target_id = "hub:test-remote-mcp"

    register = client.post(
        "/v1/root/mcp/targets",
        headers=owner_headers,
        json={
            "target_id": target_id,
            "title": "Remote MCP Test Hub",
            "kind": "hub",
            "environment": "test",
            "status": "online",
            "zone": "lab-remote",
            "subnet_id": "subnet:remote",
            "operational_surface": {"published_by": "skill:infra_access_skill", "enabled": True},
        },
    )
    assert register.status_code == 200

    issued = client.post(
        "/v1/root/mcp/sessions",
        headers=owner_headers,
        json={
            "audience": "openai-remote-mcp",
            "target_id": target_id,
            "capability_profile": "ProfileOpsRead",
            "ttl_seconds": 900,
        },
    )
    assert issued.status_code == 200
    access_token = issued.json()["session"]["access_token"]
    bearer_headers = {"Authorization": f"Bearer {access_token}"}

    initialize = client.post(
        "/v1/root/mcp",
        headers=bearer_headers,
        json={
            "jsonrpc": "2.0",
            "id": "initialize",
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "openai-remote-mcp-smoke", "version": "1.0"},
            },
        },
    )
    assert initialize.status_code == 200
    init_payload = initialize.json()
    assert init_payload["result"]["protocolVersion"] == "2025-03-26"
    assert init_payload["result"]["serverInfo"]["name"] == "adaos-root"

    initialized = client.post(
        "/v1/root/mcp",
        headers=bearer_headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
    )
    assert initialized.status_code == 202

    tools = client.post(
        "/v1/root/mcp",
        headers=bearer_headers,
        json={"jsonrpc": "2.0", "id": "tools-list", "method": "tools/list", "params": {}},
    )
    assert tools.status_code == 200
    tool_names = {item["name"] for item in tools.json()["result"]["tools"]}
    assert "get_nlu_authoring_context" in tool_names
    assert "check_nlu_phrase" in tool_names

    captured = {}

    class _FakeBridge:
        def __init__(self, profile, **kwargs):
            captured["profile"] = profile

        def handle_request(self, request):
            return {
                "jsonrpc": "2.0",
                "id": request.get("id"),
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": "remote mcp call reached AdaOS",
                        }
                    ]
                },
            }

    monkeypatch.setattr(root_endpoints, "CodexRootMcpBridge", _FakeBridge)
    called = client.post(
        "/v1/root/mcp",
        headers=bearer_headers,
        json={
            "jsonrpc": "2.0",
            "id": "tools-call",
            "method": "tools/call",
            "params": {"name": "get_nlu_authoring_context", "arguments": {"webspace_id": "desktop"}},
        },
    )
    assert called.status_code == 200
    assert called.json()["result"]["content"][0]["text"] == "remote mcp call reached AdaOS"
    profile = captured["profile"]
    assert profile.root_url == "http://testserver"
    assert profile.target_id == target_id
    assert profile.access_token == access_token
    assert profile.session_id == issued.json()["session"]["session_id"]
    assert profile.capability_profile == "ProfileOpsRead"

    tool_response = client.get(
        f"/v1/root/mcp/sessions/{issued.json()['session']['session_id']}/openai-tool",
        headers=bearer_headers,
        params={"server_label": "adaos_nlu", "allowed_tools": "get_nlu_authoring_context,check_nlu_phrase"},
    )
    assert tool_response.status_code == 200
    tool_payload = tool_response.json()
    responses_tool = tool_payload["openai"]["responses_tool"]
    assert responses_tool == {
        "type": "mcp",
        "server_label": "adaos_nlu",
        "server_url": "http://testserver/v1/root/mcp",
        "authorization": access_token,
        "require_approval": "never",
        "allowed_tools": ["get_nlu_authoring_context", "check_nlu_phrase"],
    }
    assert tool_payload["session"]["target_id"] == target_id
    assert tool_payload["session"]["capability_profile"] == "ProfileOpsRead"


def test_root_mcp_session_management_tools_project_through_infra_access_surface(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import sessions as session_registry
    from adaos.services.root_mcp import targets as target_registry

    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(session_registry, "_sessions_path", lambda: tmp_path / "mcp_sessions.json")

    client = _make_client()
    headers = {
        "X-Owner-Token": "owner-secret",
        "X-AdaOS-Subnet-Id": "subnet:profile",
        "X-AdaOS-Zone": "lab-profile",
    }
    target_id = "hub:test-profileops"

    register = client.post(
        "/v1/root/mcp/targets",
        headers={"X-Owner-Token": "owner-secret"},
        json={
            "target_id": target_id,
            "title": "ProfileOps Test Hub",
            "kind": "hub",
            "environment": "test",
            "status": "online",
            "zone": "lab-profile",
            "subnet_id": "subnet:profile",
            "operational_surface": {
                "published_by": "skill:infra_access_skill",
                "enabled": True,
                "execution_mode": "reported_only",
                "token_management": {
                    "enabled": True,
                    "issuer_mode": "root_mcp",
                    "web_client_ready": True,
                },
                "capabilities": [
                    "hub.get_operational_surface",
                    "hub.issue_mcp_session",
                    "hub.list_mcp_sessions",
                    "hub.revoke_mcp_session",
                ],
            },
        },
    )
    assert register.status_code == 200

    issued = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "hub.issue_mcp_session",
            "arguments": {
                "target_id": target_id,
                "audience": "codex-vscode",
                "capability_profile": "ProfileOpsRead",
                "ttl_seconds": 900,
            },
        },
    )
    assert issued.status_code == 200
    issued_payload = issued.json()["response"]["result"]
    assert issued_payload["target_id"] == target_id
    assert issued_payload["capability_profile"] == "ProfileOpsRead"
    assert issued_payload["published_by"] == "skill:infra_access_skill"

    listed = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "hub.list_mcp_sessions",
            "arguments": {
                "target_id": target_id,
                "active_only": True,
                "capability_profile": "ProfileOpsRead",
            },
        },
    )
    assert listed.status_code == 200
    listed_sessions = listed.json()["response"]["result"]["sessions"]
    assert len(listed_sessions) == 1
    assert listed_sessions[0]["session_id"] == issued_payload["session_id"]
    assert listed_sessions[0]["target_id"] == target_id

    revoked = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "hub.revoke_mcp_session",
            "arguments": {
                "target_id": target_id,
                "session_id": issued_payload["session_id"],
                "reason": "rotate",
            },
        },
    )
    assert revoked.status_code == 200
    revoked_session = revoked.json()["response"]["result"]["session"]
    assert revoked_session["status"] == "revoked"


def test_root_mcp_control_reports_enable_operational_tools(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import reports as report_registry
    from adaos.services.root_mcp import targets as target_registry
    from adaos.services.root_mcp import tokens as token_registry

    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(report_registry, "_reports_path", lambda: tmp_path / "control_reports.json")
    monkeypatch.setattr(token_registry, "_tokens_path", lambda: tmp_path / "access_tokens.json")

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}
    target_id = "hub:subnet-test-1"
    logs_dir = tmp_path / "base" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "adaos.log").write_text("line-1\nline-2\nline-3\n", encoding="utf-8")
    (logs_dir / "service.alpha.log").write_text("svc-1\nsvc-2\n", encoding="utf-8")

    report = client.post(
        "/v1/hub/control/report",
        json={
            "target_id": target_id,
            "title": "Test Hub 1",
            "subnet_id": "subnet-test-1",
            "role": "hub",
            "environment": "test",
            "zone": "lab-b",
            "reported_at": "2026-04-07T12:00:00Z",
            "lifecycle": {
                "node_state": "running",
                "reason": "healthy",
                "draining": False,
                "accepting_new_work": True,
            },
            "root_control": {
                "status": "ok",
                "summary": "connected",
            },
            "route": {
                "status": "ok",
                "summary": "root-proxy",
            },
            "transport": {
                "requested_transport": "root_proxy",
                "effective_transport": "root_proxy",
                "selected_server": "root-a",
                "assessment_state": "ok",
            },
            "runtime": {
                "active_slot": "slot-a",
                "git_commit": "abcdef123456",
                "target_rev": "refs/heads/main",
            },
            "operational_surface": {
                "published_by": "skill:infra_access_skill",
                "enabled": True,
                "availability": "enabled",
                "execution_mode": "local_process",
                "token_management": {
                    "enabled": True,
                    "issuer_mode": "root_mcp",
                    "web_client_ready": True,
                },
                "webui": {
                    "available": True,
                    "app_ids": ["infra_access_app"],
                    "widget_ids": ["infra_access_tokens"],
                },
                "observability": {
                    "enabled": True,
                    "channels": ["root_mcp.audit", "hub.control_report"],
                },
                "capabilities": [
                    "hub.get_status",
                    "hub.get_runtime_summary",
                    "hub.get_operational_surface",
                    "hub.get_activity_log",
                    "hub.get_capability_usage_summary",
                    "hub.get_logs",
                    "hub.run_healthchecks",
                    "hub.issue_access_token",
                    "hub.list_access_tokens",
                    "hub.revoke_access_token",
                ],
            },
        },
    )
    assert report.status_code == 200
    report_payload = report.json()
    assert report_payload["ok"] is True
    assert report_payload["duplicate"] is False
    assert report_payload["target_id"] == target_id
    assert report_payload["auth"]["method"] == "hub_control_report_unverified"
    assert report_payload["report_verified"] is False
    assert report_payload["audit_event_id"]

    reports = client.get(
        "/v1/hubs/control/reports",
        headers={**owner_headers, "X-AdaOS-Subnet-Id": "subnet-test-1", "X-AdaOS-Zone": "lab-b"},
        params={"hub_id": target_id},
    )
    assert reports.status_code == 200
    report_items = reports.json()["reports"]
    assert len(report_items) == 1
    assert report_items[0]["target"]["target_id"] == target_id
    assert report_items[0]["ingest_auth"]["method"] == "hub_control_report_unverified"

    status_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_status",
            "arguments": {"target_id": target_id},
        },
    )
    assert status_call.status_code == 200
    status_payload = status_call.json()
    assert status_payload["ok"] is True
    assert status_payload["response"]["result"]["target"]["target_id"] == target_id
    assert status_payload["response"]["result"]["lifecycle"]["node_state"] == "running"
    assert status_payload["response"]["meta"]["routing_mode"] == "root.control_report_projection"
    assert status_payload["response"]["meta"]["target_surface_enabled"] is True

    runtime_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_runtime_summary",
            "arguments": {"target_id": target_id},
        },
    )
    assert runtime_call.status_code == 200
    runtime_payload = runtime_call.json()
    assert runtime_payload["ok"] is True
    assert runtime_payload["response"]["result"]["runtime"]["active_slot"] == "slot-a"
    assert runtime_payload["response"]["result"]["transport"]["effective_transport"] == "root_proxy"
    assert runtime_payload["response"]["meta"]["report_verified"] is False

    surface_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_operational_surface",
            "arguments": {"target_id": target_id},
        },
    )
    assert surface_call.status_code == 200
    surface_payload = surface_call.json()
    assert surface_payload["ok"] is True
    assert surface_payload["response"]["result"]["operational_surface"]["published_by"] == "skill:infra_access_skill"
    assert surface_payload["response"]["result"]["token_management"]["enabled"] is True
    assert surface_payload["response"]["result"]["webui"]["available"] is True
    assert any(item["tool_id"] == "hub.get_activity_log" for item in surface_payload["response"]["result"]["operational_surface"]["webui"]["data_sources"])
    assert surface_payload["response"]["meta"]["routing_mode"] == "root.control_report_projection"

    activity_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_activity_log",
            "arguments": {"target_id": target_id, "limit": 10},
        },
    )
    assert activity_call.status_code == 200
    activity_payload = activity_call.json()
    assert activity_payload["ok"] is True
    assert activity_payload["response"]["meta"]["routing_mode"] == "root.audit_projection.activity"
    assert activity_payload["response"]["result"]["activity"]["items"]
    assert any(item["tool_id"] == "hub.control_report.ingest" for item in activity_payload["response"]["result"]["activity"]["items"])

    usage_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_capability_usage_summary",
            "arguments": {"target_id": target_id, "limit": 50},
        },
    )
    assert usage_call.status_code == 200
    usage_payload = usage_call.json()
    assert usage_payload["ok"] is True
    assert usage_payload["response"]["meta"]["routing_mode"] == "root.audit_projection.capability_usage"
    assert any(item["tool_id"] == "hub.control_report.ingest" for item in usage_payload["response"]["result"]["usage"]["tools"])

    logs_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_logs",
            "arguments": {"target_id": target_id, "tail": 2},
        },
    )
    assert logs_call.status_code == 200
    logs_payload = logs_call.json()
    assert logs_payload["ok"] is True
    assert logs_payload["response"]["meta"]["routing_mode"] == "infra_access.local_process.logs"
    assert logs_payload["response"]["result"]["logs"]["files"]
    assert any(item["name"] == "adaos.log" for item in logs_payload["response"]["result"]["logs"]["files"])

    healthchecks_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.run_healthchecks",
            "arguments": {"target_id": target_id},
        },
    )
    assert healthchecks_call.status_code == 200
    healthchecks_payload = healthchecks_call.json()
    assert healthchecks_payload["ok"] is True
    assert healthchecks_payload["response"]["meta"]["routing_mode"] == "infra_access.local_process.healthchecks"
    assert healthchecks_payload["response"]["result"]["healthchecks"]["checks"]
    assert healthchecks_payload["response"]["result"]["healthchecks"]["mode"] == "local_process"

    token_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.issue_access_token",
            "arguments": {"target_id": target_id, "audience": "codex-vscode"},
        },
    )
    assert token_call.status_code == 200
    token_payload = token_call.json()
    assert token_payload["ok"] is True
    assert token_payload["response"]["result"]["target_ids"] == [target_id]
    assert token_payload["response"]["result"]["target_id"] == target_id
    assert token_payload["response"]["result"]["issuer_mode"] == "root_mcp"
    assert token_payload["response"]["result"]["subnet_id"] == "subnet-test-1"
    assert token_payload["response"]["result"]["zone"] == "lab-b"
    assert token_payload["response"]["meta"]["routing_mode"] == "root.access_token_issuer"
    assert token_payload["response"]["meta"]["redactions"] == ["result.access_token"]

    issued_token_id = token_payload["response"]["result"]["token_id"]

    list_tokens_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.list_access_tokens",
            "arguments": {"target_id": target_id, "active_only": True},
        },
    )
    assert list_tokens_call.status_code == 200
    list_tokens_payload = list_tokens_call.json()
    assert list_tokens_payload["ok"] is True
    assert list_tokens_payload["response"]["meta"]["routing_mode"] == "root.access_token_registry"
    assert any(item["token_id"] == issued_token_id for item in list_tokens_payload["response"]["result"]["tokens"])


def test_root_memory_profile_reports_ingest_and_list(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import memory_reports as report_registry
    from adaos.services.root_mcp import targets as target_registry

    monkeypatch.setattr(report_registry, "_reports_path", lambda: tmp_path / "memory_profile_reports.json")
    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    target_registry.upsert_managed_target(
        {
            "target_id": "hub:subnet-test-1",
            "title": "ProfileOps Hub",
            "kind": "hub",
            "environment": "test",
            "status": "online",
            "zone": "lab-b",
            "subnet_id": "subnet-test-1",
            "operational_surface": {
                "published_by": "skill:infra_access_skill",
                "enabled": True,
                "capabilities": [
                    "hub.memory.get_status",
                    "hub.memory.list_sessions",
                    "hub.memory.get_session",
                    "hub.memory.list_incidents",
                    "hub.memory.list_artifacts",
                    "hub.memory.get_artifact",
                    "hub.get_activity_log",
                    "hub.get_capability_usage_summary",
                ],
            },
        }
    )

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}

    report = client.post(
        "/v1/hub/memory_profile/report",
        json={
            "target_id": "hub:subnet-test-1",
            "subnet_id": "subnet-test-1",
            "zone": "lab-b",
            "reported_at": "2026-04-18T12:00:00Z",
            "_protocol": {"message_id": "mem-msg-1", "cursor": 3, "flow_id": "hub_root.memory_profile"},
            "session": {
                "session_id": "mem-001",
                "profile_mode": "trace_profile",
                "session_state": "finished",
                "suspected_leak": True,
                "artifact_refs": [
                    {
                        "artifact_id": "mem-001-final",
                        "kind": "tracemalloc_final_snapshot",
                        "published_ref": "root://hub-memory-profile/mem-001/mem-001-final",
                        "publish_status": "inline_available",
                        "remote_available": True,
                        "fetch_strategy": "inline_content",
                        "source_api_path": "/api/supervisor/memory/sessions/mem-001/artifacts/mem-001-final",
                    },
                    {
                        "artifact_id": "mem-001-raw",
                        "kind": "heap_dump",
                        "published_ref": "root://hub-memory-profile/mem-001/mem-001-raw",
                        "publish_status": "kind_not_allowed",
                        "remote_available": False,
                        "fetch_strategy": "local_control_pull",
                        "source_api_path": "/api/supervisor/memory/sessions/mem-001/artifacts/mem-001-raw",
                    },
                ],
            },
            "operations_tail": [{"event": "tool_invoked"}],
            "telemetry_tail": [{"sampled_at": 1.0, "rss_growth_bytes": 64}],
            "artifact_payloads": [{"artifact_id": "mem-001-final", "content": {"top_allocations": []}}],
            "artifact_policy": {"delivery_mode": "inline_json_only", "fallback_delivery_mode": "local_control_pull", "max_inline_bytes": 262144},
        },
    )
    assert report.status_code == 200
    report_payload = report.json()
    assert report_payload["ok"] is True
    assert report_payload["duplicate"] is False
    assert report_payload["hub_id"] == "hub:subnet-test-1"
    assert report_payload["session_id"] == "mem-001"
    assert report_payload["audit_event_id"]

    reports = client.get(
        "/v1/hubs/memory_profile/reports",
        headers={**owner_headers, "X-AdaOS-Subnet-Id": "subnet-test-1", "X-AdaOS-Zone": "lab-b"},
        params={"hub_id": "hub:subnet-test-1", "session_id": "mem-001"},
    )
    assert reports.status_code == 200
    payload = reports.json()
    assert payload["ok"] is True
    assert payload["scope"]["subnet_id"] == "subnet-test-1"
    assert len(payload["reports"]) == 1
    stored = payload["reports"][0]
    assert stored["session_id"] == "mem-001"
    assert stored["hub_id"] == "hub:subnet-test-1"
    assert stored["report"]["session"]["profile_mode"] == "trace_profile"
    assert stored["report"]["telemetry_tail"][0]["rss_growth_bytes"] == 64

    filtered = client.get(
        "/v1/hubs/memory_profile/reports",
        headers={**owner_headers, "X-AdaOS-Subnet-Id": "subnet-test-1", "X-AdaOS-Zone": "lab-b"},
        params={"hub_id": "hub:subnet-test-1", "state": "finished", "suspected_only": "true"},
    )
    assert filtered.status_code == 200
    assert len(filtered.json()["reports"]) == 1

    report_item = client.get(
        "/v1/hubs/memory_profile/reports/mem-001",
        headers={**owner_headers, "X-AdaOS-Subnet-Id": "subnet-test-1", "X-AdaOS-Zone": "lab-b"},
    )
    assert report_item.status_code == 200
    report_payload = report_item.json()["report"]
    assert report_payload["session_id"] == "mem-001"
    assert report_payload["report"]["session"]["session_state"] == "finished"

    artifact_list = client.get(
        "/v1/hubs/memory_profile/reports/mem-001/artifacts",
        headers={**owner_headers, "X-AdaOS-Subnet-Id": "subnet-test-1", "X-AdaOS-Zone": "lab-b"},
    )
    assert artifact_list.status_code == 200
    artifact_list_payload = artifact_list.json()
    assert artifact_list_payload["artifact_policy"]["delivery_mode"] == "inline_json_only"
    assert artifact_list_payload["artifact_policy"]["fallback_delivery_mode"] == "local_control_pull"
    assert len(artifact_list_payload["artifacts"]) == 2
    assert artifact_list_payload["artifacts"][0]["remote_available"] is True
    assert artifact_list_payload["artifacts"][1]["publish_status"] == "kind_not_allowed"

    artifact_item = client.get(
        "/v1/hubs/memory_profile/reports/mem-001/artifacts/mem-001-final",
        headers={**owner_headers, "X-AdaOS-Subnet-Id": "subnet-test-1", "X-AdaOS-Zone": "lab-b"},
    )
    assert artifact_item.status_code == 200
    artifact_payload = artifact_item.json()
    assert artifact_payload["exists"] is True
    assert artifact_payload["artifact"]["artifact_id"] == "mem-001-final"
    assert artifact_payload["artifact"]["fetch_strategy"] == "inline_content"
    assert artifact_payload["delivery"]["mode"] == "root_inline_content"
    assert artifact_payload["delivery"]["relay_supported"] is True
    assert artifact_payload["delivery"]["relay_reason"] == "inline_content_available_at_root"
    assert artifact_payload["transfer"]["encoding"] == "json"
    assert artifact_payload["content"]["top_allocations"] == []

    raw_artifact_item = client.get(
        "/v1/hubs/memory_profile/reports/mem-001/artifacts/mem-001-raw",
        headers={**owner_headers, "X-AdaOS-Subnet-Id": "subnet-test-1", "X-AdaOS-Zone": "lab-b"},
        params={"offset": 0, "max_bytes": 1024},
    )
    assert raw_artifact_item.status_code == 200
    raw_artifact_payload = raw_artifact_item.json()
    assert raw_artifact_payload["exists"] is False
    assert raw_artifact_payload["delivery"]["mode"] == "local_control_pull"
    assert raw_artifact_payload["delivery"]["relay_supported"] is False
    assert raw_artifact_payload["delivery"]["source_api_path"] == "/api/supervisor/memory/sessions/mem-001/artifacts/mem-001-raw"
    assert raw_artifact_payload["transfer"]["requested_max_bytes"] == 1024

    profileops_status = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={"tool_id": "hub.memory.get_status", "arguments": {"target_id": "hub:subnet-test-1"}},
    )
    assert profileops_status.status_code == 200
    status_payload = profileops_status.json()["response"]["result"]
    assert status_payload["report_count"] == 1
    assert status_payload["latest_session"]["session_id"] == "mem-001"

    profileops_sessions = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={"tool_id": "hub.memory.list_sessions", "arguments": {"target_id": "hub:subnet-test-1", "state": "finished"}},
    )
    assert profileops_sessions.status_code == 200
    sessions_payload = profileops_sessions.json()["response"]["result"]["sessions"]
    assert len(sessions_payload) == 1
    assert sessions_payload[0]["session_id"] == "mem-001"

    profileops_artifacts = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={"tool_id": "hub.memory.list_artifacts", "arguments": {"target_id": "hub:subnet-test-1", "session_id": "mem-001"}},
    )
    assert profileops_artifacts.status_code == 200
    assert len(profileops_artifacts.json()["response"]["result"]["artifacts"]) == 2

    profileops_artifact = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.memory.get_artifact",
            "arguments": {"target_id": "hub:subnet-test-1", "session_id": "mem-001", "artifact_id": "mem-001-final"},
        },
    )
    assert profileops_artifact.status_code == 200
    assert profileops_artifact.json()["response"]["result"]["artifact"]["artifact_id"] == "mem-001-final"

    profiler_audit = client.get(
        "/v1/root/mcp/audit",
        headers=owner_headers,
        params={"tool_id": "hub.memory_profile_report.ingest"},
    )
    assert profiler_audit.status_code == 200
    profiler_events = profiler_audit.json()["events"]
    assert profiler_events
    assert profiler_events[0]["meta"]["profile_ops"]["action"] == "report_ingest"
    assert profiler_events[0]["meta"]["profile_ops"]["session_id"] == "mem-001"

    profileops_activity = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={"tool_id": "hub.get_activity_log", "arguments": {"target_id": "hub:subnet-test-1", "limit": 10}},
    )
    assert profileops_activity.status_code == 200
    activity_items = profileops_activity.json()["response"]["result"]["activity"]["items"]
    assert any(item["kind"] == "profile_ops" and item["profile_ops"]["session_id"] == "mem-001" for item in activity_items)

    profileops_usage = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={"tool_id": "hub.get_capability_usage_summary", "arguments": {"target_id": "hub:subnet-test-1", "limit": 50}},
    )
    assert profileops_usage.status_code == 200
    usage_payload = profileops_usage.json()["response"]["result"]["usage"]
    assert usage_payload["planes"]["profile_ops_event_count"] >= 1


def test_root_mcp_local_execution_write_tools(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import reports as report_registry
    from adaos.services.root_mcp import service as root_mcp_service
    from adaos.services.root_mcp import targets as target_registry

    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(report_registry, "_reports_path", lambda: tmp_path / "control_reports.json")

    def fake_restart_local_service(*, service: str, allowed_services: list[str] | None = None):
        assert service == "alpha"
        assert allowed_services == ["alpha"]
        return {"mode": "local_process", "service": service, "status": {"running": True, "health_ok": True}}

    def fake_run_allowed_tests(*, target_id: str, allowed_test_paths: list[str] | None = None, requested_tests: list[str] | None = None, timeout_seconds: int = 120):
        assert target_id == "hub:subnet-test-5"
        assert allowed_test_paths == ["tests/test_sample_dummy.py"]
        assert requested_tests == ["tests/test_sample_dummy.py"]
        return {
            "target_id": target_id,
            "mode": "local_process",
            "selected_tests": requested_tests,
            "allowed_tests": allowed_test_paths,
            "status": "passed",
            "exit_code": 0,
        }

    def fake_read_test_results(*, target_id: str):
        assert target_id == "hub:subnet-test-5"
        return {"available": True, "target_id": target_id, "result": {"status": "passed", "selected_tests": ["tests/test_sample_dummy.py"]}}

    def fake_start_local_memory_profile(*, profile_mode: str, reason: str, trigger_source: str = "root_mcp"):
        assert profile_mode == "trace_profile"
        assert trigger_source == "root_mcp"
        return {
            "mode": "local_process",
            "control": {
                "ok": True,
                "control_mode": "phase2_supervisor_restart",
                "session": {"session_id": "mem-101", "session_state": "requested", "profile_mode": profile_mode},
            },
        }

    def fake_stop_local_memory_profile(session_id: str, *, reason: str):
        assert session_id == "mem-101"
        return {
            "mode": "local_process",
            "control": {
                "ok": True,
                "control_mode": "phase2_supervisor_restart",
                "session": {"session_id": session_id, "session_state": "cancelled"},
            },
        }

    def fake_retry_local_memory_profile(session_id: str, *, reason: str):
        assert session_id == "mem-101"
        return {
            "mode": "local_process",
            "control": {
                "ok": True,
                "control_mode": "phase2_supervisor_restart",
                "retry_of_session_id": session_id,
                "session": {"session_id": "mem-102", "session_state": "requested", "profile_mode": "trace_profile"},
            },
        }

    def fake_publish_local_memory_profile(session_id: str, *, reason: str):
        assert session_id == "mem-101"
        return {
            "mode": "local_process",
            "control": {
                "ok": True,
                "control_mode": "phase2_supervisor_restart",
                "session": {"session_id": session_id, "publish_state": "published"},
            },
        }

    monkeypatch.setattr(root_mcp_service, "restart_local_service", fake_restart_local_service)
    monkeypatch.setattr(root_mcp_service, "run_allowed_tests", fake_run_allowed_tests)
    monkeypatch.setattr(root_mcp_service, "read_test_results", fake_read_test_results)
    monkeypatch.setattr(root_mcp_service, "start_local_memory_profile", fake_start_local_memory_profile)
    monkeypatch.setattr(root_mcp_service, "stop_local_memory_profile", fake_stop_local_memory_profile)
    monkeypatch.setattr(root_mcp_service, "retry_local_memory_profile", fake_retry_local_memory_profile)
    monkeypatch.setattr(root_mcp_service, "publish_local_memory_profile", fake_publish_local_memory_profile)

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}
    target_id = "hub:subnet-test-5"

    report = client.post(
        "/v1/hub/control/report",
        json={
            "target_id": target_id,
            "subnet_id": "subnet-test-5",
            "environment": "test",
            "zone": "lab-f",
            "reported_at": "2026-04-07T12:20:00Z",
            "lifecycle": {"node_state": "running"},
            "operational_surface": {
                "published_by": "skill:infra_access_skill",
                "enabled": True,
                "availability": "enabled",
                "execution_mode": "local_process",
                "allowed_services": ["alpha"],
                "allowed_test_paths": ["tests/test_sample_dummy.py"],
                "allowed_deploy_refs": ["refs/heads/test-main", "refs/tags/v1"],
                "capabilities": [
                    "hub.restart_service",
                    "hub.run_allowed_tests",
                    "hub.get_test_results",
                    "hub.deploy_ref",
                    "hub.rollback_last_test_deploy",
                    "hub.memory.start_profile",
                    "hub.memory.stop_profile",
                    "hub.memory.retry_profile",
                    "hub.memory.publish_profile",
                    "hub.get_activity_log",
                    "hub.get_capability_usage_summary",
                ],
            },
        },
    )
    assert report.status_code == 200

    restart_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.restart_service",
            "arguments": {"target_id": target_id, "service": "alpha"},
        },
    )
    assert restart_call.status_code == 200
    restart_payload = restart_call.json()
    assert restart_payload["ok"] is True
    assert restart_payload["response"]["meta"]["routing_mode"] == "infra_access.local_process.service_restart"

    run_tests_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.run_allowed_tests",
            "arguments": {"target_id": target_id, "tests": ["tests/test_sample_dummy.py"]},
        },
    )
    assert run_tests_call.status_code == 200
    run_tests_payload = run_tests_call.json()
    assert run_tests_payload["ok"] is True
    assert run_tests_payload["response"]["meta"]["routing_mode"] == "infra_access.local_process.pytest"
    assert run_tests_payload["response"]["result"]["tests"]["status"] == "passed"

    get_results_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_test_results",
            "arguments": {"target_id": target_id},
        },
    )
    assert get_results_call.status_code == 200
    get_results_payload = get_results_call.json()
    assert get_results_payload["ok"] is True
    assert get_results_payload["response"]["meta"]["routing_mode"] == "infra_access.local_process.test_results"
    assert get_results_payload["response"]["result"]["test_results"]["available"] is True

    start_profile_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.memory.start_profile",
            "trace_id": "trace-profileops-1",
            "arguments": {"target_id": target_id, "profile_mode": "trace_profile"},
        },
    )
    assert start_profile_call.status_code == 200
    start_profile_payload = start_profile_call.json()
    assert start_profile_payload["ok"] is True
    assert start_profile_payload["response"]["meta"]["routing_mode"] == "profile_ops.local_process.start"
    assert start_profile_payload["response"]["result"]["profile"]["control"]["session"]["session_id"] == "mem-101"
    assert start_profile_payload["response"]["meta"]["trace"]["profile_ops"] == {
        "plane": "profile_ops",
        "action": "start_profile",
        "session_id": "mem-101",
        "profile_mode": "trace_profile",
    }

    stop_profile_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.memory.stop_profile",
            "arguments": {"target_id": target_id, "session_id": "mem-101"},
        },
    )
    assert stop_profile_call.status_code == 200
    stop_profile_payload = stop_profile_call.json()
    assert stop_profile_payload["ok"] is True
    assert stop_profile_payload["response"]["meta"]["routing_mode"] == "profile_ops.local_process.stop"
    assert stop_profile_payload["response"]["result"]["profile"]["control"]["session"]["session_state"] == "cancelled"
    assert stop_profile_payload["response"]["meta"]["trace"]["profile_ops"] == {
        "plane": "profile_ops",
        "action": "stop_profile",
        "session_id": "mem-101",
    }

    retry_profile_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.memory.retry_profile",
            "arguments": {"target_id": target_id, "session_id": "mem-101"},
        },
    )
    assert retry_profile_call.status_code == 200
    retry_profile_payload = retry_profile_call.json()
    assert retry_profile_payload["ok"] is True
    assert retry_profile_payload["response"]["meta"]["routing_mode"] == "profile_ops.local_process.retry"
    assert retry_profile_payload["response"]["result"]["profile"]["control"]["retry_of_session_id"] == "mem-101"
    assert retry_profile_payload["response"]["meta"]["trace"]["profile_ops"] == {
        "plane": "profile_ops",
        "action": "retry_profile",
        "session_id": "mem-101",
        "profile_mode": "trace_profile",
        "retry_of_session_id": "mem-101",
    }

    publish_profile_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.memory.publish_profile",
            "trace_id": "trace-profileops-1",
            "arguments": {"target_id": target_id, "session_id": "mem-101"},
        },
    )
    assert publish_profile_call.status_code == 200
    publish_profile_payload = publish_profile_call.json()
    assert publish_profile_payload["ok"] is True
    assert publish_profile_payload["response"]["meta"]["routing_mode"] == "profile_ops.local_process.publish"
    assert publish_profile_payload["response"]["result"]["profile"]["control"]["session"]["publish_state"] == "published"
    assert publish_profile_payload["response"]["meta"]["trace"]["profile_ops"] == {
        "plane": "profile_ops",
        "action": "publish_profile",
        "session_id": "mem-101",
        "publish_state": "published",
    }

    trace_audit = client.get(
        "/v1/root/mcp/audit",
        headers=owner_headers,
        params={"trace_id": "trace-profileops-1"},
    )
    assert trace_audit.status_code == 200
    trace_events = trace_audit.json()["events"]
    assert {item["tool_id"] for item in trace_events} >= {"hub.memory.start_profile", "hub.memory.publish_profile"}
    assert all(item["meta"]["profile_ops"]["plane"] == "profile_ops" for item in trace_events)
    publish_event = next(item for item in trace_events if item["event_id"] == publish_profile_payload["response"]["audit_event_id"])
    assert publish_event["meta"]["profile_ops"] == {
        "plane": "profile_ops",
        "action": "publish_profile",
        "session_id": "mem-101",
        "publish_state": "published",
    }

    activity_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={"tool_id": "hub.get_activity_log", "arguments": {"target_id": target_id, "limit": 20}},
    )
    assert activity_call.status_code == 200
    activity_items = activity_call.json()["response"]["result"]["activity"]["items"]
    assert any(item["kind"] == "profile_ops" and item["trace_id"] == "trace-profileops-1" for item in activity_items)

    usage_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={"tool_id": "hub.get_capability_usage_summary", "arguments": {"target_id": target_id, "limit": 100}},
    )
    assert usage_call.status_code == 200
    usage_payload = usage_call.json()["response"]["result"]["usage"]
    assert usage_payload["planes"]["profile_ops_event_count"] >= 2

    deploy_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.deploy_ref",
            "arguments": {"target_id": target_id, "ref": "refs/heads/test-main", "note": "pilot deploy"},
        },
    )
    assert deploy_call.status_code == 200
    deploy_payload = deploy_call.json()
    assert deploy_payload["ok"] is True
    assert deploy_payload["response"]["meta"]["routing_mode"] == "infra_access.local_process.deploy_ref"
    assert deploy_payload["response"]["result"]["deployment"]["state"]["current_ref"] == "refs/heads/test-main"
    assert deploy_payload["response"]["meta"]["trace"]["result"]["kind"] == "object"

    rollback_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.rollback_last_test_deploy",
            "arguments": {"target_id": target_id},
        },
    )
    assert rollback_call.status_code == 200
    rollback_payload = rollback_call.json()
    assert rollback_payload["ok"] is False
    assert rollback_payload["response"]["error"]["code"] == "invalid_request"

    second_deploy_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.deploy_ref",
            "arguments": {"target_id": target_id, "ref": "refs/tags/v1"},
        },
    )
    assert second_deploy_call.status_code == 200
    second_deploy_payload = second_deploy_call.json()
    assert second_deploy_payload["ok"] is True

    rollback_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.rollback_last_test_deploy",
            "arguments": {"target_id": target_id},
        },
    )
    assert rollback_call.status_code == 200
    rollback_payload = rollback_call.json()
    assert rollback_payload["ok"] is True
    assert rollback_payload["response"]["meta"]["routing_mode"] == "infra_access.local_process.rollback"
    assert rollback_payload["response"]["result"]["deployment"]["state"]["current_ref"] == "refs/heads/test-main"


def test_root_mcp_operational_tool_requires_published_skill_capability(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import reports as report_registry
    from adaos.services.root_mcp import targets as target_registry

    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(report_registry, "_reports_path", lambda: tmp_path / "control_reports.json")

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}
    target_id = "hub:subnet-test-2"

    report = client.post(
        "/v1/hub/control/report",
        json={
            "target_id": target_id,
            "subnet_id": "subnet-test-2",
            "environment": "test",
            "zone": "lab-c",
            "reported_at": "2026-04-07T12:05:00Z",
            "lifecycle": {"node_state": "running"},
            "operational_surface": {
                "published_by": "skill:infra_access_skill",
                "enabled": True,
                "availability": "enabled",
                "capabilities": ["hub.get_status"],
            },
        },
    )
    assert report.status_code == 200

    runtime_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_runtime_summary",
            "arguments": {"target_id": target_id},
        },
    )
    assert runtime_call.status_code == 200
    runtime_payload = runtime_call.json()
    assert runtime_payload["ok"] is False
    assert runtime_payload["response"]["error"]["code"] == "capability_not_published"


def test_root_mcp_local_execution_tools_require_local_process_route(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import reports as report_registry
    from adaos.services.root_mcp import targets as target_registry

    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(report_registry, "_reports_path", lambda: tmp_path / "control_reports.json")

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}
    target_id = "hub:subnet-test-4"

    report = client.post(
        "/v1/hub/control/report",
        json={
            "target_id": target_id,
            "subnet_id": "subnet-test-4",
            "environment": "test",
            "zone": "lab-e",
            "reported_at": "2026-04-07T12:15:00Z",
            "lifecycle": {"node_state": "running"},
            "operational_surface": {
                "published_by": "skill:infra_access_skill",
                "enabled": True,
                "availability": "enabled",
                "execution_mode": "reported_only",
                "capabilities": ["hub.get_logs", "hub.run_healthchecks"],
            },
        },
    )
    assert report.status_code == 200

    logs_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_logs",
            "arguments": {"target_id": target_id, "tail": 10},
        },
    )
    assert logs_call.status_code == 200
    logs_payload = logs_call.json()
    assert logs_payload["ok"] is False
    assert logs_payload["response"]["error"]["code"] == "execution_route_unavailable"


def test_root_mcp_token_tools_require_target_token_management(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import reports as report_registry
    from adaos.services.root_mcp import targets as target_registry

    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(report_registry, "_reports_path", lambda: tmp_path / "control_reports.json")

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}
    target_id = "hub:subnet-test-4b"

    report = client.post(
        "/v1/hub/control/report",
        json={
            "target_id": target_id,
            "subnet_id": "subnet-test-4b",
            "environment": "test",
            "zone": "lab-e",
            "reported_at": "2026-04-07T12:16:00Z",
            "lifecycle": {"node_state": "running"},
            "operational_surface": {
                "published_by": "skill:infra_access_skill",
                "enabled": True,
                "availability": "enabled",
                "capabilities": ["hub.issue_access_token", "hub.list_access_tokens", "hub.revoke_access_token"],
            },
        },
    )
    assert report.status_code == 200

    token_call = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.issue_access_token",
            "arguments": {"target_id": target_id, "audience": "codex-vscode"},
        },
    )
    assert token_call.status_code == 200
    token_payload = token_call.json()
    assert token_payload["ok"] is False
    assert token_payload["response"]["error"]["code"] == "token_management_unavailable"


def test_root_mcp_can_require_verified_control_reports(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    monkeypatch.setenv("ADAOS_ROOT_HUB_REPORT_TOKEN", "hub-report-secret")
    monkeypatch.setenv("ADAOS_ROOT_MCP_REQUIRE_VERIFIED_REPORTS", "1")
    from adaos.services.root_mcp import reports as report_registry
    from adaos.services.root_mcp import targets as target_registry

    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(report_registry, "_reports_path", lambda: tmp_path / "control_reports.json")

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}
    target_id = "hub:subnet-test-3"
    base_report = {
        "target_id": target_id,
        "subnet_id": "subnet-test-3",
        "environment": "test",
        "zone": "lab-d",
        "reported_at": "2026-04-07T12:10:00Z",
        "lifecycle": {"node_state": "running"},
        "operational_surface": {
            "published_by": "skill:infra_access_skill",
            "enabled": True,
            "availability": "enabled",
            "capabilities": ["hub.get_status"],
        },
    }

    unverified = client.post("/v1/hub/control/report", json=base_report)
    assert unverified.status_code == 200
    assert unverified.json()["report_verified"] is False

    denied = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_status",
            "arguments": {"target_id": target_id},
        },
    )
    assert denied.status_code == 200
    denied_payload = denied.json()
    assert denied_payload["ok"] is False
    assert denied_payload["response"]["error"]["code"] == "report_unverified"

    verified = client.post(
        "/v1/hub/control/report",
        headers={"X-AdaOS-Hub-Report-Token": "hub-report-secret"},
        json={**base_report, "reported_at": "2026-04-07T12:11:00Z"},
    )
    assert verified.status_code == 200
    assert verified.json()["auth"]["method"] == "hub_report_token"
    assert verified.json()["report_verified"] is True

    allowed = client.post(
        "/v1/root/mcp/call",
        headers=owner_headers,
        json={
            "tool_id": "hub.get_status",
            "arguments": {"target_id": target_id},
        },
    )
    assert allowed.status_code == 200
    allowed_payload = allowed.json()
    assert allowed_payload["ok"] is True
    assert allowed_payload["response"]["meta"]["report_verified"] is True


def test_root_mcp_access_token_rejects_scope_override(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    from adaos.services.root_mcp import targets as target_registry
    from adaos.services.root_mcp import tokens as token_registry

    monkeypatch.setattr(target_registry, "_registry_path", lambda: tmp_path / "managed_targets.json")
    monkeypatch.setattr(token_registry, "_tokens_path", lambda: tmp_path / "access_tokens.json")

    client = _make_client()
    owner_headers = {"X-Owner-Token": "owner-secret"}
    client.post(
        "/v1/root/mcp/targets",
        headers=owner_headers,
        json={
            "target_id": "hub:test-extra",
            "title": "Extra Test Hub",
            "kind": "hub",
            "environment": "test",
            "status": "online",
            "zone": "lab-b",
            "subnet_id": "subnet:extra",
        },
    )
    issued = client.post(
        "/v1/root/mcp/access-tokens",
        headers=owner_headers,
        json={"audience": "codex-vscode", "target_id": "hub:test-extra"},
    )
    token = issued.json()["token"]["access_token"]

    resp = client.get(
        "/v1/root/mcp/foundation",
        headers={
            "Authorization": f"Bearer {token}",
            "X-AdaOS-Zone": "other-zone",
        },
    )
    assert resp.status_code == 403
    detail = resp.json()["detail"]
    assert detail["code"] == "zone_mismatch"


def test_root_mcp_placeholder_tool_returns_structured_error(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    headers = {"X-Owner-Token": "owner-secret"}
    targets = client.get("/v1/root/mcp/targets", headers=headers)
    assert targets.status_code == 200
    target_id = targets.json()["targets"][0]["target_id"]

    resp = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "hub.deploy_ref",
            "request_id": "req-root-mcp-2",
            "arguments": {"target_id": target_id, "ref": "refs/heads/main"},
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is False
    envelope = payload["response"]
    assert envelope["tool_id"] == "hub.deploy_ref"
    assert envelope["status"] == "error"
    assert envelope["error"]["code"] == "capability_not_published"
    assert "hub.deploy_ref" not in envelope["meta"]["published_capabilities"]


def test_root_mcp_descriptor_not_found_is_structured(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-secret")
    client = _make_client()
    headers = {"X-Owner-Token": "owner-secret"}

    resp = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "development.get_descriptor_set",
            "request_id": "req-root-mcp-3",
            "arguments": {"descriptor_id": "missing_descriptor"},
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is False
    envelope = payload["response"]
    assert envelope["status"] == "error"
    assert envelope["error"]["code"] == "not_found"


def test_root_mcp_bearer_is_read_only_by_default(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_ROOT_BEARER_TOKEN", "bearer-secret")
    client = _make_client()
    headers = {"Authorization": "Bearer bearer-secret"}

    descriptors = client.get("/v1/root/mcp/descriptors", headers=headers)
    assert descriptors.status_code == 200

    targets = client.get("/v1/root/mcp/targets", headers=headers)
    assert targets.status_code == 200
    target_id = targets.json()["targets"][0]["target_id"]

    resp = client.post(
        "/v1/root/mcp/call",
        headers=headers,
        json={
            "tool_id": "hub.deploy_ref",
            "request_id": "req-root-mcp-4",
            "arguments": {"target_id": target_id, "ref": "refs/heads/main"},
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is False
    assert payload["response"]["error"]["code"] == "forbidden"


_ABI_SCHEMA_FILES = {
    "builder_task_schema": "abi/builder.task.v1.schema.json",
    "builder_realize_request_schema": "abi/builder.realize_request.v1.schema.json",
    "builder_draft_schema": "abi/builder.draft.v1.schema.json",
    "skill_manifest_schema": "services/skill/skill_schema.json",
    "scenario_manifest_schema": "abi/scenario.schema.json",
    "nlu_teacher_schema": "abi/nlu.teacher.v1.schema.json",
    "skill_factory_dev_node_registration_schema": "abi/skill_factory.dev_node_registration.v1.schema.json",
    "skill_factory_dev_task_assignment_schema": "abi/skill_factory.dev_task_assignment.v1.schema.json",
    "skill_factory_dev_result_schema": "abi/skill_factory.dev_result.v1.schema.json",
    "skill_factory_dev_ready_event_schema": "abi/skill_factory.dev_ready_event.v1.schema.json",
    "skill_factory_dev_task_failure_schema": "abi/skill_factory.dev_task_failure.v1.schema.json",
    "descriptor_overview_row_schema": "abi/descriptor.overview_row.v1.schema.json",
    "context_capsule_schema": "abi/context.capsule.v2.schema.json",
    "context_relationship_schema": "abi/context.relationship.v1.schema.json",
    "context_subject_binding_schema": "abi/context.subject_binding.v1.schema.json",
    "context_plan_schema": "abi/context.plan.v1.schema.json",
    "context_delta_schema": "abi/context.delta.v1.schema.json",
    "context_receipt_schema": "abi/agent.context_receipt.v1.schema.json",
    "context_memory_candidate_schema": "abi/context.memory_candidate.v1.schema.json",
}


@pytest.fixture(params=tuple(_ABI_SCHEMA_FILES))
def abi_descriptor_id(request) -> str:
    return request.param


def _read_canonical_abi(descriptor_id: str) -> dict:
    package_dir = Path(__file__).resolve().parents[1] / "src" / "adaos"
    return json.loads((package_dir / _ABI_SCHEMA_FILES[descriptor_id]).read_text(encoding="utf-8"))


def _descriptor_payload_without_delivery_times(value):
    if isinstance(value, dict):
        return {
            key: _descriptor_payload_without_delivery_times(item)
            for key, item in value.items()
            if key not in {"generated_at", "fresh_until", "issued_at"}
        }
    if isinstance(value, list):
        return [_descriptor_payload_without_delivery_times(item) for item in value]
    return value


def _expected_abi_overview(entry: dict, descriptor_id: str) -> dict:
    identity = {
        "row_id": descriptor_id,
        "kind": "descriptor.schema",
        "title": entry["title"],
        "summary": entry["summary"],
        "version": None,
        "stability": "stable",
        "side_effects": None,
        "owner": "root",
        "schema_id": descriptor_id,
        "required_args_digest": None,
        "capability_digest": canonical_payload_digest(entry["tags"]),
    }
    fingerprint = canonical_payload_digest(identity)
    return {
        "schema": "adaos.descriptor.overview_row.v1",
        **identity,
        "fingerprint": fingerprint,
        "freshness": {"state": "descriptor_bound"},
        "drill_down": {
            "descriptor_id": descriptor_id,
            "item_id": descriptor_id,
            "content_hash": fingerprint,
        },
        "metadata": {},
    }


def test_abi_descriptor_keeps_overview_identity(abi_descriptor_id):
    from adaos.services.root_mcp.service import list_descriptor_registry

    entries = list_descriptor_registry()
    [entry] = [item for item in entries if item["descriptor_id"] == abi_descriptor_id]
    expected = _expected_abi_overview(entry, abi_descriptor_id)
    overview = dict(entry["overview"])
    overview["metadata"] = {
        key: value for key, value in overview["metadata"].items() if key != "abi"
    }

    assert entry["descriptor_class"] == "schema"
    assert entry["stability"] == "stable"
    assert entry["source"] == {"kind": abi_descriptor_id, "published_by": "root"}
    assert entry["drill_down"] == expected["drill_down"]
    assert entry["fingerprint"] == expected["fingerprint"]
    assert overview == expected


def test_abi_descriptor_keeps_canonical_detail_and_etag(abi_descriptor_id, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from adaos.services.root_mcp.descriptor_search import get_descriptor_item
    from adaos.services.root_mcp.registry import get_descriptor_set

    schema = _read_canonical_abi(abi_descriptor_id)
    etag = canonical_payload_digest(_descriptor_payload_without_delivery_times(schema))
    descriptor = get_descriptor_set(abi_descriptor_id, level="std")
    overview = _expected_abi_overview(descriptor, abi_descriptor_id)

    assert descriptor["descriptor_id"] == abi_descriptor_id
    assert descriptor["overview"] == overview
    assert descriptor["drill_down"] == overview["drill_down"]
    assert descriptor["payload"] == schema
    assert descriptor["etag"] == etag
    assert descriptor["delivery"] == {"mode": "full", "etag": etag, "cache": "content-addressed"}
    integrity = descriptor["metadata"]["integrity"]
    assert integrity["status"] == "signed"
    assert integrity["statement"]["content_digest"] == etag
    assert integrity["statement"]["provenance"]["descriptor_id"] == abi_descriptor_id
    assert integrity["signature"]["key_id"] == integrity["key"]["key_id"]
    public_key = Ed25519PublicKey.from_public_bytes(b64decode(integrity["key"]["public_key_b64"]))
    public_key.verify(
        b64decode(integrity["signature"]["signature_b64"]),
        canonical_json_bytes(integrity["statement"]),
    )

    exact = get_descriptor_item(abi_descriptor_id, abi_descriptor_id, level="std")
    assert exact["schema"] == "adaos.descriptor.item.v1"
    assert exact["descriptor_id"] == exact["item_id"] == abi_descriptor_id
    assert exact["level"] == "std"
    item = exact["item"]
    assert item.keys() == descriptor.keys()
    assert {key: value for key, value in item.items() if key != "metadata"} == {
        key: value for key, value in descriptor.items() if key != "metadata"
    }
    receipt = exact["receipt"]
    assert receipt["schema"] == "adaos.descriptor.item_receipt.v1"
    assert receipt["descriptor_id"] == receipt["item_id"] == abi_descriptor_id
    assert receipt["selection_reason"] == "exact_item_id"
    assert receipt["descriptor_etag"] == etag
    assert receipt["integrity"] == item["metadata"]["integrity"] == integrity
    assert receipt["provenance"] == item["metadata"]["provenance"]
    assert receipt["source_digests"]["item"] == canonical_payload_digest(item)

    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-abi-fixture")
    with _make_client() as client:
        response = client.get(
            f"/v1/root/mcp/descriptors/{abi_descriptor_id}",
            headers={"X-Owner-Token": "owner-abi-fixture"},
            params={"if_none_match": etag},
        )
    assert response.status_code == 200
    assert response.headers["etag"] == f'"{etag}"'
    conditional = response.json()["descriptor"]
    assert conditional["etag"] == etag
    assert conditional["delivery"] == {
        "mode": "not_modified",
        "etag": etag,
        "cache": "content-addressed",
    }
    assert conditional["payload"] is None
    assert conditional["metadata"]["integrity"] == integrity


def test_builder_abi_search_keeps_headers_digest_and_cursor():
    from adaos.services.root_mcp.descriptor_search import search_descriptors
    from adaos.services.root_mcp.registry import list_descriptor_sets

    descriptor_ids = ["builder_task_schema", "builder_realize_request_schema"]
    entries = {entry["descriptor_id"]: entry for entry in list_descriptor_sets()}
    headers = []
    for descriptor_id in descriptor_ids:
        entry = entries[descriptor_id]
        overview = _expected_abi_overview(entry, descriptor_id)
        headers.append(
            {
                "descriptor_id": descriptor_id,
                "item_id": descriptor_id,
                "kind": overview["kind"],
                "title": entry["title"],
                "summary": entry["summary"],
                "owner": "root",
                "stability": "stable",
                "fingerprint": overview["fingerprint"],
                "drill_down": {"descriptor_id": descriptor_id, "item_id": descriptor_id},
                "tags": entry["tags"],
            }
        )

    query = "builder schema"
    field_mask = [key for key in headers[0] if key != "tags"] + ["rank"]
    digest = canonical_payload_digest({"items": headers, "field_mask": field_mask})
    query_digest = canonical_payload_digest(
        {"query": query, "descriptor_ids": sorted(descriptor_ids), "kinds": []}
    )
    first = search_descriptors(query, descriptor_ids=descriptor_ids, limit=1)
    assert first["next_cursor"]
    second = search_descriptors(
        query, descriptor_ids=descriptor_ids, limit=1, cursor=first["next_cursor"]
    )
    for rank, (page, header) in enumerate(zip((first, second), headers, strict=True), start=1):
        expected_item = {key: value for key, value in header.items() if key != "tags"}
        assert page["schema"] == "adaos.descriptor.search.v1"
        assert page["query_digest"] == query_digest
        assert page["digest"] == digest
        assert page["field_mask"] == field_mask
        assert page["count"] == page["limit"] == 1
        assert page["total_count"] == 2
        assert page["offset"] == rank - 1
        assert page["items"] == [{**expected_item, "rank": rank}]

    assert first["has_more"] is True
    assert second["has_more"] is False
    assert second["next_cursor"] is None


def test_descriptor_bundle_keeps_published_abi_details():
    from adaos.services.root_mcp.registry import get_descriptor_set, list_descriptor_sets

    entries = {
        entry["descriptor_id"]: entry
        for entry in list_descriptor_sets()
        if entry["descriptor_id"] != "descriptor_bundle"
    }
    bundle = get_descriptor_set("descriptor_bundle", level="std")
    payload = bundle["payload"]
    assert payload["bundle_id"] == "root_descriptor_bundle"
    assert payload["descriptor_count"] == len(entries)
    assert [item["descriptor_id"] for item in payload["descriptors"]] == list(entries)
    assert bundle["etag"] == canonical_payload_digest(
        _descriptor_payload_without_delivery_times(payload)
    )
    assert bundle["metadata"]["integrity"]["statement"]["content_digest"] == bundle["etag"]

    details = {item["descriptor_id"]: item for item in payload["descriptors"]}
    for descriptor_id in _ABI_SCHEMA_FILES:
        item = details[descriptor_id]
        schema = _read_canonical_abi(descriptor_id)
        overview = _expected_abi_overview(entries[descriptor_id], descriptor_id)
        assert item["payload"] == schema
        assert item["overview"] == overview
        assert item["drill_down"] == overview["drill_down"]
        assert item["fingerprint"] == overview["fingerprint"]
        assert item["etag"] == canonical_payload_digest(
            _descriptor_payload_without_delivery_times(schema)
        )


def _listed_abi_entry(descriptor_id):
    from adaos.services.root_mcp.service import list_descriptor_registry

    [entry] = [
        item for item in list_descriptor_registry() if item["descriptor_id"] == descriptor_id
    ]
    return entry


def _required_abi_metadata(entry):
    metadata = entry["overview"]["metadata"].get("abi")
    assert isinstance(metadata, dict), f"missing overview.metadata.abi for {entry['descriptor_id']}"
    return metadata


def _canonical_abi_sha256(schema):
    encoded = json.dumps(
        schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return "sha256:" + sha256(encoded).hexdigest()


@pytest.fixture
def abi_loads(monkeypatch):
    from adaos.services.root_mcp import registry

    package_dir = Path(__file__).resolve().parents[1] / "src" / "adaos"
    descriptor_ids = {package_dir / filename: key for key, filename in _ABI_SCHEMA_FILES.items()}
    load_json = registry._load_json
    loads = []

    def record_schema_load(path):
        descriptor_id = descriptor_ids.get(path)
        if descriptor_id is not None:
            loads.append(descriptor_id)
        return load_json(path)

    monkeypatch.setattr(registry, "_load_json", record_schema_load)
    return loads


@pytest.fixture
def abi_catalog_client(monkeypatch):
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "owner-abi-catalog-fixture")
    with _make_client() as client:
        client.headers["X-Owner-Token"] = "owner-abi-catalog-fixture"
        yield client


def test_abi_catalog_metadata_matches_canonical_schema(abi_descriptor_id):
    from jsonschema import Draft202012Validator

    schema = _read_canonical_abi(abi_descriptor_id)
    entry = _listed_abi_entry(abi_descriptor_id)
    overview_schema = _read_canonical_abi("descriptor_overview_row_schema")
    Draft202012Validator(overview_schema).validate(entry["overview"])
    metadata = _required_abi_metadata(entry)

    if "$id" in schema:
        assert metadata["canonical_id"] == schema["$id"]
        version = schema["$id"].removesuffix(".schema.json").rsplit(".", 1)[-1]
        assert metadata["version"] == version
    assert metadata["title"] == schema.get("title", entry["title"])
    assert metadata["dialect"] == schema["$schema"]
    assert metadata["schema_content_digest"] == _canonical_abi_sha256(schema)


@pytest.mark.parametrize(
    ("change", "same_digest"),
    [
        ("object-key-order", True),
        ("array-order", False),
        ("nested-constraint", False),
        ("generated-at", False),
        ("fresh-until-and-issued-at", False),
    ],
)
def test_abi_full_digest_is_canonical_and_keeps_schema_unchanged(
    monkeypatch, change, same_digest
):
    from adaos.services.root_mcp import registry

    descriptor_id = "builder_realize_request_schema"
    canonical = _read_canonical_abi(descriptor_id)
    variant = deepcopy(canonical)
    snapshot = variant["properties"]["snapshot_context"]["properties"]
    match change:
        case "object-key-order":
            variant = {key: variant[key] for key in reversed(variant)}
        case "array-order":
            policy = variant["properties"]["realization_policy"]["properties"]
            policy["classification"]["enum"].reverse()
        case "nested-constraint":
            variant["$defs"]["repoRef"]["properties"]["sparse_paths"]["minItems"] = 2
        case "generated-at":
            snapshot["generated_at"]["maxLength"] = 64
        case "fresh-until-and-issued-at":
            snapshot["fresh_until"] = {"type": "string", "format": "date-time"}
            snapshot["issued_at"] = {"type": "string", "format": "date-time"}

    expected = tuple(_canonical_abi_sha256(schema) for schema in (canonical, variant))
    assert (expected[0] == expected[1]) is same_digest
    entries = []
    for schema in (canonical, variant, variant):
        before = json.dumps(schema, ensure_ascii=False, allow_nan=False)
        monkeypatch.setattr(registry, "_builder_realize_request_schema", lambda: schema)
        entries.append(_listed_abi_entry(descriptor_id))
        assert json.dumps(schema, ensure_ascii=False, allow_nan=False) == before

    published_digests = tuple(
        _required_abi_metadata(entry)["schema_content_digest"] for entry in entries
    )
    assert published_digests == (expected[0], expected[1], expected[1])


def test_abi_catalog_derives_declared_version_from_uri(monkeypatch):
    from adaos.services.root_mcp import registry

    schema = _read_canonical_abi("builder_task_schema")
    schema["$id"] = "adaos://abi/builder.task.v12.schema.json"
    monkeypatch.setattr(registry, "_builder_task_schema", lambda: schema)

    metadata = _required_abi_metadata(_listed_abi_entry("builder_task_schema"))
    assert metadata["canonical_id"] == schema["$id"]
    assert metadata["version"] == "v12"


@pytest.mark.parametrize("page_kind", ["with-abi", "without-abi", "empty", "max-page"])
def test_abi_mcp_list_projects_only_returned_page(abi_catalog_client, abi_loads, page_kind):
    from adaos.services.root_mcp.codex_bridge import _tool_text
    from adaos.services.root_mcp.output_profile import measure_output
    from adaos.services.root_mcp.registry import list_descriptor_sets

    catalog = list_descriptor_sets()
    abi_loads.clear()
    offset = len(catalog) if page_kind == "empty" else 0
    arguments = {"offset": offset}
    if page_kind == "max-page":
        arguments["limit"] = 64
    elif page_kind != "with-abi":
        arguments["limit"] = 1
    limit = arguments.get("limit", 8)
    expected_ids = [item["descriptor_id"] for item in catalog[offset : offset + limit]]
    expected_abis = [descriptor_id for descriptor_id in expected_ids if descriptor_id in _ABI_SCHEMA_FILES]
    if page_kind == "with-abi":
        assert 0 < len(expected_abis) < len(_ABI_SCHEMA_FILES)
    elif page_kind == "max-page":
        assert set(expected_abis) == set(_ABI_SCHEMA_FILES)
    else:
        assert not expected_abis

    call = abi_catalog_client.post(
        "/v1/root/mcp/call",
        json={"tool_id": "development.list_descriptor_sets", "arguments": arguments},
    )
    assert call.status_code == 200
    envelope = call.json()["response"]
    assert envelope["ok"] is True
    page = envelope["result"]
    assert [item["descriptor_id"] for item in page["descriptors"]] == expected_ids
    assert page["count"] == len(expected_ids)
    assert page["total_count"] == len(catalog)
    assert page["limit"] == limit
    assert page["offset"] == offset
    has_more = offset + len(expected_ids) < len(catalog)
    assert page["has_more"] is has_more
    assert page["next_offset"] == (offset + len(expected_ids) if has_more else None)

    profile = envelope["meta"]["trace"]["result"]
    measurement = measure_output(page)
    assert {key: profile[key] for key in measurement} == measurement
    if page_kind == "max-page":
        assert measurement["serialized_bytes"] <= 65_536
    else:
        rendered = _tool_text(envelope)
        projection = rendered["_meta"]["adaos/modelProjection"]
        assert projection["output_limited"] is False
        assert projection["bytes"] <= projection["limit_bytes"]
        assert rendered["structuredContent"]["result"] == page

    projected_ids = [
        item["descriptor_id"] for item in page["descriptors"] if "abi" in item["overview"]["metadata"]
    ]
    assert projected_ids == expected_abis, "MCP page is missing the expected ABI overviews"
    assert Counter(abi_loads) == Counter(expected_abis)


def test_abi_http_catalog_preserves_unenriched_descriptors(abi_catalog_client, monkeypatch):
    import asyncio

    from adaos.services.root_mcp import registry

    load_json = registry._load_json

    def load_schema(path):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return load_json(path)

    expected = registry.list_descriptor_sets()
    monkeypatch.setattr(registry, "_load_json", load_schema)
    response = abi_catalog_client.get("/v1/root/mcp/descriptors")
    assert response.status_code == 200
    rows = response.json()["descriptors"]
    assert [row["descriptor_id"] for row in rows] == [row["descriptor_id"] for row in expected]
    for row, base in zip(rows, expected, strict=True):
        if base["descriptor_id"] not in _ABI_SCHEMA_FILES:
            assert row == base

    projected = {row["descriptor_id"] for row in rows if "abi" in row["overview"]["metadata"]}
    assert projected == set(_ABI_SCHEMA_FILES), f"HTTP catalog is missing ABI overviews: {projected!r}"


@pytest.mark.parametrize("surface", ["search", "descriptor-set", "descriptor-item", "scoped-plane"])
def test_abi_discovery_and_detail_avoid_extra_schema_loads(
    abi_catalog_client, abi_loads, surface
):
    from adaos.services.root_mcp.descriptor_search import get_descriptor_item, search_descriptors
    from adaos.services.root_mcp.registry import get_descriptor_set

    descriptor_id = "builder_task_schema"
    if surface == "search":
        result = search_descriptors("builder task", descriptor_ids=[descriptor_id], limit=1)
        [header] = result["items"]
        assert header["descriptor_id"] == descriptor_id
        assert "metadata" not in header and "abi" not in header
        assert abi_loads == []
    elif surface == "scoped-plane":
        response = abi_catalog_client.get("/v1/root/mcp/descriptors/mcp_plane_registry")
        assert response.status_code == 200
        result = response.json()["descriptor"]
        assert result["delivery"]["cache"] == "current-scope"
        assert result["cache"]["enabled"] is False
        assert "abi" not in result["overview"]["metadata"]
        assert abi_loads == []
    else:
        result = (
            get_descriptor_set(descriptor_id)
            if surface == "descriptor-set"
            else get_descriptor_item(descriptor_id, descriptor_id)["item"]
        )
        assert "abi" not in result["overview"]["metadata"]
        assert abi_loads == [descriptor_id]


def test_abi_catalog_reports_unavailable_schema_metadata(monkeypatch):
    from adaos.services.root_mcp import registry

    descriptor_id = "builder_task_schema"
    [base] = [
        entry for entry in registry.list_descriptor_sets() if entry["descriptor_id"] == descriptor_id
    ]
    monkeypatch.setattr(registry, "_builder_task_schema", dict)

    records = []

    def capture_record(record: logging.LogRecord) -> bool:
        records.append(record)
        return True

    logger = logging.getLogger(registry.__name__)
    logger.addFilter(capture_record)
    try:
        entry = _listed_abi_entry(descriptor_id)
    finally:
        logger.removeFilter(capture_record)

    assert entry == base
    assert "abi" not in entry["overview"]["metadata"]
    warnings = [
        record
        for record in records
        if record.levelno == logging.WARNING
        and "schema_metadata_unavailable" in record.getMessage()
    ]
    assert len(warnings) == 1, "missing schema_metadata_unavailable warning for builder_task_schema"
    [warning] = warnings
    fields = getattr(warning, "extra", {})
    assert (getattr(warning, "descriptor_id", None) or fields.get("descriptor_id")) == descriptor_id
    assert "payload" not in fields and "payload" not in vars(warning)
    assert "{}" not in warning.getMessage()


def test_abi_mcp_overview_digests_match_exact_item(abi_catalog_client, abi_descriptor_id):
    from jsonschema import Draft202012Validator
    from jsonschema.validators import validator_for
    from adaos.services.root_mcp.registry import list_descriptor_sets

    descriptor_id = abi_descriptor_id
    canonical = _read_canonical_abi(descriptor_id)
    validator_for(canonical).check_schema(canonical)
    offset = [entry["descriptor_id"] for entry in list_descriptor_sets()].index(descriptor_id)
    response = abi_catalog_client.post(
        "/v1/root/mcp/call",
        json={
            "tool_id": "development.list_descriptor_sets",
            "arguments": {"offset": offset, "limit": 1},
        },
    )
    assert response.status_code == 200
    envelope = response.json()["response"]
    assert envelope["ok"] is True
    [entry] = envelope["result"]["descriptors"]
    assert entry["descriptor_id"] == descriptor_id
    overview = entry["overview"]
    Draft202012Validator(_read_canonical_abi("descriptor_overview_row_schema")).validate(overview)
    assert overview["schema_id"] == descriptor_id
    assert overview["stability"] == "stable"
    locator = overview["drill_down"]
    assert locator["descriptor_id"] == locator["item_id"] == descriptor_id
    metadata = _required_abi_metadata(entry)

    detail = abi_catalog_client.post(
        "/v1/root/mcp/call",
        json={
            "tool_id": "development.get_descriptor_item",
            "arguments": {
                "descriptor_id": locator["descriptor_id"],
                "item_id": locator["item_id"],
                "level": "std",
            },
        },
    )
    assert detail.status_code == 200
    envelope = detail.json()["response"]
    assert envelope["ok"] is True
    payload = envelope["result"]["descriptor_item"]["item"]["payload"]
    assert payload == canonical
    assert metadata["schema_content_digest"] == _canonical_abi_sha256(payload)
    assert metadata.get("root_required_digest") == _canonical_abi_sha256(
        sorted(payload.get("required", []))
    ), f"incorrect root_required_digest for {descriptor_id}"


@pytest.mark.parametrize("change", ["root-order", "root-membership", "nested-required", "absent-to-empty"])
def test_abi_root_required_digest_normalizes_only_root(monkeypatch, change):
    from jsonschema import Draft202012Validator
    from adaos.services.root_mcp import registry

    if change == "absent-to-empty":
        descriptor_id = "nlu_teacher_schema"
        loader = "_nlu_teacher_schema"
    else:
        descriptor_id = "builder_realize_request_schema"
        loader = "_builder_realize_request_schema"
    canonical = _read_canonical_abi(descriptor_id)
    variant = deepcopy(canonical)
    match change:
        case "root-order":
            variant["required"].reverse()
        case "root-membership":
            variant["required"].pop()
        case "nested-required":
            variant["$defs"]["repoRef"]["required"].pop()
        case "absent-to-empty":
            assert "required" not in canonical
            variant["required"] = []

    metadata = []
    for schema in (canonical, variant):
        Draft202012Validator.check_schema(schema)
        before = deepcopy(schema)
        monkeypatch.setattr(registry, loader, lambda: schema)
        metadata.append(_required_abi_metadata(_listed_abi_entry(descriptor_id)))
        assert schema == before

    expected = [
        _canonical_abi_sha256(sorted(schema.get("required", [])))
        for schema in (canonical, variant)
    ]
    assert (expected[0] == expected[1]) is (change != "root-membership")
    assert [item["schema_content_digest"] for item in metadata] == [
        _canonical_abi_sha256(canonical), _canonical_abi_sha256(variant)
    ]
    assert metadata[0]["schema_content_digest"] != metadata[1]["schema_content_digest"]
    assert [item.get("root_required_digest") for item in metadata] == expected


@pytest.mark.parametrize("descriptor_id", ["skill_manifest_schema", "scenario_manifest_schema"])
def test_abi_manifest_version_is_explicitly_null(descriptor_id):
    schema = _read_canonical_abi(descriptor_id)
    assert "$id" not in schema
    assert "version" in schema["properties"]
    metadata = _required_abi_metadata(_listed_abi_entry(descriptor_id))
    assert "version" in metadata
    assert metadata["version"] is None


@pytest.mark.parametrize("required", [None, "schema", ["schema", 1], ["schema", "schema"]])
def test_abi_invalid_required_preserves_unenriched_row(monkeypatch, required):
    from jsonschema import Draft202012Validator, SchemaError
    from adaos.services.root_mcp import registry

    descriptor_id = "builder_task_schema"
    schema = _read_canonical_abi(descriptor_id)
    schema["required"] = required
    with pytest.raises(SchemaError):
        Draft202012Validator.check_schema(schema)
    [base] = [
        entry for entry in registry.list_descriptor_sets() if entry["descriptor_id"] == descriptor_id
    ]
    monkeypatch.setattr(registry, "_builder_task_schema", lambda: schema)
    assert _listed_abi_entry(descriptor_id) == base


def test_abi_unrecognized_declared_version_keeps_existing_projection(monkeypatch):
    from adaos.services.root_mcp import registry

    schema = _read_canonical_abi("builder_task_schema")
    schema["$id"] = "adaos://abi/builder.task.v01.schema.json"
    monkeypatch.setattr(registry, "_builder_task_schema", lambda: schema)
    metadata = _required_abi_metadata(_listed_abi_entry("builder_task_schema"))
    assert metadata["canonical_id"] == schema["$id"]
    assert "version" not in metadata


@pytest.mark.parametrize("descriptor_id", ["builder_task_schema", "builder_realize_request_schema"])
def test_builder_abi_overview_is_smaller_than_exact_schema(descriptor_id):
    from adaos.domain.artifact_release import canonical_json_bytes
    from adaos.services.root_mcp.descriptor_search import get_descriptor_item

    entry = _listed_abi_entry(descriptor_id)
    _required_abi_metadata(entry)
    overview = entry["overview"]
    locator = overview["drill_down"]
    payload = get_descriptor_item(
        locator["descriptor_id"], locator["item_id"], level="std"
    )["item"]["payload"]
    overview_json = canonical_json_bytes(overview)
    full_json = canonical_json_bytes(payload)

    assert len(overview_json) < len(full_json)
    assert len(overview_json.decode("utf-8")) < len(full_json.decode("utf-8"))


@pytest.mark.parametrize(
    "problem",
    [
        "missing-dialect",
        "array",
        "scalar",
        "nan",
        "positive-infinity",
        "negative-infinity",
        "null-dialect",
        "numeric-dialect",
        "empty-dialect",
        "null-id",
        "numeric-id",
        "blank-id",
        "null-title",
        "numeric-title",
    ],
)
def test_abi_catalog_preserves_base_row_for_invalid_schema_metadata(monkeypatch, problem):
    from adaos.services.root_mcp import registry
    from adaos.services.root_mcp.service import list_descriptor_registry

    descriptor_id = "builder_task_schema"
    schema = _read_canonical_abi(descriptor_id)
    match problem:
        case "missing-dialect":
            del schema["$schema"]
        case "array":
            schema = [schema]
        case "scalar":
            schema = True
        case "nan":
            schema["default"] = {"value": float("nan")}
        case "positive-infinity":
            schema["default"] = {"value": float("inf")}
        case "negative-infinity":
            schema["default"] = {"value": float("-inf")}
        case "null-dialect":
            schema["$schema"] = None
        case "numeric-dialect":
            schema["$schema"] = 1
        case "empty-dialect":
            schema["$schema"] = ""
        case "null-id":
            schema["$id"] = None
        case "numeric-id":
            schema["$id"] = 1
        case "blank-id":
            schema["$id"] = " "
        case "null-title":
            schema["title"] = None
        case "numeric-title":
            schema["title"] = 1

    base_rows = {entry["descriptor_id"]: entry for entry in registry.list_descriptor_sets()}
    monkeypatch.setattr(registry, "_builder_task_schema", lambda: schema)
    records = []

    def capture_record(record: logging.LogRecord) -> bool:
        records.append(record)
        return True

    logger = logging.getLogger(registry.__name__)
    logger.addFilter(capture_record)
    try:
        catalog = {entry["descriptor_id"]: entry for entry in list_descriptor_registry()}
    finally:
        logger.removeFilter(capture_record)

    assert list(catalog) == list(base_rows)
    assert catalog[descriptor_id] == base_rows[descriptor_id]
    _required_abi_metadata(catalog["builder_realize_request_schema"])
    warnings = [
        record for record in records
        if record.levelno == logging.WARNING and record.getMessage() == "schema_metadata_unavailable"
    ]
    assert len(warnings) == 1
    [warning] = warnings
    fields = getattr(warning, "extra", {})
    assert (getattr(warning, "descriptor_id", None) or fields.get("descriptor_id")) == descriptor_id
    assert "payload" not in fields and "payload" not in vars(warning)
