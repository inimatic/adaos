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


def test_root_mcp_reads_scoped_node_descriptors_and_observes_changes(registry):
    contracts = {item.id: item for item in mcp_service.list_tool_contracts()}
    assert contracts["subnet.nodes.list"].required_capability == "subnet.nodes.read"
    assert contracts["subnet.nodes.show"].metadata["registry_provider"] == "subnet_nodes"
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
