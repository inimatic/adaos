from __future__ import annotations

from queue import Queue
from threading import Lock

import pytest

from adaos.apps.api import application_access as application_access_api
from adaos.services.applications import access


class _AliveThread:
    def is_alive(self) -> bool:
        return True


class _AuditStore:
    def __init__(self, root: str, *, fail_batch: bool = False, fail_inline: bool = False):
        self.root = root
        self.fail_batch = fail_batch
        self.fail_inline = fail_inline
        self.batches: list[list[dict[str, object]]] = []
        self.inline: list[dict[str, object]] = []

    def append_application_access_audits(self, payloads):
        if self.fail_batch:
            raise OSError("audit store unavailable")
        self.batches.append(list(payloads))

    def append_application_access_audit(self, payload):
        if self.fail_inline:
            raise OSError("audit store unavailable")
        self.inline.append(dict(payload))


def _isolate_audit_queue(monkeypatch, *, capacity: int = 2) -> Queue:
    queue = Queue(maxsize=capacity)
    stats = {
        "enqueued_total": 0,
        "persisted_total": 0,
        "failed_total": 0,
        "inline_fallback_total": 0,
        "inline_fallback_failed_total": 0,
        "in_flight": 0,
    }
    monkeypatch.setattr(access, "_DEFERRED_AUDIT_QUEUE", queue)
    monkeypatch.setattr(access, "_DEFERRED_AUDIT_STATS_LOCK", Lock())
    monkeypatch.setattr(access, "_DEFERRED_AUDIT_STATS", stats)
    monkeypatch.setattr(access, "_DEFERRED_AUDIT_TIMINGS", dict.fromkeys(access._DEFERRED_AUDIT_TIMINGS))
    monkeypatch.setattr(access, "_DEFERRED_AUDIT_THREAD", _AliveThread())
    return queue


def test_deferred_audit_queue_snapshot_reports_writes_and_full_fallback(monkeypatch) -> None:
    queue = _isolate_audit_queue(monkeypatch)
    persisted = _AuditStore("persisted")
    failed = _AuditStore("failed", fail_batch=True)

    access._defer_application_access_audit(persisted, {"event": "queued-1"})
    access._defer_application_access_audit(failed, {"event": "queued-2"})
    access._defer_application_access_audit(persisted, {"event": "inline-fallback"})

    batch = [queue.get_nowait(), queue.get_nowait()]
    access._update_deferred_application_access_audit_stats(in_flight=len(batch))
    access._persist_deferred_application_access_audit_batch(batch)
    for _ in batch:
        queue.task_done()
    access._update_deferred_application_access_audit_stats(in_flight=-len(batch))

    snapshot = access.deferred_application_access_audit_queue_snapshot()
    for field in ("last_queue_wait_ms", "max_queue_wait_ms", "last_batch_persist_ms", "max_batch_persist_ms"):
        assert snapshot.pop(field) >= 0
    assert snapshot == {
        "schema": "adaos.application_access_audit_queue_diagnostics.v1",
        "scope": "process",
        "capacity": 2,
        "queued": 0,
        "in_flight": 0,
        "worker_alive": True,
        "enqueued_total": 2,
        "persisted_total": 2,
        "failed_total": 1,
        "inline_fallback_total": 1,
        "inline_fallback_failed_total": 0,
    }
    assert persisted.inline == [{"event": "inline-fallback"}]
    assert len(persisted.batches) == 1


def test_inline_audit_fallback_failure_is_counted_and_propagated(monkeypatch) -> None:
    _isolate_audit_queue(monkeypatch, capacity=1)
    store = _AuditStore("fallback-failure", fail_inline=True)
    access._defer_application_access_audit(store, {"event": "queued"})

    with pytest.raises(OSError, match="audit store unavailable"):
        access._defer_application_access_audit(store, {"event": "inline-fallback"})

    snapshot = access.deferred_application_access_audit_queue_snapshot()
    assert snapshot["queued"] == 1
    assert snapshot["enqueued_total"] == 1
    assert snapshot["failed_total"] == 1
    assert snapshot["inline_fallback_total"] == 1
    assert snapshot["inline_fallback_failed_total"] == 1


def test_deferred_audit_reports_queue_wait_and_persistence_separately(monkeypatch) -> None:
    queue = _isolate_audit_queue(monkeypatch)
    clock = iter((1.01, 1.02, 1.195, 1.23, 1.24, 1.26, 1.264))
    monkeypatch.setattr(access, "monotonic", lambda: next(clock))
    store = _AuditStore("audit")
    access._defer_application_access_audit(store, {"event": "first"})
    access._defer_application_access_audit(store, {"event": "second"})
    access._persist_deferred_application_access_audit_batch([queue.get_nowait(), queue.get_nowait()])
    failed = _AuditStore("failed", fail_batch=True)
    access._defer_application_access_audit(failed, {"event": "failed"})
    access._persist_deferred_application_access_audit_batch([queue.get_nowait()])

    actual = access.deferred_application_access_audit_queue_snapshot()
    assert actual["last_queue_wait_ms"] == 20.0
    assert actual["max_queue_wait_ms"] == 185.0
    assert actual["last_batch_persist_ms"] == 4.0
    assert actual["max_batch_persist_ms"] == 35.0
    assert actual["persisted_total"] == 2 and actual["failed_total"] == 1


def test_audit_queue_diagnostics_endpoint_returns_process_snapshot(monkeypatch) -> None:
    expected = {
        "schema": "adaos.application_access_audit_queue_diagnostics.v1",
        "scope": "process",
        "capacity": 2048,
        "queued": 3,
        "in_flight": 1,
        "worker_alive": True,
        "enqueued_total": 9,
        "persisted_total": 5,
        "failed_total": 1,
        "inline_fallback_total": 2,
        "inline_fallback_failed_total": 0,
        "last_queue_wait_ms": 199.4,
        "max_queue_wait_ms": 271.4,
        "last_batch_persist_ms": 2.3,
        "max_batch_persist_ms": 15.0,
    }
    monkeypatch.setattr(
        application_access_api,
        "deferred_application_access_audit_queue_snapshot",
        lambda: expected,
    )

    assert application_access_api.audit_queue_diagnostics() == expected
    schema = application_access_api.ApplicationAccessAuditQueueDiagnostics
    assert schema.model_validate(expected).model_dump(by_alias=True) == expected
    assert any(
        route.path == "/application-access/diagnostics/audit-queue"
        for route in application_access_api.router.routes
    )
