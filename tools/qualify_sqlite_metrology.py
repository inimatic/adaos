"""Measure metrology overhead on disposable, identical SQLite workloads.

Use a new managed-run output directory. Nothing reads the configured node
database. Every trial gets a fresh database; alternate off/on to reduce
time-order bias. Run with the candidate checkout on PYTHONPATH.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import platform
import sqlite3
import statistics
import time
import tracemalloc

from adaos.adapters.db.sqlite_store import SQLite


class Paths:
    def __init__(self, root: Path):
        self.root = root

    def state_dir(self):
        return self.root


def measure(fn, count: int):
    wall, cpu = [], []
    for index in range(count):
        cpu_start = time.thread_time_ns()
        started = time.perf_counter_ns()
        fn(index)
        wall.append(time.perf_counter_ns() - started)
        cpu.append(time.thread_time_ns() - cpu_start)
    ordered = sorted(wall)
    return {
        "count": count, "total_ms": sum(wall) / 1e6,
        "mean_thread_cpu_ms": statistics.mean(cpu) / 1e6,
        "p50_ms": statistics.median(wall) / 1e6,
        "p95_ms": ordered[math.ceil(count * .95) - 1] / 1e6,
        "p99_ms": ordered[math.ceil(count * .99) - 1] / 1e6,
        "max_ms": max(wall) / 1e6,
    }


def workload(path: Path, samples: int):
    sql = SQLite(Paths(path))
    with sql.connect() as con:
        con.execute("CREATE TABLE fixture (id INTEGER PRIMARY KEY, value INTEGER, text TEXT)")
        con.executemany("INSERT INTO fixture VALUES (?, ?, ?)",
                        ((n, n, "fixture" * 8) for n in range(5000)))

    def read_one(n):
        with sql.connect(read_only=True) as con:
            assert con.execute("SELECT value FROM fixture WHERE id=?", (n % 5000,)).fetchone()

    def read_batch(n):
        with sql.connect(read_only=True) as con:
            assert len(con.execute("SELECT * FROM fixture LIMIT 500").fetchall()) == 500

    def iterate(n):
        with sql.connect(read_only=True) as con:
            assert sum(1 for _ in con.execute("SELECT * FROM fixture")) == 5000

    def write(n):
        with sql.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            assert con.execute("SELECT value FROM fixture WHERE id=?", (n % 5000,)).fetchone()
            con.execute("UPDATE fixture SET value=value+1 WHERE id=?", (n % 5000,))
            con.commit()

    def batch(n):
        with sql.connect() as con:
            con.executemany("UPDATE fixture SET value=value+1 WHERE id=?", ((i,) for i in range(64)))
            con.commit()

    for fn in (read_one, read_batch, iterate, write, batch):
        fn(0)
    return {
        "read_one": measure(read_one, samples),
        "fetchall_500": measure(read_batch, max(20, samples // 2)),
        "iterate_5000": measure(iterate, max(10, samples // 10)),
        "short_write": measure(write, max(40, samples // 2)),
        "write_batch_64": measure(batch, max(20, samples // 4)),
    }


def observer_capacity():
    """Worst-cardinality synthetic recorder, not a runtime RSS measurement."""
    from adaos.adapters.db import sqlite_metrology as metrics
    tracemalloc.start()
    recorder = metrics.Metrology()
    for start in range(0, 4096, 64):
        local = metrics.LocalMeasurements("fixture-capacity")
        for index in range(start, start + 64):
            local.observe(f"fixture.function_{index}:1", "gate_hold", 1_000_000)
        recorder.publish(local)
    retained, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    snapshots = {}
    for mode in ("full", "export"):
        timings, copy_timings = [], []
        for _ in range(5):
            start = time.perf_counter_ns()
            data = recorder.snapshot(quantiles=mode == "full")
            encoded = json.dumps(data, separators=(",", ":")).encode("utf-8")
            timings.append((time.perf_counter_ns() - start) / 1e6)
            copy_timings.append(data["aggregation_copy_wall_ns"] / 1e6)
        snapshots[mode] = {
            "snapshot_json_bytes": len(encoded),
            "snapshot_plus_json_p50_ms": statistics.median(timings),
            "snapshot_plus_json_max_ms": max(timings),
            "aggregation_copy_max_ms": max(copy_timings),
        }
    return {
        "series": recorder.summary()["series_count"],
        "python_allocations_retained_bytes": retained,
        "python_allocations_peak_bytes": peak,
        "snapshots": snapshots,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=300)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--modes", nargs="+", choices=["off", "on", "deep"], default=["off", "on", "deep"])
    args = parser.parse_args()
    if not 10 <= args.samples <= 10000 or not 1 <= args.repeats <= 10:
        parser.error("use 10..10000 samples and 1..10 repeats")
    args.output.mkdir(parents=True, exist_ok=False)
    os.environ["ADAOS_SQLITE_CONNECTION_WARN_S"] = "60"
    os.environ["ADAOS_SQLITE_WRITE_GATE_WARN_S"] = "60"
    os.environ["ADAOS_SQLITE_METROLOGY_EXPORT_INTERVAL_S"] = "0"
    result = {"schema": "adaos.sqlite.metrology.overhead.v1", "platform": platform.platform(),
              "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
              "samples": args.samples, "repeats": args.repeats, "trials": []}
    for trial in range(args.repeats):
        shift = trial % len(args.modes)
        modes = args.modes[shift:] + args.modes[:shift]
        for mode in modes:
            os.environ["ADAOS_SQLITE_METROLOGY_ENABLED"] = "0" if mode == "off" else "1"
            os.environ["ADAOS_SQLITE_METROLOGY_ITERATION_ENABLED"] = "1" if mode == "deep" else "0"
            result["trials"].append({"round": trial, "mode": mode,
                                     "workload": workload(args.output / f"{trial}-{mode}", args.samples)})
    result["median_across_trials"] = {
        mode: {name: {field: statistics.median(
            item["workload"][name][field] for item in result["trials"] if item["mode"] == mode
        ) for field in ("p50_ms", "p95_ms", "p99_ms", "total_ms", "mean_thread_cpu_ms")}
            for name in result["trials"][0]["workload"]}
        for mode in args.modes
    }
    result["observer_capacity"] = observer_capacity()
    (args.output / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result["median_across_trials"], indent=2))


if __name__ == "__main__":
    main()
