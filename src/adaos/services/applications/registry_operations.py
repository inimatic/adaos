"""Latest ApplicationOperation observation, not an operation executor/store."""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from typing import Any, Mapping, Sequence, TYPE_CHECKING

if TYPE_CHECKING:
    from .registry_owner_operations import PreparedOperationSource


@dataclass(frozen=True, slots=True)
class PendingOperationReference:
    application_id: str
    operation_id: str
    intent_token: str
    previously_indexed: bool
    indexed_created_at: str | None = None


@dataclass(frozen=True, slots=True)
class OperationCandidates:
    summaries: tuple[dict[str, Any], ...]
    pending: tuple[PendingOperationReference, ...]


@dataclass(frozen=True, slots=True)
class OperationRecordCandidates:
    """One current matching operation relation and its exact undecided refs."""

    summaries: tuple[dict[str, Any], ...]
    pending: tuple[PendingOperationReference, ...]
    indexed_total: int | None = None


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
    # One current scalar record for every operation, not its execution plan,
    # attempt log or event history. Both exact Application latest and exact
    # action/release latest use this relation; the all-Application latest
    # summary remains a compact derived aggregate for inventory consumers.
    con.execute("""CREATE TABLE IF NOT EXISTS application_operation_index(
        operation_id TEXT PRIMARY KEY, application_id TEXT NOT NULL,
        action TEXT, release_digest TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL,
        revision INTEGER NOT NULL, payload_json TEXT NOT NULL
    )""")
    # A previously interrupted preparation may have created the older
    # scalar relation. Do not certify its newly added filter as current;
    # profile migration resets operations_ready before the owner rebuild.
    if "status" not in {row[1] for row in con.execute("PRAGMA table_info(application_operation_index)")}:
        con.execute("ALTER TABLE application_operation_index ADD COLUMN status TEXT NOT NULL DEFAULT 'unknown'")
    con.execute("""CREATE INDEX IF NOT EXISTS application_operation_by_owner
        ON application_operation_index(application_id,created_at DESC,operation_id DESC)""")
    con.execute("""CREATE INDEX IF NOT EXISTS application_operation_by_release
        ON application_operation_index(application_id,action,release_digest,created_at DESC,operation_id DESC)""")
    con.execute("""CREATE INDEX IF NOT EXISTS application_operation_by_owner_status
        ON application_operation_index(application_id,status,created_at DESC,operation_id DESC)""")
    con.execute("""CREATE INDEX IF NOT EXISTS application_operation_by_status_action
        ON application_operation_index(status,action,created_at DESC,operation_id DESC)""")
    con.execute("""CREATE TABLE IF NOT EXISTS application_operation_source(
        operation_id TEXT PRIMARY KEY REFERENCES application_operation_index(operation_id) ON DELETE CASCADE,
        witness TEXT NOT NULL
    )""")


def prepared_application_operation_sources(con: sqlite3.Connection) -> dict[str, PreparedOperationSource]:
    from .registry_owner_operations import PreparedOperationSource, _projected_fields

    rows = con.execute("""SELECT o.operation_id,o.application_id,o.action,o.release_digest,o.status,
        o.created_at,o.revision,o.payload_json,s.witness FROM application_operation_index o
        JOIN application_operation_source s USING(operation_id)""")
    return {row[0]: PreparedOperationSource(row[0], _projected_fields(row[:-1]), row[-1]) for row in rows}


def apply_operation_record(con: sqlite3.Connection, summary: Mapping[str, Any], *,
                           source_digest: bytes | None = None) -> None:
    action, release = summary.get("action"), summary.get("release_digest")
    values = (summary["operation_id"], summary["application_id"],
              action if isinstance(action, str) else None, release if isinstance(release, str) else None,
              summary["status"], summary["created_at"], int(summary["revision"]),
              json.dumps(dict(summary), ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    applied = con.execute("""INSERT INTO application_operation_index(
        operation_id,application_id,action,release_digest,status,created_at,revision,payload_json
        ) VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(operation_id) DO UPDATE SET
            application_id=excluded.application_id,action=excluded.action,
            release_digest=excluded.release_digest,status=excluded.status,created_at=excluded.created_at,
            revision=excluded.revision,payload_json=excluded.payload_json
        WHERE excluded.revision>=application_operation_index.revision""", values)
    if source_digest is not None and applied.rowcount:
        from .registry_owner_operations import _projected_fields, _source_witness

        witness = _source_witness(source_digest, _projected_fields(values))
        con.execute("""INSERT INTO application_operation_source VALUES(?,?)
            ON CONFLICT(operation_id) DO UPDATE SET witness=excluded.witness""", (summary["operation_id"], witness))


def apply_operation_summary(con: sqlite3.Connection, summary: Mapping[str, Any], *,
                            source_digest: bytes | None = None) -> None:
    """Keep the native latest-operation ordering and revision semantics."""
    apply_operation_record(con, summary, source_digest=source_digest)
    apply_latest_operation_summary(con, summary)


def apply_latest_operation_summary(con: sqlite3.Connection, summary: Mapping[str, Any]) -> None:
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
    pending: list[PendingOperationReference] = []
    batches = [None] if application_ids is None else [
        application_ids[start:start + 500] for start in range(0, len(application_ids), 500)
    ]
    for batch in batches:
        condition = "" if batch is None else " AND application_id IN (" + ",".join("?" for _ in batch) + ")"
        args = () if batch is None else tuple(batch)
        summaries.extend(json.loads(row[0]) for row in con.execute(
            "SELECT payload_json FROM application_latest_operation_index WHERE 1=1" + condition, args,
        ))
        pending.extend(pending_operation_references(con, batch))
    return OperationCandidates(tuple(summaries), tuple(pending))


def pending_operation_references(
    con: sqlite3.Connection, application_ids: Sequence[str] | None = None,
) -> tuple[PendingOperationReference, ...]:
    scope = "" if application_ids is None else " AND i.application_id IN (" + ",".join("?" for _ in application_ids) + ")"
    return tuple(PendingOperationReference(row[0], row[1], row[2], row[3] is not None, row[3]) for row in con.execute(
        """SELECT i.application_id,substr(i.fact,11),i.token,(
            SELECT o.created_at FROM application_operation_index o
            WHERE o.application_id=i.application_id AND o.operation_id=substr(i.fact,11))
            FROM application_navigation_intent i WHERE i.fact LIKE 'operation:%'"""
        + scope + " ORDER BY i.application_id,i.fact", tuple(application_ids or ()),
    ))


def _latest_operation_records(con: sqlite3.Connection, application_ids: Sequence[str] | None) -> OperationRecordCandidates:
    indexed = operation_candidates(con, application_ids)
    pending = {reference.operation_id for reference in indexed.pending}
    summaries = []
    for summary in indexed.summaries:
        if summary["operation_id"] in pending:
            # Keep the settled predecessor while the store verifies the pending
            # latest operation at its native address.
            predecessor = con.execute("""SELECT o.payload_json FROM application_operation_index o
                WHERE o.application_id=? AND NOT EXISTS(SELECT 1 FROM application_navigation_intent i
                    WHERE i.application_id=o.application_id AND i.fact='operation:'||o.operation_id)
                ORDER BY o.created_at DESC,o.operation_id DESC LIMIT 1""", (summary["application_id"],)).fetchone()
            if predecessor is not None:
                summaries.append(json.loads(predecessor[0]))
        else:
            summaries.append(summary)
    summaries.sort(key=lambda item: (item["created_at"], item["operation_id"]), reverse=True)
    return OperationRecordCandidates(tuple(summaries), indexed.pending)


def operation_record_candidates(
    con: sqlite3.Connection, application_id: str | None, *, statuses: Sequence[str] | None,
    actions: Sequence[str] | None, release_digest: str | None, latest_only: bool, recent_limit: int | None = None,
    application_ids: Sequence[str] | None = None,
) -> OperationRecordCandidates:
    """Select matching current records without expanding unrelated history.

    An in-flight owner can have changed a previously indexed record. Exclude
    every pending exact reference from the base relation and observe those
    records directly at the caller. This also covers a change of filter
    membership, without assuming the derived summary is current.
    """
    if latest_only and statuses is None and actions is None and release_digest is None and recent_limit is None:
        scope_ids = (application_id,) if application_id is not None else application_ids
        return _latest_operation_records(con, scope_ids)
    if application_ids is not None:
        raise ValueError("An Application operation collection requires an unfiltered latest-record read")
    if statuses == () or actions == ():
        return OperationRecordCandidates((), (), indexed_total=0)
    predicates = ["NOT EXISTS(SELECT 1 FROM application_navigation_intent i "
                  "WHERE i.application_id=o.application_id AND i.fact='operation:'||o.operation_id)"]
    arguments: list[Any] = []
    if application_id is not None:
        predicates.append("o.application_id=?")
        arguments.append(application_id)
    for column, requested in (("status", statuses), ("action", actions)):
        if requested is not None:
            predicates.append("o." + column + " IN (" + ",".join("?" for _ in requested) + ")")
            arguments.extend(requested)
    if release_digest is not None:
        predicates.append("o.release_digest=?")
        arguments.append(release_digest)
    scope = " FROM application_operation_index o WHERE " + " AND ".join(predicates)
    indexed_total = None
    if recent_limit is not None:
        indexed_total = con.execute("SELECT COUNT(*)" + scope, arguments).fetchone()[0]
        query = ("SELECT o.payload_json" + scope
                 + " ORDER BY json_extract(o.payload_json,'$.updated_at') DESC,o.operation_id DESC LIMIT ?")
        arguments.append(recent_limit)
    elif latest_only and application_id is None:
        query = ("SELECT payload_json FROM (SELECT o.payload_json,o.created_at,o.operation_id,"
                 "row_number() OVER (PARTITION BY o.application_id ORDER BY o.created_at DESC,o.operation_id DESC) AS rank"
                 + scope + ") WHERE rank=1 ORDER BY created_at DESC,operation_id DESC")
    else:
        query = "SELECT o.payload_json" + scope + " ORDER BY o.created_at DESC,o.operation_id DESC"
        if latest_only:
            query += " LIMIT 1"
    summaries = tuple(json.loads(row[0]) for row in con.execute(query, arguments))
    pending = pending_operation_references(con, (application_id,) if application_id is not None else None)
    return OperationRecordCandidates(summaries, pending, indexed_total=indexed_total)
