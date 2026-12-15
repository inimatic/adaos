"""Addressed grant references in APREG, not a copy of access policy.

Only the owning grant id, scope, revision and canonical record digest are
indexed. The ApplicationStore remains the grant authority; consumers
hydrate and verify only the relevant current records.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3

from adaos.domain.application_access import ApplicationAccessGrant
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.application_registry_projection import execute_projection_schema


@dataclass(frozen=True, slots=True)
class AccessGrantReference:
    grant_id: str
    application_id: str
    subject_ref: str
    revision: int
    record_digest: str

    @classmethod
    def from_grant(cls, grant: ApplicationAccessGrant) -> "AccessGrantReference":
        return cls(
            grant.grant_id, grant.application_id, grant.subject_ref,
            grant.revision, canonical_payload_digest(grant.to_dict()),
        )


def ensure_grant_schema(con: sqlite3.Connection) -> None:
    execute_projection_schema(con,
        """
        CREATE TABLE IF NOT EXISTS application_access_grant_ref(
            grant_id TEXT PRIMARY KEY,
            application_id TEXT NOT NULL,
            subject_ref TEXT NOT NULL,
            revision INTEGER NOT NULL,
            record_digest TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS application_access_grant_subject
            ON application_access_grant_ref(application_id,subject_ref,grant_id);
        """
    )
    columns = {row[1] for row in con.execute("PRAGMA table_info(application_navigation_state)")}
    if "access_generation" not in columns:
        con.execute(
            "ALTER TABLE application_navigation_state ADD COLUMN access_generation INTEGER NOT NULL DEFAULT 0"
        )


def apply_grant_reference(con: sqlite3.Connection, grant: ApplicationAccessGrant) -> None:
    value = AccessGrantReference.from_grant(grant)
    con.execute(
        """INSERT INTO application_access_grant_ref(grant_id,application_id,subject_ref,revision,record_digest)
           VALUES(?,?,?,?,?)
           ON CONFLICT(grant_id) DO UPDATE SET
             application_id=excluded.application_id, subject_ref=excluded.subject_ref,
             revision=excluded.revision, record_digest=excluded.record_digest""",
        (value.grant_id, value.application_id, value.subject_ref, value.revision, value.record_digest),
    )


def grant_references(
    con: sqlite3.Connection, application_id: str, subject_refs: tuple[str, ...] | None = None,
) -> tuple[AccessGrantReference, ...]:
    query = """SELECT grant_id,application_id,subject_ref,revision,record_digest
               FROM application_access_grant_ref WHERE application_id=?"""
    params = (application_id,)
    if subject_refs is not None:
        query += " AND subject_ref IN (SELECT value FROM json_each(?))"
        params += (json.dumps(subject_refs),)
    return tuple(AccessGrantReference(*row) for row in con.execute(
        query + " ORDER BY grant_id", params,
    ))


def grant_references_by_application(
    con: sqlite3.Connection, application_ids: tuple[str, ...], subject_refs: tuple[str, ...],
) -> dict[str, tuple[AccessGrantReference, ...]]:
    grouped: dict[str, list[AccessGrantReference]] = {application_id: [] for application_id in application_ids}
    for row in con.execute(
        """SELECT grant_id,application_id,subject_ref,revision,record_digest
           FROM application_access_grant_ref
           WHERE application_id IN (SELECT value FROM json_each(?))
             AND subject_ref IN (SELECT value FROM json_each(?))
           ORDER BY application_id,grant_id""",
        (json.dumps(application_ids), json.dumps(subject_refs)),
    ):
        reference = AccessGrantReference(*row)
        grouped[reference.application_id].append(reference)
    return {application_id: tuple(references) for application_id, references in grouped.items()}
