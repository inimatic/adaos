"""Latest ApplicationOperation observation, not an operation executor/store."""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from typing import Any, Mapping, Sequence


@dataclass(frozen=True, slots=True)
class OperationCandidates:
    summaries: tuple[dict[str, Any], ...]
    pending: tuple[tuple[str, str], ...]


def operation_summary_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    fields = ("operation_id", "application_id", "kind", "status", "revision",
              "recovery_reason", "created_at", "updated_at")
    return {
        "schema": "adaos.application.operation.v1",
        **{field: raw.get(field) for field in fields},
        "action": (raw.get("plan") or {}).get("action"),
        "release_digest": (raw.get("plan") or {}).get("release_digest"),
    }


def ensure_operations_schema(con: sqlite3.Connection) -> None:
    columns = {row[1] for row in con.execute("PRAGMA table_info(application_navigation_state)")}
    for name, declaration in (
        ("operations_ready", "INTEGER NOT NULL DEFAULT 0"),
        ("operation_generation", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in columns:
            con.execute(f"ALTER TABLE application_navigation_state ADD COLUMN {name} {declaration}")
    con.execute(
        """CREATE TABLE IF NOT EXISTS application_latest_operation_index(
               application_id TEXT PRIMARY KEY,
               operation_id TEXT NOT NULL,
               created_at TEXT NOT NULL,
               revision INTEGER NOT NULL,
               payload_json TEXT NOT NULL
           )"""
    )


def apply_operation_summary(con: sqlite3.Connection, summary: Mapping[str, Any]) -> None:
    """Keep the native latest-operation ordering and revision semantics."""
    app_id = str(summary["application_id"])
    op_id = str(summary["operation_id"])
    created_at = str(summary["created_at"])
    revision = int(summary["revision"])
    previous = con.execute(
        "SELECT operation_id,created_at,revision FROM application_latest_operation_index WHERE application_id=?",
        (app_id,),
    ).fetchone()
    if previous is not None:
        if (created_at, op_id) < (previous[1], previous[0]):
            return
        if op_id == previous[0] and revision < int(previous[2]):
            return
    con.execute(
        """INSERT INTO application_latest_operation_index VALUES(?,?,?,?,?)
           ON CONFLICT(application_id) DO UPDATE SET
               operation_id=excluded.operation_id,created_at=excluded.created_at,
               revision=excluded.revision,payload_json=excluded.payload_json""",
        (app_id, op_id, created_at, revision,
         json.dumps(dict(summary), ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
    )


def operation_candidates(
    con: sqlite3.Connection, application_ids: Sequence[str] | None,
) -> OperationCandidates:
    """Indexed latest records plus exact owner refs whose projection is pending."""
    summaries: list[dict[str, Any]] = []
    pending: list[tuple[str, str]] = []
    batches = [None] if application_ids is None else [
        application_ids[start:start + 500] for start in range(0, len(application_ids), 500)
    ]
    for batch in batches:
        condition = "" if batch is None else " AND application_id IN (" + ",".join("?" for _ in batch) + ")"
        args = () if batch is None else tuple(batch)
        summaries.extend(json.loads(row[0]) for row in con.execute(
            "SELECT payload_json FROM application_latest_operation_index WHERE 1=1" + condition, args,
        ))
        pending.extend((row[0], row[1].removeprefix("operation:")) for row in con.execute(
            """SELECT application_id,fact FROM application_navigation_intent
               WHERE fact LIKE 'operation:%'""" + condition, args,
        ))
    return OperationCandidates(tuple(summaries), tuple(pending))
