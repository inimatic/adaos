from __future__ import annotations

import threading

from adaos.services.diagnostic_work import DiagnosticWorkLane


def test_diagnostic_lane_bounds_and_coalesces_pending_evidence() -> None:
    lane = DiagnosticWorkLane("fixture-diagnostic-lane", max_pending=2)
    started = threading.Event()
    release = threading.Event()
    applied = []

    def blocked():
        started.set()
        assert release.wait(5)

    assert lane.submit("held", blocked)
    try:
        assert started.wait(3)
        assert lane.submit("latest", applied.append, 1)
        assert lane.submit("latest", applied.append, 2)
        assert lane.submit("other", applied.append, 3)
        assert not lane.submit("overflow", applied.append, 4)
        state = lane.snapshot()
        assert state["pending"] == 2
        assert state["coalesced_total"] == 1
        assert state["dropped_total"] == 1
    finally:
        release.set()
        assert lane.close(timeout=5)
    assert applied == [2, 3]
    assert not lane.submit("closed", applied.append, 5)
