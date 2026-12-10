"""Compare the same operation transactions in SQLite, native DuckDB and local IPC.

Run on a disposable output directory, with the storage-owner extra installed:
    python tools/qualify_storage_owner_latency.py --output .tmp/<managed-run>/latency
No existing database, configured node, or transport listener is used.
"""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import math
import os
from pathlib import Path
import platform
import statistics
import threading
import time
import uuid

import duckdb
import psutil

from adaos.apps.supervisor_runtime.storage_owner import StorageOwnerController
from adaos.services.operation_registry import OperationRegistry
from adaos.services.storage.duckdb_operation_registry import DuckDBOperationRegistry
from adaos.services.storage.owner_protocol import (
    ENABLE_ENV, StorageOperationRegistry, atomic_json,
)

NODE, SUBNET, INSTANCE = "hub:storage-benchmark", "sn_storage_benchmark", "benchmark-core"


def operation(n, *, peer=NODE, revision=1):
    return {"node_id": peer, "operation_id": f"fixture.{n}", "kind": "maintenance",
            "status": "running", "revision": revision, "webspace_id": "desktop",
            "started_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T10:01:00Z"}


def seed(state, count):
    registry = OperationRegistry(state, SUBNET, NODE)
    with registry.connect() as db, db:
        registry.begin_write(db)
        for n in range(count):
            for revision in range(1, 4):
                registry.store(db, operation(n, revision=revision))
    return registry


def summarize(samples, elapsed):
    ordered = sorted(samples)
    return {
        "count": len(samples), "p50_ms": round(statistics.median(samples), 3),
        "p95_ms": round(ordered[math.ceil(len(samples)*0.95)-1], 3),
        "p99_ms": round(ordered[math.ceil(len(samples)*0.99)-1], 3),
        "max_ms": round(max(samples), 3), "elapsed_seconds": round(elapsed, 4),
        "throughput_per_second": round(len(samples)/elapsed, 2),
    }


def measure(call, samples, *, concurrency=1):
    def once(n):
        start = time.perf_counter()
        call(n)
        return (time.perf_counter() - start) * 1000
    started = time.perf_counter()
    if concurrency == 1:
        result = [once(n) for n in range(samples)]
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as workers:
            result = list(workers.map(once, range(samples)))
    return summarize(result, time.perf_counter() - started)


def workload(registry, samples, heads):
    for _ in range(12):
        assert len(registry.snapshot(webspace_id="desktop", limit=25)["items"]) == 25
    snapshot = lambda _: registry.snapshot(webspace_id="desktop", limit=25)
    history = lambda n: registry.history(NODE, f"fixture.{n % heads}", limit=25)
    page = lambda _: registry.request("new-peer")

    def write(n, batch):
        peer = f"fixture-peer-{batch}-{n}"
        rows = [operation(i, peer=peer) for i in range(batch)]
        result = registry.respond(peer, {"seen": {"epoch": "", "seq": 0},
            "page": {"epoch": "a"*32, "start": 0, "seq": batch, "rows": rows}})
        assert result["accepted"]["seq"] == batch

    return {
        "snapshot_25": measure(snapshot, samples),
        "history_3": measure(history, samples),
        "page_64": measure(page, samples),
        "snapshot_25_four_readers": measure(snapshot, samples, concurrency=4),
        "exchange_1_row": measure(lambda n: write(n, 1), min(samples, 40)),
        "exchange_16_rows": measure(lambda n: write(n, 16), min(samples, 25)),
    }


def binding(state, *, ready):
    atomic_json(state / "supervisor" / "realtime-binding.json", {
        "schema": "adaos.realtime.active-binding.v1", "runtime_instance_id": INSTANCE,
        "transition_role": "active", "runtime_host": "127.0.0.1", "runtime_port": 18777,
        "observed_at": time.time(), "ready": ready, "serving_state": "ready" if ready else "recovering",
        "authority_state": "verified", "shared_state_write_authorized": ready,
    })


async def run(output, samples, heads):
    result = {"duckdb": duckdb.__version__, "sqlite": __import__("sqlite3").sqlite_version,
              "platform": platform.platform(), "sample_count_per_read": samples,
              "initial_operations": heads, "initial_revisions": heads * 3,
              "scope": "isolated actual native engine, real loopback HTTP/JSON, synthetic runtime lease"}
    result["sqlite_direct"] = await asyncio.to_thread(workload, seed(output / "sqlite" / "state", heads), samples, heads)
    state = output / "native" / "state"
    seed(state, heads)
    with closing(DuckDBOperationRegistry(state, SUBNET, NODE, allow_legacy_import=True)) as native:
        result["duckdb_direct"] = await asyncio.to_thread(workload, native, samples, heads)
    state = output / "ipc" / "state"
    seed(state, heads)
    atomic_json(state / "supervisor" / "operator-stop.json", {
        "schema": "adaos.supervisor.operator_stop.v1", "state": "confirmed",
        "base_dir": str(state.parent.resolve()), "node_id": NODE, "subnet_id": SUBNET,
    })
    binding(state, ready=False)
    os.environ[ENABLE_ENV] = "1"
    token = uuid.uuid4().hex
    controller = StorageOwnerController(state, NODE, SUBNET, token)
    stop = threading.Event()
    rss = []
    renewal_errors = []
    renewals = []
    refresh = None
    try:
        started = time.perf_counter()
        await controller.start(allow_legacy_import=True)
        result["ipc_startup_import_seconds"] = round(time.perf_counter() - started, 3)
        binding(state, ready=True)
        owner = psutil.Process(controller.status()["pid"])
        def renew():
            while not stop.wait(0.5):
                try:
                    binding(state, ready=True)
                    renewals.append(time.monotonic())
                    rss.append(owner.memory_info().rss)
                except Exception as exc:
                    renewal_errors.append(type(exc).__name__)
                    return
        refresh = threading.Thread(target=renew, daemon=True)
        refresh.start()
        with closing(StorageOperationRegistry(state, SUBNET, NODE, token=token, instance=INSTANCE)) as client:
            result["duckdb_ipc"] = await asyncio.to_thread(workload, client, samples, heads)
        rss.append(owner.memory_info().rss)
        result["owner_peak_observed_rss_mib"] = round(max(rss)/1048576, 2)
    except BaseException as exc:
        result["incomplete"] = type(exc).__name__ + ":" + str(exc)
        raise
    finally:
        stop.set()
        if refresh:
            await asyncio.to_thread(refresh.join, 2)
        result["lease_renewals"] = len(renewals)
        result["lease_renewal_errors"] = renewal_errors
        await controller.stop()
        if result.get("incomplete") or renewal_errors:
            atomic_json(output / "latency.json", result)
    if renewal_errors:
        raise RuntimeError("Storage benchmark fixture could not renew its binding")
    result["ipc_minus_duckdb_direct_ms"] = {
        name: {percentile: round(result["duckdb_ipc"][name][percentile] - direct[percentile], 3)
               for percentile in ("p50_ms", "p95_ms", "p99_ms")}
        for name, direct in result["duckdb_direct"].items()
    }
    atomic_json(output / "latency.json", result)
    print(json.dumps(result, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=160)
    parser.add_argument("--heads", type=int, default=200)
    args = parser.parse_args()
    if not 20 <= args.samples <= 2000 or not 25 <= args.heads <= 1000:
        parser.error("bounded qualification requires 20..2000 samples and 25..1000 heads")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    asyncio.run(run(output, args.samples, args.heads))


if __name__ == "__main__":
    main()
