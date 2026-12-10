"""Controller-adoption release only: transactional consumer of the v0 registry.

This release has no indexed-format marker. The same current access policy
consumer operates on the legacy durable-state record until the qualified
Supervisor is adopted. The controller, indexed adapter and offline format
transition remain intact; this module never reads or writes indexed facts.
Remove this module with the next indexed-consumer release.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
import time
from typing import Any

from adaos.adapters.db.access_link_store import _LEGACY_BUCKETS, _PRESENCE_FIELDS, _json, _object
from adaos.adapters.db.sqlite_schema import ensure_schema
from adaos.services.agent_context import get_ctx
from adaos.services.runtime_identity import runtime_shared_state_write_authorized


class AccessLinkTransaction:
    def __init__(self, payload: dict[str, Any], *, writable: bool):
        self.payload = payload
        self.writable = writable
        self.dirty = False
        for bucket in _LEGACY_BUCKETS.values():
            if not isinstance(payload.setdefault(bucket, {}), dict):
                raise ValueError("access_link_store_invalid_legacy_bucket")

    def _bucket(self, kind: str) -> dict[str, Any]:
        return self.payload[_LEGACY_BUCKETS[kind]]

    def _record(self, kind: str, entry_id: str) -> dict[str, Any] | None:
        bucket = self._bucket(kind)
        if entry_id not in bucket:
            return None
        value = bucket[entry_id]
        if not isinstance(value, dict):
            raise ValueError("access_link_store_invalid_legacy_entry")
        return value

    def facts(self, kind: str, entry_id: str) -> dict[str, Any] | None:
        value = self._record(kind, entry_id)
        return deepcopy({k: v for k, v in value.items() if k not in _PRESENCE_FIELDS}) if value is not None else None

    def get(self, kind: str, entry_id: str) -> dict[str, Any] | None:
        return deepcopy(self._record(kind, entry_id))

    def entries(self, kind: str) -> list[tuple[str, dict[str, Any]]]:
        records = []
        for entry_id in self._bucket(kind):
            record = self.get(kind, entry_id)
            if record is None:
                raise ValueError("access_link_store_invalid_legacy_entry")
            records.append((entry_id, record))
        return records

    def _require_write(self) -> None:
        if not self.writable:
            raise RuntimeError("access_link_store_write_not_authorized")

    def put(self, kind: str, entry_id: str, entry: Mapping[str, Any]) -> None:
        self._require_write()
        if not entry_id:
            raise ValueError("access_link_store_invalid_legacy_entry")
        bucket = self._bucket(kind)
        value = deepcopy(dict(entry))
        if self._record(kind, entry_id) != value:
            bucket[entry_id] = value
            self.dirty = True

    def delete(self, kind: str, entry_id: str) -> None:
        self._require_write()
        bucket = self._bucket(kind)
        if entry_id in bucket:
            del bucket[entry_id]
            self.dirty = True


@contextmanager
def access_link_transaction(*, write: bool = False, sql=None) -> Iterator[AccessLinkTransaction]:
    sql = sql if sql is not None else get_ctx().sql
    authorized = runtime_shared_state_write_authorized()
    if write and not authorized:
        raise RuntimeError("access_link_store_write_not_authorized")
    if authorized:
        ensure_schema(sql)
    with sql.connect(read_only=not write) as con:
        # Hold the existing writer gate before loading the legacy record.
        # Snapshot reads never take the writer gate. A passive candidate
        # cannot migrate or mutate the current writer's registry.
        con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='access_link_store_version'"
        ).fetchone() and con.execute("SELECT version FROM access_link_store_version WHERE singleton=1").fetchone():
            raise RuntimeError("access_link_store_legacy_bridge_requires_export")
        row = con.execute(
            "SELECT value_json FROM durable_state WHERE namespace=? AND key=?",
            ("access_links", "registry"),
        ).fetchone()
        tx = AccessLinkTransaction(_object(row[0]) if row is not None else {}, writable=write)
        yield tx
        if write and tx.dirty:
            con.execute(
                """INSERT INTO durable_state(namespace,key,value_json,updated_at)
                VALUES(?,?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET
                value_json=excluded.value_json,updated_at=excluded.updated_at""",
                ("access_links", "registry", _json(tx.payload), time.time()),
            )


def verify_legacy_access_link_storage(sql=None) -> None:
    """A passive bridge can inspect the v0 snapshot, never export indexed data."""
    with access_link_transaction(sql=sql):
        pass
