"""Bounded wall-clock metrology for the common SQLite adapter.

Durations use a monotonic clock. UTC timestamps are correlation evidence, not
the source of elapsed times. No SQL text, parameters, row contents or paths
are recorded. Local accumulation is merged after a connection/gate closes;
diagnostics must not become another writer-gate workload.
"""
from __future__ import annotations

import atexit
import asyncio
from bisect import bisect_left
from collections import deque
from dataclasses import dataclass, field
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Callable
import uuid


ENABLE_ENV = "ADAOS_SQLITE_METROLOGY_ENABLED"
EXPORT_ENV = "ADAOS_SQLITE_METROLOGY_EXPORT_INTERVAL_S"
ITERATION_ENV = "ADAOS_SQLITE_METROLOGY_ITERATION_ENABLED"
SCHEMA = "adaos.sqlite.metrology.v1"
BUCKETS_MS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 25, 50,
              100, 250, 500, 1000, 2000, 5000, 10000, 30000, 60000)
_BUCKETS_NS = tuple(int(value * 1_000_000) for value in BUCKETS_MS)
_SERIES_LIMIT = 4096
_LOCAL_SERIES_LIMIT = 128
_SLOW_LIMIT = 128
_SLOW_SQL_NS = 100_000_000
_SLOW_CONNECTION_NS = 2_000_000_000
_KINDS = frozenset(("SELECT", "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER",
                    "DROP", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE", "PRAGMA",
                    "WITH", "REINDEX", "VACUUM", "ATTACH", "DETACH", "EXPLAIN"))


def enabled() -> bool:
    # Detailed metrology is an explicit observation profile. The ordinary
    # production/idle path keeps its existing diagnostics and native cursors.
    return str(os.getenv(ENABLE_ENV, "0")).strip().lower() in {"1", "true", "yes", "on"}


def iteration_enabled() -> bool:
    return str(os.getenv(ITERATION_ENV, "0")).strip().lower() in {"1", "true", "yes", "on"}


def on_event_loop_thread() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def database_identity(path: Path) -> str:
    # Same canonical path identity across cooperating processes, not across
    # machines. Never disclose the path or database contents in diagnostics.
    value = os.path.normcase(str(path.resolve()))
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def statement_kind(kind: str) -> str:
    return kind if kind in _KINDS else "OTHER"


def _function(caller: str) -> str:
    return caller.rsplit(":", 1)[0][:240]


@dataclass(slots=True)
class Distribution:
    count: int = 0
    total_ns: int = 0
    max_ns: int = 0
    cpu_ns: int = 0
    cpu_samples: int = 0
    failures: int = 0
    busy_failures: int = 0
    rows: int = 0
    event_loop_count: int = 0
    event_loop_wall_ns: int = 0
    engine_changes: int = 0
    dml_api_calls: int = 0
    zero_change_dml_calls: int = 0
    bins: list[int] = field(default_factory=lambda: [0] * (len(_BUCKETS_NS) + 1))

    def observe(self, duration_ns: int, *, cpu_ns: int | None = None,
                failed: bool = False, busy: bool = False, rows: int = 0, on_event_loop: bool = False):
        duration_ns = max(0, duration_ns)
        self.count += 1
        self.total_ns += duration_ns
        self.max_ns = max(self.max_ns, duration_ns)
        self.failures += int(failed)
        self.busy_failures += int(busy)
        self.rows += max(0, rows)
        if cpu_ns is not None:
            self.cpu_ns += max(0, cpu_ns)
            self.cpu_samples += 1
        if on_event_loop:
            self.event_loop_count += 1
            self.event_loop_wall_ns += duration_ns
        self.bins[bisect_left(_BUCKETS_NS, duration_ns)] += 1

    def observe_iteration(self, duration_ns: int, rows: int, failed: bool, busy: bool, on_event_loop: bool):
        # Individual sqlite3_step calls are timed, not inter-row application
        # processing. Avoid CPU clock queries, key construction and global
        # publication on every row. CPU coverage for iteration is explicit.
        self.count += 1
        self.total_ns += duration_ns
        if duration_ns > self.max_ns:
            self.max_ns = duration_ns
        self.rows += rows
        self.failures += failed
        self.busy_failures += busy
        if on_event_loop:
            self.event_loop_count += 1
            self.event_loop_wall_ns += duration_ns
        self.bins[bisect_left(_BUCKETS_NS, duration_ns)] += 1

    def merge(self, other: Distribution):
        self.count += other.count
        self.total_ns += other.total_ns
        self.max_ns = max(self.max_ns, other.max_ns)
        self.cpu_ns += other.cpu_ns
        self.cpu_samples += other.cpu_samples
        self.failures += other.failures
        self.busy_failures += other.busy_failures
        self.rows += other.rows
        self.event_loop_count += other.event_loop_count
        self.event_loop_wall_ns += other.event_loop_wall_ns
        self.engine_changes += other.engine_changes
        self.dml_api_calls += other.dml_api_calls
        self.zero_change_dml_calls += other.zero_change_dml_calls
        self.bins = [a + b for a, b in zip(self.bins, other.bins)]

    def copy(self):
        return Distribution(
            count=self.count, total_ns=self.total_ns, max_ns=self.max_ns,
            cpu_ns=self.cpu_ns, cpu_samples=self.cpu_samples, failures=self.failures,
            busy_failures=self.busy_failures, rows=self.rows,
            event_loop_count=self.event_loop_count, event_loop_wall_ns=self.event_loop_wall_ns,
            engine_changes=self.engine_changes, dml_api_calls=self.dml_api_calls,
            zero_change_dml_calls=self.zero_change_dml_calls, bins=list(self.bins),
        )

    def combined(self, other: Distribution):
        # Published distributions are replaced, not mutated. Export holds the
        # aggregation lock only while taking a shallow snapshot of references.
        return Distribution(
            count=self.count + other.count, total_ns=self.total_ns + other.total_ns,
            max_ns=max(self.max_ns, other.max_ns), cpu_ns=self.cpu_ns + other.cpu_ns,
            cpu_samples=self.cpu_samples + other.cpu_samples,
            failures=self.failures + other.failures,
            busy_failures=self.busy_failures + other.busy_failures, rows=self.rows + other.rows,
            event_loop_count=self.event_loop_count + other.event_loop_count,
            event_loop_wall_ns=self.event_loop_wall_ns + other.event_loop_wall_ns,
            engine_changes=self.engine_changes + other.engine_changes,
            dml_api_calls=self.dml_api_calls + other.dml_api_calls,
            zero_change_dml_calls=self.zero_change_dml_calls + other.zero_change_dml_calls,
            bins=[a + b for a, b in zip(self.bins, other.bins)],
        )

    def snapshot(self, *, quantiles=True):
        # Quantiles are bucket upper bounds, not interpolated exact samples.
        def percentile(q):
            rank = max(1, math.ceil(self.count * q))
            seen = 0
            for index, count in enumerate(self.bins):
                seen += count
                if seen >= rank:
                    return BUCKETS_MS[index] if index < len(BUCKETS_MS) else None
            return None
        result = {
            "count": self.count, "total_ns": self.total_ns, "max_ns": self.max_ns,
            "cpu_ns": self.cpu_ns, "cpu_samples": self.cpu_samples,
            "failures": self.failures, "busy_failures": self.busy_failures,
            "rows": self.rows, "buckets": list(self.bins),
            "event_loop_count": self.event_loop_count,
            "event_loop_wall_ns": self.event_loop_wall_ns,
            "engine_changes": self.engine_changes,
            "dml_api_calls": self.dml_api_calls, "zero_change_dml_calls": self.zero_change_dml_calls,
        }
        if quantiles:
            result.update(p50_upper_ms=percentile(0.5), p95_upper_ms=percentile(0.95),
                          p99_upper_ms=percentile(0.99))
        return result


class LocalMeasurements:
    """Thread-owned aggregates. No global lock on individual SQL/fetch calls."""
    def __init__(self, database_id: str, on_event_loop: bool = False):
        self.database_id = database_id
        self.on_event_loop = on_event_loop
        self.series: dict[tuple[str, str, str, str], Distribution] = {}
        self.slow = deque(maxlen=16)
        self.slow_overwritten = 0

    def _distribution(self, key):
        row = self.series.get(key)
        if row is None:
            if len(self.series) >= _LOCAL_SERIES_LIMIT - 1:
                key = (self.database_id, "<overflow>", "overflow", "")
            row = self.series.get(key)
            if row is None:
                row = self.series[key] = Distribution()
        return row

    def distribution(self, caller, phase, kind=""):
        return self._distribution((self.database_id, _function(caller), phase, kind))

    def observe(self, caller, phase, duration_ns, *, kind="", cpu_ns=None, failed=False, busy=False,
                rows=0, synchronous=False):
        row = self.distribution(caller, phase, kind)
        row.observe(
            duration_ns, cpu_ns=cpu_ns, failed=failed, busy=busy, rows=rows,
            on_event_loop=synchronous and self.on_event_loop,
        )
        return row

    def retain(self, item):
        if len(self.slow) == self.slow.maxlen:
            self.slow_overwritten += 1
        self.slow.append({"event_id": get_metrology().next_id(), **item})

    def merge(self, other: LocalMeasurements):
        for key, value in other.series.items():
            self._distribution(key).merge(value)
        self.slow_overwritten += other.slow_overwritten
        for item in other.slow:
            if len(self.slow) == self.slow.maxlen:
                self.slow_overwritten += 1
            self.slow.append(item)


class Metrology:
    def __init__(self):
        self.pid = os.getpid()
        self.generation = uuid.uuid4().hex
        self.started_at_ns = time.time_ns()
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._series: dict[tuple[str, str, str, str], Distribution] = {}
        self._slow = deque(maxlen=_SLOW_LIMIT)
        self._series_overflow = 0
        self._slow_overwritten = 0
        self._merged_batches = 0
        self._totals = {
            "connections_completed": 0, "physical_gate_holds": 0,
            "gate_acquisitions": 0, "gate_failures": 0, "gate_release_failures": 0,
            "connection_setup_failures": 0,
            "connection_close_failures": 0,
            "write_api_calls_without_measured_gate": 0, "custom_cursor_connections": 0,
            "native_iteration_starts": 0, "partition_overlap_spans": 0,
        }
        self._reporter_failures = 0
        self._reporter_exports = 0
        self._reporter_last_wall_ns = 0
        self._reporter_max_wall_ns = 0

    def next_id(self):
        return next(self._ids)

    def publish(self, local: LocalMeasurements, **totals):
        with self._lock:
            for key, value in local.series.items():
                current = self._series.get(key)
                if current is None:
                    if len(self._series) >= _SERIES_LIMIT - 1:
                        key = ("<mixed>", "<overflow>", "overflow", "")
                    current = self._series.get(key)
                if key[2] == "overflow":
                    self._series_overflow += value.count
                if current is None:
                    self._series[key] = value.copy()
                else:
                    self._series[key] = current.combined(value)
            self._slow_overwritten += local.slow_overwritten
            for item in local.slow:
                if len(self._slow) == self._slow.maxlen:
                    self._slow_overwritten += 1
                self._slow.append(item)
            for key, value in totals.items():
                self._totals[key] += value
            self._merged_batches += 1

    def reporter_completed(self, duration_ns: int, *, failed: bool):
        with self._lock:
            self._reporter_failures += int(failed)
            self._reporter_exports += int(not failed)
            self._reporter_last_wall_ns = duration_ns
            self._reporter_max_wall_ns = max(self._reporter_max_wall_ns, duration_ns)

    def summary(self):
        with self._lock:
            return {"schema": SCHEMA, "enabled": enabled(), "deep_iteration": iteration_enabled(),
                    "pid": self.pid, "generation": self.generation,
                    **self._totals, "series_count": len(self._series),
                    "series_overflow_observations": self._series_overflow,
                    "slow_events_retained": len(self._slow),
                    "slow_events_overwritten": self._slow_overwritten,
                    "reporter_failures": self._reporter_failures,
                    "reporter_exports": self._reporter_exports,
                    "reporter_last_wall_ns": self._reporter_last_wall_ns,
                    "reporter_max_wall_ns": self._reporter_max_wall_ns}

    def snapshot(self, *, quantiles=True):
        waiting_at = time.perf_counter_ns()
        with self._lock:
            acquired_at = time.perf_counter_ns()
            # Published distributions are immutable by ownership convention;
            # publish replaces values. Don't copy thousands of histograms
            # while closing connections are waiting on the aggregation lock.
            copies = list(self._series.items())
            slow = list(self._slow)
            totals = dict(self._totals)
            overflow = self._series_overflow
            overwritten = self._slow_overwritten
            batches = self._merged_batches
            failures = self._reporter_failures
            exports = self._reporter_exports
            export_last = self._reporter_last_wall_ns
            export_max = self._reporter_max_wall_ns
            captured_at_ns = time.time_ns()
            copy_wall_ns = time.perf_counter_ns() - acquired_at
        if quantiles:
            copies.sort(key=lambda item: item[1].total_ns, reverse=True)
        series = [
            {"database_id": key[0], "caller": key[1], "phase": key[2],
             "statement_kind": key[3], **value.snapshot(quantiles=quantiles)}
            for key, value in copies
        ]
        return {
            "schema": SCHEMA, "enabled": enabled(), "pid": self.pid, "generation": self.generation,
            "deep_iteration": iteration_enabled(),
            "started_at_ns": self.started_at_ns, "captured_at_ns": captured_at_ns,
            "scope": "adaos.adapters.db.SQLite; other native sqlite3/Go stores not covered",
            "measurement": "SQL API wall includes engine lock wait, OS scheduling and row conversion; CPU is calling-thread CPU, not measured per iteration step",
            "iteration_coverage": ("native step timing (higher observer cost)" if iteration_enabled()
                                   else "native iterator preserved; iteration starts counted, step wall not included in SQL API wall"),
            "thread_cpu_clock_resolution_ns": int(time.get_clock_info("thread_time").resolution * 1e9),
            "event_loop_measurement": "synchronous adapter API calls on a thread with a running asyncio loop at connection open; not event-loop lag or cumulative connection/hold wall",
            "histogram_upper_ms": list(BUCKETS_MS), "histogram_overflow": "above_last_bucket",
            "totals": totals, "merged_batches": batches, "series_cap": _SERIES_LIMIT,
            "series_overflow_observations": overflow, "slow_events_overwritten": overwritten,
            "reporter_failures": failures, "reporter_exports": exports,
            "reporter_last_wall_ns": export_last, "reporter_max_wall_ns": export_max,
            "aggregation_copy_wall_ns": copy_wall_ns,
            "aggregation_lock_wait_ns": acquired_at - waiting_at,
            "series": series, "recent_slow_spans": slow,
        }


_METROLOGY = Metrology()


def get_metrology():
    global _METROLOGY
    if _METROLOGY.pid != os.getpid():
        _METROLOGY = Metrology()
    return _METROLOGY


@dataclass(slots=True)
class GateAttempt:
    database_id: str
    caller: str
    origin: str
    origin_chain: tuple[str, ...]
    kind: str
    connection_id: int
    on_event_loop: bool = False
    started_ns: int = field(default_factory=time.perf_counter_ns)
    started_at_ns: int = field(default_factory=time.time_ns)
    thread_wait_ns: int = 0
    process_wait_ns: int = 0
    finished_ns: int = 0
    outcome: str = "acquired"
    reentrant: bool = False
    phase: str = "gate_thread_wait"
    observed_local_holder: dict | None = None
    span: GateSpan | None = None

    def record(self, local: LocalMeasurements):
        total = max(0, (self.finished_ns or time.perf_counter_ns()) - self.started_ns)
        failed = self.outcome != "acquired"
        for phase, value in (("gate_wait", total), ("gate_thread_wait", self.thread_wait_ns),
                             ("gate_process_admission", self.process_wait_ns)):
            local.observe(self.caller, phase, value, kind=self.kind, failed=failed, synchronous=True)
        if total >= _SLOW_SQL_NS or failed:
            local.retain({
                "event": "gate_wait", "database_id": self.database_id, "caller": self.caller,
                "connection_origin": self.origin, "origin_chain": list(self.origin_chain),
                "connection_id": self.connection_id, "thread_id": threading.get_ident(),
                "thread_name": threading.current_thread().name,
                "on_event_loop": self.on_event_loop,
                "started_at_ns": self.started_at_ns, "duration_ns": total,
                "thread_wait_ns": self.thread_wait_ns, "process_admission_ns": self.process_wait_ns,
                "outcome": self.outcome, "reentrant": self.reentrant,
                "observed_local_holder": self.observed_local_holder, "statement_kind": self.kind,
            })
        return total


class GateSpan:
    """One physical per-database gate ownership, including reentrant users."""
    def __init__(self, attempt: GateAttempt, acquired_ns: int, acquired_at_ns: int):
        self.database_id = attempt.database_id
        self.pid = os.getpid()
        self.caller = attempt.caller
        self.origin = attempt.origin
        self.origin_chain = attempt.origin_chain
        self.connection_id = attempt.connection_id
        self.thread_id = threading.get_ident()
        self.span_id = get_metrology().next_id()
        self.started_ns = acquired_ns
        self.started_at_ns = acquired_at_ns
        self.on_event_loop = attempt.on_event_loop
        self.sql_ns = self.cpu_ns = self.finalize_ns = self.statements = self.rows_changed = 0
        self.fetch_ns = 0
        self.setup_ns = 0
        self.native_iteration_starts = 0
        self.acquisitions = 0
        self.local = LocalMeasurements(self.database_id, self.on_event_loop)
        self.deferred_totals: dict[str, int] = {}

    def observation(self):
        return {"span_id": self.span_id, "caller": self.caller, "connection_origin": self.origin,
                "connection_id": self.connection_id, "thread_id": self.thread_id,
                "database_id": self.database_id, "on_event_loop": self.on_event_loop,
                "started_at_ns": self.started_at_ns,
                "held_ns": max(0, time.perf_counter_ns() - self.started_ns)}

    def add_attempt(self, attempt):
        self.acquisitions += 1
        attempt.record(self.local)

    def record_sql(self, phase, duration_ns, *, cpu_ns=0, statement=False, changed=0):
        self.sql_ns += duration_ns
        self.cpu_ns += cpu_ns
        self.statements += int(statement)
        self.rows_changed += changed
        if phase in {"sql_fetch", "sql_iterate"}:
            self.fetch_ns += duration_ns
        elif phase in {"sql_commit", "sql_rollback", "sql_context_exit", "sql_cursor_close", "sql_close"}:
            self.finalize_ns += duration_ns

    def defer(self, local: LocalMeasurements, **totals):
        # Reentrant connections can close while an outer connection still
        # owns the physical gate. Don't acquire the global aggregation lock.
        self.local.merge(local)
        for key, value in totals.items():
            self.deferred_totals[key] = self.deferred_totals.get(key, 0) + value

    def complete(self, released_ns: int, *, released: bool = True):
        hold = max(0, released_ns - self.started_ns)
        overlap = max(0, self.sql_ns + self.setup_ns - hold)
        other = max(0, hold - self.sql_ns - self.setup_ns)
        for phase, duration in (("gate_hold", hold), ("gate_sql_api_wall", self.sql_ns),
                                ("gate_other_wall", other), ("gate_fetch_wall", self.fetch_ns),
                                ("gate_connection_setup_wall", self.setup_ns),
                                ("gate_finalize_wall", self.finalize_ns)):
            self.local.observe(self.caller, phase, duration, failed=not released)
        if self.native_iteration_starts:
            self.local.observe(self.caller, "gate_hold_with_native_iteration", hold)
        if hold >= _SLOW_SQL_NS or not released or overlap:
            self.local.retain({
                "event": "gate_hold", "database_id": self.database_id, "span_id": self.span_id,
                "caller": self.caller, "connection_origin": self.origin, "origin_chain": list(self.origin_chain),
                "connection_id": self.connection_id, "thread_id": self.thread_id,
                "thread_name": threading.current_thread().name, "on_event_loop": self.on_event_loop,
                "started_at_ns": self.started_at_ns, "duration_ns": hold,
                "sql_api_wall_ns": self.sql_ns, "sql_api_thread_cpu_ns": self.cpu_ns,
                "fetch_wall_ns": self.fetch_ns, "finalize_wall_ns": self.finalize_ns,
                "connection_setup_wall_ns": self.setup_ns,
                "unmeasured_iteration_starts": self.native_iteration_starts,
                "partition_overlap_ns": overlap,
                "other_wall_ns": other, "statement_api_calls": self.statements,
                "engine_changes": self.rows_changed, "acquisitions": self.acquisitions,
                "released": released,
            })
        totals = dict(self.deferred_totals)
        totals["physical_gate_holds"] = totals.get("physical_gate_holds", 0) + 1
        totals["gate_acquisitions"] = totals.get("gate_acquisitions", 0) + self.acquisitions
        totals["gate_release_failures"] = totals.get("gate_release_failures", 0) + int(not released)
        totals["partition_overlap_spans"] = totals.get("partition_overlap_spans", 0) + int(bool(overlap))
        get_metrology().publish(self.local, **totals)


class ConnectionMeasurement:
    def __init__(self, *, database_id, origin, origin_chain, connection_id, read_only,
                 opened_ns, opened_at_ns, connect_ns, configuration_ns, gate):
        self.database_id = database_id
        self.pid = os.getpid()
        self.origin = origin
        self.origin_chain = origin_chain
        self.attribution = origin
        for caller in origin_chain:
            self.attribution = caller
            if _function(caller).rsplit(".", 1)[-1] not in {
                "connect", "_connect", "connection", "read_connection", "access_link_transaction",
                "transaction",
            }:
                break
        self.connection_id = connection_id
        self.read_only = read_only
        self.opened_ns = opened_ns
        self.opened_at_ns = opened_at_ns
        self.connect_ns = connect_ns
        self.configuration_ns = configuration_ns
        self.gate = gate
        self.on_event_loop = on_event_loop_thread()
        self.local = LocalMeasurements(database_id, self.on_event_loop)
        self.sql_ns = self.fetch_ns = self.finalize_ns = self.gate_wait_ns = 0
        self.statements = self.rows_fetched = self.rows_changed = 0
        self.unguarded_writes = self.custom_cursors = 0
        self.native_iteration_starts = 0
        self.standalone_gate_attempts = self.gate_failures = 0
        self.active = None
        self.gate_attempt: GateAttempt | None = None
        self.closed = False
        self.transaction_started_ns = None
        self.transaction_ns = 0

    def start(self, phase, caller, kind=""):
        cpu = time.thread_time_ns()
        started_ns = time.perf_counter_ns()
        self.active = (phase, caller, kind, started_ns)
        return started_ns, cpu

    def finish(self, phase, caller, kind, started, *, ended=None, failed=False, busy=False,
               rows=0, changed=None, statement=False, dml_completed=False):
        end, cpu_end = ended if ended is not None else (time.perf_counter_ns(), time.thread_time_ns())
        duration = max(0, end - started[0])
        cpu = max(0, cpu_end - started[1])
        self.active = None
        self.sql_ns += duration
        row = self.local.observe(caller, phase, duration, kind=kind, cpu_ns=cpu, failed=failed, busy=busy,
                                 rows=rows, synchronous=True)
        if changed is not None:
            row.engine_changes += changed
            if dml_completed and kind in {"INSERT", "UPDATE", "DELETE", "REPLACE"} and not failed:
                row.dml_api_calls += 1
                row.zero_change_dml_calls += int(changed == 0)
        self.statements += int(statement)
        self.rows_changed += changed or 0
        if phase == "sql_fetch":
            self.fetch_ns += duration
            self.rows_fetched += rows
        elif phase in {"sql_commit", "sql_rollback", "sql_context_exit", "sql_cursor_close", "sql_close"}:
            self.finalize_ns += duration
        # Read-only/nested calls on this database in the actual owner thread
        # also occupy its physical writer gate; don't double-count a nested gate.
        span = self.gate.measured_span_for_current_thread() if self.gate else None
        if span is not None:
            span.record_sql(phase, duration, cpu_ns=cpu, statement=statement, changed=changed or 0)
        if duration >= _SLOW_SQL_NS or failed:
            self.local.retain({
                "event": "sql_api", "database_id": self.database_id, "caller": caller,
                "connection_origin": self.origin, "origin_chain": list(self.origin_chain),
                "connection_id": self.connection_id, "thread_id": threading.get_ident(),
                "thread_name": threading.current_thread().name, "on_event_loop": self.on_event_loop,
                "phase": phase, "statement_kind": kind, "duration_ns": duration,
                "thread_cpu_ns": cpu, "ended_at_ns": time.time_ns(), "failed": failed,
                "sqlite_busy_or_locked": busy,
            })

    def observe_iteration(self, distribution, caller, kind, started_ns, *, rows, failed=False, busy=False):
        duration = max(0, time.perf_counter_ns() - started_ns)
        self.active = None
        distribution.observe_iteration(duration, rows, failed, busy, self.on_event_loop)
        self.sql_ns += duration
        self.fetch_ns += duration
        self.rows_fetched += rows
        span = self.gate.measured_span_for_current_thread() if self.gate else None
        if span is not None:
            span.sql_ns += duration
            span.fetch_ns += duration
        if duration >= _SLOW_SQL_NS or failed:
            self.local.retain({
                "event": "sql_api", "database_id": self.database_id, "caller": caller,
                "connection_origin": self.origin, "origin_chain": list(self.origin_chain),
                "connection_id": self.connection_id, "thread_id": threading.get_ident(),
                "thread_name": threading.current_thread().name, "on_event_loop": self.on_event_loop,
                "phase": "sql_iterate", "statement_kind": kind, "duration_ns": duration,
                "thread_cpu_ns": None, "ended_at_ns": time.time_ns(), "failed": failed,
                "sqlite_busy_or_locked": busy,
            })

    def note_native_iteration(self, caller, kind):
        self.native_iteration_starts += 1
        self.local.observe(caller, "native_iteration_unmeasured", 0, kind=kind)
        span = self.gate.measured_span_for_current_thread() if self.gate else None
        if span is not None:
            span.native_iteration_starts += 1

    def observe_transaction(self, in_transaction, now=None):
        now = time.perf_counter_ns() if now is None else now
        if in_transaction and self.transaction_started_ns is None:
            self.transaction_started_ns = now
        elif not in_transaction and self.transaction_started_ns is not None:
            duration = max(0, now - self.transaction_started_ns)
            phase = "explicit_read_transaction_hold" if self.read_only else "engine_transaction_hold"
            self.local.observe(self.attribution, phase, duration)
            self.transaction_ns += duration
            self.transaction_started_ns = None

    def active_snapshot(self):
        now = time.perf_counter_ns()
        active = self.active
        attempt = self.gate_attempt
        transaction_started = self.transaction_started_ns
        return {
            "measurement_connection_id": self.connection_id, "database_id": self.database_id,
            "origin_chain": list(self.origin_chain), "attributed_caller": self.attribution,
            "read_only": self.read_only,
            "on_event_loop": self.on_event_loop, "lifetime_ns": max(0, now - self.opened_ns),
            "sql_api_wall_ns": self.sql_ns, "gate_wait_ns": self.gate_wait_ns,
            "unmeasured_iteration_starts": self.native_iteration_starts,
            "observed_transaction_age_ns": (max(0, now - transaction_started)
                                             if transaction_started is not None else None),
            "active_api": ({
                "phase": active[0], "caller": active[1], "statement_kind": active[2],
                "age_ns": max(0, now - active[3]),
            } if active is not None else None),
            "active_gate_wait": ({
                "phase": attempt.phase, "caller": attempt.caller, "statement_kind": attempt.kind,
                "started_at_ns": attempt.started_at_ns, "age_ns": max(0, now - attempt.started_ns),
                "thread_wait_ns": attempt.thread_wait_ns,
                "observed_local_holder": attempt.observed_local_holder,
            } if attempt is not None else None),
        }

    def complete(self, closed_ns: int, *, close_failed: bool = False):
        if self.closed:
            return
        self.closed = True
        self.observe_transaction(False, now=closed_ns)
        lifetime = max(0, closed_ns - self.opened_ns)
        accounted = self.connect_ns + self.configuration_ns + self.sql_ns + self.gate_wait_ns
        other = max(0, lifetime - accounted)
        overlap = max(0, accounted - lifetime)
        for phase, duration in (
            ("connection_open", self.connect_ns), ("connection_configure", self.configuration_ns),
            ("connection_wall", lifetime), ("connection_sql_api_wall", self.sql_ns),
            ("connection_gate_wait_wall", self.gate_wait_ns), ("connection_other_wall", other),
        ):
            self.local.observe(self.attribution, phase, duration, failed=close_failed,
                               synchronous=phase in {"connection_open", "connection_configure"})
        if self.native_iteration_starts:
            self.local.observe(self.attribution, "connection_with_native_iteration", lifetime)
        if lifetime >= _SLOW_CONNECTION_NS or overlap or close_failed:
            self.local.retain({
                "event": "connection", "database_id": self.database_id, "caller": self.attribution,
                "connection_origin": self.origin, "close_failed": close_failed,
                "origin_chain": list(self.origin_chain), "connection_id": self.connection_id,
                "thread_id": threading.get_ident(), "read_only": self.read_only,
                "thread_name": threading.current_thread().name, "on_event_loop": self.on_event_loop,
                "started_at_ns": self.opened_at_ns, "duration_ns": lifetime,
                "connect_ns": self.connect_ns, "configuration_ns": self.configuration_ns,
                "sql_api_wall_ns": self.sql_ns, "fetch_wall_ns": self.fetch_ns,
                "finalize_wall_ns": self.finalize_ns, "gate_wait_ns": self.gate_wait_ns,
                "other_wall_ns": other, "observed_transaction_ns": self.transaction_ns,
                "unmeasured_iteration_starts": self.native_iteration_starts,
                "partition_overlap_ns": overlap,
                "statement_api_calls": self.statements, "rows_fetched": self.rows_fetched,
                "engine_changes": self.rows_changed,
            })
        totals = dict(connections_completed=1, connection_close_failures=int(close_failed),
                      gate_acquisitions=self.standalone_gate_attempts, gate_failures=self.gate_failures,
                      native_iteration_starts=self.native_iteration_starts,
                      partition_overlap_spans=int(bool(overlap)),
                      write_api_calls_without_measured_gate=self.unguarded_writes,
                      custom_cursor_connections=int(self.custom_cursors > 0))
        span = self.gate.measured_span_for_current_thread() if self.gate else None
        if span is not None:
            span.defer(self.local, **totals)
        else:
            get_metrology().publish(self.local, **totals)


_REPORTER = None
_REPORTER_LOCK = threading.Lock()


class _Reporter:
    """Opt-in latest per-process receipt; no I/O in the transaction path."""
    def __init__(self, directory: Path, interval: float, supplier: Callable[[], dict]):
        self.directory = directory
        self.interval = interval
        self.supplier = supplier
        self.pid = os.getpid()
        self._lock = threading.Lock()

    def flush(self):
        if self.pid != os.getpid() or not self._lock.acquire(timeout=0.1):
            return
        started = time.perf_counter_ns()
        failed = True
        temporary = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            destination = self.directory / f"process-{self.pid}.json"
            temporary = destination.with_name(f".{destination.name}.prepare")
            payload = self.supplier()
            temporary.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            for attempt in range(4):
                try:
                    os.replace(temporary, destination)
                    failed = False
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.01)
        except Exception:
            pass  # Status/duration below; never fail the node on export.
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            self._lock.release()
            get_metrology().reporter_completed(time.perf_counter_ns() - started, failed=failed)

    def run(self):
        while True:
            time.sleep(self.interval)
            self.flush()


def start_reporter(state_dir: Path, supplier: Callable[[], dict]):
    global _REPORTER
    if not enabled():
        return
    try:
        interval = float(os.getenv(EXPORT_ENV, "0") or "0")
    except ValueError:
        return
    if not math.isfinite(interval) or interval <= 0:
        return
    with _REPORTER_LOCK:
        if _REPORTER is not None and _REPORTER.pid == os.getpid():
            return
        reporter = _Reporter(state_dir / "diagnostics" / "sqlite-metrology",
                             max(2.0, min(300.0, interval)), supplier)
        try:
            threading.Thread(target=reporter.run, name="sqlite-metrology-export", daemon=True).start()
        except RuntimeError:
            get_metrology().reporter_completed(0, failed=True)
            return
        _REPORTER = reporter
        atexit.register(reporter.flush)


def _after_fork():
    global _METROLOGY, _REPORTER_LOCK, _REPORTER
    _METROLOGY = Metrology()
    _REPORTER_LOCK = threading.Lock()
    _REPORTER = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)
