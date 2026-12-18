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
    monkeypatch.setattr(dedicated_cpu, "_status", lambda ctx: {"node": {
        "cloud_node_id": "cloud", "phase": "ready", "connected": True, "member_id": "member",
    }})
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
        assert result == {"node_id": "member", "component_ref": "skill:meeting", "package_digest": "sha256:" + expected}
        assert dedicated_cpu.stop_when_idle("cloud", settled_batch="previous") == {"ok": True}
        assert dedicated_cpu.stop_when_idle("cloud", settled_batch="previous") == {"ok": True}
    assert checks == [("alpha", {"administer": True})] * 3
    assert len(calls) == 2 and calls[0] == calls[1] and calls[0]["action"] == "stop"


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
