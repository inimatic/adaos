from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from adaos.services.system_model import runtime_status as status


IDENTITY = {
    "node_id": "hub-1", "subnet_id": "subnet-1", "role": "hub",
    "primary_node_name": "Hub One", "ready": True, "node_state": "ready",
}


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setattr(status, "current_base_dir", lambda: tmp_path)
    monkeypatch.setattr(status, "runtime_source_identity", lambda: {
        "version": "0.1.1356+boot", "commit": "a" * 40,
        "branch": "dev2027", "mode": "checkout", "slot": "B",
    })
    monkeypatch.setattr(status, "runtime_identity_snapshot", lambda: {
        "runtime_instance_id": "rt-a-owner", "transition_role": "active",
        "shared_state_write_authorized": True,
    })
    from adaos.services.system_model import service
    monkeypatch.setattr(service, "current_node_identity_status_payload", lambda: dict(IDENTITY))
    return tmp_path


def _write_update(root, value):
    path = root / "state" / "core_update" / "status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _report(now, **overrides):
    member = {
        "node_id": "member-1", "subnet_id": "subnet-1", "role": "member",
        "primary_node_name": "Member One", "captured_at": now,
        "ready": True, "node_state": "ready",
        # The old installer projection disagrees with the actual owner.
        "build": {"version": "0.1.1289+actual", "runtime_version": "0.1.9999"},
        "slots": {"active_slot": "A"},
    }
    member["runtime_status"] = {
        "schema": status.SCHEMA, "node_id": "member-1", "authority": "runtime_owner",
        "available": True, "freshness": "current", "observed_at": now,
        "runtime_instance_id": "rt-a-member", "version": "0.1.1289",
        "build_version": "0.1.1289+actual", "mode": "managed_slot", "slot": "B",
        "commit": "b" * 40, "branch": "main",
        "update": {"available": True, "state": "succeeded", "message": "validated"},
    }
    member.update(overrides)
    return member


def test_local_core_observation_never_invents_idle_or_a_checkout_slot(owner):
    value = status.runtime_status_payload()
    assert value["authority"] == "runtime_owner"
    assert value["version"] == "0.1.1356"
    assert value["build_version"] == "0.1.1356+boot"
    assert value["runtime_instance_id"] == "rt-a-owner"
    assert value["commit"] == "a" * 40
    assert value["slot"] is None
    assert value["node_details"]["slot"] == "Not managed"
    assert value["freshness"] == "current"
    assert value["value"] == "0.1.1356"
    assert value["update"]["available"] is False
    assert value["update_tile"]["value"] == "Unavailable"
    assert not value["buttons"]
    assert not (owner / "state").exists()


def test_local_recorded_update_is_bounded_and_boot_slot_is_actual(owner, monkeypatch):
    monkeypatch.setattr(status, "runtime_source_identity", lambda: {
        "version": "0.1.1356+boot", "commit": "a" * 40,
        "branch": "main", "mode": "managed_slot", "slot": "A",
    })
    _write_update(owner, {
        "state": "countdown", "phase": "prepare", "target_slot": "B",
        "target_version": "0.1.1357", "updated_at": 100.0,
        "message": "m" * 1000, "manifest": {"private_history": "x" * 300_000},
    })
    value = status.runtime_status_payload()
    assert value["slot"] == "A"
    assert value["update"]["target_slot"] == "B"
    assert value["update"]["state"] == "countdown"
    assert value["update"]["updated_at"] == 100.0
    assert len(value["update"]["message"]) == 320
    assert "manifest" not in value["update"]
    assert len(json.dumps(value)) < 8192
    assert {b["id"] for b in value["buttons"]} == {"cancel_update", "defer_update_5m", "defer_update_15m"}
    _write_update(owner, {"state": "idle", "updated_at": 101.0})
    assert status.runtime_status_payload()["update_tile"]["value"] == "idle"


@pytest.mark.parametrize("transition_role,authorized", [("candidate", False), ("active", False)])
def test_candidate_does_not_claim_active_runtime(owner, monkeypatch, transition_role, authorized):
    monkeypatch.setattr(status, "runtime_identity_snapshot", lambda: {
        "runtime_instance_id": "rt-c-candidate", "transition_role": transition_role,
        "shared_state_write_authorized": authorized,
    })
    monkeypatch.setattr(status, "runtime_source_identity", lambda: pytest.fail("candidate is not status authority"))
    result = status.runtime_status_payload()
    assert not result["available"]
    assert result["freshness"] == "unavailable"
    assert result["reason"] == "runtime_not_authoritative"
    assert result["version"] is None
    assert not result["buttons"]


def test_member_version_and_slot_come_from_its_own_report():
    now = time.time()
    snap = _report(now)
    result = status.member_runtime_status("member-1", snap, connected=True, received_at=now, now=now)
    assert result["freshness"] == "current"
    assert result["authority"] == "member_report"
    assert result["slot"] == "B"
    assert result["build_version"] == "0.1.1289+actual"
    assert result["runtime_instance_id"] == "rt-a-member"
    assert result["update"]["state"] == "succeeded"
    for connected, receipt, clock in ((False, None, now), (True, None, now), (True, now, now + 31)):
        cached = status.member_runtime_status("member-1", snap, connected=connected, received_at=receipt, now=clock)
        assert cached["freshness"] == "stale"
        assert cached["observed_at"] == now
        assert cached["build_version"] == result["build_version"]
        assert not status._surface(cached)["buttons"]
    delayed = status.member_runtime_status("member-1", snap, connected=True, received_at=now + 120, now=now + 120)
    assert delayed["freshness"] == "stale"


def test_legacy_member_reports_real_build_but_not_unproved_slot_or_idle():
    now = time.time()
    snap = _report(now, update_status={"state": "idle"})
    snap.pop("runtime_status")
    result = status.member_runtime_status("member-1", snap, connected=True, received_at=now, now=now)
    assert result["version"] == "0.1.1289"
    assert result["authority"] == "legacy_member_report"
    assert result["runtime_instance_id"] is None
    assert result["slot"] is None
    assert not result["update"]["available"]


def test_member_report_target_mismatch_and_candidate_are_unavailable():
    now = time.time()
    snap = _report(now)
    for patch in ({"node_id": "other-node"}, {"authority": "candidate"}, {"runtime_instance_id": None}):
        report = dict(snap["runtime_status"], **patch)
        result = status.member_runtime_status("member-1", dict(snap, runtime_status=report), connected=True, received_at=now, now=now)
        assert result["freshness"] == "unavailable"
        assert result["version"] is None


def test_roster_and_member_status_do_not_load_capacity_or_substitute_hub(owner, monkeypatch):
    from adaos.services.registry import subnet_directory
    from adaos.services.subnet import link_manager
    now = time.time()
    snapshots = {
        "member-1": {"connected": True, "received_at": now, "snapshot": _report(now)},
        "member-foreign": {"connected": True, "received_at": now,
                           "snapshot": _report(now, node_id="member-foreign", subnet_id="other-subnet")},
    }
    monkeypatch.setattr(link_manager, "peek_member_runtime_reports", lambda: snapshots)
    monkeypatch.setattr(status, "_member_admitted", lambda node: node != "member-detached")
    known = [
        {"node_id": "member-1", "subnet_id": "subnet-1"},
        {"node_id": "member-offline", "subnet_id": "subnet-1"},
        {"node_id": "member-detached", "subnet_id": "subnet-1"},
    ]
    repo = SimpleNamespace(
        list_nodes=lambda: known,
        get_node=lambda node: next((r for r in known if r["node_id"] == node), None),
        runtime_projection_for_node=lambda node: {},
    )
    monkeypatch.setattr(subnet_directory, "get_directory", lambda: SimpleNamespace(
        repo=repo, list_known_nodes=lambda: pytest.fail("runtime roster must not load capacity"),
    ))
    result = status.runtime_status_payload(include_members=True)
    assert "hub:hub-1" in [item["id"] for item in result["members"]]
    assert "member:member-detached" not in [item["id"] for item in result["members"]]
    assert "member:member-foreign" not in [item["id"] for item in result["members"]]
    assert len(json.dumps(result)) < 65536
    member = status.runtime_status_payload("member:member-1")
    assert member["version"] == "0.1.1289"
    for target in ("member-offline", "member-detached", "member-foreign", "not-known"):
        missing = status.runtime_status_payload(target)
        assert missing["node_id"] == target
        assert missing["version"] is None
        assert missing["freshness"] == "unavailable"
        assert missing["update_tile"]["value"] == "Unavailable"


def test_retained_member_report_is_stale_after_hub_restart(owner, monkeypatch):
    from adaos.services.registry import subnet_directory
    from adaos.services.subnet import link_manager
    now = time.time() - 100
    monkeypatch.setattr(status, "_member_admitted", lambda _: True)
    monkeypatch.setattr(link_manager, "peek_member_runtime_reports", lambda: {})
    monkeypatch.setattr(subnet_directory, "get_directory", lambda: SimpleNamespace(repo=SimpleNamespace(
        get_node=lambda _: {"node_id": "member-1", "subnet_id": "subnet-1"},
        runtime_projection_for_node=lambda _: {"snapshot": _report(now)},
    )))
    value = status.runtime_status_payload("member-1")
    assert value["freshness"] == "stale"
    assert value["observed_at"] == now
    assert value["version"] == "0.1.1289"
    assert value["update_tile"]["description"].startswith("Last reported state")


@pytest.mark.asyncio
async def test_member_read_single_flight_survives_one_cancelled_caller(monkeypatch):
    from adaos.services import agent_context, runtime_executor
    monkeypatch.setattr(agent_context, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-1")))
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def read(fn, target, **kwargs):
        calls.append((target, kwargs))
        started.set()
        await release.wait()
        return {"node_id": target}

    monkeypatch.setattr(runtime_executor, "run_runtime_interactive", read)
    one = asyncio.create_task(status.read_runtime_status("member-1"))
    await started.wait()
    two = asyncio.create_task(status.read_runtime_status("member:member-1"))
    await asyncio.sleep(0)
    one.cancel()
    with pytest.raises(asyncio.CancelledError):
        await one
    release.set()
    assert await two == {"node_id": "member-1"}
    assert calls == [("member-1", {"include_members": False})]


def test_runtime_compat_catalog_binds_old_member_widget_to_its_own_core():
    from adaos.services.scenario import webspace_runtime as runtime
    old = {
        "id": "node:member-1:infrastate_widget", "node_id": "member-1",
        "type": "visual.metricTile",
        "dataSource": {"kind": "y", "path": "data/nodes/member-1/infrastate/summary"},
    }
    converted = runtime._apply_node_context_to_ui(old, {}, node_id="member-1")
    assert converted["dataSource"]["url"] == "/api/node/runtime-status"
    assert converted["dataSource"]["params"]["target_node_id"] == "member-1"
    assert converted["dataSource"]["params"]["webspace_id"] == "$client.webspaceId"
    assert converted["inputs"]["refreshMs"] == 10000
    retained = runtime._refresh_pinned_widgets_from_catalog_entries([old], [])
    assert retained[0]["dataSource"]["params"]["target_node_id"] == "member-1"
    rewritten = runtime._scope_node_data_source(dict(converted["dataSource"], params={"target_node_id": "hub-1"}), node_id="member-1")
    assert rewritten["params"]["target_node_id"] == "member-1"
    unrelated = dict(old, id="other")
    assert runtime._apply_node_context_to_ui(unrelated, {}, node_id="member-1")["dataSource"]["kind"] == "y"


def test_runtime_status_data_route_has_both_schema_and_bounded_owner_contract():
    from adaos.services.skill.validation import validate_data_route_contract, validate_manifest_schema
    route = {
        "surface": "widget:runtime-status", "route": "api",
        "owner": "core:runtime_status", "path": "/api/node/runtime-status",
        "first_paint": "Unavailable until observed", "recovery": "Refresh this node",
        "guard_visibility": "Explicit stale observation",
        "budget": {"max_payload_bytes": 8192},
        "read_policy": {"mode": "stale_while_revalidate", "triggers": ["mount", "reconnect"],
                        "max_request_hz": 0.2, "preserve_last_value": True},
    }
    manifest = {"name": "runtime_status_test", "version": "0.1.0", "data_routes": [route]}
    assert not validate_manifest_schema(manifest)
    assert not validate_data_route_contract(manifest)
    wrong = dict(manifest, data_routes=[dict(route, owner="skill:other")])
    assert any(issue.code == "data_routes.core_api_required" for issue in validate_data_route_contract(wrong))
