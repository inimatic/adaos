"""Validation witnesses for the native Stable and prerelease channel pointers."""

from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from typing import Any, Iterable, Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.application_registry_projection import APPLICATION_STORE_SOURCE_KIND, execute_projection_schema


_VALIDATOR_VERSION = "adaos.application.channel_set_projection_source.v1"


@dataclass(frozen=True, slots=True)
class ChannelSetSource:
    application_id: str
    revision: int | None
    stable: str | None
    prerelease: str | None
    content_digest: str

    @classmethod
    def observe(cls, value: Mapping[str, Any], digest: str) -> "ChannelSetSource":
        pointers = value["channels"]
        revision = value.get("revision")
        if type(revision) is not int or not -(2**63) <= revision < 2**63:
            revision = None
        return cls(str(value["application_id"]), revision, pointers.get("stable"), pointers.get("prerelease"), digest)

    @property
    def channels(self) -> dict[str, str | None]:
        return {"stable": self.stable, "prerelease": self.prerelease}

    @property
    def witness(self) -> str:
        return canonical_payload_digest([
            _VALIDATOR_VERSION, self.application_id, self.revision, self.stable, self.prerelease, self.content_digest,
        ])


def ensure_channel_set_source_schema(con: sqlite3.Connection) -> None:
    execute_projection_schema(con, """
        CREATE TABLE IF NOT EXISTS application_channel_set_source(
            application_id TEXT PRIMARY KEY,
            revision INTEGER,
            content_digest TEXT NOT NULL,
            witness TEXT NOT NULL,
            record_key TEXT
        );
    """)
    if not any(row[1] == "record_key" for row in con.execute("PRAGMA table_info(application_channel_set_source)")):
        con.execute("ALTER TABLE application_channel_set_source ADD COLUMN record_key TEXT")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS application_channel_set_source_key "
                "ON application_channel_set_source(record_key)")


def prepared_channel_set_sources(con: sqlite3.Connection) -> tuple[ChannelSetSource, ...]:
    sources = []
    for row in con.execute("""
        SELECT s.application_id,s.revision,s.content_digest,s.witness,a.stable_release_digest,a.prerelease_release_digest
        FROM application_channel_set_source s JOIN application_index a USING(application_id)
        WHERE a.source_kind=? AND a.validation_status='valid'
    """, (APPLICATION_STORE_SOURCE_KIND,)):
        source = ChannelSetSource(
            row["application_id"], row["revision"], row["stable_release_digest"],
            row["prerelease_release_digest"], row["content_digest"],
        )
        if source.witness == row["witness"]:
            sources.append(source)
    return tuple(sources)


def publish_channel_set_sources(
    con: sqlite3.Connection, sources: Iterable[ChannelSetSource],
) -> None:
    from .store import _key

    con.executemany("""
        INSERT INTO application_channel_set_source(application_id,revision,content_digest,witness,record_key)
        VALUES(?,?,?,?,?)
        ON CONFLICT(application_id) DO UPDATE SET revision=excluded.revision,
         content_digest=excluded.content_digest,witness=excluded.witness,record_key=excluded.record_key
    """, [(item.application_id, item.revision, item.content_digest, item.witness, _key(item.application_id))
          for item in sources])


def prune_channel_set_sources(con: sqlite3.Connection, applications: Iterable[str]) -> None:
    con.execute("""DELETE FROM application_channel_set_source
                    WHERE application_id NOT IN (SELECT value FROM json_each(?))""", (json.dumps(list(applications)),))
