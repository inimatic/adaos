from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.adapters.db.sqlite_store import SQLite
from adaos.services.applications.trusted_metadata import MetadataSigner
from adaos.services.root_mcp import opaque_cursor, service as mcp_service
from adaos.services.root_mcp import sessions, tokens
from adaos.services.root_mcp.policy import DEFAULT_BEARER_CAPABILITIES, list_capability_classes
from adaos.services.root_mcp import registry_read
from adaos.services.registry.subnet_repo import SubnetRepo
from adaos.sdk import subnet_nodes as sdk
from adaos.sdk.data import root_mcp as sdk_root_mcp


class _FakePaths:
    def __init__(self, root: Path) -> None:
        self._root = root

    def state_dir(self) -> Path:
        return self._root


def _node(node_id: str, *, subnet_id: str = "alpha", roles: list[str] | None = None) -> dict:
    return {
        "node_id": node_id,
        "subnet_id": subnet_id,
        "roles": roles or ["member"],
        "hostname": f"{node_id}.local",
        "base_url": f"http://{node_id}.local",
        "node_state": "ready",
        "last_seen": 10.0,
    }


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    signer = MetadataSigner.generate("root")
    monkeypatch.setattr(opaque_cursor, "_signer", lambda: signer)
    monkeypatch.setattr(mcp_service, "append_audit_event", lambda *_: None)
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    repo.upsert_node(_node("member-a"))
    repo.upsert_node(_node("member-b"))
    repo.upsert_node(_node("foreign-c", subnet_id="beta"))

    authority_context = SimpleNamespace(
        sql=sql,
        config=SimpleNamespace(subnet_id_value="subnet:alpha"),
    )
    monkeypatch.setattr(
        "adaos.services.agent_context.get_ctx",
        lambda: SimpleNamespace(authority_context=authority_context),
    )
    return repo


def _call(tool: str, *, capabilities: list[str], scope: dict, arguments: dict):
    auth = {
        "method": "bearer",
        "actor": "bearer:root",
        "verified": True,
        "capabilities": capabilities,
    }
    return mcp_service.invoke_tool(
        tool,
        actor="bearer:root",
        auth_method="bearer",
        auth_context=auth,
        scope=scope,
        arguments=arguments,
    )


def test_native_node_reads_use_canonical_jsonrpc_contract_and_verified_scope(registry, tmp_path, monkeypatch):
    from jsonschema import Draft202012Validator
    from test_root_mcp_foundation import _make_client
    from test_root_mcp_discovery_visibility import bridge_through_fixture_http
    from adaos.apps.api import root_endpoints

    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "fixture-node-jsonrpc-owner")
    monkeypatch.setattr(tokens, "_tokens_path", lambda: tmp_path / "jsonrpc-access-tokens.json")
    client = _make_client()
    owner = {"X-Owner-Token": "fixture-node-jsonrpc-owner"}
    issued = client.post("/v1/root/mcp/access-tokens", headers=owner, json={
        "audience": "fixture-node-jsonrpc", "capabilities": ["subnet.nodes.read"],
    })
    assert issued.status_code == 200, issued.text
    token = issued.json()["token"]
    # Explicit effective subnet from the verified HTTP ingress must survive
    # the bridge's own Root client call even for an otherwise unbound bearer.
    auth = {"Authorization": f"Bearer {token['access_token']}", "X-AdaOS-Subnet-Id": "alpha"}
    response = client.post("/v1/root/mcp", headers=auth, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
    })
    assert response.status_code == 200, response.text
    tools = {item["name"]: item for item in response.json()["result"]["tools"]}
    assert set(tools) == {"subnet.nodes.list", "subnet.nodes.show", "subnet.nodes.changes"}
    for name, definition in tools.items():
        contract = mcp_service.get_tool_contract(name)
        assert definition["inputSchema"] == contract.input_schema
        assert definition["annotations"]["readOnlyHint"] is True
    calls = bridge_through_fixture_http(client, monkeypatch)
    monkeypatch.setattr(root_endpoints, "visible_tool_contracts",
                        lambda **_: pytest.fail("known native read required discovery"))
    def read(tool, arguments):
        rpc = client.post("/v1/root/mcp", headers=auth, json={
            "jsonrpc": "2.0", "id": tool, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        })
        assert rpc.status_code == 200
        body = rpc.json()["result"]
        assert not body.get("isError"), body
        payload = body["structuredContent"]
        Draft202012Validator(tools[tool]["outputSchema"]).validate(payload)
        direct = client.post("/v1/root/mcp/call", headers=auth,
                             json={"tool_id": tool, "arguments": arguments})
        assert direct.status_code == 200
        assert payload["scope"] == direct.json()["scope"] == {"subnet_id": "alpha"}
        assert payload["response"]["result"] == direct.json()["response"]["result"]
        return payload["response"]["result"]
    snapshot = read("subnet.nodes.list", {"limit": 10})
    assert {item["node_id"] for item in snapshot["nodes"]} == {"member-a", "member-b"}
    assert read("subnet.nodes.show", {"node_id": "member-a"})["node"]["node_id"] == "member-a"
    registry.upsert_node(_node("member-c"))
    changes = read("subnet.nodes.changes", {"after": snapshot["page"]["cut"], "limit": 10})
    assert [item["resource_ref"] for item in changes["changes"]] == ["subnet.node:member-c"]
    assert len(calls) == 3 and all(call[1] == "/v1/root/mcp/call" for call in calls)
    revoked = client.post(f"/v1/root/mcp/access-tokens/{token['token_id']}/revoke", headers=owner,
                          json={"reason": "fixture"})
    assert revoked.status_code == 200
    denied = client.post("/v1/root/mcp", headers=auth, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "subnet.nodes.list", "arguments": {}},
    })
    assert denied.status_code in {401, 403} and len(calls) == 3


def test_subnet_repo_cache_reuses_and_rebinds_by_authority_sql_handle(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(registry_read, "_SUBNET_REPOSITORY_SQL", None)
    monkeypatch.setattr(registry_read, "_SUBNET_REPOSITORY", None)
    schema_checks = []
    original_schema_check = SubnetRepo._ensure_schema

    def count_schema_check(repository):
        schema_checks.append(repository.sql)
        return original_schema_check(repository)

    monkeypatch.setattr(SubnetRepo, "_ensure_schema", count_schema_check)
    first_sql = SQLite(_FakePaths(tmp_path / "authority-a"))
    second_sql = SQLite(_FakePaths(tmp_path / "authority-b"))

    first = registry_read._subnet_node_repo(first_sql)
    assert registry_read._subnet_node_repo(first_sql) is first
    second = registry_read._subnet_node_repo(second_sql)
    assert second is not first
    assert registry_read._subnet_node_repo(second_sql) is second
    assert first.sql is first_sql and second.sql is second_sql
    assert schema_checks == [first_sql, second_sql]


def test_published_node_change_snapshot_uses_its_actual_local_read_contract(registry):
    from adaos.services.registry.subnet_node_registry_read import subnet_node_registry_read_profile
    from adaos.services.root_mcp.policy import RootMcpPolicyDecision

    profile = subnet_node_registry_read_profile()
    contract = mcp_service.get_tool_contract("subnet.nodes.list")
    with registry_read.verified_registry_ingress(
        contract, RootMcpPolicyDecision(True), actor="bearer:root", auth_method="bearer",
        arguments=profile["changes"]["snapshot_query"], scope={"subnet_id": "alpha"},
        auth_context={"actor": "bearer:root", "method": "bearer", "verified": True,
                      "capabilities": ["subnet.nodes.read"]},
    ):
        assert registry_read.current_subnet_node_registry_reader() is not None
        assert registry_read.current_application_registry_reader() is None
    initial = _call("subnet.nodes.list", capabilities=["subnet.nodes.read"], scope={"subnet_id": "alpha"},
                    arguments=profile["changes"]["snapshot_query"])
    assert initial.ok and not initial.result["page"]["has_more"]
    cut = initial.result["page"]["cut"]
    assert cut["collection_ref"] == profile["changes"]["collection_ref"]
    assert _call("subnet.nodes.changes", capabilities=["subnet.nodes.read"], scope={"subnet_id": "alpha"},
                 arguments={"after": cut}).ok


def test_root_mcp_reads_scoped_node_descriptors_and_observes_changes(registry):
    contracts = {item.id: item for item in mcp_service.list_tool_contracts()}
    assert contracts["subnet.nodes.list"].required_capability == "subnet.nodes.read"
    assert contracts["subnet.nodes.show"].metadata["registry_provider"] == "subnet_nodes"
    for read_contract in (
        contracts["subnet.nodes.list"],
        contracts["subnet.nodes.show"],
        contracts["subnet.nodes.changes"],
    ):
        details = read_contract.output_schema["properties"]["error"]["properties"][
            "details"
        ]
        assert details["properties"]["reason_code"]["type"] == "string"
        assert details["properties"]["reason_code"]["maxLength"] == 100
        assert details["properties"]["reason_code"]["pattern"] == (
            r"^[a-z][a-z0-9_]*$"
        )
        assert details["properties"]["read_status"]["enum"] == [
            "stale", "partial", "unknown", "unavailable", "invalid", "not_found",
            "denied", "unsupported", "resync_required",
        ]
        assert details["properties"]["retryable"]["type"] == "boolean"
    capability = next(item for item in list_capability_classes() if item["capability"] == "subnet.nodes.read")
    assert capability["default_grants"] == ["owner_token"]
    assert sessions.DEFAULT_CAPABILITY_PROFILES["SubnetObserver"] == ["subnet.nodes.read"]
    assert "subnet.nodes.read" not in DEFAULT_BEARER_CAPABILITIES
    assert "subnet.nodes.read" not in sessions.DEFAULT_CAPABILITY_PROFILES["ApplicationsOperator"]

    first = _call(
        "subnet.nodes.list",
        capabilities=["subnet.nodes.read"],
        scope={"subnet_id": "alpha"},
        arguments={"limit": 1},
    )
    assert first.ok, first.to_dict()
    assert [item["node_id"] for item in first.result["nodes"]] == ["member-a"]
    page = first.result["page"]
    assert page["consistency"] == "current" and page["read_mode"] == "current" and page["next_cursor"]
    assert page["cut"]["authority_ref"] == "subnet:alpha"

    second = _call(
        "subnet.nodes.list",
        capabilities=["subnet.nodes.read"],
        scope={"subnet_id": "alpha"},
        arguments={"limit": 1, "cursor": page["next_cursor"]},
    )
    assert second.ok, second.to_dict()
    assert [item["node_id"] for item in second.result["nodes"]] == ["member-b"]
    assert second.result["page"]["cut"] == page["cut"]

    shown = _call(
        "subnet.nodes.show",
        capabilities=["subnet.nodes.read"],
        scope={"subnet_id": "alpha"},
        arguments={"node_id": "member-b"},
    )
    assert shown.ok and shown.result["node"]["node_id"] == "member-b"
    assert shown.result["registry"]["resource_ref"] == "subnet.node:member-b"
    show_cut = shown.result["registry"]["cut"]

    registry.upsert_node(_node("member-c"))
    changes = _call(
        "subnet.nodes.changes",
        capabilities=["subnet.nodes.read"],
        scope={"subnet_id": "alpha"},
        arguments={"after": page["cut"]},
    )
    assert changes.ok, changes.to_dict()
    assert [(item["resource_ref"], item["kind"]) for item in changes.result["changes"]] == [
        ("subnet.node:member-c", "upsert"),
    ]

    at_least_list = _call(
        "subnet.nodes.list",
        capabilities=["subnet.nodes.read"],
        scope={"subnet_id": "alpha"},
        arguments={"limit": 1, "read": {"mode": "at_least", "cut": page["cut"]}},
    )
    assert at_least_list.ok, at_least_list.to_dict()
    assert at_least_list.result["page"]["read_mode"] == "at_least"
    assert at_least_list.result["page"]["cut"] != page["cut"]
    stale_list = _call(
        "subnet.nodes.list",
        capabilities=["subnet.nodes.read"],
        scope={"subnet_id": "alpha"},
        arguments={"limit": 1, "read": {"mode": "exact", "cut": page["cut"]}},
    )
    assert not stale_list.ok and stale_list.error.code == "registry_resync_required"

    registry.upsert_node(_node("member-b", roles=["member", "worker"]))
    at_least_show = _call(
        "subnet.nodes.show",
        capabilities=["subnet.nodes.read"],
        scope={"subnet_id": "alpha"},
        arguments={"node_id": "member-b", "read": {"mode": "at_least", "cut": show_cut}},
    )
    assert at_least_show.ok, at_least_show.to_dict()
    assert at_least_show.result["registry"]["resource_revision"] == 2
    stale_show = _call(
        "subnet.nodes.show",
        capabilities=["subnet.nodes.read"],
        scope={"subnet_id": "alpha"},
        arguments={"node_id": "member-b", "read": {"mode": "exact", "cut": show_cut}},
    )
    assert not stale_show.ok and stale_show.error.code == "registry_resync_required"


def test_sdk_node_registry_reads_cross_authenticated_local_root_ingress(
    registry, monkeypatch
):
    actor = "skill:node_reader"
    auth = {
        "method": "root_token",
        "actor": actor,
        "local_control_authenticated": True,
        "capabilities": ["subnet.nodes.read"],
        "capability_profile": "SubnetObserver",
        "grant_source": "local_capability_profile",
        "allowed_target_ids": ["hub:alpha"],
        "subnet_id": "alpha",
    }
    context = SimpleNamespace(
        skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="node_reader"))
    )
    capability_checks = []
    calls = []
    monkeypatch.setattr(sdk, "require_ctx", lambda *_args: context)
    monkeypatch.setattr(
        sdk,
        "require_skill_capability",
        lambda _ctx, capability: capability_checks.append(capability),
    )

    def local_bridge(tool_id, *, arguments, capability_profile, actor, **_kwargs):
        assert capability_profile == "SubnetObserver"
        calls.append((tool_id, dict(arguments), actor))
        response = mcp_service.invoke_tool(
            tool_id,
            actor=actor,
            auth_method="root_token",
            auth_context=dict(auth),
            scope={"subnet_id": "alpha", "target_id": "hub:alpha"},
            arguments=dict(arguments),
        )
        return {"ok": response.ok, "response": response.to_dict()}

    monkeypatch.setattr(sdk_root_mcp, "call_local_root_mcp_tool", local_bridge)

    page = sdk.read_subnet_node_catalog_page(limit=1)

    assert page["ok"] is True
    assert page["result"]["nodes"][0]["node_id"] == "member-a"
    cut = page["result"]["page"]["cut"]
    assert page["result"]["page"]["read_mode"] == "current"
    assert calls[0][0] == "subnet.nodes.list"
    assert calls[0][2] == actor

    registry.upsert_node(_node("member-c"))
    changes = sdk.read_subnet_node_changes(cut, limit=10)
    assert changes["ok"] is True
    assert [item["resource_ref"] for item in changes["result"]["changes"]] == [
        "subnet.node:member-c"
    ]
    assert calls[1][0] == "subnet.nodes.changes"

    auth["capabilities"] = ["applications.read"]
    denied = sdk.read_subnet_node_catalog_page(limit=1)
    assert denied["ok"] is False
    assert denied["error"]["code"] == "forbidden"
    assert capability_checks == ["subnet.nodes.read"] * 3

    auth["capabilities"] = ["subnet.nodes.read"]
    auth["local_control_authenticated"] = False
    unverified = mcp_service.invoke_tool(
        "subnet.nodes.list",
        actor=actor,
        auth_method="root_token",
        auth_context=dict(auth),
        scope={"subnet_id": "alpha", "target_id": "hub:alpha"},
        arguments={"limit": 1},
    )
    assert unverified.ok is False
    assert unverified.error.code == "registry_read_unsupported"
    assert not unverified.result


def test_sdk_node_read_crosses_local_http_and_root_dispatcher(
    registry, monkeypatch
):
    from fastapi.testclient import TestClient

    from adaos.apps.api import server as api_server
    from adaos.services import runtime_executor

    monkeypatch.setenv("ADAOS_TOKEN", "fixture-local-token")
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(subnet_id="alpha")),
    )
    monkeypatch.setattr(api_server, "invoke_root_mcp_tool", mcp_service.invoke_tool)

    async def dispatch_interactively(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(runtime_executor, "run_runtime_interactive", dispatch_interactively)
    context = SimpleNamespace(
        skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="node_reader"))
    )
    monkeypatch.setattr(sdk, "require_ctx", lambda *_args: context)
    monkeypatch.setattr(sdk, "require_skill_capability", lambda *_args: None)

    client = TestClient(api_server.app)
    requests = []

    def local_http_bridge(
        tool_id, *, arguments, capability_profile, actor, **_kwargs
    ):
        requests.append((tool_id, capability_profile, actor))
        response = client.post(
            "/api/admin/root_mcp/call",
            headers={"X-AdaOS-Token": "fixture-local-token"},
            json={
                "tool_id": tool_id,
                "arguments": dict(arguments),
                "capability_profile": capability_profile,
                "actor": actor,
            },
        )
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(sdk_root_mcp, "call_local_root_mcp_tool", local_http_bridge)

    page = sdk.read_subnet_node_catalog_page(limit=1)

    assert page["ok"] is True
    assert [item["node_id"] for item in page["result"]["nodes"]] == ["member-a"]
    cut = page["result"]["page"]["cut"]
    assert requests == [("subnet.nodes.list", "SubnetObserver", "skill:node_reader")]

    registry.upsert_node(_node("member-c"))
    changes = sdk.read_subnet_node_changes(cut, limit=10)

    assert changes["ok"] is True
    assert [item["resource_ref"] for item in changes["result"]["changes"]] == [
        "subnet.node:member-c"
    ]
    assert requests[1] == ("subnet.nodes.changes", "SubnetObserver", "skill:node_reader")


def test_application_read_grant_and_wrong_subnet_do_not_admit_node_registry(registry, monkeypatch):
    monkeypatch.setattr(registry_read, "_SUBNET_REPOSITORY_SQL", None)
    monkeypatch.setattr(registry_read, "_SUBNET_REPOSITORY", None)
    schema_checks = []
    original_schema_check = SubnetRepo._ensure_schema

    def count_schema_check(repository):
        schema_checks.append(repository.sql)
        return original_schema_check(repository)

    monkeypatch.setattr(SubnetRepo, "_ensure_schema", count_schema_check)
    wrong_capability = _call(
        "subnet.nodes.list",
        capabilities=["applications.read"],
        scope={"subnet_id": "alpha"},
        arguments={"limit": 10},
    )
    assert not wrong_capability.ok and wrong_capability.error.code == "forbidden"
    assert not wrong_capability.result

    wrong_scope = _call(
        "subnet.nodes.list",
        capabilities=["subnet.nodes.read"],
        scope={"subnet_id": "beta"},
        arguments={"limit": 10},
    )
    assert not wrong_scope.ok and wrong_scope.error.code == "forbidden"
    assert not wrong_scope.result

    unscoped = _call(
        "subnet.nodes.list",
        capabilities=["subnet.nodes.read"],
        scope={},
        arguments={"limit": 10},
    )
    assert not unscoped.ok and unscoped.error.code == "forbidden"
    assert not unscoped.result
    assert schema_checks == []


def test_issued_token_grant_and_revocation_are_rechecked_during_registry_read(registry, monkeypatch):
    token_id = "fixture-token"
    record = {
        "token_id": token_id,
        "status": "active",
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        "capabilities": ["subnet.nodes.read"],
        "subnet_id": "alpha",
        "zone": None,
        "audience": "fixture",
        "target_ids": [],
    }
    monkeypatch.setattr(tokens, "get_access_token_record", lambda _token_id: dict(record))
    auth = {
        "method": "mcp_access_token",
        "actor": f"mcp_access_token:{token_id}",
        "verified": True,
        "access_token_id": token_id,
        "capabilities": ["subnet.nodes.read"],
        "subnet_id": "alpha",
    }
    kwargs = {
        "actor": auth["actor"],
        "auth_method": "mcp_access_token",
        "auth_context": auth,
        "scope": {"subnet_id": "alpha"},
        "arguments": {"limit": 10},
    }
    allowed = mcp_service.invoke_tool("subnet.nodes.list", **kwargs)
    assert allowed.ok and allowed.result["nodes"]

    record["capabilities"] = ["applications.read"]
    denied = mcp_service.invoke_tool("subnet.nodes.list", **kwargs)
    assert not denied.ok and denied.error.code == "forbidden"
    assert not denied.result

    record["capabilities"] = ["subnet.nodes.read"]
    record["status"] = "revoked"
    revoked = mcp_service.invoke_tool("subnet.nodes.list", **kwargs)
    assert not revoked.ok and revoked.error.code == "forbidden"
    assert not revoked.result


def test_subnet_observer_session_lease_is_scoped_and_rechecked(registry, monkeypatch):
    session_id = "fixture-subnet-session"
    record = {
        "session_id": session_id,
        "status": "active",
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        "capabilities": sessions.DEFAULT_CAPABILITY_PROFILES["SubnetObserver"],
        "subnet_id": "alpha",
        "zone": None,
        "audience": "fixture",
        "target_ids": [],
    }
    monkeypatch.setattr(sessions, "get_mcp_session_lease_record", lambda _session_id: dict(record))
    auth = {
        "method": "mcp_session_lease",
        "actor": f"mcp_session_lease:{session_id}",
        "verified": True,
        "mcp_session_id": session_id,
        "capabilities": ["subnet.nodes.read"],
        "subnet_id": "alpha",
    }
    kwargs = {
        "actor": auth["actor"],
        "auth_method": "mcp_session_lease",
        "auth_context": auth,
        "scope": {"subnet_id": "alpha"},
        "arguments": {"limit": 10},
    }
    allowed = mcp_service.invoke_tool("subnet.nodes.list", **kwargs)
    assert allowed.ok and allowed.result["nodes"]

    record["status"] = "revoked"
    revoked = mcp_service.invoke_tool("subnet.nodes.list", **kwargs)
    assert not revoked.ok and revoked.error.code == "forbidden"
    assert not revoked.result
