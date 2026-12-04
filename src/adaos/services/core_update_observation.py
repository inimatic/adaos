"""Replayable public progress for a node's own Supervisor update attempts."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import re

from adaos.services.operation_registry import OperationRegistry


_RELEASE = re.compile(r"(?:[a-f0-9]{7,64}|[0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.-]+)?)")
_TERMINAL = {"completed", "failed", "cancelled"}


def _progress(attempt):
    state = attempt.get("state")
    if state == "completed":
        return "completed", "completed", 8
    if state in {"expired", "failed", "rolled_back"}:
        return "failed", "blocked", 9
    if state == "cancelled":
        return "cancelled", None, 10
    if state == "awaiting_root_restart":
        return "reconciling", "reconciling", 6
    if state == "planned":
        return "queued", "planned", 0
    if state != "active":
        return None
    status = attempt.get("last_status")
    status = status if isinstance(status, dict) else {}
    if status.get("state") in {"countdown", "scheduled", "queued"}:
        return "queued", "waiting", 2
    if status.get("phase") in {"validate", "readiness", "root_promotion", "root_promoted", "root_promotion_pending"}:
        return "running", "confirming", 5
    if status.get("state") in {"preparing", "planned"}:
        return "running", "planned", 1
    return "running", "applying", 4


def _retire_displaced_preparations(journal, db, current):
    # Older Supervisors minted another ID at countdown. Their single admitted
    # attempt file proves an earlier preparation is no longer active, but does
    # not attest to its outcome. Keep its original event and retire the head.
    rows = db.execute("""
        SELECT o.body FROM heads h JOIN operations o ON o.seq=h.seq
        WHERE h.node=? AND h.id GLOB 'coreupdate.*' AND h.id<>?
          AND o.status='running' AND o.revision<?
    """, (journal.node_id, current["operation_id"], current["revision"]))
    for (body,) in rows.fetchall():
        old = json.loads(body)
        if (old["kind"] == "core_update" and old.get("stage") == "planned"
                and old["updated_at"] <= current["started_at"] and old["started_at"] < current["started_at"]):
            journal.store(db, {**old, "status": "cancelled", "updated_at": current["updated_at"],
                               "revision": current["revision"]})


def record_attempt(journal, attempt, *, timeout=5, replay=False):
    if not isinstance(attempt, dict):
        return
    policy = attempt.get("source_policy") or {}
    if (attempt.get("authority") != "supervisor" or attempt.get("accepted") is not True
            or attempt.get("action") != "update" or not isinstance(policy, dict) or policy.get("confirmed") is not True
            or policy.get("hub_id") != journal.subnet_id):
        return
    phase = _progress(attempt)
    if phase is None:
        return
    start = attempt.get("requested_at")
    updated = attempt.get("completed_at") or attempt.get("updated_at")
    if not all(type(value) in (float, int) and math.isfinite(value) and 0 < value < 253402300799
               for value in (start, updated)) or updated < start:
        return
    status, stage, order = phase
    # The timestamp and stage order are stable when either index is rebuilt.
    # Millisecond precision keeps the revision exact in browser number fields.
    updated_ms = int(updated * 1000)
    row = {"node_id": journal.node_id, "operation_id": f"coreupdate.{round(start * 1_000_000)}",
           "kind": "core_update", "status": status, "revision": updated_ms * 16 + order,
           "started_at": datetime.fromtimestamp(start, timezone.utc).isoformat(),
           "updated_at": datetime.fromtimestamp(updated_ms / 1000, timezone.utc).isoformat()}
    if stage:
        row["stage"] = stage
    version = attempt.get("target_version")
    if isinstance(version, str) and len(version) <= 128 and _RELEASE.fullmatch(version):
        row["version"] = version
    with journal.connect(timeout=timeout) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT o.body FROM heads h JOIN operations o ON h.seq=o.seq WHERE h.node=? AND h.id=?",
                              (journal.node_id, row["operation_id"])).fetchone()
        if not previous or replay:
            _retire_displaced_preparations(journal, db, row)
        if previous:
            last = json.loads(previous[0])
            if (last["revision"] >= row["revision"] or last["status"] in _TERMINAL
                    or all(last.get(key) == row.get(key) for key in ("status", "stage", "version"))):
                return
        journal.store(db, row)


def catch_up(registry, last_write):
    """Replay the retained attempt after an upgrade and mirror the owner's history."""
    root = registry.state / "supervisor"
    journal = OperationRegistry(root, registry.subnet_id, registry.node_id)
    attempt = root / "update_attempt.json"
    try:
        stamp = attempt.stat().st_mtime_ns
    except FileNotFoundError:
        stamp = None
    if stamp is not None and stamp != last_write:
        record_attempt(journal, json.loads(attempt.read_bytes()), replay=last_write is None)
    if not journal.path.is_file():
        return stamp, 0
    with journal.connect() as source, registry.connect() as index, index:
        cursor = registry.cursor(index, "supervisor")
        page = journal.local_page(source, cursor)
        if not page["rows"] and page["epoch"] == cursor["epoch"]:
            return stamp, 0
        index.execute("BEGIN IMMEDIATE")
        if registry.cursor(index, "supervisor") != cursor:
            return stamp, 0
        for row in page["rows"]:
            registry.store(index, row)
        registry.advance(index, "supervisor", page["epoch"], page["seq"])
    return stamp, len(page["rows"])
