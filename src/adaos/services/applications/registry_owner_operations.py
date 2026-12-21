"""Current operation relations for native authoring and distribution owners.

This is an APREG observation profile, not another journal, execution queue,
idempotency boundary or access decision. Each owner publishes an addressed
intent under its existing mutation lock before replacing its current record.
Only the scalar observation needed by existing readers lives here. Plans,
test results, publication receipts and recovery authority stay with the owner.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import sqlite3
from typing import Any, Callable, Iterator, Mapping, Protocol, Sequence
from pathlib import Path

from .registry_operations import OperationRecordCandidates, PendingOperationReference


OWNER_OPERATION_FAMILIES = ("authoring", "distribution")
AUTHORING_UPDATED_INDEX = "application_authoring_by_application_update"
AUTHORING_SOURCE_INDEX = "application_authoring_by_application_source"
AUTHORING_COUNT_TRIGGERS = ("application_authoring_count_added", "application_authoring_count_removed",
                            "application_authoring_count_moved")
_OWNER_SOURCE_VALIDATOR = b"adaos.application.owner-operation-source.v1\x00"


@dataclass(frozen=True, slots=True)
class OwnerOperationQuery:
    application_ids: tuple[str, ...] | None = None
    actions: tuple[str, ...] | None = None
    statuses: tuple[str, ...] | None = None
    subnet_ref: str | None = None
    queued: bool | None = None
    recent_limit: int | None = None

    def __post_init__(self) -> None:
        # The same addressed scope has one cut regardless of input order;
        # duplicate IDs must not expand a base or pending ref twice.
        for field in ("application_ids", "actions", "statuses"):
            values = getattr(self, field)
            if values is not None:
                object.__setattr__(self, field, tuple(sorted(set(values))))
        if self.recent_limit is not None and (
            self.application_ids is None or len(self.application_ids) != 1
            or type(self.recent_limit) is not int or not 1 <= self.recent_limit <= 200
        ):
            raise ValueError("A recent operation page requires one Application and a bounded limit")

    def matches(self, summary: Mapping[str, Any]) -> bool:
        return (
            (self.application_ids is None or summary["application_id"] in self.application_ids)
            and (self.actions is None or summary["action"] in self.actions)
            and (self.statuses is None or summary["status"] in self.statuses)
            and (self.subnet_ref is None or summary.get("subnet_ref") == self.subnet_ref)
            and (self.queued is None or bool(summary.get("queued_for_core")) == self.queued)
        )


class OperationOwner(Protocol):
    @property
    def lock_path(self) -> Path: ...
    @property
    def operation_directory(self) -> Path: ...
    def get(self, operation_id: str) -> dict[str, Any]: ...
    def observe_operation_sources(
        self, prepared: Mapping[str, PreparedOperationSource],
    ) -> Iterator[OperationSource]: ...


@dataclass(frozen=True, slots=True)
class PreparedOperationSource:
    operation_id: str
    projected_fields: bytes
    witness: str


@dataclass(frozen=True, slots=True)
class OperationSource:
    operation_id: str
    source_digest: bytes
    summary: Mapping[str, Any] | None


def _projected_fields(values: Sequence[Any]) -> bytes:
    return json.dumps(list(values), ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _source_witness(source_digest: bytes, fields: bytes) -> str:
    return hashlib.sha256(_OWNER_SOURCE_VALIDATOR + source_digest + fields).hexdigest()


def observe_operation_source(
    path: Path, prepared: PreparedOperationSource | None,
    validate: Callable[[Path, bytes], Mapping[str, Any]],
) -> OperationSource:
    """Use the same current bytes for a source check and any required validation."""
    content = path.read_bytes()
    source_digest = hashlib.sha256(content).digest()
    if prepared is not None and _source_witness(source_digest, prepared.projected_fields) == prepared.witness:
        return OperationSource(prepared.operation_id, source_digest, None)
    summary = validate(path, content)
    return OperationSource(summary["operation_id"], source_digest, summary)


def owner_for_family(state_dir: Path, family: str) -> OperationOwner:
    if family == "authoring":
        from .development import ApplicationDevelopmentCoordinator
        return ApplicationDevelopmentCoordinator(state_dir)
    if family == "distribution":
        from .distribution_journal import DistributionOperationJournal
        return DistributionOperationJournal(state_dir)
    raise ValueError("unknown Application operation owner family")


def owner_operation_family(fact: str) -> str | None:
    family, separator, reference = fact.partition(":")
    return family if separator and reference and family in OWNER_OPERATION_FAMILIES else None


def _identity(raw: Mapping[str, Any], field: str) -> str:
    value = raw.get(field)
    if not isinstance(value, str) or not value:
        raise ValueError("invalid native operation " + field)
    return value


def _optional_text(raw: Mapping[str, Any], field: str) -> str | None:
    value = raw.get(field)
    if value is not None and not isinstance(value, str):
        raise ValueError("invalid native operation " + field)
    return value


def owner_operation_summary(family: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    if family == "authoring":
        if raw.get("schema") != "adaos.application.development_operation.v1":
            raise ValueError("invalid authoring operation schema")
        revision = raw.get("revision")
        if type(revision) is not int or revision < 1:
            raise ValueError("invalid authoring operation revision")
        queued = raw.get("queued_for_core")
        if queued is not None and type(queued) is not bool:
            raise ValueError("invalid authoring operation queue membership")
        intent = raw.get("intent") or {}
        if not isinstance(intent, Mapping):
            raise ValueError("invalid authoring operation intent")
        return {
            "operation_id": _identity(raw, "operation_id"),
            "application_id": _identity(raw, "application_id"),
            "action": _identity(raw, "action"),
            "status": _identity(raw, "status"),
            "revision": revision,
            "subnet_ref": _optional_text(raw, "subnet_ref"),
            "created_at": _identity(raw, "created_at"),
            "updated_at": _identity(raw, "updated_at"),
            "queued_for_core": queued,
            "intent": {"source_webspace_id": _optional_text(intent, "source_webspace_id")},
        }
    if family == "distribution":
        if raw.get("schema") != "adaos.application.distribution_operation.v1":
            raise ValueError("invalid distribution operation schema")
        # Distribution's native address is the Candidate, not a synthesized
        # ApplicationOperation ID. Its nested receipts have their own status;
        # preserve the correlated history's existing top-level observation.
        candidate_id = _identity(raw, "candidate_id")
        return {
            "operation_id": candidate_id,
            "application_id": _identity(raw, "application_id"),
            "action": "publication",
            "status": _optional_text(raw, "status") or "unknown",
            "created_at": _identity(raw, "created_at"),
            "updated_at": _identity(raw, "updated_at"),
            "release_digest": _identity(raw, "release_digest"),
            "display_operation_id": _optional_text(raw, "operation_id") or "distribution:" + candidate_id,
        }
    raise ValueError("unknown Application operation owner family")


def ensure_owner_operations_schema(con: sqlite3.Connection) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS application_owner_operation_state(
        family TEXT PRIMARY KEY, ready INTEGER NOT NULL, generation INTEGER NOT NULL
    )""")
    con.executemany(
        "INSERT OR IGNORE INTO application_owner_operation_state VALUES(?,0,0)",
        [(family,) for family in OWNER_OPERATION_FAMILIES],
    )
    con.execute("""CREATE TABLE IF NOT EXISTS application_owner_operation_index(
        family TEXT NOT NULL, operation_id TEXT NOT NULL, application_id TEXT NOT NULL,
        action TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
        subnet_ref TEXT, queued INTEGER NOT NULL, payload_json TEXT NOT NULL,
        PRIMARY KEY(family,operation_id)
    )""")
    # Older owners still insert positional values into the existing index.
    # Keep the optional source evidence in its own dependent row.
    con.execute("""CREATE TABLE IF NOT EXISTS application_owner_operation_source(
        family TEXT NOT NULL, operation_id TEXT NOT NULL, witness TEXT NOT NULL,
        PRIMARY KEY(family,operation_id),
        FOREIGN KEY(family,operation_id) REFERENCES application_owner_operation_index(family,operation_id) ON DELETE CASCADE
    )""")
    con.execute("""CREATE INDEX IF NOT EXISTS application_owner_operation_by_app
        ON application_owner_operation_index(family,application_id,created_at DESC,operation_id DESC)""")
    con.execute("""CREATE INDEX IF NOT EXISTS application_owner_operation_by_queue
        ON application_owner_operation_index(family,queued,status,created_at,operation_id)""")
    con.execute("""CREATE INDEX IF NOT EXISTS application_owner_operation_by_scope
        ON application_owner_operation_index(family,subnet_ref,action,status,application_id)""")
    con.execute("""CREATE INDEX IF NOT EXISTS application_owner_operation_by_action
        ON application_owner_operation_index(family,action,status,application_id)""")
    con.execute(f"""CREATE INDEX IF NOT EXISTS {AUTHORING_UPDATED_INDEX} ON application_owner_operation_index(
        subnet_ref,application_id,json_extract(payload_json,'$.updated_at') DESC,operation_id DESC
    ) WHERE family='authoring'""")
    con.execute(f"""CREATE INDEX IF NOT EXISTS {AUTHORING_SOURCE_INDEX} ON application_owner_operation_index(
        subnet_ref,application_id,json_extract(payload_json,'$.updated_at') DESC,operation_id DESC
    ) WHERE family='authoring' AND json_extract(payload_json,'$.intent.source_webspace_id') <> ''""")
    _ensure_authoring_counts(con)


def _ensure_authoring_counts(con: sqlite3.Connection) -> None:
    # Keep the aggregate in the same commit as the prepared owner rows.
    # The triggers also follow older writers that still use the original table.
    if con.execute("""SELECT COUNT(*) FROM sqlite_schema WHERE name IN
                   ('application_authoring_operation_count',?,?,?)""", AUTHORING_COUNT_TRIGGERS).fetchone()[0] == 4:
        return
    con.execute("""CREATE TABLE IF NOT EXISTS application_authoring_operation_count(
        subnet_ref TEXT NOT NULL, application_id TEXT NOT NULL, operation_count INTEGER NOT NULL CHECK(operation_count>=0),
        PRIMARY KEY(subnet_ref,application_id)
    ) WITHOUT ROWID""")
    added, removed, moved = AUTHORING_COUNT_TRIGGERS
    increment = """INSERT INTO application_authoring_operation_count
        SELECT NEW.subnet_ref,NEW.application_id,1 WHERE NEW.family='authoring' AND NEW.subnet_ref IS NOT NULL
        ON CONFLICT(subnet_ref,application_id) DO UPDATE SET operation_count=operation_count+1;"""
    decrement = """UPDATE application_authoring_operation_count SET operation_count=operation_count-1
        WHERE OLD.family='authoring' AND subnet_ref=OLD.subnet_ref AND application_id=OLD.application_id;
        DELETE FROM application_authoring_operation_count WHERE OLD.family='authoring'
        AND subnet_ref=OLD.subnet_ref AND application_id=OLD.application_id AND operation_count=0;"""
    con.execute(f"""CREATE TRIGGER IF NOT EXISTS {added} AFTER INSERT ON application_owner_operation_index
        WHEN NEW.family='authoring' AND NEW.subnet_ref IS NOT NULL BEGIN {increment} END""")
    con.execute(f"""CREATE TRIGGER IF NOT EXISTS {removed} AFTER DELETE ON application_owner_operation_index
        WHEN OLD.family='authoring' AND OLD.subnet_ref IS NOT NULL BEGIN {decrement} END""")
    con.execute(f"""CREATE TRIGGER IF NOT EXISTS {moved}
        AFTER UPDATE OF family,subnet_ref,application_id ON application_owner_operation_index
        WHEN (OLD.family='authoring' OR NEW.family='authoring')
        AND (OLD.family<>NEW.family OR OLD.subnet_ref IS NOT NEW.subnet_ref OR OLD.application_id<>NEW.application_id)
        BEGIN {decrement} {increment} END""")
    con.execute("DELETE FROM application_authoring_operation_count")
    con.execute("""INSERT INTO application_authoring_operation_count
        SELECT subnet_ref,application_id,COUNT(*) FROM application_owner_operation_index
        WHERE family='authoring' AND subnet_ref IS NOT NULL GROUP BY subnet_ref,application_id""")


def reset_owner_operation_epoch(con: sqlite3.Connection, *, preserve_sources: bool = False) -> None:
    scope = (" WHERE family NOT IN (SELECT family FROM application_owner_operation_state WHERE ready=1)"
             if preserve_sources else "")
    con.execute("DELETE FROM application_owner_operation_source" + scope)
    con.execute("UPDATE application_owner_operation_state SET ready=0,generation=generation+1")


def advance_owner_operation(con: sqlite3.Connection, family: str) -> None:
    con.execute("UPDATE application_owner_operation_state SET generation=generation+1 WHERE family=?", (family,))


def owner_operation_ready(con: sqlite3.Connection, family: str) -> bool:
    row = con.execute("SELECT ready FROM application_owner_operation_state WHERE family=?", (family,)).fetchone()
    return row is not None and row[0] == 1


def prepared_operation_sources(con: sqlite3.Connection, family: str) -> dict[str, PreparedOperationSource]:
    rows = con.execute("""SELECT o.family,o.operation_id,o.application_id,o.action,o.status,o.created_at,
                          o.subnet_ref,o.queued,o.payload_json,s.witness
                          FROM application_owner_operation_source s JOIN application_owner_operation_index o
                            ON o.family=s.family AND o.operation_id=s.operation_id WHERE s.family=?""", (family,))
    return {row[1]: PreparedOperationSource(row[1], _projected_fields(row[:-1]), row[-1]) for row in rows}


def apply_owner_operation(
    con: sqlite3.Connection, family: str, summary: Mapping[str, Any], *, source_digest: bytes | None = None,
) -> None:
    previous = con.execute("""SELECT application_id FROM application_owner_operation_index
        WHERE family=? AND operation_id=?""", (family, summary["operation_id"])).fetchone()
    if previous is not None and previous[0] != summary["application_id"]:
        raise ValueError("native operation owner identity changed")
    values = (family, summary["operation_id"], summary["application_id"], summary["action"], summary["status"],
              summary["created_at"], summary.get("subnet_ref"), int(bool(summary.get("queued_for_core"))),
              json.dumps(dict(summary), ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    con.execute("""INSERT INTO application_owner_operation_index VALUES(?,?,?,?,?,?,?,?,?)
        ON CONFLICT(family,operation_id) DO UPDATE SET
            application_id=excluded.application_id,action=excluded.action,status=excluded.status,
            created_at=excluded.created_at,subnet_ref=excluded.subnet_ref,queued=excluded.queued,
            payload_json=excluded.payload_json""", values)
    if source_digest is not None:
        witness = _source_witness(source_digest, _projected_fields(values))
        con.execute("""INSERT INTO application_owner_operation_source VALUES(?,?,?)
            ON CONFLICT(family,operation_id) DO UPDATE SET witness=excluded.witness""",
            (family, summary["operation_id"], witness))


def authoring_development_states(
    con: sqlite3.Connection, subnet_ref: str, application_ids: tuple[str, ...] | None,
) -> dict[str, dict[str, Any]] | None:
    """Count committed operations and read the newest display and source facts."""
    if application_ids == ():
        return {}
    address_predicate = " IN (SELECT value FROM json_each(:applications))"
    scope = " AND application_id" + address_predicate if application_ids is not None else ""
    count_scope = " AND c.application_id" + address_predicate if application_ids is not None else ""
    params = {"subnet": subnet_ref, "applications": json.dumps(application_ids)}
    if con.execute(
        "SELECT 1 FROM application_navigation_intent WHERE fact LIKE 'authoring:%'" + scope + " LIMIT 1",
        params,
    ).fetchone():
        # A pending record may already be committed by the owner. The
        # existing summaries reader can verify that exact native address.
        return None
    con.create_function("normalize_workspace_ref", 1, lambda value: (value or "").strip() or None,
                        deterministic=True)
    rows = con.execute(f"""
        SELECT c.application_id,o.status,o.action,json_extract(o.payload_json,'$.updated_at') AS updated_at,
               c.operation_count,
               (SELECT normalize_workspace_ref(json_extract(s.payload_json,'$.intent.source_webspace_id'))
                FROM application_owner_operation_index s INDEXED BY {AUTHORING_SOURCE_INDEX}
                WHERE s.family='authoring' AND s.subnet_ref=c.subnet_ref
                 AND s.application_id=c.application_id
                 AND json_extract(s.payload_json,'$.intent.source_webspace_id') <> ''
                 AND normalize_workspace_ref(json_extract(s.payload_json,'$.intent.source_webspace_id')) IS NOT NULL
                ORDER BY json_extract(s.payload_json,'$.updated_at') DESC,s.operation_id DESC LIMIT 1) AS source_webspace_id
        FROM application_authoring_operation_count c
        CROSS JOIN application_owner_operation_index o ON o.family='authoring' AND o.operation_id=(
            SELECT h.operation_id FROM application_owner_operation_index h
            WHERE h.family='authoring' AND h.subnet_ref=c.subnet_ref AND h.application_id=c.application_id
            ORDER BY json_extract(h.payload_json,'$.updated_at') DESC,h.operation_id DESC LIMIT 1
        )
        WHERE c.subnet_ref=:subnet{count_scope} AND (o.action!='delete' OR o.status!='succeeded')
    """, params)
    return {row["application_id"]: {
        "exists": True, "status": row["status"], "latest_action": row["action"],
        "updated_at": row["updated_at"], "operation_count": row["operation_count"],
        "source_webspace_id": row["source_webspace_id"],
    } for row in rows}


def owner_operation_candidates(
    con: sqlite3.Connection, family: str, query: OwnerOperationQuery,
) -> OperationRecordCandidates:
    """One matching scalar relation, excluding every pending native address."""
    if query.application_ids == () or query.statuses == () or query.actions == ():
        return OperationRecordCandidates((), (), indexed_total=0)
    bases: list[dict[str, Any]] = []
    pending: list[PendingOperationReference] = []
    prefix = family + ":"
    application_ids = query.application_ids
    indexed_total = None
    batches: Sequence[tuple[str, ...] | None] = [None] if application_ids is None else [
        application_ids[start:start + 500] for start in range(0, len(application_ids), 500)
    ]
    for batch in batches:
        predicates = ["o.family=?", "NOT EXISTS(SELECT 1 FROM application_navigation_intent i "
                      "WHERE i.application_id=o.application_id AND i.fact=?||o.operation_id)"]
        args: list[Any] = [family, prefix]
        if batch is not None:
            predicates.append("o.application_id IN (" + ",".join("?" for _ in batch) + ")")
            args.extend(batch)
        for column, values in (("action", query.actions), ("status", query.statuses)):
            if values is not None:
                predicates.append("o." + column + " IN (" + ",".join("?" for _ in values) + ")")
                args.extend(values)
        if query.subnet_ref is not None:
            predicates.append("o.subnet_ref=?")
            args.append(query.subnet_ref)
        if query.queued is not None:
            predicates.append("o.queued=?")
            args.append(int(query.queued))
        where = " FROM application_owner_operation_index o WHERE " + " AND ".join(predicates)
        select = "SELECT o.payload_json" + where
        if query.recent_limit is not None:
            indexed_total = con.execute("SELECT COUNT(*)" + where, args).fetchone()[0]
            order_id = "json_extract(o.payload_json,'$.display_operation_id')" if family == "distribution" else "o.operation_id"
            select += (" ORDER BY json_extract(o.payload_json,'$.updated_at') DESC," + order_id
                       + " DESC,o.created_at DESC,o.operation_id DESC LIMIT ?")
            args.append(query.recent_limit)
        bases.extend(json.loads(row[0]) for row in con.execute(select, args))
        # A pending operation can enter or leave any status/action/queue
        # filter. Restrict only by its immutable Application owner address.
        scope = "" if batch is None else " AND i.application_id IN (" + ",".join("?" for _ in batch) + ")"
        pending.extend(PendingOperationReference(row[0], row[1][len(prefix):], row[2], bool(row[3]))
            for row in con.execute("""SELECT i.application_id,i.fact,i.token,EXISTS(
                SELECT 1 FROM application_owner_operation_index o WHERE o.family=?
                AND o.application_id=i.application_id AND o.operation_id=substr(i.fact,?))
                FROM application_navigation_intent i WHERE i.fact LIKE ?""" + scope,
                (family, len(prefix) + 1, prefix + "%", *(batch or ()))))
    return OperationRecordCandidates(
        tuple(sorted(bases, key=lambda item: (item["created_at"], item["operation_id"]), reverse=True)),
        tuple(sorted(pending, key=lambda item: (item.application_id, item.operation_id))),
        indexed_total=indexed_total,
    )


def read_owner_operations(
    state_dir: Path, family: str, owner: OperationOwner, query: OwnerOperationQuery, *,
    hydrate: bool, require_addressed: bool,
) -> list[dict[str, Any]] | None:
    page = read_owner_operation_records(state_dir, family, owner, query, hydrate=hydrate,
                                        require_addressed=require_addressed)
    return None if page is None else page[0]


def _recent_order(summary: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (summary["updated_at"], summary.get("display_operation_id", summary["operation_id"]),
            summary["created_at"], summary["operation_id"])


def read_owner_operation_records(
    state_dir: Path, family: str, owner: OperationOwner, query: OwnerOperationQuery, *,
    hydrate: bool, require_addressed: bool,
) -> tuple[list[dict[str, Any]], int] | None:
    """Observe one owner cut; exact native source remains recovery authority.

    Summary consumers need no base-record reads. Effect admission and rich
    history hydrate only matching addresses. Pending obligations always read
    their exact current record, and a second relation read fences membership
    changes without invalidating this query for unrelated owner writes.
    """
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from .registry_navigation import NavigationProjectionUnavailable

    navigation = ApplicationRegistryProjection(state_dir).navigation
    cut = navigation.owner_operation_candidates(family, query)
    if cut is None:
        if require_addressed:
            raise NavigationProjectionUnavailable(family + "_operation_profile_unprepared")
        return None
    values: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    try:
        for summary in cut.summaries:
            if not query.matches(summary):
                raise NavigationProjectionUnavailable(family + "_operation_source_changed")
            values.append((summary, None))
        for reference in cut.pending:
            try:
                value = owner.get(reference.operation_id)
            except FileNotFoundError:
                if reference.previously_indexed:
                    raise NavigationProjectionUnavailable(family + "_operation_source_unavailable")
                continue
            summary = owner_operation_summary(family, value)
            if summary["application_id"] != reference.application_id:
                raise NavigationProjectionUnavailable(family + "_operation_source_changed")
            if query.matches(summary):
                values.append((summary, value))
        total = len(values)
        if query.recent_limit is not None:
            assert cut.indexed_total is not None
            total += cut.indexed_total - len(cut.summaries)
            values.sort(key=lambda item: _recent_order(item[0]), reverse=True)
            values = values[:query.recent_limit]
        else:
            values.sort(key=lambda item: (item[0]["created_at"], item[0]["operation_id"]), reverse=True)
        result = []
        for summary, value in values:
            if not hydrate:
                result.append(summary)
                continue
            if value is None:
                value = owner.get(summary["operation_id"])
                if owner_operation_summary(family, value) != summary:
                    raise NavigationProjectionUnavailable(family + "_operation_source_changed")
            result.append(value)
    except NavigationProjectionUnavailable:
        raise
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        raise NavigationProjectionUnavailable(family + "_operation_source_unavailable") from exc
    # A summary-only, non-pending result already has a linearization point
    # in its SQLite snapshot. Exact hydration/pending reads cross that cut.
    if ((hydrate and cut.summaries) or cut.pending) and navigation.owner_operation_candidates(family, query) != cut:
        raise NavigationProjectionUnavailable(family + "_operation_membership_changed")
    return result, total
