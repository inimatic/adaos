"""Canonical indexed access-link storage.

Policy/identity and volatile presence are separate rows. All changes to an
entry are transactional; admission reads only its own committed facts.
The former durable-state registry is consumed once in an atomic migration,
never used as a second live writer or a stale authorization cache.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import json
import os
import sqlite3
import threading
import time
from typing import Any
from weakref import WeakSet

from adaos.adapters.db.sqlite_schema import ensure_schema
from adaos.services.agent_context import get_ctx
from adaos.services.runtime_identity import runtime_shared_state_write_authorized

_VERSION = 1
ACCESS_LINK_FORMAT_ENV = "ADAOS_ACCESS_LINK_FORMAT_TRANSITION"
ACCESS_LINK_FORMAT_MARKER = "src/adaos/abi/access-link-store-format.v1.json"
ACCESS_LINK_FORMAT_INDEXED = "indexed-v1"
_LEGACY_BUCKETS = {"browser": "browsers", "member": "members", "redevice": "redevices"}
MEMBER_LINK_CREDENTIAL_FIELD = "_member_link_credential"
_PRESENCE_FIELDS = frozenset({
    "updated_at", "last_seen_at", "online", "connection_state", "last_webspace_id",
    "browser_family", "browser_origin", "browser_zone", "browser_page_id",
    "browser_session_id", "client_build_id", "client_build_version", "os_name",
    "form_factor", "user_agent", "media_control", "diagnostic_report",
    "endpoint_health", "service_state", "active_app", "active_surface",
    "runtime_source", "events_channel_state", "yjs_channel_state",
})
_INITIALIZED: WeakSet = WeakSet()
_INIT_LOCK = threading.RLock()

_DDL = (
    """CREATE TABLE IF NOT EXISTS access_link_store_version (
        singleton INTEGER PRIMARY KEY CHECK (singleton=1), version INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS access_link_facts (
        kind TEXT NOT NULL CHECK (kind IN ('browser','member','redevice')),
        entry_id TEXT NOT NULL,
        facts_json TEXT NOT NULL,
        PRIMARY KEY (kind, entry_id)
    )""",
    """CREATE TABLE IF NOT EXISTS access_link_presence (
        kind TEXT NOT NULL, entry_id TEXT NOT NULL, presence_json TEXT NOT NULL,
        PRIMARY KEY (kind, entry_id),
        FOREIGN KEY (kind, entry_id) REFERENCES access_link_facts(kind, entry_id)
            ON DELETE CASCADE
    )""",
)


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _object(raw: str) -> dict[str, Any]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("access_link_store_invalid_record")
    return data


class AccessLinkTransaction:
    def __init__(self, connection: sqlite3.Connection):
        self._con = connection

    def facts(self, kind: str, entry_id: str) -> dict[str, Any] | None:
        row = self._con.execute(
            "SELECT facts_json FROM access_link_facts WHERE kind=? AND entry_id=?",
            (kind, entry_id),
        ).fetchone()
        return _object(row[0]) if row is not None else None

    @staticmethod
    def _merged(facts: str, presence: str | None) -> dict[str, Any]:
        # Presence is not an alternate source of access facts.
        result = _object(facts)
        if presence is not None:
            result.update({k: v for k, v in _object(presence).items() if k in _PRESENCE_FIELDS})
        return result

    def get(self, kind: str, entry_id: str) -> dict[str, Any] | None:
        row = self._con.execute(
            """SELECT f.facts_json,p.presence_json FROM access_link_facts f
            LEFT JOIN access_link_presence p USING(kind,entry_id)
            WHERE f.kind=? AND f.entry_id=?""",
            (kind, entry_id),
        ).fetchone()
        return self._merged(*row) if row is not None else None

    def entries(self, kind: str) -> list[tuple[str, dict[str, Any]]]:
        rows = self._con.execute(
            """SELECT f.entry_id,f.facts_json,p.presence_json FROM access_link_facts f
            LEFT JOIN access_link_presence p USING(kind,entry_id) WHERE f.kind=?""",
            (kind,),
        ).fetchall()
        return [(row[0], self._merged(row[1], row[2])) for row in rows]

    def put(self, kind: str, entry_id: str, entry: Mapping[str, Any]) -> None:
        facts = {k: v for k, v in entry.items() if k not in _PRESENCE_FIELDS}
        presence = {k: v for k, v in entry.items() if k in _PRESENCE_FIELDS}
        if kind == "member" and MEMBER_LINK_CREDENTIAL_FIELD not in facts:
            previous = self.facts(kind, entry_id) or {}
            if MEMBER_LINK_CREDENTIAL_FIELD in previous:
                facts[MEMBER_LINK_CREDENTIAL_FIELD] = previous[MEMBER_LINK_CREDENTIAL_FIELD]
        self._con.execute(
            """INSERT INTO access_link_facts(kind,entry_id,facts_json) VALUES(?,?,?)
            ON CONFLICT(kind,entry_id) DO UPDATE SET facts_json=excluded.facts_json
            WHERE access_link_facts.facts_json<>excluded.facts_json""",
            (kind, entry_id, _json(facts)),
        )
        self._con.execute(
            """INSERT INTO access_link_presence(kind,entry_id,presence_json) VALUES(?,?,?)
            ON CONFLICT(kind,entry_id) DO UPDATE SET presence_json=excluded.presence_json
            WHERE access_link_presence.presence_json<>excluded.presence_json""",
            (kind, entry_id, _json(presence)),
        )

    def set_member_link_credential(self, entry_id: str, credential: Mapping[str, str]) -> None:
        facts = self.facts("member", entry_id)
        if facts is None:
            raise ValueError("member_link_missing")
        facts[MEMBER_LINK_CREDENTIAL_FIELD] = dict(credential)
        self._con.execute(
            "UPDATE access_link_facts SET facts_json=? WHERE kind='member' AND entry_id=?",
            (_json(facts), entry_id),
        )

    def delete(self, kind: str, entry_id: str) -> None:
        self._con.execute("DELETE FROM access_link_facts WHERE kind=? AND entry_id=?", (kind, entry_id))


def require_indexed_access_controller() -> None:
    """Refuse even passive startup under a pre-format-transition controller."""
    if (str(os.getenv("ADAOS_SUPERVISOR_ENABLED") or "").lower() in {"1", "true", "yes", "on"}
            and os.getenv(ACCESS_LINK_FORMAT_ENV) != ACCESS_LINK_FORMAT_INDEXED):
        raise RuntimeError("access_link_store_requires_qualified_supervisor")


def initialize_access_link_store(sql=None) -> None:
    sql = sql if sql is not None else get_ctx().sql
    write_authorized = runtime_shared_state_write_authorized()
    # Every supervised indexed writer, not just the first migrator, must
    # have an owner that understands how to perform an offline downgrade.
    if write_authorized:
        require_indexed_access_controller()
    with _INIT_LOCK:
        if sql in _INITIALIZED:
            return
        if not write_authorized:
            # A passive candidate must never import/replace shared access facts.
            with sql.connect(read_only=True) as con:
                try:
                    version = con.execute(
                        "SELECT version FROM access_link_store_version WHERE singleton=1"
                    ).fetchone()
                except sqlite3.OperationalError as exc:
                    raise RuntimeError("access_link_store_not_initialized") from exc
                if version != (_VERSION,):
                    raise RuntimeError("access_link_store_not_initialized")
            _INITIALIZED.add(sql)
            return
        ensure_schema(sql)
        with sql.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            for statement in _DDL:
                con.execute(statement)
            version = con.execute(
                "SELECT version FROM access_link_store_version WHERE singleton=1"
            ).fetchone()
            legacy = con.execute(
                "SELECT value_json, updated_at FROM durable_state WHERE namespace=? AND key=?",
                ("access_links", "registry"),
            ).fetchone()
            if version is not None:
                if version != (_VERSION,) or legacy is not None:
                    raise RuntimeError("access_link_store_authority_conflict")
            else:
                if con.execute("SELECT 1 FROM access_link_facts LIMIT 1").fetchone():
                    raise RuntimeError("access_link_store_uncommitted_migration")
                if legacy is not None:
                    payload = _object(legacy[0])
                    tx = AccessLinkTransaction(con)
                    for kind, bucket in _LEGACY_BUCKETS.items():
                        entries = payload.get(bucket, {})
                        if not isinstance(entries, dict):
                            raise ValueError("access_link_store_invalid_legacy_bucket")
                        for entry_id, entry in entries.items():
                            if not entry_id or not isinstance(entry, dict):
                                raise ValueError("access_link_store_invalid_legacy_entry")
                            tx.put(kind, entry_id, entry)
                    # Preserve the exact consumed input once as recovery data,
                    # not as an authorization source or rollback's live state.
                    con.execute(
                        """INSERT OR IGNORE INTO durable_state(namespace,key,value_json,updated_at)
                        VALUES(?,?,?,?)""",
                        ("access_links_migration", "registry_v0_archive", legacy[0], legacy[1]),
                    )
                    con.execute("DELETE FROM durable_state WHERE namespace=? AND key=?",
                                ("access_links", "registry"))
                con.execute("INSERT INTO access_link_store_version VALUES(1,?)", (_VERSION,))
        _INITIALIZED.add(sql)


@contextmanager
def access_link_transaction(*, write: bool = False, sql=None) -> Iterator[AccessLinkTransaction]:
    sql = sql if sql is not None else get_ctx().sql
    if write and not runtime_shared_state_write_authorized():
        raise RuntimeError("access_link_store_write_not_authorized")
    initialize_access_link_store(sql)
    with sql.connect(read_only=not write) as con:
        if write:
            # Acquire the shared SQLite writer gate BEFORE reading the row,
            # so presence cannot overwrite a concurrently committed policy.
            con.execute("BEGIN IMMEDIATE")
        yield AccessLinkTransaction(con)


def indexed_access_link_store_active(sql) -> bool:
    """Read-only format observation, safe before the runtime owns the DB."""
    with sql.connect(read_only=True) as con:
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='access_link_store_version'"
        ).fetchone():
            return False
        version = con.execute("SELECT version FROM access_link_store_version WHERE singleton=1").fetchone()
        if version is None:
            return False
        if version != (_VERSION,):
            raise RuntimeError("access_link_store_version_unsupported")
        return True


def export_legacy_registry_for_offline_rollback(sql) -> bool:
    """Reverse the format transition using CURRENT data, not the old archive.

    Only the process owner may call this after retiring the current writer
    and before starting an older runtime. This is a migration, not a shadow
    writer. The two layouts are mutually exclusive at commit.
    """
    with _INIT_LOCK:
        ensure_schema(sql)
        with sql.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='access_link_store_version'"
            ).fetchone():
                return False
            version = con.execute("SELECT version FROM access_link_store_version WHERE singleton=1").fetchone()
            if version is None:
                return False
            if version != (_VERSION,) or con.execute(
                "SELECT 1 FROM durable_state WHERE namespace=? AND key=?", ("access_links", "registry")
            ).fetchone():
                raise RuntimeError("access_link_store_authority_conflict")
            tx = AccessLinkTransaction(con)
            payload = {bucket: dict(tx.entries(kind)) for kind, bucket in _LEGACY_BUCKETS.items()}
            con.execute(
                "INSERT INTO durable_state(namespace,key,value_json,updated_at) VALUES(?,?,?,?)",
                ("access_links", "registry", _json(payload), time.time()),
            )
            con.execute("DELETE FROM access_link_presence")
            con.execute("DELETE FROM access_link_facts")
            con.execute("DELETE FROM access_link_store_version")
        _INITIALIZED.discard(sql)
        return True
