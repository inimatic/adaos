"""Prepared, disposable current ComponentUpdate metadata owned by its journal.

The notice owner publishes a semantic revision in the same atomic state.json
commit as its records. This addressed SQLite snapshot is never a writer,
viewer receipt, runtime admission or retained-history source.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any

from adaos.services.artifact_pipeline.storage import replace_with_retry, sync_directory


CURRENT_METADATA_SCHEMA = "adaos.component_updates.current_metadata.v1"
CurrentNoticeRow = tuple[str, str, str, str, str]  # kind, id, scope, room, base metadata JSON
_SOURCE_HEADER = re.compile(
    rb'^\{\n  "schema": "adaos\.component_updates\.state\.v1",\n'
    rb'  "current_metadata_revision": "(sha256:[0-9a-f]{64})",\n'
)
_BATCH = 200


def _digest(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


class CurrentNoticeProjection:
    def __init__(self, root: Path):
        self.path = Path(root) / "current_metadata.sqlite3"

    @staticmethod
    def source_revision(state_path: Path) -> str | None:
        """Observe the compact owner revision, not a TTL or filesystem guess."""
        try:
            with state_path.open("rb") as handle:
                match = _SOURCE_HEADER.match(handle.read(256))
        except OSError:
            return None
        return match[1].decode("ascii") if match else None

    @staticmethod
    def revision(rows: Sequence[CurrentNoticeRow]) -> str:
        return _digest(json.dumps(list(rows), ensure_ascii=False, separators=(",", ":")))

    def _read_connection(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.25)

    @staticmethod
    def _profile(connection: sqlite3.Connection, revision: str) -> int | None:
        header = connection.execute(
            "SELECT schema,revision,row_count FROM current_profile WHERE singleton=1"
        ).fetchone()
        if not header or header[0] != CURRENT_METADATA_SCHEMA or header[1] != revision:
            return None
        return int(header[2])

    def is_current(self, revision: str | None, *, verify: bool = False) -> bool:
        if revision is None or not self.path.is_file():
            return False
        try:
            with closing(self._read_connection()) as connection:
                connection.execute("BEGIN")
                count = self._profile(connection, revision)
                if count is None:
                    return False
                if not verify:
                    return True
                # Full validation belongs to owner preparation/repair, not
                # each interactive component observation.
                records = connection.execute(
                    """SELECT kind,component_id,scope,room,payload,payload_digest
                       FROM current_notice ORDER BY kind,component_id,scope,room"""
                ).fetchall()
                return (len(records) == count and
                        all(_digest(row[4]) == row[5] for row in records) and
                        self.revision([tuple(row[:5]) for row in records]) == revision)
        except (OSError, sqlite3.Error, TypeError, ValueError):
            return False

    def read(
        self, revision: str | None, refs: Iterable[tuple[str, str]], *,
        placement_webspace_id: str | None,
    ) -> dict[tuple[str, str], dict[str, Any]] | None:
        if not revision or not self.path.is_file():
            return None
        scope = "all" if placement_webspace_id is None else "room"
        room = "" if placement_webspace_id is None else placement_webspace_id
        requested = sorted(set(refs))
        result = {}
        try:
            with closing(self._read_connection()) as connection:
                connection.execute("BEGIN")
                if self._profile(connection, revision) is None:
                    return None
                for start in range(0, len(requested), _BATCH):
                    batch = requested[start:start + _BATCH]
                    placeholders = ",".join("(?,?)" for _ in batch)
                    rows = connection.execute(
                        f"""WITH requested(kind,id) AS (VALUES {placeholders})
                            SELECT m.kind,m.component_id,m.payload,m.payload_digest
                            FROM requested r CROSS JOIN current_notice m
                            ON m.kind=r.kind AND m.component_id=r.id
                            WHERE m.scope=? AND m.room=?""",
                        (*[value for ref in batch for value in ref], scope, room),
                    )
                    for kind, component_id, payload, digest in rows:
                        if _digest(payload) != digest:
                            return None
                        item = json.loads(payload)
                        ref = (kind, component_id)
                        component = item.get("component") or {}
                        if ((str(component.get("type") or "").strip(), str(component.get("id") or "").strip()) != ref
                                or (scope == "room" and str(item.get("webspace_id") or "").strip() != room)
                                or {"viewer_state", "unread", "auto_prompt"} & item.keys()):
                            return None
                        result[ref] = item
                return result
        except (OSError, sqlite3.Error, TypeError, ValueError, AttributeError):
            return None

    def publish(self, revision: str, rows: Sequence[CurrentNoticeRow]) -> None:
        """Build and atomically replace only the derived current snapshot.

        No writer ever modifies the published SQLite file in place, so an
        interrupted build cannot leave a stale journal attached to a new
        snapshot. A source commit without this publication is a read miss.
        """
        if self.revision(rows) != revision:
            raise ValueError("current notice projection revision mismatch")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".current_metadata.", suffix=".sqlite3", dir=self.path.parent)
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            with closing(sqlite3.connect(temporary)) as connection:
                connection.execute("PRAGMA journal_mode=DELETE")
                connection.execute("PRAGMA synchronous=FULL")
                connection.executescript("""
                    CREATE TABLE current_profile(
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        schema TEXT NOT NULL,revision TEXT NOT NULL,row_count INTEGER NOT NULL
                    );
                    CREATE TABLE current_notice(
                        kind TEXT NOT NULL,component_id TEXT NOT NULL,
                        scope TEXT NOT NULL,room TEXT NOT NULL,
                        payload TEXT NOT NULL,payload_digest TEXT NOT NULL,
                        PRIMARY KEY(kind,component_id,scope,room)
                    ) WITHOUT ROWID;
                """)
                with connection:
                    connection.execute("INSERT INTO current_profile VALUES(1,?,?,?)",
                                       (CURRENT_METADATA_SCHEMA, revision, len(rows)))
                    connection.executemany("INSERT INTO current_notice VALUES(?,?,?,?,?,?)",
                                           ((*row, _digest(row[4])) for row in rows))
            replace_with_retry(temporary, self.path)
            sync_directory(self.path.parent)
        finally:
            temporary.unlink(missing_ok=True)
