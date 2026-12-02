from __future__ import annotations

from adaos.services.runtime_lifecycle import (
    admit_runtime_work,
    is_accepting_new_work,
    request_drain,
    reset_runtime_lifecycle,
    runtime_lifecycle_snapshot,
    wait_for_runtime_work,
)


def test_runtime_lifecycle_defaults_ready() -> None:
    reset_runtime_lifecycle()
    snapshot = runtime_lifecycle_snapshot()
    assert snapshot["node_state"] == "ready"
    assert snapshot["draining"] is False
    assert is_accepting_new_work() is True


def test_runtime_lifecycle_switches_to_draining() -> None:
    reset_runtime_lifecycle()
    request_drain(reason="test")
    snapshot = runtime_lifecycle_snapshot()
    assert snapshot["node_state"] == "draining"
    assert snapshot["reason"] == "test"
    assert snapshot["accepting_new_work"] is False
    reset_runtime_lifecycle()


def test_drain_reports_admitted_worker_and_rejects_new_owners():
    reset_runtime_lifecycle()
    try:
        with admit_runtime_work("test.owner", "operation.1") as admitted:
            assert admitted
            with admit_runtime_work("test.owner", "operation.1") as duplicate:
                assert not duplicate
            request_drain(reason="test")
            with admit_runtime_work("test.owner", "operation.2") as another:
                assert not another
            assert not wait_for_runtime_work(0)
            active, = runtime_lifecycle_snapshot()["active_work"]
            assert (active["owner"], active["operation_id"]) == ("test.owner", "operation.1")
        assert wait_for_runtime_work(0)
    finally:
        reset_runtime_lifecycle()
