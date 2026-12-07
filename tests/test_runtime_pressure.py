import time

from adaos.services.runtime_pressure import RuntimePressureGate, GATE
from adaos.services.runtime_lifecycle import admit_runtime_work, runtime_lifecycle_snapshot


def test_pressure_gate_reserves_realtime_and_recovers_with_hysteresis(monkeypatch):
    monkeypatch.setenv("ADAOS_RUNTIME_DEFERRABLE_ACTIVE_LIMIT", "1")
    gate = RuntimePressureGate()
    gate.start()
    assert not gate.admit(active_deferrable=0, now=10)
    gate.observe({}, (), now=10)
    gate.observe({}, (), now=11)
    assert gate.admit(active_deferrable=0, now=11)
    assert not gate.admit(active_deferrable=1, now=11)
    gate.observe({}, ("control:attachment_control",), now=12)
    assert not gate.admit(active_deferrable=0, now=12)
    for at in range(13, 17):
        gate.observe({}, (), now=at)
        assert not gate.admit(active_deferrable=0, now=at)
    gate.observe({}, (), now=17)
    assert gate.admit(active_deferrable=0, now=17)
    assert not gate.admit(active_deferrable=0, now=22)  # observation expired


def test_pressure_never_cancels_acquired_work_or_delays_durable_settlement():
    GATE.start()
    try:
        GATE.observe({}, ())
        GATE.observe({}, ())
        with admit_runtime_work("builder.work_plan", "already-started") as admitted:
            assert admitted
            GATE.observe({}, ("loop:late_or_unobserved",))
            with admit_runtime_work("applications.auto_update", "new") as allowed:
                assert not allowed
            with admit_runtime_work("tool.continuations", "settlement") as allowed:
                assert allowed
                snapshot = runtime_lifecycle_snapshot()
                assert {row["operation_id"] for row in snapshot["active_work"]} >= {"already-started", "settlement"}
                assert snapshot["resource_admission"]["state"] == "protecting"
    finally:
        GATE.stop()
