"""Prepared requirement relations for the DEV Project source owner."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
import sqlite3
from typing import Any
from uuid import uuid4

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.capability_binding_state import CapabilityBindingStateContractError
from adaos.services.builder.cbs import (
    BUILDER_CBS_COMPILER_VERSION,
    ProjectWithoutCBSRequirements,
    compile_project_cbs,
)
from adaos.services.builder.workflow import BuilderWorkflowError


DEVELOPMENT_CBS_PROFILE_KEY = "development_cbs_profile"
DEVELOPMENT_CAPABILITY_PATTERN = r"^capability:[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}$"
_CAPABILITY_REF = re.compile(DEVELOPMENT_CAPABILITY_PATTERN)


def valid_development_capability_ref(value: Any) -> bool:
    return isinstance(value, str) and _CAPABILITY_REF.fullmatch(value) is not None


def ensure_development_cbs_schema(con: sqlite3.Connection) -> None:
    from adaos.services.application_registry_projection import execute_projection_schema

    execute_projection_schema(con, """
        CREATE TABLE IF NOT EXISTS development_cbs_project(
            project_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            source_digest TEXT NOT NULL,
            compiler_version TEXT NOT NULL,
            compilation_digest TEXT,
            status TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS development_cbs_requirement(
            project_id TEXT NOT NULL REFERENCES development_cbs_project(project_id) ON DELETE CASCADE,
            requirement_digest TEXT NOT NULL,
            requirement_ref TEXT NOT NULL,
            capability_ref TEXT NOT NULL,
            contract_range TEXT NOT NULL,
            PRIMARY KEY(project_id, requirement_digest)
        );
        CREATE INDEX IF NOT EXISTS development_cbs_requirement_by_capability
            ON development_cbs_requirement(capability_ref, project_id, requirement_digest);
        CREATE TABLE IF NOT EXISTS development_cbs_capability_cut(
            capability_ref TEXT PRIMARY KEY,
            revision TEXT NOT NULL
        );
    """)


def _touched_capabilities(con: sqlite3.Connection, project_id: str) -> set[str]:
    return {row[0] for row in con.execute(
        "SELECT capability_ref FROM development_cbs_requirement WHERE project_id=?", (project_id,),
    )}


def prune_development_cbs_projects(con: sqlite3.Connection, owned: set[str]) -> None:
    retired = {row[0] for row in con.execute("SELECT project_id FROM development_cbs_project")} - owned
    for project_id in retired:
        remove_development_cbs_project(con, project_id)


def _advance_capability_cuts(con: sqlite3.Connection, refs: set[str]) -> None:
    if not refs:
        return
    revision = uuid4().hex
    con.executemany("""
        INSERT INTO development_cbs_capability_cut(capability_ref, revision)
        SELECT ?, ? WHERE EXISTS(SELECT 1 FROM development_cbs_requirement WHERE capability_ref=?)
        ON CONFLICT(capability_ref) DO UPDATE SET revision=excluded.revision
    """, ((ref, revision, ref) for ref in sorted(refs)))
    con.executemany("""
        DELETE FROM development_cbs_capability_cut WHERE capability_ref=?
        AND NOT EXISTS(SELECT 1 FROM development_cbs_requirement WHERE capability_ref=?)
    """, ((ref, ref) for ref in sorted(refs)))


def put_development_cbs_project(
    con: sqlite3.Connection, project: Mapping[str, Any], *, source_id: str, source_digest: str,
) -> None:
    project_id = project["id"]
    previous = con.execute(
        "SELECT source_id, source_digest, compiler_version FROM development_cbs_project WHERE project_id=?",
        (project_id,),
    ).fetchone()
    if previous is not None and tuple(previous) == (source_id, source_digest, BUILDER_CBS_COMPILER_VERSION):
        return

    refs = _touched_capabilities(con, project_id)
    con.execute("DELETE FROM development_cbs_project WHERE project_id=?", (project_id,))
    status = "compiled"
    compilation_digest = None
    declarations = ()
    try:
        compilation = compile_project_cbs(project)
        declarations = tuple(compilation["requirements"])
        if not all(valid_development_capability_ref(item["capability_ref"]) for item in declarations):
            raise BuilderWorkflowError("Project declares a capability outside the registry address bounds")
        compilation_digest = compilation["compilation_digest"]
    except ProjectWithoutCBSRequirements:
        status = "empty"
    except (BuilderWorkflowError, CapabilityBindingStateContractError):
        status = "invalid"
        declarations = ()

    con.execute("INSERT INTO development_cbs_project VALUES(?, ?, ?, ?, ?, ?)", (
        project_id, source_id, source_digest, BUILDER_CBS_COMPILER_VERSION, compilation_digest, status,
    ))
    con.executemany("""
        INSERT INTO development_cbs_requirement(project_id, requirement_digest, requirement_ref, capability_ref, contract_range)
        VALUES(?, ?, ?, ?, ?)
    """, (
        (project_id, row["requirement_digest"], row["requirement_ref"], row["capability_ref"], row["contract_range"])
        for row in declarations
    ))
    refs.update(row["capability_ref"] for row in declarations)
    _advance_capability_cuts(con, refs)


def remove_development_cbs_project(con: sqlite3.Connection, project_id: str) -> None:
    refs = _touched_capabilities(con, project_id)
    con.execute("DELETE FROM development_cbs_project WHERE project_id=?", (project_id,))
    _advance_capability_cuts(con, refs)


@dataclass(frozen=True, slots=True)
class DevelopmentCBSPage:
    status: str
    revision: str | None = None
    requirements: tuple[dict[str, Any], ...] = ()
    has_more: bool = False


def read_development_cbs_page(
    con: sqlite3.Connection, *, project_id: str | None, capability_ref: str | None,
    source_id: str | None, source_digest: str | None, offset: int, limit: int,
) -> DevelopmentCBSPage:
    output = """SELECT r.project_id, d.source_digest, d.compilation_digest, r.requirement_digest,
                       r.requirement_ref, r.capability_ref, r.contract_range
                FROM development_cbs_requirement r
                JOIN development_cbs_project d USING(project_id)"""
    if project_id is not None:
        head = con.execute(
            """SELECT source_id, source_digest, compilation_digest, status FROM development_cbs_project
               WHERE project_id=? AND compiler_version=?""",
            (project_id, BUILDER_CBS_COMPILER_VERSION),
        ).fetchone()
        if head is None or (source_id, source_digest) != (head["source_id"], head["source_digest"]):
            return DevelopmentCBSPage("unavailable")
        if head["status"] == "invalid":
            return DevelopmentCBSPage("invalid")
        revision = canonical_payload_digest(dict(head))
        order = "WHERE r.project_id=? ORDER BY r.requirement_digest"
        identity = project_id
    else:
        head = con.execute(
            "SELECT revision FROM development_cbs_capability_cut WHERE capability_ref=?", (capability_ref,),
        ).fetchone()
        revision = head[0] if head is not None else "empty"
        order = "WHERE r.capability_ref=? ORDER BY r.project_id, r.requirement_digest"
        identity = capability_ref
    rows = con.execute(f"{output} {order} LIMIT ? OFFSET ?", (identity, limit + 1, offset)).fetchall()
    return DevelopmentCBSPage("ready", revision, tuple(dict(row) for row in rows[:limit]), len(rows) > limit)
