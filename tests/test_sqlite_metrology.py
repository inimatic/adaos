from __future__ import annotations

import asyncio
import json
import multiprocessing
from pathlib import Path
import sqlite3
import threading
import time

import pytest

from adaos.adapters.db import sqlite_metrology as metrics
from adaos.adapters.db.sqlite_store import SQLite, sqlite_metrology_snapshot
from tools.collect_sqlite_metrology import IntervalCollector, read_receipts, series_delta


class Paths:
    def __init__(self, root):
        self.root = Path(root)

    def state_dir(self):
        return self.root


@pytest.fixture(autouse=True)
def observation_profile(monkeypatch):
    monkeypatch.setenv(metrics.ENABLE_ENV, "1")
    monkeypatch.setenv(metrics.ITERATION_ENV, "0")
    monkeypatch.setenv(metrics.EXPORT_ENV, "0")
    monkeypatch.setattr(metrics, "_METROLOGY", metrics.Metrology())


def database(path):
    sql = SQLite(Paths(path))
    with sql.connect() as con:
        con.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, value TEXT)")
        con.executemany("INSERT INTO items(value) VALUES (?)", [("a",), ("b",), ("c",)])
        con.commit()
    return sql


def rows(snapshot, phase, caller="", kind=None):
    return [row for row in snapshot["series"]
            if row["phase"] == phase and caller in row["caller"]
            and (kind is None or row["statement_kind"] == kind)]


def only(snapshot, phase, caller="", kind=None):
    result = rows(snapshot, phase, caller, kind)
    assert len(result) == 1, result
    return result[0]


def await_sample(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate(sqlite_metrology_snapshot())
        if value:
            return value
        time.sleep(.005)
    raise AssertionError("expected active observation not published")


def test_local_wait_identifies_physical_owner_not_connection_wrapper(tmp_path):
    sql = database(tmp_path)
    ready, release = threading.Event(), threading.Event()
    errors = []

    def connect():
        return sql.connect()

    def holder():
        try:
            with connect() as con:
                con.execute("BEGIN IMMEDIATE")
                con.execute("INSERT INTO items(value) VALUES ('holder')")
                ready.set()
                if not release.wait(8):
                    raise AssertionError("release not signalled")
                con.commit()
        except BaseException as exc:
            errors.append(exc)

    def waiting_writer():
        try:
            with connect() as con:
                con.execute("INSERT INTO items(value) VALUES ('waiter')")
                con.commit()
        except BaseException as exc:
            errors.append(exc)

    owner = threading.Thread(target=holder)
    waiter = threading.Thread(target=waiting_writer)
    owner.start()
    try:
        assert ready.wait(3)
        waiter.start()
        sample = await_sample(lambda s: next((
            item for item in s["active_connections"]
            if item["active_gate_wait"] and
            "waiting_writer" in item["active_gate_wait"]["caller"]
        ), None))
        observed = sample["active_gate_wait"]["observed_local_holder"]
        assert observed and ".holder:" in observed["caller"]
        assert "connect" in observed["connection_origin"]
        assert ".waiting_writer" in sample["attributed_caller"]
        time.sleep(.15)
    finally:
        release.set()
        owner.join(5)
        if waiter.ident is not None:
            waiter.join(5)
    assert not owner.is_alive() and not waiter.is_alive() and not errors
    snap = sqlite_metrology_snapshot()
    hold = only(snap, "gate_hold", ".holder")
    blocked = only(snap, "gate_thread_wait", ".waiting_writer")
    sql_wall = only(snap, "gate_sql_api_wall", ".holder")
    assert hold["count"] == 1 and hold["total_ns"] >= 100_000_000
    assert blocked["total_ns"] >= 100_000_000
    assert only(snap, "gate_other_wall", ".holder")["total_ns"] >= 100_000_000
    assert sql_wall["total_ns"] < hold["total_ns"]
    evidence = next(event for event in snap["recent_slow_spans"]
                    if event["event"] == "gate_wait" and ".waiting_writer:" in event["caller"])
    assert evidence["observed_local_holder"]["span_id"] == observed["span_id"]
    assert any(event["event"] == "gate_hold" and event["span_id"] == observed["span_id"]
               for event in snap["recent_slow_spans"])


def test_reentrant_owner_is_published_once_after_outer_release(tmp_path):
    sql = database(tmp_path)
    before = sqlite_metrology_snapshot()["totals"]
    with sql.connect() as outer:
        outer.execute("BEGIN")  # deferred engine transaction, physical gate held
        with sql.connect() as nested:
            nested.execute("INSERT INTO items(value) VALUES ('nested')")
            nested.commit()
        pending = sqlite_metrology_snapshot()
        assert pending["totals"]["connections_completed"] == before["connections_completed"]
        assert pending["active_gate_count"] == 1
        outer.rollback()
    after = sqlite_metrology_snapshot()["totals"]
    assert after["physical_gate_holds"] - before["physical_gate_holds"] == 1
    assert after["gate_acquisitions"] - before["gate_acquisitions"] == 2
    assert after["connections_completed"] - before["connections_completed"] == 2
    assert after["partition_overlap_spans"] == before["partition_overlap_spans"]


def test_disabled_profile_keeps_native_cursor_and_no_reporter(tmp_path, monkeypatch):
    monkeypatch.setenv(metrics.ENABLE_ENV, "0")
    monkeypatch.setenv(metrics.EXPORT_ENV, "2")
    monkeypatch.setenv(metrics.ITERATION_ENV, "1")
    sql = database(tmp_path)
    with sql.connect() as con:
        assert type(con.execute("SELECT 1")) is sqlite3.Cursor
    assert metrics.get_metrology().summary()["connections_completed"] == 0
    assert not (tmp_path / "diagnostics" / "sqlite-metrology").exists()


def test_engine_busy_is_not_a_writer_gate_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("ADAOS_SQLITE_TIMEOUT_S", ".1")
    sql = database(tmp_path)
    raw = sqlite3.connect(tmp_path / "adaos.db", timeout=.1)
    try:
        raw.execute("BEGIN IMMEDIATE")
        with sql.connect() as con:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                con.execute("INSERT INTO items(value) VALUES ('blocked')")
            con.rollback()
    finally:
        raw.close()
    snap = sqlite_metrology_snapshot()
    event = only(snap, "sql_execute", "test_engine_busy", "INSERT")
    assert event["failures"] == event["busy_failures"] == 1
    assert event["total_ns"] >= 70_000_000
    gate = only(snap, "gate_wait", "test_engine_busy", "INSERT")
    assert gate["failures"] == 0
    assert snap["totals"]["gate_failures"] == 0
    assert any(item["event"] == "sql_api" and item["sqlite_busy_or_locked"]
               for item in snap["recent_slow_spans"] if item["event"] == "sql_api")


def test_bounded_thread_admission_failure_does_not_count_engine_execute(tmp_path):
    sql = database(tmp_path)
    failures = []

    def contender():
        with sql.connect() as con:
            con.set_write_gate_timeout(.05)
            try:
                con.execute("INSERT INTO items(value) VALUES ('never executed')")
            except sqlite3.OperationalError as exc:
                failures.append(str(exc))

    with sql.connect() as owner:
        owner.execute("BEGIN IMMEDIATE")
        thread = threading.Thread(target=contender)
        thread.start()
        thread.join(3)
        assert not thread.is_alive()
        assert failures and "thread write gate" in failures[0]
        owner.rollback()
    snap = sqlite_metrology_snapshot()
    assert only(snap, "gate_wait", ".contender")["failures"] == 1
    assert not rows(snap, "sql_execute", ".contender", "INSERT")
    assert snap["totals"]["gate_failures"] == 1
    event = next(item for item in snap["recent_slow_spans"] if item.get("outcome") == "thread_timeout")
    assert event["observed_local_holder"]


def test_explicit_read_snapshot_lifetime_not_writer_hold(tmp_path):
    sql = database(tmp_path)
    completed = threading.Event()

    def writer():
        with sql.connect() as con:
            con.execute("INSERT INTO items(value) VALUES ('writer')")
            con.commit()
        completed.set()

    with sql.connect(read_only=True) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM items").fetchone() == (3,)
        thread = threading.Thread(target=writer)
        thread.start()
        assert completed.wait(3)
        time.sleep(.12)
        assert reader.execute("SELECT COUNT(*) FROM items").fetchone() == (3,)
        reader.rollback()
        thread.join(3)
    snap = sqlite_metrology_snapshot()
    assert only(snap, "explicit_read_transaction_hold", "test_explicit_read")["total_ns"] >= 100_000_000
    connection = next(row for row in rows(snap, "connection_other_wall", "test_explicit_read")
                      if row["caller"].endswith("test_explicit_read_snapshot_lifetime_not_writer_hold"))
    assert connection["total_ns"] >= 100_000_000
    assert not any(row["caller"].endswith("test_explicit_read_snapshot_lifetime_not_writer_hold")
                   for row in rows(snap, "gate_hold"))


@pytest.mark.parametrize("deep", [False, True])
def test_native_cursor_results_and_coverage(tmp_path, monkeypatch, deep):
    monkeypatch.setenv(metrics.ITERATION_ENV, "1" if deep else "0")
    sql = database(tmp_path)
    class CustomCursor(sqlite3.Cursor):
        pass
    with sql.connect(read_only=True) as con:
        con.row_factory = sqlite3.Row
        cursor = con.cursor()
        assert isinstance(cursor, sqlite3.Cursor)
        assert [row["value"] for row in cursor.execute("SELECT value FROM items ORDER BY id")] == ["a", "b", "c"]
        assert cursor.execute("SELECT value FROM items ORDER BY id").fetchone()["value"] == "a"
        assert len(cursor.fetchmany(2)) == 2
        assert cursor.fetchall() == []
        assert type(con.cursor(factory=CustomCursor)) is CustomCursor
    snap = sqlite_metrology_snapshot()
    if deep:
        iteration = only(snap, "sql_iterate", "test_native_cursor_results", "SELECT")
        assert iteration["count"] == 4 and iteration["rows"] == 3
        assert iteration["cpu_samples"] == 0
        assert snap["totals"]["native_iteration_starts"] == 0
    else:
        assert not rows(snap, "sql_iterate")
        assert snap["totals"]["native_iteration_starts"] == 1
        assert only(snap, "native_iteration_unmeasured", "test_native_cursor_results")["count"] == 1
    assert only(snap, "sql_fetch", "test_native_cursor_results", "SELECT")["rows"] == 3
    assert snap["totals"]["custom_cursor_connections"] == 1


def test_zero_change_classification_and_no_sql_or_arguments_in_receipt(tmp_path):
    sql = database(tmp_path)
    secret = "fixture-private-value-123456"
    with sql.connect() as con:
        con.execute("UPDATE items SET value=? WHERE id=999", (secret,))
        con.execute("INSERT INTO items(value) VALUES (?)", (secret,))
        con.execute("INSERT INTO items(value) VALUES ('fixture-private-statement-987')")
        con.rollback()
    with sql.connect(read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM items").fetchone() == (3,)
    snap = sqlite_metrology_snapshot()
    update = only(snap, "sql_execute", "test_zero_change", "UPDATE")
    assert update["dml_api_calls"] == update["zero_change_dml_calls"] == 1
    assert update["engine_changes"] == 0
    insert = only(snap, "sql_execute", "test_zero_change", "INSERT")
    assert insert["engine_changes"] == 2  # observed engine effects, not committed rows
    receipt = json.dumps(snap)
    assert secret not in receipt and "fixture-private-statement-987" not in receipt
    assert str(tmp_path) not in receipt


def test_explicit_cursor_write_is_measured_without_changing_admission(tmp_path):
    sql = database(tmp_path)
    before = sqlite_metrology_snapshot()["totals"]
    with sql.connect() as con:
        cursor = con.cursor()
        cursor.execute("UPDATE items SET value='changed' WHERE id=1")
        cursor.close()
        con.commit()
    snap = sqlite_metrology_snapshot()
    assert snap["totals"]["physical_gate_holds"] == before["physical_gate_holds"]
    assert (snap["totals"]["write_api_calls_without_measured_gate"]
            - before["write_api_calls_without_measured_gate"]) == 1
    assert only(snap, "sql_execute", "test_explicit_cursor_write", "UPDATE")["engine_changes"] == 1
    assert only(snap, "sql_cursor_close", "test_explicit_cursor_write")["count"] == 1


def test_event_loop_api_wall_is_distinguished_from_connection_lifetime(tmp_path):
    sql = database(tmp_path)
    async def caller():
        with sql.connect(read_only=True) as con:
            con.execute("SELECT 1").fetchone()
            await asyncio.sleep(.05)
    asyncio.run(caller())
    snap = sqlite_metrology_snapshot()
    execute = only(snap, "sql_execute", ".caller", "SELECT")
    assert execute["event_loop_count"] == 1
    assert execute["event_loop_wall_ns"] == execute["total_ns"]
    lifetime = only(snap, "connection_wall", ".caller")
    assert lifetime["total_ns"] >= 40_000_000
    assert lifetime["event_loop_wall_ns"] == 0


def _process_holder(directory, ready, release, queue):
    sql = SQLite(Paths(directory))
    with sql.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("INSERT INTO items(value) VALUES ('process')")
        queue.put(sqlite_metrology_snapshot())
        Path(ready).touch()
        deadline = time.monotonic() + 12
        while not Path(release).exists() and time.monotonic() < deadline:
            time.sleep(.005)
        con.commit()
    queue.put(sqlite_metrology_snapshot())


def test_cross_process_wait_has_separate_admission_and_correlated_holder(tmp_path):
    sql = database(tmp_path)
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    ready, release = tmp_path / "ready", tmp_path / "release"
    process = context.Process(target=_process_holder,
                              args=(str(tmp_path), str(ready), str(release), queue))
    process.start()
    try:
        child_active = queue.get(timeout=8)
        assert child_active["active_gate_count"] == 1
        collector = IntervalCollector(time.time_ns())
        collector.ingest([sqlite_metrology_snapshot(), child_active], time.time_ns())

        def bounded_process_wait():
            with sql.connect() as con:
                con.set_write_gate_timeout(.06)
                with pytest.raises(sqlite3.OperationalError, match="bounded AdaOS write gate"):
                    con.execute("INSERT INTO items(value) VALUES ('not admitted')")

        bounded_process_wait()
        timer = threading.Timer(.2, release.touch)
        timer.start()
        with sql.connect() as con:
            con.execute("INSERT INTO items(value) VALUES ('parent')")
            con.commit()
        timer.join(3)
        child_done = queue.get(timeout=8)
    finally:
        release.touch(exist_ok=True)
        process.join(6)
        if process.is_alive():
            process.terminate()
            process.join(3)
        queue.close()
        queue.join_thread()
    assert process.exitcode == 0
    parent = sqlite_metrology_snapshot()
    process_wait = next(row for row in rows(parent, "gate_process_admission", "test_cross_process", "INSERT")
                        if not row["caller"].endswith(".bounded_process_wait"))
    assert process_wait["total_ns"] >= 120_000_000
    assert only(parent, "gate_process_admission", ".bounded_process_wait", "INSERT")["failures"] == 1
    assert not rows(parent, "sql_execute", ".bounded_process_wait", "INSERT")
    wait = next(item for item in parent["recent_slow_spans"]
                if item["event"] == "gate_wait" and "test_cross_process" in item["caller"]
                and item["outcome"] == "acquired")
    assert wait["observed_local_holder"] is None
    assert child_done["pid"] != parent["pid"]
    collector.ingest([parent, child_done], time.time_ns())
    report = collector.finish(time.time_ns())
    assert report["coverage"]["rankings_complete_for_observed_generations"]
    correlation = next(item for item in report["gate_wait_correlations"]
                       if item["wait_event_id"] == wait["event_id"] and item["wait_pid"] == parent["pid"])
    assert correlation["cross_process_overlap_candidates"][0]["pid"] == child_done["pid"]
    assert correlation["cross_process_overlap_candidates"][0]["overlap_ns"] >= 100_000_000


def _export_process(directory):
    sql = database(Path(directory))
    with sql.connect(read_only=True) as con:
        con.execute("SELECT 1").fetchone()
    # Let the actual background reporter complete more than one tick.
    time.sleep(4.5)


def test_opt_in_background_export_overwrites_one_bounded_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv(metrics.EXPORT_ENV, "2")
    process = multiprocessing.get_context("spawn").Process(target=_export_process, args=(str(tmp_path),))
    process.start()
    try:
        process.join(12)
    finally:
        if process.is_alive():
            process.terminate()
            process.join(3)
    assert process.exitcode == 0
    directory = tmp_path / "diagnostics" / "sqlite-metrology"
    assert len(list(directory.iterdir())) == 1
    receipts, errors = read_receipts(directory)
    assert not errors and len(receipts) == 1 and receipts[0]["pid"] == process.pid
    assert receipts[0]["totals"]["connections_completed"] == 3
    assert receipts[0]["reporter_exports"] >= 1
    assert receipts[0]["reporter_last_wall_ns"] > 0
    assert all("p95_upper_ms" not in row for row in receipts[0]["series"])


def test_histograms_and_series_limits_account_for_all_overflow(monkeypatch):
    monkeypatch.setattr(metrics, "_LOCAL_SERIES_LIMIT", 4)
    monkeypatch.setattr(metrics, "_SERIES_LIMIT", 5)
    local = metrics.LocalMeasurements("fixture-db")
    for index in range(10):
        local.observe(f"f{index}:1", "gate_hold", 100_000_000_000)
    metrics.get_metrology().publish(local)
    snapshot = metrics.get_metrology().snapshot()
    assert len(snapshot["series"]) == 4
    assert snapshot["series_overflow_observations"] == 7
    assert sum(row["count"] for row in snapshot["series"]) == 10
    assert all(row["p99_upper_ms"] is None for row in snapshot["series"])


def test_export_snapshot_stays_consistent_during_concurrent_publication():
    recorder = metrics.get_metrology()
    def publish():
        for _ in range(200):
            local = metrics.LocalMeasurements("db")
            local.observe("caller:1", "gate_hold", 123_000)
            recorder.publish(local)
            time.sleep(0)
    thread = threading.Thread(target=publish)
    thread.start()
    try:
        while thread.is_alive():
            view = recorder.snapshot(quantiles=False)
            if view["series"]:
                row = view["series"][0]
                assert sum(row["buckets"]) == row["count"] == view["merged_batches"]
                assert row["total_ns"] == row["count"] * 123_000
            time.sleep(0)
    finally:
        thread.join(3)
    assert recorder.snapshot()["merged_batches"] == 200


def test_interval_does_not_subtract_or_reuse_cumulative_maximum():
    recorder = metrics.get_metrology()
    first = metrics.LocalMeasurements("db")
    first.observe("caller:1", "gate_hold", 2_000_000_000)
    recorder.publish(first)
    a = recorder.snapshot()
    second = metrics.LocalMeasurements("db")
    second.observe("caller:1", "gate_hold", 10_000_000)
    second.observe("caller:1", "gate_hold", 20_000_000)
    recorder.publish(second)
    b = recorder.snapshot()
    delta = next(iter(series_delta(a, b).values()))
    assert delta["count"] == 2 and delta["total_ns"] == 30_000_000
    assert delta["interval_max_ns"] is None
    assert sum(delta["buckets"]) == 2
    with pytest.raises(ValueError, match="invalid interval"):
        series_delta(b, a)


def test_interval_does_not_hide_a_process_generation_change(monkeypatch):
    started = time.time_ns()
    first = sqlite_metrology_snapshot()
    collector = IntervalCollector(started, expected_pids=[first["pid"]])
    collector.ingest([first], time.time_ns())
    monkeypatch.setattr(metrics, "_METROLOGY", metrics.Metrology())
    local = metrics.LocalMeasurements("db")
    local.observe("new_owner:1", "gate_hold", 3_000_000)
    metrics.get_metrology().publish(local)
    replacement = sqlite_metrology_snapshot()
    collector.ingest([replacement], time.time_ns())
    report = collector.finish(time.time_ns())
    assert len(report["processes"]) == 2
    assert any(item["status"] == "no_updated_receipt" for item in report["processes"])
    assert not report["coverage"]["rankings_complete_for_observed_generations"]
    assert only(report, "gate_hold", "new_owner")["count"] == 1
