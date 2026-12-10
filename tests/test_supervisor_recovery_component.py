from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from adaos.apps.supervisor_runtime import RuntimeRecoveryFacts, RuntimeRecoveryPolicy


@pytest.mark.asyncio
async def test_runtime_health_observation_does_not_wait_for_auxiliary_maintenance(monkeypatch):
    from adaos.apps.supervisor_runtime.monitoring import SupervisorMonitoringService

    service = SupervisorMonitoringService()
    maintenance_entered = asyncio.Event()
    release = asyncio.Event()
    sampled = asyncio.Event()
    calls = []

    async def maintenance(*_args):
        maintenance_entered.set()
        await release.wait()

    async def observe():
        calls.append(1)
        if len(calls) >= 2:
            sampled.set()

    manager = SimpleNamespace(_stopping=False, _maybe_self_heal_runtime=observe)
    monkeypatch.setattr(service, "_maintenance_loop", maintenance)
    task = asyncio.create_task(service.run_iteration_loop(
        manager, SimpleNamespace(logger=SimpleNamespace(warning=lambda *_a, **_k: None)),
    ))
    try:
        await asyncio.wait_for(maintenance_entered.wait(), 1)
        await asyncio.wait_for(sampled.wait(), 2.5)
        assert not task.done()
    finally:
        release.set()
        await asyncio.wait_for(task, 2)


def _facts(**overrides):
    facts = RuntimeRecoveryFacts(
        process_running=True,
        stopping=False,
        desired_running=True,
        update_state="idle",
        update_phase="",
        current_slot="B",
        managed_executable="/slot/B/python",
        managed_cwd="/slot/B",
        expected_executable="/slot/B/python",
        expected_cwd="/slot/B",
        managed_matches_active_slot=True,
        runtime_host="127.0.0.1",
        runtime_port=8778,
        runtime_url="http://127.0.0.1:8778",
        listener_running=False,
        runtime_api_ready=False,
        now=100.0,
        unhealthy_kind=None,
        unhealthy_since=None,
        last_start_at=0.0,
        listener_startup_grace_sec=0.0,
        listener_restart_timeout_sec=45.0,
        api_restart_timeout_sec=60.0,
    )
    return replace(facts, **overrides)


def test_recovery_policy_starts_unhealthy_window() -> None:
    result = RuntimeRecoveryPolicy.evaluate(_facts())

    assert result.unhealthy_kind == "listener_lost"
    assert result.unhealthy_since == 100.0
    assert result.decision is None


def test_recovery_policy_restarts_after_timeout() -> None:
    result = RuntimeRecoveryPolicy.evaluate(
        _facts(now=146.0, unhealthy_kind="listener_lost", unhealthy_since=100.0)
    )

    assert result.decision is not None
    assert result.decision["reason"] == "supervisor.runtime.listener_lost"


def test_recovery_policy_prioritizes_slot_mismatch_over_apply_guard() -> None:
    result = RuntimeRecoveryPolicy.evaluate(
        _facts(
            update_state="applying",
            update_phase="apply",
            managed_matches_active_slot=False,
            expected_executable="/slot/A/python",
        )
    )

    assert result.decision is not None
    assert result.decision["reason"] == "supervisor.runtime.slot_mismatch"


def test_recovery_policy_owns_unhealthy_window_and_evidence() -> None:
    policy = RuntimeRecoveryPolicy()
    evaluation = policy.evaluate(_facts())

    assert policy.record_evaluation(evaluation) is None
    assert policy.unhealthy_kind == "listener_lost"
    assert policy.unhealthy_since == 100.0

    policy.record_evidence({"pid": 42})
    assert policy.last_evidence == {"pid": 42}
    policy.clear_unhealthy_window()
    assert policy.unhealthy_kind is None


def test_verified_boot_has_one_absolute_deadline_even_when_health_probes_miss() -> None:
    facts = _facts(
        listener_running=True, now=145.0, last_start_at=100.0,
        boot_readiness_state="starting", boot_ready_grace_sec=180.0,
    )
    first = RuntimeRecoveryPolicy.evaluate(facts)
    assert first.unhealthy_kind == "booting"
    assert first.decision is None
    missing = replace(
        facts, boot_readiness_state=None, unhealthy_kind=first.unhealthy_kind,
        unhealthy_since=first.unhealthy_since, now=279.0,
    )
    assert RuntimeRecoveryPolicy.evaluate(missing).decision is None
    expired = RuntimeRecoveryPolicy.evaluate(replace(missing, now=280.0))
    assert expired.decision is not None
    assert expired.decision["reason"] == "supervisor.runtime.startup_timeout"
    assert expired.decision["timeout_sec"] == 180.0


def test_boot_grace_does_not_change_steady_failure_or_source_fencing() -> None:
    boot = _facts(
        listener_running=True, now=200.0, last_start_at=100.0,
        boot_readiness_state="starting", boot_ready_grace_sec=180.0,
        unhealthy_kind="booting", unhealthy_since=130.0,
    )
    ready = RuntimeRecoveryPolicy.evaluate(replace(boot, runtime_api_ready=True, boot_readiness_state="ready"))
    assert ready.unhealthy_kind is None
    assert ready.decision is None
    stalled = replace(
        boot, boot_readiness_state=None, unhealthy_kind="api_unready",
        unhealthy_since=201.0, now=261.0,
    )
    decision = RuntimeRecoveryPolicy.evaluate(stalled).decision
    assert decision is not None
    assert decision["reason"] == "supervisor.runtime.api_unready"
    assert decision["timeout_sec"] == 60.0
    failed = RuntimeRecoveryPolicy.evaluate(replace(boot, boot_readiness_state="failed"))
    assert failed.unhealthy_kind == "api_unready"
    mismatch = RuntimeRecoveryPolicy.evaluate(replace(boot, managed_matches_active_slot=False))
    assert mismatch.decision["reason"] == "supervisor.runtime.slot_mismatch"


def test_new_managed_process_has_boot_deadline_before_http_listener() -> None:
    # RCA: the old 90s listener deadline cancelled a real boot at 90.1s.
    boot = _facts(
        listener_running=False, initial_boot_pending=True, last_start_at=100.0,
        now=190.109, listener_startup_grace_sec=90.0,
        boot_ready_grace_sec=180.0, boot_progress_phase="entrypoint",
        unhealthy_kind="booting", unhealthy_since=101.0,
    )
    observation = RuntimeRecoveryPolicy.evaluate(boot)
    assert observation.unhealthy_kind == "booting" and observation.decision is None
    assert RuntimeRecoveryPolicy.evaluate(replace(boot, now=279.9, boot_progress_phase="api_start")).decision is None
    expired = RuntimeRecoveryPolicy.evaluate(replace(boot, now=280.0, boot_progress_phase="boot_sequence"))
    assert expired.decision["reason"] == "supervisor.runtime.startup_timeout"
    assert expired.decision["boot_phase"] == "boot_sequence"
    terminal = RuntimeRecoveryPolicy.evaluate(replace(boot, boot_progress_phase="failed"))
    assert terminal.unhealthy_kind == "listener_lost"
