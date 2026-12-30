"""Native byte witnesses for the prepared Application runtime channel cut."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Callable, Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.application_registry_projection import execute_projection_schema
from .runtime_channel import RuntimeChannelConflict, RuntimeChannelSnapshot, runtime_channel_record_key


_VALIDATOR_VERSION = "adaos.application.runtime_channel_projection_source.v1"


@dataclass(frozen=True, slots=True)
class RuntimeChannelProjectionSource:
    snapshot: RuntimeChannelSnapshot
    content_digest: str
    transition_pending: bool

    @property
    def witness(self) -> str:
        return canonical_payload_digest({
            "validator": _VALIDATOR_VERSION, "content_digest": self.content_digest,
            "channel_cut": self.snapshot.observation_digest(), "transition_pending": self.transition_pending,
        })


@dataclass(slots=True)
class RuntimeChannelCatalogPreparation:
    prepared_sources: Mapping[str, RuntimeChannelProjectionSource] = field(default_factory=dict)
    observed_digests: Mapping[str, str] = field(default_factory=dict)
    preferred_keys: frozenset[str] = frozenset()
    current_sources: dict[str, RuntimeChannelProjectionSource] = field(default_factory=dict)
    reused: set[str] = field(default_factory=set)
    validated: int = 0


def _file_identity(stat: os.stat_result) -> tuple[int, int, int, int, int]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def channel_file_identity(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        return _file_identity(path.stat())
    except OSError:
        return None


def _channel_bytes_digest(path: Path, identity: tuple[int, int, int, int, int] | None) -> str | None:
    if identity is None:
        return None
    try:
        with path.open("rb") as stream:
            if _file_identity(os.fstat(stream.fileno())) != identity:
                return None
            digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            if _file_identity(os.fstat(stream.fileno())) != identity:
                return None
    except OSError:
        return None
    return digest if channel_file_identity(path) == identity else None


def observe_unchanged_channel_bytes(path: Path) -> str | None:
    wal = path.with_suffix(".sqlite3-wal")
    journal = path.with_suffix(".sqlite3-journal")
    if wal.exists() or journal.exists():
        return None
    digest = _channel_bytes_digest(path, channel_file_identity(path))
    return digest if digest is not None and not wal.exists() and not journal.exists() else None


def capture_runtime_channel_source(
    path: Path, identity: tuple[int, int, int, int, int] | None, con: sqlite3.Connection,
    snapshot: RuntimeChannelSnapshot, *, transition_pending: bool,
) -> RuntimeChannelProjectionSource | None:
    # A rollback-journal reader holds its native cut while the bytes are
    # hashed. WAL frames can contain current facts outside the main file.
    if con.execute("PRAGMA journal_mode").fetchone()[0] not in {"delete", "truncate", "persist"}:
        return None
    digest = _channel_bytes_digest(path, identity)
    return RuntimeChannelProjectionSource(snapshot, digest, transition_pending) if digest is not None else None


def ensure_runtime_channel_source_schema(con: sqlite3.Connection) -> None:
    execute_projection_schema(con, """
        CREATE TABLE IF NOT EXISTS application_runtime_channel_source(
            application_id TEXT PRIMARY KEY,
            content_digest TEXT NOT NULL,
            witness TEXT NOT NULL
        );
    """)


def reuse_runtime_channel_sources(
    con: sqlite3.Connection, check_cancelled: Callable[[], None],
) -> dict[str, RuntimeChannelProjectionSource]:
    from .registry_catalog import selected_edition_from_row, selected_placement_from_row
    from .registry_navigation import NavigationProjectionUnavailable

    placements = defaultdict(list)
    for row in con.execute("""
        SELECT p.application_id,p.webspace_id AS placement_webspace_id,p.revision AS placement_revision,
               p.payload_json AS placement_json
        FROM application_runtime_channel_source s
        JOIN application_selected_placement_index p ON p.application_id=s.application_id
        ORDER BY p.application_id,p.webspace_id
    """):
        check_cancelled()
        placements[row["application_id"]].append(row)

    prepared = {}
    for row in con.execute("""
        SELECT e.application_id,e.edition_revision,e.placements_revision,e.payload_json AS edition_json,
               e.transition_pending,r.release_digest,s.content_digest,s.witness
        FROM application_runtime_channel_source s
        JOIN application_selected_edition_index e ON e.application_id=s.application_id
        LEFT JOIN application_selected_release_index r ON r.application_id=s.application_id
    """):
        check_cancelled()
        app_id = row["application_id"]
        rows = placements.get(app_id, ())
        try:
            edition = None
            actual = ()
            if row["edition_json"] is not None:
                edition = selected_edition_from_row(row)
                actual = tuple(selected_placement_from_row(placement, edition) for placement in rows)
            elif rows or row["release_digest"] is not None:
                continue
            # This cut builds registry facts. Runtime admission still reads the
            # native channel for the current placement incarnation.
            snapshot = RuntimeChannelSnapshot(
                app_id, row["edition_revision"], edition, actual, row["placements_revision"],
            )
        except (NavigationProjectionUnavailable, RuntimeChannelConflict, ValueError, TypeError):
            continue
        source = RuntimeChannelProjectionSource(snapshot, row["content_digest"], bool(row["transition_pending"]))
        if source.witness == row["witness"]:
            prepared[runtime_channel_record_key(app_id)] = source
    return prepared


def publish_runtime_channel_sources(
    con: sqlite3.Connection, sources: dict[str, RuntimeChannelProjectionSource], reused: set[str],
) -> None:
    con.execute("""DELETE FROM application_runtime_channel_source
                    WHERE application_id NOT IN (SELECT value FROM json_each(?))""",
                (json.dumps([source.snapshot.application_id for source in sources.values()]),))
    con.executemany("""
        INSERT INTO application_runtime_channel_source(application_id,content_digest,witness) VALUES(?,?,?)
        ON CONFLICT(application_id) DO UPDATE SET
         content_digest=excluded.content_digest,witness=excluded.witness
    """, [(source.snapshot.application_id, source.content_digest, source.witness)
          for source in sources.values() if source.snapshot.application_id not in reused])
