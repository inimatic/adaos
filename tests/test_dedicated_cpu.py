from contextlib import nullcontext
import hashlib
from types import SimpleNamespace

import pytest

from adaos.domain.personalization_access import SubjectRef
from adaos.sdk.manage import dedicated_cpu
from adaos.services.policy.caller import CallerAccessDenied, verified_caller
from adaos.services.policy.invocation import verified_invocation
from adaos.services.tool_continuations import admitted_tool


@pytest.fixture
def dedicated_context(tmp_path, monkeypatch):
    dev = tmp_path / "dev"
    active = dev / ".runtime" / "meeting" / "v0.2" / "slots" / "A" / "src" / "skills" / "meeting"
    active.mkdir(parents=True)
    (active / "worker.py").write_bytes(b"pass\n")
    skill = SimpleNamespace(name="meeting", path=active)
    ctx = SimpleNamespace(
        skill_ctx=SimpleNamespace(get=lambda: skill),
        paths=SimpleNamespace(dev_skills_dir=lambda: dev),
        config=SimpleNamespace(subnet_id="subnet"),
    )
    monkeypatch.setattr(dedicated_cpu, "require_ctx", lambda: ctx)
    monkeypatch.setattr(dedicated_cpu.access, "require", lambda action: None)
    monkeypatch.setattr(dedicated_cpu, "require_skill_capability", lambda ctx, capability: None)
    return ctx, skill


def test_dedicated_development_workload_and_stop_require_exact_owner(dedicated_context, monkeypatch):
    ctx, _ = dedicated_context
    checks = []
    monkeypatch.setattr(dedicated_cpu, "require_sdk_desktop", lambda desktop, **kw: checks.append((desktop, kw)))
    node = {"cloud_node_id": "cloud", "phase": "ready", "connected": True, "member_id": "member", "incarnation": 1}
    monkeypatch.setattr(dedicated_cpu, "_status", lambda ctx: {"node": node})
    link = SimpleNamespace(
        application_execution_link_ref=lambda member, **kw: "exact-link",
        rpc_call_sync=lambda member, *, params, **kw: {"node_id": member, **params},
    )
    monkeypatch.setattr(dedicated_cpu, "get_hub_link_manager", lambda: link)
    calls = []
    client = SimpleNamespace(request=lambda *args, **kw: calls.append(kw["json"]) or {"ok": True})
    monkeypatch.setattr(dedicated_cpu, "_client", lambda _: client)

    body = SimpleNamespace(tool="meeting:enqueue", dev=True)
    with (
        verified_caller(SubjectRef("user", "owner")),
        verified_invocation(request_id="request", idempotency_key="request", webspace_id="alpha"),
        admitted_tool(ctx, None, body, None, mutating=True),
    ):
        result = dedicated_cpu.workload("cloud", files=("worker.py",))
        expected = hashlib.sha256(b"worker.py\0" + hashlib.sha256(b"pass\n").digest()).hexdigest()
        assert result == {"node_id": "member", "component_ref": "skill:meeting", "package_digest": "sha256:" + expected,
                          "incarnation": 1}
        for _ in range(2):
            assert dedicated_cpu.stop_when_idle("cloud", settled_batch="previous", expected_incarnation=1) == {"ok": True}
        node["incarnation"] = 2
        assert dedicated_cpu.stop_when_idle("cloud", settled_batch="previous", expected_incarnation=1)["stale_batch"]
    assert checks == [("alpha", {"administer": True})] * 4
    assert len(calls) == 2 and calls[0] == calls[1] and calls[0]["action"] == "stop"
    assert calls[0]["expected_incarnation"] == 1


@pytest.mark.parametrize("case", ["stable", "foreign_skill", "read", "unadmitted", "wrong_source", "fileless", "denied"])
def test_dedicated_workload_denies_ineligible_development_calls(case, dedicated_context, monkeypatch):
    ctx, skill = dedicated_context
    if case == "wrong_source":
        skill.path = ctx.paths.dev_skills_dir().parent / "foreign" / skill.name
    body = SimpleNamespace(tool="foreign:enqueue" if case == "foreign_skill" else "meeting:enqueue", dev=case != "stable")
    admission = nullcontext() if case == "unadmitted" else admitted_tool(ctx, None, body, None, mutating=case != "read")

    def desktop_check(*args, **kwargs):
        if case == "denied":
            raise CallerAccessDenied("desktop rejected")
        pytest.fail("ineligible call reached the desktop guard")

    monkeypatch.setattr(dedicated_cpu, "require_sdk_desktop", desktop_check)
    with (
        verified_caller(SubjectRef("user", "owner")),
        verified_invocation(request_id="request", idempotency_key="request", webspace_id="alpha"),
        admission,
    ):
        with pytest.raises(CallerAccessDenied):
            dedicated_cpu.workload("cloud", files=() if case == "fileless" else ("worker.py",))


def test_dedicated_installed_workload_still_requires_the_accepted_grant(dedicated_context, monkeypatch):
    envelope = SimpleNamespace(binding=SimpleNamespace(component_ref="skill:meeting"))
    grant = SimpleNamespace(permission_ceiling={"workspace.write"})
    monkeypatch.setattr(dedicated_cpu, "current_envelope", lambda: envelope)
    monkeypatch.setattr(dedicated_cpu, "current_accepted_executor_facts", lambda: SimpleNamespace(grant=grant))
    with pytest.raises(CallerAccessDenied, match="dedicated_workload_application_grant_required"):
        dedicated_cpu.workload("cloud", files=("worker.py",))


def test_dedicated_power_action_rejects_a_tab_for_a_retired_member(dedicated_context, monkeypatch):
    monkeypatch.setattr(dedicated_cpu, "_require_desktop_admin", lambda ctx: None)
    monkeypatch.setattr(dedicated_cpu.access, "invocation", lambda: {"request_id": "stop"})
    monkeypatch.setattr(dedicated_cpu, "_status", lambda ctx: {"node": {"member_id": "new-member"}})
    result = dedicated_cpu.change("stop", expected_member_id="previous-member")
    assert result == {"ok": False, "error": "cloud_node_state_conflict"}


def test_dedicated_power_request_fences_the_provider_incarnation(dedicated_context, monkeypatch):
    monkeypatch.setattr(dedicated_cpu, "_require_desktop_admin", lambda ctx: None)
    monkeypatch.setattr(dedicated_cpu.access, "invocation", lambda: {"request_id": "stop"})
    node = {"cloud_node_id": "cloud", "member_id": "member", "incarnation": 2, "phase": "ready"}
    monkeypatch.setattr(dedicated_cpu, "_status", lambda ctx: {"node": node})
    calls = []
    monkeypatch.setattr(dedicated_cpu, "_client", lambda _: SimpleNamespace(request=lambda *args, **kwargs:
                        calls.append(kwargs["json"]) or {"ok": True}))
    assert not dedicated_cpu.change("stop", expected_incarnation=1)["ok"]
    assert not calls
    assert dedicated_cpu.change("stop", expected_incarnation=2)["ok"]
    assert {key: value for key, value in calls[0].items() if key.startswith("expected_")} == {
        "expected_cloud_node_id": "cloud", "expected_member_id": "member", "expected_incarnation": 2,
    }


def test_force_stop_and_idle_policy_require_the_reviewed_incarnation(dedicated_context, monkeypatch):
    monkeypatch.setattr(dedicated_cpu, "_require_desktop_admin", lambda ctx: None)
    monkeypatch.setattr(dedicated_cpu.access, "invocation", lambda: {"request_id": "change"})
    node = {"cloud_node_id": "cloud", "member_id": "member", "incarnation": 2, "phase": "ready"}
    monkeypatch.setattr(dedicated_cpu, "_status", lambda ctx: {"node": node})
    calls = []
    monkeypatch.setattr(dedicated_cpu, "_client", lambda _: SimpleNamespace(request=lambda *args, **kwargs:
                        calls.append(kwargs["json"]) or {"ok": True}))
    reviewed = {"expected_member_id": "member", "expected_incarnation": 2}
    assert not dedicated_cpu.change("force_stop")["ok"]
    assert not dedicated_cpu.change("idle_policy", **reviewed)["ok"]
    assert not dedicated_cpu.change("idle_policy", idle_stop_enabled=True, **{**reviewed, "expected_incarnation": 1})["ok"]
    assert not calls
    assert dedicated_cpu.change("force_stop", **reviewed)["ok"]
    assert dedicated_cpu.change("idle_policy", idle_stop_enabled=False, **reviewed)["ok"]
    assert calls[0]["action"] == "force_stop" and calls[0]["expected_incarnation"] == 2
    assert calls[1]["action"] == "idle_policy" and calls[1]["idle_stop_enabled"] is False


def test_profile_erase_waits_for_terminal_departure_receipt(dedicated_context, monkeypatch):
    from adaos.services import access_links, node_departure

    monkeypatch.setattr(dedicated_cpu, "_require_desktop_admin", lambda ctx: None)
    monkeypatch.setattr(dedicated_cpu.access, "invocation", lambda: {"request_id": "delete"})
    monkeypatch.setattr(dedicated_cpu, "use_ctx", lambda ctx: nullcontext())
    node = {"cloud_node_id": "cloud", "member_id": "member", "incarnation": 2, "phase": "retiring",
            "operation_id": "reviewed-delete", "profile_saved": True}
    monkeypatch.setattr(dedicated_cpu, "_status", lambda ctx: {"node": node})
    monkeypatch.setattr(access_links, "member_departure", lambda _: None)
    events = []

    def depart(member, *, operation_id, subnet_id):
        events.append("departed")
        assert operation_id == node["operation_id"]
        return {"node_id": member, "subnet_id": subnet_id, "departure_operation_id": operation_id}

    monkeypatch.setattr(access_links, "delete_member_link", depart)
    monkeypatch.setattr(node_departure, "report_deleted_node_to_root", lambda *args, **kwargs:
                        events.append("root-unconfirmed") or {"status": "not_registered_with_root"})
    calls = []
    monkeypatch.setattr(dedicated_cpu, "_client", lambda _: SimpleNamespace(request=lambda *args, **kwargs:
                        calls.append(kwargs["json"]) or {"ok": True}))
    assert dedicated_cpu.change("delete", expected_incarnation=2)["error"] == "cloud_member_departure_unconfirmed"
    assert not calls and events == ["departed", "root-unconfirmed"]
    monkeypatch.setattr(node_departure, "report_deleted_node_to_root", lambda *args, **kwargs:
                        events.append("root-confirmed") or {"status": "confirmed"})
    assert dedicated_cpu.change("delete", expected_incarnation=2)["ok"]
    assert events[-2:] == ["departed", "root-confirmed"]
    assert calls[0]["action"] == "erase" and calls[0]["expected_incarnation"] == 2
