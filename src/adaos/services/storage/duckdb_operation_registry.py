"""DuckDB implementation of the rebuildable public operation index.

This module is imported by the storage owner, never by a Core IPC client.
Replication cursors describe committed sequence order, so writes to *this*
index keep a small domain lock. Other storage domains need not share it.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Callable
import uuid

from adaos.services.operation_registry import OperationRegistry, validate_metadata
from adaos.services.storage.owner_protocol import (
    BACKEND_SCHEMA, StorageOwnerUnavailable, atomic_json, binding_path, index_path, registry_stem,
)

_WRITE_GUARD: ContextVar[Callable[[], None] | None] = ContextVar("storage_index_write_guard", default=None)
_SCHEMA = (
    """CREATE TABLE operations (
        seq BIGINT PRIMARY KEY, node VARCHAR NOT NULL, id VARCHAR NOT NULL,
        revision BIGINT NOT NULL, status VARCHAR NOT NULL, updated VARCHAR NOT NULL,
        webspace VARCHAR, body VARCHAR NOT NULL, UNIQUE(node,id,revision))""",
    """CREATE TABLE heads (node VARCHAR NOT NULL, id VARCHAR NOT NULL, seq BIGINT NOT NULL,
        PRIMARY KEY(node,id))""",
    "CREATE INDEX operations_status ON operations(status,updated)",
    "CREATE INDEX operations_origin ON operations(node,seq)",
    "CREATE TABLE cursors (name VARCHAR PRIMARY KEY, epoch VARCHAR NOT NULL, value BIGINT NOT NULL)",
    """CREATE TABLE index_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        schema_version INTEGER NOT NULL, node_id VARCHAR NOT NULL, subnet_id VARCHAR NOT NULL,
        next_seq BIGINT NOT NULL CHECK(next_seq>0))""",
)


@contextmanager
def write_authority(guard: Callable[[], None]):
    token = _WRITE_GUARD.set(guard)
    try:
        yield
    finally:
        _WRITE_GUARD.reset(token)


def _native_open(path: Path):
    import duckdb

    # The owner does not install or load remote extensions, execute user SQL,
    # or permit arbitrary external file reads through DuckDB.
    return duckdb.connect(str(path), config={
        "threads": "2", "memory_limit": "192MB", "autoinstall_known_extensions": "false",
        "autoload_known_extensions": "false", "enable_external_access": "false",
        "temp_directory": str(path.parent / "duckdb-spill"),
    })


def _binding(node: str, subnet: str) -> dict:
    return {"schema": BACKEND_SCHEMA, "backend": "duckdb-sidecar", "node_id": node,
            "subnet_id": subnet, "schema_version": 1}


def _values(rows):
    """Bounded internal relation; every data value remains a bound parameter."""
    width = len(rows[0])
    return ",".join(["(" + ",".join(["?"] * width) + ")"] * len(rows)), [
        value for row in rows for value in row
    ]


def _insert_rows(db, table, rows):
    if rows:
        values, parameters = _values(rows)
        db.execute(f"INSERT INTO {table} VALUES {values}", parameters)


def _import_legacy(db, source_path: Path) -> None:
    """Copy the prior index in one read snapshot, preserving sequence/epoch.

    Invoked only by the owner during an explicitly stopped-node transition.
    The legacy file is never modified or used as a second writer.
    """
    with closing(sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as source:
        source.execute("BEGIN")
        if source.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise StorageOwnerUnavailable("operation_index_legacy_schema_unavailable")
        cursor = source.execute("SELECT seq,node,id,revision,status,updated,webspace,body FROM operations ORDER BY seq")
        count = 0
        max_seq = 0
        while rows := cursor.fetchmany(256):
            for seq, node, op, revision, status, updated, webspace, body in rows:
                value = json.loads(body)
                validate_metadata(value)
                if (type(seq) is not int or seq <= max_seq or
                        (node, op, revision, status, updated, webspace) != (
                            value["node_id"], value["operation_id"], value["revision"],
                            value["status"], value["updated_at"], value.get("webspace_id"))):
                    raise StorageOwnerUnavailable("operation_index_legacy_row_mismatch")
                max_seq = seq
            _insert_rows(db, "operations", rows)
            count += len(rows)
        cursor = source.execute("SELECT node,id,seq FROM heads ORDER BY node,id")
        while rows := cursor.fetchmany(256):
            _insert_rows(db, "heads", rows)
        invalid_heads = db.execute("""SELECT COUNT(*) FROM heads h LEFT JOIN operations o ON h.seq=o.seq
            WHERE o.seq IS NULL OR o.node<>h.node OR o.id<>h.id OR EXISTS (
                SELECT 1 FROM operations p WHERE p.node=h.node AND p.id=h.id AND p.revision>o.revision)""").fetchone()[0]
        missing_heads = db.execute("""SELECT COUNT(*) FROM (SELECT DISTINCT node,id FROM operations) o
            LEFT JOIN heads h ON o.node=h.node AND o.id=h.id WHERE h.seq IS NULL""").fetchone()[0]
        if invalid_heads or missing_heads or db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] != count:
            raise StorageOwnerUnavailable("operation_index_legacy_head_mismatch")
        cursor = source.execute("SELECT name,epoch,value FROM cursors")
        while rows := cursor.fetchmany(256):
            for name, epoch, value in rows:
                if (not isinstance(name, str) or not 0 < len(name) <= 512 or
                        not isinstance(epoch, str) or len(epoch) > 128 or
                        type(value) is not int or not 0 <= value < 2**63 - 1):
                    raise StorageOwnerUnavailable("operation_index_legacy_cursor_invalid")
            _insert_rows(db, "cursors", rows)
        identity = db.execute("SELECT epoch,value FROM cursors WHERE name='identity'").fetchone()
        if not identity or not re.fullmatch("[0-9a-f]{32}", identity[0]) or identity[1] != 0:
            raise StorageOwnerUnavailable("operation_index_legacy_epoch_invalid")
        saved = source.execute("SELECT seq FROM sqlite_sequence WHERE name='operations'").fetchone()
        last = max(max_seq, int(saved[0]) if saved else 0)
        if last >= 2**63 - 2:
            raise StorageOwnerUnavailable("operation_index_sequence_exhausted")
        db.execute("UPDATE index_meta SET next_seq=? WHERE singleton=1", (last + 1,))


class _Connection:
    def __init__(self, cursor, lock: threading.RLock):
        self.cursor = cursor
        self.lock = lock
        self.transaction = False
        self.writing = False

    def execute(self, statement, parameters=()):
        return self.cursor.execute(statement, parameters)

    def begin(self, *, write: bool):
        if self.transaction:
            if write and not self.writing:
                raise RuntimeError("operation_index_read_transaction_cannot_upgrade")
            return
        if write:
            if not self.lock.acquire(timeout=1.0):
                raise StorageOwnerUnavailable("operation_index_write_busy")
        try:
            if write and (guard := _WRITE_GUARD.get()) is not None:
                guard()
            self.cursor.execute("BEGIN TRANSACTION")
            self.transaction, self.writing = True, write
        except BaseException:
            if write:
                self.lock.release()
            raise

    def _finish(self, *, commit: bool):
        if not self.transaction:
            return
        try:
            if commit:
                if self.writing and (guard := _WRITE_GUARD.get()) is not None:
                    guard()
                self.cursor.execute("COMMIT")
            else:
                self.cursor.execute("ROLLBACK")
        except BaseException:
            if commit:
                try:
                    self.cursor.execute("ROLLBACK")
                except Exception:
                    pass
            raise
        finally:
            self.transaction = False
            if self.writing:
                self.writing = False
                self.lock.release()

    def __enter__(self):
        self.begin(write=True)
        return self

    def __exit__(self, exc_type, exc, tb):
        self._finish(commit=exc_type is None)
        return False


class DuckDBOperationRegistry(OperationRegistry):
    def __init__(self, state_dir, subnet_id, node_id, *, allow_legacy_import=False):
        super().__init__(state_dir, subnet_id, node_id)
        self.state = self.state.resolve()
        self.legacy_path = self.state / "operation_registry" / (registry_stem(subnet_id) + ".sqlite3")
        self.path = index_path(self.state, subnet_id)
        self.marker = binding_path(self.state, subnet_id)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._cursor_lock = threading.Lock()
        expected = _binding(node_id, subnet_id)
        if self.marker.exists():
            if json.loads(self.marker.read_text(encoding="utf-8")) != expected or not self.path.is_file():
                raise StorageOwnerUnavailable("operation_index_binding_unavailable")
        else:
            if self.path.exists():
                raise StorageOwnerUnavailable("operation_index_uncommitted_preparation")
            if self.legacy_path.exists() and not allow_legacy_import:
                raise StorageOwnerUnavailable("operation_index_offline_import_required")
            temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.prepare")
            with closing(_native_open(temporary)) as db:
                db.execute("BEGIN TRANSACTION")
                try:
                    for statement in _SCHEMA:
                        db.execute(statement)
                    db.execute("INSERT INTO index_meta VALUES (1,1,?,?,1)", (node_id, subnet_id))
                    if self.legacy_path.exists():
                        _import_legacy(db, self.legacy_path)
                    else:
                        db.execute("INSERT INTO cursors VALUES ('identity',?,0)", (uuid.uuid4().hex,))
                    db.execute("COMMIT")
                except BaseException:
                    with suppress(Exception):
                        db.execute("ROLLBACK")
                    raise
                db.execute("CHECKPOINT")
            # The final DB must exist and be closed before publishing the binding.
            # An interrupted prepare is not permission to reactivate SQLite.
            if self.path.exists() or self.marker.exists():
                raise StorageOwnerUnavailable("operation_index_prepare_conflict")
            with temporary.open("r+b") as stream:
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            if os.name != "nt":
                fd = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            atomic_json(self.marker, expected)
        self._root = _native_open(self.path)
        try:
            row = self._root.execute("SELECT schema_version,node_id,subnet_id,next_seq FROM index_meta WHERE singleton=1").fetchone()
            if not row or row[:3] != (1, node_id, subnet_id) or row[3] <= self._root.execute("SELECT COALESCE(MAX(seq),0) FROM operations").fetchone()[0]:
                raise StorageOwnerUnavailable("operation_index_authority_mismatch")
        except BaseException:
            self._root.close()
            raise

    def close(self):
        self._root.close()

    @contextmanager
    def connect(self, *, timeout=5):
        with self._cursor_lock:
            cursor = self._root.cursor()
        db = _Connection(cursor, self._write_lock)
        try:
            yield db
        finally:
            try:
                db._finish(commit=False)
            finally:
                cursor.close()

    @contextmanager
    def read_connection(self):
        with self.connect() as db:
            db.begin(write=False)
            yield db

    @staticmethod
    def begin_write(db):
        db.begin(write=True)

    @staticmethod
    def advance(db, name, epoch, seq):
        if not db.writing:
            raise RuntimeError("operation_index_write_transaction_required")
        db.execute("INSERT INTO cursors VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET epoch=excluded.epoch,value=excluded.value", (name, epoch, seq))

    def store(self, db, row):
        self.store_many(db, [row])

    def store_many(self, db, rows):
        if not db.writing:
            raise RuntimeError("operation_index_write_transaction_required")
        # An OLAP engine is expensive when treated as a row-at-a-time OLTP
        # adapter. Resolve duplicates and heads once for the complete page.
        pending = {}
        for row in rows:
            validate_metadata(row)
            key = (row["node_id"], row["operation_id"], row["revision"])
            body = json.dumps(row, sort_keys=True, separators=(",", ":"))
            if key in pending and pending[key][1] != body:
                raise ValueError("Operation revision conflicts with its recorded metadata")
            pending[key] = (row, body)
        if not pending:
            return
        values, parameters = _values(list(pending))
        existing = db.execute(f"""SELECT o.node,o.id,o.revision,o.body FROM operations o
            JOIN (VALUES {values}) AS p(node,id,revision)
              ON o.node=p.node AND o.id=p.id AND o.revision=p.revision""", parameters).fetchall()
        for node, op, revision, body in existing:
            if pending.pop((node, op, revision))[1] != body:
                raise ValueError("Operation revision conflicts with its recorded metadata")
        if not pending:
            return
        count = len(pending)
        seq = db.execute("UPDATE index_meta SET next_seq=next_seq+? WHERE singleton=1 RETURNING next_seq",
                         (count,)).fetchone()[0] - count
        records = []
        newest = {}
        for (node, op, revision), (row, body) in pending.items():
            records.append((seq, node, op, revision, row["status"], row["updated_at"], row.get("webspace_id"), body))
            key = node, op
            if key not in newest or newest[key][3] < revision:
                newest[key] = (node, op, seq, revision)
            seq += 1
        _insert_rows(db, "operations", records)
        values, parameters = _values(list(newest.values()))
        # All four statements are within the same domain transaction. Older
        # replays remain history but cannot replace a newer committed head.
        db.execute(f"""UPDATE heads h SET seq=p.seq
            FROM (VALUES {values}) AS p(node,id,seq,revision), operations o
            WHERE h.node=p.node AND h.id=p.id AND o.seq=h.seq AND o.revision<p.revision""", parameters)
        db.execute(f"""INSERT INTO heads(node,id,seq)
            SELECT p.node,p.id,p.seq FROM (VALUES {values}) AS p(node,id,seq,revision)
            WHERE NOT EXISTS (SELECT 1 FROM heads h WHERE h.node=p.node AND h.id=p.id)""", parameters)
