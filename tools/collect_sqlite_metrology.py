"""Collect a bounded interval of local SQLite metrology receipts.

Read only the opt-in per-process receipts, never open a node database.
Rankings are based on histogram/counter deltas for the same process generation,
not cumulative maxima or warning-selected samples. Cross-process overlaps are
correlation candidates, not proof of lock ownership.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import time

from adaos.adapters.db.sqlite_metrology import BUCKETS_MS, SCHEMA


_FIELDS = ("database_id", "caller", "phase", "statement_kind")
_COUNTERS = (
    "count", "total_ns", "cpu_ns", "cpu_samples", "failures", "busy_failures",
    "rows", "event_loop_count", "event_loop_wall_ns", "engine_changes",
    "dml_api_calls", "zero_change_dml_calls",
)
_MAX_FILE = 8 * 1024 * 1024
_MAX_PROCESSES = 64
_MAX_EVENTS = 4096
_MAX_SERIES = 8192


def read_receipts(directory: Path, *, max_age_seconds=900):
    receipts, errors = [], []
    paths = []
    cutoff = time.time_ns() - int(max_age_seconds * 1e9)
    for path in directory.glob("process-*.json"):
        if not re.fullmatch(r"process-[0-9]+\.json", path.name):
            continue
        try:
            stamp = path.stat().st_mtime_ns
            if stamp >= cutoff:
                paths.append((stamp, path))
        except OSError:
            errors.append(path.name + ":stat_failed")
    paths.sort(reverse=True)
    if len(paths) > _MAX_PROCESSES:
        errors.append("process_file_limit")
    for _, path in paths[:_MAX_PROCESSES]:
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_FILE + 1)
            if len(raw) > _MAX_FILE:
                raise ValueError("receipt_size_limit")
            receipt = json.loads(raw)
            if (receipt["schema"] != SCHEMA or receipt["histogram_upper_ms"] != list(BUCKETS_MS)
                    or type(receipt["pid"]) is not int or not receipt["enabled"]
                    or path.name != f'process-{receipt["pid"]}.json'
                    or not isinstance(receipt["generation"], str)
                    or type(receipt["captured_at_ns"]) is not int
                    or type(receipt["started_at_ns"]) is not int
                    or len(receipt["series"]) > 4096):
                raise ValueError("incompatible_receipt")
            if (len(receipt["recent_slow_spans"]) > 128
                    or len(receipt["active_connections"]) > 64
                    or len(receipt["active_gate_holders"]) > 64
                    or not isinstance(receipt["totals"], dict)
                    or any(type(receipt[key]) is not int for key in (
                        "series_overflow_observations", "slow_events_overwritten", "reporter_failures",
                        "active_connection_count", "active_gate_count",
                    )) or any(type(event["event_id"]) is not int
                              for event in receipt["recent_slow_spans"])):
                raise ValueError("invalid_receipt_shape")
            receipts.append(receipt)
        except (OSError, ValueError, KeyError, TypeError):
            errors.append(path.name + ":unreadable_or_incompatible")
    return receipts, errors


def _rows(receipt):
    series = receipt.get("series", [])
    result = {tuple(row[key] for key in _FIELDS): row for row in series}
    if len(result) != len(series):
        raise ValueError("duplicate series keys")
    return result


def _percentile(buckets, count, q):
    rank = max(1, math.ceil(count * q))
    seen = 0
    for index, n in enumerate(buckets):
        seen += n
        if seen >= rank:
            return BUCKETS_MS[index] if index < len(BUCKETS_MS) else None
    return None


def series_delta(first, last):
    previous, current = _rows(first), _rows(last)
    if previous.keys() - current.keys():
        raise ValueError("series disappeared within one process generation")
    result = {}
    for key, after in current.items():
        before = previous.get(key, {})
        row = {field: after[field] - before.get(field, 0) for field in _COUNTERS}
        old_bins = before.get("buckets", [0] * (len(BUCKETS_MS) + 1))
        buckets = [a - b for a, b in zip(after["buckets"], old_bins, strict=True)]
        if (len(buckets) != len(BUCKETS_MS) + 1 or min(buckets) < 0
                or min(row.values()) < 0 or sum(buckets) != row["count"]):
            raise ValueError("invalid interval counters")
        if row["count"]:
            row["buckets"] = buckets
            # Equal cumulative maximum cannot establish the interval maximum.
            row["interval_max_ns"] = (
                after["max_ns"] if not before.get("count", 0) or
                after["max_ns"] > before["max_ns"] else None
            )
            result[key] = row
    return result


class IntervalCollector:
    def __init__(self, started_at_ns, max_age_seconds=30, expected_pids=()):
        self.started_at_ns = started_at_ns
        self.max_age_ns = int(max_age_seconds * 1e9)
        self.tracks = {}
        self.expected_pids = set(expected_pids)
        self.events = {}
        self.active_holders = {}
        self.active_connections = {}
        self.active_truncated = False
        self.events_truncated = False
        self.process_limit = False
        self.errors = set()
        self.polls = 0

    def ingest(self, receipts, captured_at_ns, errors=()):
        self.polls += 1
        self.errors.update(errors)
        for receipt in receipts:
            key = receipt["pid"], receipt["generation"]
            stamp = receipt["captured_at_ns"]
            track = self.tracks.get(key)
            if track is None:
                if captured_at_ns - stamp > self.max_age_ns:
                    continue  # Ignore receipts from before this observation.
                if len(self.tracks) >= _MAX_PROCESSES:
                    self.process_limit = True
                    continue
                born_in_window = receipt["started_at_ns"] >= self.started_at_ns
                track = self.tracks[key] = {
                    "first": {} if born_in_window else receipt,
                    "last": receipt, "first_seen_poll": self.polls,
                    "born_in_window": born_in_window,
                    "baseline_event_ids": set() if born_in_window else {
                        event["event_id"] for event in receipt["recent_slow_spans"]
                    },
                }
            elif stamp <= track["last"]["captured_at_ns"]:
                continue
            track["last"] = receipt
            for event in receipt["recent_slow_spans"]:
                event_id = event["event_id"]
                if event_id in track["baseline_event_ids"]:
                    continue
                identity = (*key, event_id)
                if identity not in self.events:
                    if len(self.events) >= _MAX_EVENTS:
                        self.events_truncated = True
                    else:
                        self.events[identity] = {**event, "pid": key[0], "generation": key[1]}
            self.active_truncated |= (
                receipt["active_connection_count"] > len(receipt["active_connections"]) or
                receipt["active_gate_count"] > len(receipt["active_gate_holders"])
            )
            for holder in receipt["active_gate_holders"]:
                identity = (*key, holder["span_id"])
                known = self.active_holders.get(identity)
                if known is None and len(self.active_holders) >= _MAX_EVENTS:
                    self.active_truncated = True
                elif known is None or holder["held_ns"] > known["held_ns"]:
                    self.active_holders[identity] = {
                        **holder, "pid": key[0], "generation": key[1],
                        "observed_at_ns": stamp,
                    }
            for connection in receipt["active_connections"]:
                identity = (*key, connection["measurement_connection_id"])
                known = self.active_connections.get(identity)
                if known is None and len(self.active_connections) >= 128:
                    self.active_truncated = True
                    shortest = min(self.active_connections,
                                   key=lambda item: self.active_connections[item]["lifetime_ns"])
                    if self.active_connections[shortest]["lifetime_ns"] >= connection["lifetime_ns"]:
                        continue
                    del self.active_connections[shortest]
                if known is None or connection["lifetime_ns"] > known["lifetime_ns"]:
                    self.active_connections[identity] = {
                        **connection, "pid": key[0], "generation": key[1], "observed_at_ns": stamp,
                    }

    def _correlations(self):
        holds = [event for event in self.events.values() if event["event"] == "gate_hold"]
        completed = {(event["pid"], event["generation"], event["span_id"]) for event in holds}
        # Include observed still-open owners (or owners whose completion
        # receipt was lost) without inventing their ending time.
        holds.extend({**holder, "duration_ns": holder["held_ns"], "ongoing_observation": True}
                     for key, holder in self.active_holders.items() if key not in completed)
        waits = sorted((event for event in self.events.values() if event["event"] == "gate_wait"),
                       key=lambda event: event["duration_ns"], reverse=True)[:100]
        output = []
        for wait in waits:
            candidates = []
            start = wait["started_at_ns"] + wait["thread_wait_ns"]
            end = wait["started_at_ns"] + wait["duration_ns"]
            for hold in holds:
                if (hold["database_id"] != wait["database_id"] or hold["pid"] == wait["pid"]
                        or wait["process_admission_ns"] <= 0):
                    continue
                overlap = min(end, hold["started_at_ns"] + hold["duration_ns"]) - max(
                    start, hold["started_at_ns"])
                if overlap > 0:
                    candidates.append({
                        "pid": hold["pid"], "generation": hold["generation"],
                        "span_id": hold["span_id"], "caller": hold["caller"], "overlap_ns": overlap,
                        "ongoing_observation": hold.get("ongoing_observation", False),
                    })
            candidates.sort(key=lambda item: item["overlap_ns"], reverse=True)
            output.append({
                "wait_pid": wait["pid"], "wait_generation": wait["generation"],
                "wait_event_id": wait["event_id"], "wait_caller": wait["caller"],
                "duration_ns": wait["duration_ns"], "database_id": wait["database_id"],
                "observed_local_holder_at_start": wait.get("observed_local_holder"),
                "cross_process_overlap_candidates": candidates[:5],
                "additional_overlap_candidates": max(0, len(candidates) - 5),
            })
        return output

    def finish(self, finished_at_ns):
        aggregate, processes = {}, []
        series_limit = False
        for (pid, generation), track in self.tracks.items():
            first, last = track["first"], track["last"]
            initial_stamp = first.get("captured_at_ns", last["started_at_ns"])
            status = "observed"
            if last["captured_at_ns"] <= initial_stamp:
                status = "no_updated_receipt"
            elif finished_at_ns - last["captured_at_ns"] > self.max_age_ns:
                status = "ended_or_stale"
            elif track["first_seen_poll"] > 1 and not track["born_in_window"]:
                status = "late_baseline"
            try:
                delta = series_delta(first, last)
                totals = {key: value - first.get("totals", {}).get(key, 0)
                          for key, value in last["totals"].items()}
                if min(totals.values(), default=0) < 0:
                    raise ValueError("invalid total counters")
                overflow = last["series_overflow_observations"] - first.get("series_overflow_observations", 0)
                overwritten = last["slow_events_overwritten"] - first.get("slow_events_overwritten", 0)
                failures = last["reporter_failures"] - first.get("reporter_failures", 0)
                if min(overflow, overwritten, failures) < 0:
                    raise ValueError("invalid loss counters")
            except (ValueError, KeyError, TypeError):
                status = "invalid_counters"
                delta, totals, overflow, overwritten, failures = {}, {}, None, None, None
            for key, row in delta.items():
                prior = aggregate.get(key)
                if prior is None:
                    if len(aggregate) >= _MAX_SERIES:
                        series_limit = True
                        continue
                    aggregate[key] = row
                else:
                    for field in _COUNTERS:
                        prior[field] += row[field]
                    prior["buckets"] = [a + b for a, b in zip(prior["buckets"], row["buckets"])]
                    maxima = prior["interval_max_ns"], row["interval_max_ns"]
                    prior["interval_max_ns"] = max(maxima) if None not in maxima else None
            processes.append({
                "pid": pid, "generation": generation, "status": status,
                "first_capture_ns": initial_stamp, "last_capture_ns": last["captured_at_ns"],
                "deep_iteration": last["deep_iteration"],
                "series_overflow_observations": overflow, "slow_events_overwritten": overwritten,
                "reporter_failures": failures, "totals": totals,
                "reporter_exports_in_interval": last.get("reporter_exports", 0)
                - first.get("reporter_exports", 0),
                "reporter_last_wall_ns": last.get("reporter_last_wall_ns"),
                "reporter_cumulative_max_wall_ns": last.get("reporter_max_wall_ns"),
                "aggregation_copy_wall_ns_at_last_capture": last.get("aggregation_copy_wall_ns"),
                "active_connections_at_last_capture": last["active_connections"],
                "active_gate_holders_at_last_capture": last["active_gate_holders"],
                "active_connection_count_at_last_capture": last["active_connection_count"],
                "active_gate_count_at_last_capture": last["active_gate_count"],
            })
        rows = [
            {**dict(zip(_FIELDS, key)), **row,
             **{f"p{int(q*100)}_upper_ms": _percentile(row["buckets"], row["count"], q)
                for q in (.5, .95, .99)}}
            for key, row in sorted(aggregate.items(), key=lambda item: (item[0][2], -item[1]["total_ns"]))
        ]
        missing_pids = sorted(self.expected_pids - {item["pid"] for item in processes
                                                    if item["status"] == "observed"})
        scope_counters = {
            key: sum(item["totals"].get(key, 0) for item in processes)
            for key in ("native_iteration_starts", "custom_cursor_connections",
                        "write_api_calls_without_measured_gate", "partition_overlap_spans")
        }
        return {
            "schema": "adaos.sqlite.metrology.interval.v1",
            "started_at_ns": self.started_at_ns, "finished_at_ns": finished_at_ns,
            "polls": self.polls, "histogram_upper_ms": list(BUCKETS_MS),
            "interpretation": (
                "Cumulative counters are differenced by process generation; completed spans can "
                "cross window boundaries. Phases overlap; don't add their totals. SQL API wall "
                "does not separate SQLite internals from engine wait, conversion or scheduling. "
                "Only completed batches are ranked; active connections/owners may not have "
                "published their completed calls yet. Residual wall includes unmeasured "
                "native iteration/custom cursors and observer costs. "
                "Cross-process wall-clock overlap is correlation, not proof of ownership."
            ),
            "coverage": {
                "process_generation_limit": self.process_limit, "series_limit": series_limit,
                "events_truncated": self.events_truncated, "active_samples_truncated": self.active_truncated,
                "receipt_errors": sorted(self.errors),
                "missing_expected_pids": missing_pids,
                "completed_batch_scope_counters": scope_counters,
                "partition_has_no_detected_overlap": scope_counters["partition_overlap_spans"] == 0,
                "detailed_iteration_profile_only": bool(processes) and all(
                    item["deep_iteration"] for item in processes),
                "rankings_complete_for_observed_generations": bool(processes) and not (
                    self.process_limit or series_limit or self.errors or missing_pids or
                    any(p["status"] != "observed" or p["series_overflow_observations"] != 0
                        or p["reporter_failures"] != 0
                        for p in processes)
                ),
            },
            "processes": processes, "series": rows,
            "slow_events": list(self.events.values()),
            "longest_observed_gate_holders": sorted(self.active_holders.values(),
                                                   key=lambda item: item["held_ns"], reverse=True)[:100],
            "longest_observed_connections": sorted(self.active_connections.values(),
                                                    key=lambda item: item["lifetime_ns"], reverse=True)[:100],
            "gate_wait_correlations": self._correlations(),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--seconds", type=float, default=1800)
    parser.add_argument("--poll-seconds", type=float, default=5)
    parser.add_argument("--max-receipt-age-seconds", type=float, default=30)
    parser.add_argument("--expect-pid", type=int, action="append", default=[],
                        help="expected live process PID; repeat for relevant Core/Supervisor processes")
    args = parser.parse_args()
    if not (1 <= args.seconds <= 43200 and 1 <= args.poll_seconds <= 300
            and 2 <= args.max_receipt_age_seconds <= 900):
        parser.error("use a bounded observation interval, polling and receipt age")
    if args.output.exists():
        parser.error("output must be a new file")
    collector = IntervalCollector(time.time_ns(), args.max_receipt_age_seconds, args.expect_pid)
    deadline = time.monotonic() + args.seconds
    while True:
        receipts, errors = read_receipts(args.source_dir, max_age_seconds=args.max_receipt_age_seconds)
        collector.ingest(receipts, time.time_ns(), errors)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(remaining, args.poll_seconds))
    report = collector.finish(time.time_ns())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
    print(json.dumps({
        "process_generations": len(report["processes"]), "series": len(report["series"]),
        "coverage": report["coverage"], "output": str(args.output),
        "top_gate_holders": [row for row in report["series"] if row["phase"] == "gate_hold"][:5],
    }, indent=2))
    return 0 if report["processes"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
