"""Current Application catalog headers in the existing APREG application_index.

Domain records are still authoritative. These compact headers prepare
filter/order/page membership before any release, operation, placement or
publisher model is expanded. Workspace-project compatibility is explicitly
merged after the aggregate sequence, preserving the existing SDK ordering.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import sqlite3
from typing import AbstractSet, Any, Callable, Mapping, Sequence

from adaos.domain.application_access import canonical_payload_digest
from adaos.services.application_registry_projection import (
    APPLICATION_STORE_RECORD_SOURCE_KIND,
    APPLICATION_STORE_SOURCE_KIND,
    DEVELOPMENT_PROJECT_SOURCE_KIND,
    WORKSPACE_PROJECT_SOURCE_KIND,
    _application_store_source_identity,
    execute_projection_schema,
)
from adaos.domain.application import RuntimeSelection, SelectedRuntimeEdition, utc_now
from .registry_changes import PUBLIC_CATALOG_MEMBERSHIP
from .runtime_channel import RuntimeChannelSnapshot


INSTALLED_RECENCY_INDEX = "application_index_installed_recent"
MARKETPLACE_RECENCY_INDEX = "application_index_marketplace_recent"
CATALOG_TITLE_INDEX = "application_index_catalog_title"
_VALID_APPLICATION_ROW = "a.source_kind=? AND a.validation_status='valid'"
_INSTALLED_CATALOG_MEMBER = "(a.installed=1 OR a.local_beta=1)"
# Only absolute dates from definitions contribute to the index. Legacy rows
# without a date sort last, including compatibility Workspace Projects.
_DEFINITION_RECENCY = """CASE WHEN json_valid(payload_json) THEN
    CASE WHEN json_extract(payload_json,'$.application.updated_at') GLOB '????-??-??*'
    THEN julianday(json_extract(payload_json,'$.application.updated_at')) END
END"""


@dataclass(frozen=True, slots=True)
class CatalogCandidates:
    application_ids: tuple[str, ...]
    workspace_projects: tuple[dict[str, Any], ...]
    local_publisher_definition: dict[str, Any] | None
    generation: int
    release_refs: tuple[tuple[str, str], ...] = ()
    release_summaries: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    epoch_id: str = ""
    change_epoch_id: str = ""
    change_sequence: int = 0
    record_order: tuple[str, ...] = ()
    workspace_project_generation: int | None = None
    card_change_sequence: int = 0
    workspace_project_journal_generation: int | None = None
    runtime_sources: CatalogRuntimeSources | None = None


@dataclass(frozen=True, slots=True)
class CatalogSummaryPage:
    """Current Application membership cut plus detached consumer models."""

    models: tuple[dict[str, Any], ...]
    epoch_id: str
    generation: int
    change_epoch_id: str = ""
    change_sequence: int = 0
    workspace_project_generation: int | None = None
    home_pin_digest: str | None = None
    card_change_sequence: int = 0
    workspace_project_journal_generation: int | None = None


@dataclass(frozen=True, slots=True)
class DesktopInstallationFact:
    application_id: str
    installed_release_digest: str
    revision: int
    status: str


@dataclass(frozen=True, slots=True)
class CatalogRuntimeSources:
    installations: tuple[DesktopInstallationFact, ...]
    channel_application_ids: tuple[str, ...]
    empty_channels: tuple[RuntimeChannelSnapshot, ...]


@dataclass(frozen=True, slots=True)
class DesktopLauncherBasis:
    """One prepared launcher cut, with only the addressed room placements."""
    installations: tuple[DesktopInstallationFact, ...]
    selections: tuple[RuntimeSelection, ...]
    selected_editions: tuple[SelectedRuntimeEdition, ...]
    channel_application_ids: tuple[str, ...]
    pending_application_ids: frozenset[str]
    cut: str


@dataclass(frozen=True, slots=True)
class DesktopInventory(DesktopLauncherBasis):
    """The same launcher basis with materialization catalog content."""
    definitions: dict[str, DesktopDefinitionFact]
    releases: dict[tuple[str, str], dict[str, Any]]
    workspace_projects: tuple[dict[str, Any], ...]
    development_projects: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class DesktopDefinitionFact:
    application_id: str
    legacy_project_id: str
    lifecycle: str
    entrypoints: tuple[dict[str, Any], ...]
    display: dict[str, Any]
    kind: str
    slug: str


@dataclass(frozen=True, slots=True)
class LifecycleDefinitionFact:
    application_id: str
    revision: int
    publisher_ref: str
    publisher: dict[str, Any]


@dataclass(frozen=True, slots=True)
class LifecycleDefinitionView:
    change_epoch_id: str
    sequence: int
    facts: tuple[LifecycleDefinitionFact, ...]


@dataclass(frozen=True, slots=True)
class LifecycleRuntimeCut:
    installations: tuple[DesktopInstallationFact, ...]
    pending_installations: frozenset[str]
    channel_application_ids: tuple[str, ...]
    empty_channels: tuple[RuntimeChannelSnapshot, ...]
    generation: int
    epoch_id: str | None
    publisher_channel_revisions: dict[str, int | None] | None = None
    pending_channel_sets: frozenset[str] = frozenset()
    publisher_channel_generation: int = 0


def lifecycle_definition_facts(
    con: sqlite3.Connection, *, application_ids: tuple[str, ...] | None = None,
) -> tuple[LifecycleDefinitionFact, ...]:
    """Prepared definition metadata for the periodic non-authorizing observer."""
    query = """SELECT application_id,definition_revision,
        json_extract(payload_json,'$.application.application_id'),
        json_extract(payload_json,'$.application.revision'),
        json_extract(payload_json,'$.application.publisher_ref'),
        json_extract(payload_json,'$.application.publisher')
        FROM application_index WHERE source_kind=? AND validation_status='valid'"""
    params = (APPLICATION_STORE_SOURCE_KIND,)
    if application_ids is not None:
        query += " AND application_id IN (SELECT value FROM json_each(?))"
        params += (json.dumps(application_ids),)
    result = []
    for row in con.execute(query + " ORDER BY application_id", params):
        app_id, revision, bound_id, bound_revision, publisher_ref, raw = tuple(row)
        if app_id != bound_id or type(revision) is not int or revision != bound_revision:
            raise ValueError("Lifecycle definition observation identity differs from owner header")
        publisher = json.loads(raw) if raw else {}
        if not isinstance(publisher, dict):
            raise ValueError("Lifecycle publisher observation is invalid")
        result.append(LifecycleDefinitionFact(app_id, revision, str(publisher_ref or ""), publisher))
    return tuple(result)


def ensure_catalog_schema(con: sqlite3.Connection) -> None:
    state_columns = {row[1] for row in con.execute("PRAGMA table_info(application_navigation_state)")}
    for name in ("desktop_generation", "desktop_dev_generation", "placement_generation"):
        if name not in state_columns:
            con.execute(f"ALTER TABLE application_navigation_state ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    columns = {row[1] for row in con.execute("PRAGMA table_info(application_index)")}
    for name, declaration in (
        ("legacy_project_id", "TEXT"),
        ("owner_application_id", "TEXT"),
        ("definition_revision", "INTEGER"),
        ("catalog_generation", "INTEGER NOT NULL DEFAULT 0"),
        ("title_folded", "TEXT NOT NULL DEFAULT ''"),
        ("description_folded", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in columns:
            con.execute(f"ALTER TABLE application_index ADD COLUMN {name} {declaration}")
    execute_projection_schema(con,
        """
        CREATE TABLE IF NOT EXISTS application_workspace_placement_generation(
            webspace_id TEXT PRIMARY KEY,
            generation INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS application_index_legacy_identity
            ON application_index(source_kind, legacy_project_id, application_id);
        CREATE INDEX IF NOT EXISTS application_index_managed_owner
            ON application_index(source_kind, owner_application_id, kind, application_id);
        CREATE INDEX IF NOT EXISTS application_index_catalog_channel
            ON application_index(source_kind, visibility, stable_release_digest, application_id);
        CREATE INDEX IF NOT EXISTS application_index_installed_catalog
            ON application_index(source_kind,application_id)
            WHERE installed=1 OR local_beta=1;
        """
    )
    # One profile migration, not a query-time traversal of manifests. Repeat
    # safely if the process stopped between ALTER and backfill.
    for row in con.execute(
        "SELECT source_kind,application_id,title,description,payload_json FROM application_index"
    ).fetchall():
        source_kind, app_id, title, description, raw = tuple(row)
        definition = {}
        if source_kind == APPLICATION_STORE_SOURCE_KIND:
            try:
                definition = json.loads(raw).get("application") or {}
            except (ValueError, AttributeError):
                pass  # the current owner rebuild replaces this legacy row
        update_header_columns(con, source_kind, app_id, title, description, definition=definition)
    execute_projection_schema(con,
        f"""
        CREATE INDEX IF NOT EXISTS {INSTALLED_RECENCY_INDEX}
            ON application_index(source_kind, {_DEFINITION_RECENCY} DESC, application_id)
            WHERE validation_status='valid' AND (installed=1 OR local_beta=1);
        CREATE INDEX IF NOT EXISTS {MARKETPLACE_RECENCY_INDEX}
            ON application_index(source_kind, {_DEFINITION_RECENCY} DESC, application_id)
            WHERE validation_status='valid' AND {PUBLIC_CATALOG_MEMBERSHIP};
        CREATE INDEX IF NOT EXISTS {CATALOG_TITLE_INDEX}
            ON application_index(source_kind, title_folded, application_id)
            WHERE validation_status='valid';
        """,
    )


def update_header_columns(
    con: sqlite3.Connection, source_kind: str, application_id: str,
    title: str, description: str, *, definition: Mapping[str, Any] | None = None,
) -> None:
    definition = definition or {}
    con.execute(
        """UPDATE application_index SET legacy_project_id=?,owner_application_id=?,
                  definition_revision=?,title_folded=?,description_folded=?
           WHERE source_kind=? AND application_id=?""",
        (
            definition.get("legacy_project_id") or application_id,
            definition.get("owner_application_id"),
            definition.get("revision"),
            str(title or "").casefold(), str(description or "").casefold(),
            source_kind, application_id,
        ),
    )


def _existing(con: sqlite3.Connection, application_id: str) -> dict[str, Any] | None:
    row = con.execute(
        """SELECT payload_json FROM application_index WHERE source_kind=? AND application_id=?""",
        (APPLICATION_STORE_SOURCE_KIND, application_id),
    ).fetchone()
    return json.loads(row[0]) if row is not None else None


def write_catalog_header(
    registry, con: sqlite3.Connection, definition: Mapping[str, Any], *,
    installation: Mapping[str, Any] | None = None,
    selections: Sequence[Mapping[str, Any]] = (),
    selected_edition: Mapping[str, Any] | None = None,
    edition_revision: int = 0,
    placements_revision: int = 0,
    channels: Mapping[str, Any] | None = None,
    catalog_cleared: bool = False,
    verify_existing: bool = False,
    prior_headers: Mapping[str, tuple[str | None, ...]] | None = None,
) -> bool:
    """Apply current owner facts and report whether the header changed."""
    from .store import application_definition_record_path

    application_id = str(definition["application_id"])
    if installation is not None and installation.get("status") == "removed":
        installation = None
    display = definition.get("display") or {}
    channel_values = channels or {}
    payload = {
        "schema": "adaos.application.registry_application_summary.v1",
        "source_kind": APPLICATION_STORE_SOURCE_KIND,
        "application_id": application_id,
        "source_ref": f"application:{application_id}",
        "legacy_project_id": definition.get("legacy_project_id"),
        "kind": definition.get("kind") or "application",
        "owner_application_id": definition.get("owner_application_id"),
        "publisher_ref": definition.get("publisher_ref"),
        "title": str(display.get("title") or application_id),
        "description": str(display.get("summary") or ""),
        "visibility": definition.get("visibility"),
        "lifecycle": definition.get("lifecycle"),
        "installed": installation is not None,
        "local_beta_active": bool(selected_edition and selected_edition.get("source") == "local_trial"),
        "release_digest": installation.get("installed_release_digest") if installation else None,
        "channels": {key: channel_values.get(key) for key in ("stable", "prerelease")},
        "application": dict(definition),
        "installation": dict(installation) if installation else None,
        "runtime_selections": sorted(selections, key=lambda item: item["webspace_id"]),
        "selected_edition": dict(selected_edition) if selected_edition else None,
        "edition_revision": edition_revision,
        "placements_revision": placements_revision,
        # Historical release payloads are not a catalog header dependency.
        "releases": [],
    }
    digest = canonical_payload_digest(payload)
    source_path = str(application_definition_record_path(registry.state_dir, application_id))
    source_id = _application_store_source_identity(application_id)
    if not catalog_cleared:
        if prior_headers is None:
            previous = con.execute(
                """SELECT a.payload_digest,a.source_id,s.source_path FROM application_index a
                   LEFT JOIN projection_source s ON s.source_id=a.source_id
                   WHERE a.source_kind=? AND a.application_id=?""",
                (APPLICATION_STORE_SOURCE_KIND, application_id),
            ).fetchone()
        else:
            previous = prior_headers.get(application_id)
        if previous is not None and tuple(previous) == (digest, source_id, source_path):
            if not verify_existing:
                return False
            try:
                if canonical_payload_digest(_existing(con, application_id)) == digest:
                    return False
            except (TypeError, ValueError):
                pass  # The verified native payload replaces a damaged header.
        con.execute(
            "DELETE FROM projection_source WHERE source_kind=? AND source_ref=? AND source_id!=?",
            (APPLICATION_STORE_RECORD_SOURCE_KIND, payload["source_ref"], source_id),
        )
    now = utc_now()
    registry._upsert_source(con, {
        "schema": "adaos.application.registry_projection_source.v1",
        "source_id": source_id, "source_kind": APPLICATION_STORE_RECORD_SOURCE_KIND,
        "source_ref": payload["source_ref"], "source_path": source_path,
        "content_digest": digest, "parse_status": "parsed", "validation_status": "valid",
        "observed_at": now, "validated_at": now, "payload_digest": digest,
    })
    registry._insert_application_store_summary(con, payload, source_id=source_id, payload_digest=digest,
                                               index_search=not catalog_cleared)
    return True


def catalog_header_witnesses(con: sqlite3.Connection) -> dict[str, tuple[str | None, ...]]:
    """Read the existing header witnesses on the reconciliation transaction."""
    return {row[0]: row[1:] for row in con.execute("""
        SELECT a.application_id,a.payload_digest,a.source_id,s.source_path
        FROM application_index a LEFT JOIN projection_source s ON s.source_id=a.source_id
        WHERE a.source_kind=?
    """, (APPLICATION_STORE_SOURCE_KIND,))}


def update_catalog_definition(registry, con: sqlite3.Connection, application_id: str,
                              definition: Mapping[str, Any] | None, *, verify_existing: bool = False) -> bool:
    if definition is None:
        with registry._ignore_missing_fts(con):
            con.execute(
                """DELETE FROM application_index_fts WHERE rowid IN
                   (SELECT rowid FROM application_index WHERE source_kind=? AND application_id=?)""",
                (APPLICATION_STORE_SOURCE_KIND, application_id),
            )
        removed = con.execute("DELETE FROM application_index WHERE source_kind=? AND application_id=?",
                              (APPLICATION_STORE_SOURCE_KIND, application_id)).rowcount
        con.execute("DELETE FROM projection_source WHERE source_kind=? AND source_ref=?",
                    (APPLICATION_STORE_RECORD_SOURCE_KIND, f"application:{application_id}"))
        return bool(removed)
    previous = _existing(con, application_id) or {}
    return write_catalog_header(registry, con, definition, installation=previous.get("installation"),
                                selections=previous.get("runtime_selections") or (),
                                selected_edition=previous.get("selected_edition"),
                                edition_revision=previous.get("edition_revision", 0),
                                placements_revision=previous.get("placements_revision", 0),
                                channels=previous.get("channels"), verify_existing=verify_existing)


def update_catalog_fact(registry, con: sqlite3.Connection, application_id: str, fact: str, value: Any, *,
                        recover_definition: Callable[[], Mapping[str, Any] | None] | None = None) -> None:
    previous = _existing(con, application_id)
    if previous is None:
        # Older authority state has not been prepared yet. The explicit
        # initial reconciliation establishes full header coverage. In a
        # current profile a nonempty fact without its definition is instead
        # a dirty obligation, not a successfully observed absent Application.
        state = con.execute("SELECT ready FROM application_navigation_state WHERE singleton=1").fetchone()
        if not value or state is None or state[0] != 1:
            return
        definition = recover_definition() if recover_definition is not None else None
        if definition is None:
            from .registry_navigation import NavigationProjectionUnavailable

            raise NavigationProjectionUnavailable("catalog_definition_unresolved")
        previous = {"application": definition}
    previous[fact] = value
    write_catalog_header(registry, con, previous["application"], installation=previous.get("installation"),
                         selections=previous.get("runtime_selections") or (),
                         selected_edition=previous.get("selected_edition"),
                         edition_revision=previous.get("edition_revision", 0),
                         placements_revision=previous.get("placements_revision", 0),
                         channels=previous.get("channels"))


def update_catalog_selection(registry, con: sqlite3.Connection, snapshot: RuntimeChannelSnapshot) -> None:
    previous = _existing(con, snapshot.application_id)
    edition = snapshot.selected_edition
    if previous is None:
        state = con.execute("SELECT ready FROM application_navigation_state WHERE singleton=1").fetchone()
        if edition is not None and state is not None and state[0] == 1:
            from .registry_navigation import NavigationProjectionUnavailable
            raise NavigationProjectionUnavailable("catalog_definition_unresolved")
        return
    write_catalog_header(registry, con, previous["application"], installation=previous.get("installation"),
                         selections=[item.to_dict() for item in sorted(snapshot.placements, key=lambda item: item.webspace_id)],
                         selected_edition=edition.to_dict() if edition is not None else None,
                         edition_revision=snapshot.edition_revision,
                         placements_revision=snapshot.placements_revision,
                         channels=previous.get("channels"))


def clear_catalog_headers(registry, con: sqlite3.Connection) -> None:
    with registry._ignore_missing_fts(con):
        con.execute(
            """DELETE FROM application_index_fts WHERE rowid IN
               (SELECT rowid FROM application_index WHERE source_kind=?)""",
            (APPLICATION_STORE_SOURCE_KIND,),
        )
    con.execute("DELETE FROM application_index WHERE source_kind=?", (APPLICATION_STORE_SOURCE_KIND,))
    con.execute("DELETE FROM projection_source WHERE source_kind=?", (APPLICATION_STORE_RECORD_SOURCE_KIND,))


def prune_catalog_headers(registry, con: sqlite3.Connection, application_ids: AbstractSet[str]) -> None:
    prior = con.execute(
        "SELECT application_id FROM application_index WHERE source_kind=? ORDER BY application_id",
        (APPLICATION_STORE_SOURCE_KIND,),
    ).fetchall()
    for (application_id,) in prior:
        if application_id not in application_ids:
            update_catalog_definition(registry, con, application_id, None)


def index_catalog_search(registry, con: sqlite3.Connection, *,
                         source_kind: str = APPLICATION_STORE_SOURCE_KIND) -> None:
    """Materialize search rows for a cleared catalog in its rebuild transaction."""
    with registry._ignore_missing_fts(con):
        con.execute(
            """INSERT INTO application_index_fts(rowid, application_id, title, description, search_text)
               SELECT rowid, application_id, title, description, search_text FROM application_index WHERE source_kind=?""",
            (source_kind,),
        )


def _substring_clause(alias: str) -> str:
    # Python casefold is prepared at projection time. Preserve SDK substring
    # semantics (not SQL LIKE wildcard or token-only FTS semantics).
    return "(" + " OR ".join(
        f"instr(COALESCE({alias}.{column},''),?)>0"
        for column in ("application_id", "legacy_project_id", "title_folded", "description_folded")
    ) + ")"


def _unclaimed_workspace_project(owner_filters: str) -> str:
    # A fresh projection can plan an OR across the two keys as a full owner
    # scan for every Workspace row. Probe the primary key and legacy index.
    return f"""NOT EXISTS (SELECT 1 FROM application_index a WHERE {owner_filters}
                          AND a.application_id=w.application_id)
               AND NOT EXISTS (SELECT 1 FROM application_index a INDEXED BY application_index_legacy_identity
                               WHERE {owner_filters} AND a.legacy_project_id=w.application_id)"""


def _installed_catalog_rows(
    con: sqlite3.Connection, *, presentation: Mapping[str, Any],
    clause: str, args: Sequence[Any], unclaimed: str, claim_args: Sequence[Any],
    limit: int, offset: int, query: str,
) -> list[sqlite3.Row]:
    title = presentation["title"]
    recent: list[sqlite3.Row] = []
    updated_at = "NULL"
    if presentation["sort"] == "application":
        order_by = "candidate.title_folded, candidate.application_id"
    elif title or query:
        # A sparse search must test both kinds of rows. Merge it once.
        order_by = "candidate.updated_at DESC, candidate.application_id"
        updated_at = _DEFINITION_RECENCY
    else:
        # A dated Application precedes every Workspace Project. Finish a
        # page from the recency index before looking at the undated tail.
        dated = f"{clause} AND ({_DEFINITION_RECENCY}) IS NOT NULL AND (?='' OR instr(a.title_folded,?)>0)"
        recent = con.execute(
            f"""SELECT a.source_kind,a.application_id,a.payload_json
                FROM application_index a WHERE {dated}
                ORDER BY {_DEFINITION_RECENCY} DESC,a.application_id LIMIT ? OFFSET ?""",
            (*args, title, title, limit, offset),
        ).fetchall()
        if len(recent) == limit:
            return recent
        if offset > 0 and not recent:
            dated_count = con.execute(
                f"SELECT COUNT(*) FROM application_index a WHERE {dated}", (*args, title, title),
            ).fetchone()[0]
            offset -= dated_count
        else:
            offset = 0
        if limit > 0:
            limit -= len(recent)
        clause += f" AND ({_DEFINITION_RECENCY}) IS NULL"
        order_by = "candidate.application_id"

    tail = con.execute(
        f"""WITH matches AS (
            SELECT a.source_kind,a.application_id,a.title_folded,{updated_at} AS updated_at
            FROM application_index a WHERE {clause}
              AND (?='' OR instr(a.title_folded,?)>0)
            UNION ALL
            SELECT w.source_kind,w.application_id,w.title_folded,NULL
            FROM application_index w
            WHERE w.source_kind=? AND w.validation_status='valid' AND w.visibility!='hidden'
              AND (?='' OR instr(w.title_folded,?)>0)
              AND {unclaimed}
        ), selected AS (
            SELECT * FROM matches candidate
            ORDER BY {order_by} LIMIT ? OFFSET ?
        )
        SELECT candidate.source_kind,candidate.application_id,a.payload_json
        FROM selected candidate JOIN application_index a USING(source_kind,application_id)
        ORDER BY {order_by}""",
        (*args, title, title, WORKSPACE_PROJECT_SOURCE_KIND, title, title, *claim_args, limit, offset),
    ).fetchall()
    return recent + tail


def empty_runtime_channels(
    con: sqlite3.Connection, application_ids: tuple[str, ...] | None,
) -> tuple[RuntimeChannelSnapshot, ...]:
    scope = ("application_selected_edition_index e" if application_ids is None else
             "json_each(?) ids JOIN application_selected_edition_index e ON e.application_id=ids.value")
    params = () if application_ids is None else (json.dumps(application_ids),)
    return tuple(RuntimeChannelSnapshot(row[0], row[1], None, (), row[2]) for row in con.execute(
        f"""SELECT e.application_id,e.edition_revision,e.placements_revision FROM {scope}
            WHERE e.payload_json IS NULL AND e.transition_pending=0
              AND NOT EXISTS (SELECT 1 FROM application_navigation_intent n
                              WHERE n.application_id=e.application_id AND n.fact='selection')
            ORDER BY e.application_id""",
        params,
    ))


def catalog_candidates(
    con: sqlite3.Connection, *, generation: int, installed_only: bool,
    catalog_only: bool, available_only: bool, include_projects: bool,
    owner_application_id: str, query: str, offset: int, limit: int,
    local_publisher_ref: str,
    exact_application_id: str | None = None,
    exact_project_id: str | None = None,
    include_workspace_compatibility: bool = True,
    after_application_id: str | None = None,
    marketplace: Mapping[str, Any] | None = None,
    installed_presentation: Mapping[str, Any] | None = None,
    candidate_ids: tuple[str, ...] | None = None,
    include_release_summaries: bool = True,
    include_runtime_sources: bool = False,
) -> CatalogCandidates:
    """Page membership in SQL, then decode only requested compatibility rows."""
    if exact_application_id is not None and exact_project_id is not None:
        raise ValueError("catalog lookup cannot address both Application and Project")
    common = [_VALID_APPLICATION_ROW]
    common_args: list[Any] = [APPLICATION_STORE_SOURCE_KIND]
    if installed_only:
        common.append(_INSTALLED_CATALOG_MEMBER)
    unclaimed = _unclaimed_workspace_project(" AND ".join(common))
    claim_args = (*common_args, *common_args)
    where = list(common)
    args = list(common_args)
    if candidate_ids is not None:
        candidate_json = json.dumps(candidate_ids)
        where.append("a.application_id IN (SELECT value FROM json_each(?))")
        args.append(candidate_json)
    if exact_application_id is not None:
        where.append("a.application_id=?")
        args.append(exact_application_id)
    if after_application_id is not None:
        if include_workspace_compatibility or offset or exact_application_id is not None:
            raise ValueError("keyset anchor requires aggregate-only pagination")
        where.append("a.application_id>?")
        args.append(after_application_id)
    if owner_application_id:
        where.extend(("a.kind='project'", "a.owner_application_id=?"))
        args.append(owner_application_id)
    elif not include_projects:
        where.append("a.kind!='project'")
    if available_only:
        where.append("(a.installed=1 OR a.local_beta=1 OR (a.visibility='public' AND COALESCE(a.stable_release_digest,'')!=''))")
    if catalog_only:
        where.append(PUBLIC_CATALOG_MEMBERSHIP)
    if query:
        where.append(_substring_clause("a"))
        args.extend([query] * 4)
    order_by = "a.application_id"
    if marketplace is not None:
        if not catalog_only or after_application_id is not None:
            raise ValueError("Marketplace presentation requires the public catalog")
        if marketplace["title"]:
            where.append("instr(a.title_folded,?)>0")
            args.append(marketplace["title"])
        if marketplace["installed"] is True:
            where.append("(a.installed=1 OR a.local_beta=1)")
        elif marketplace["installed"] is False:
            where.append("a.installed=0 AND a.local_beta=0")
        order_by = (
            "a.title_folded, a.application_id" if marketplace["sort"] == "application"
            else f"{_DEFINITION_RECENCY} DESC, a.application_id"
        )
    clause = " AND ".join(where)
    projects: tuple[dict[str, Any], ...] = ()
    record_order: tuple[str, ...] = ()
    if installed_presentation is not None:
        if not installed_only or not include_workspace_compatibility or exact_application_id or exact_project_id:
            raise ValueError("Installed presentation requires the complete installed catalog")
        rows = _installed_catalog_rows(con, presentation=installed_presentation, clause=clause, args=args,
                                       unclaimed=unclaimed, claim_args=claim_args, limit=limit, offset=offset, query=query)
        record_order = tuple(identity for _, identity, _ in rows)
        application_rows = [(identity, raw) for source, identity, raw in rows if source == APPLICATION_STORE_SOURCE_KIND]
        projects = tuple(json.loads(raw) for source, _, raw in rows if source == WORKSPACE_PROJECT_SOURCE_KIND)
    else:
        candidate_payload = "a.payload_json" if include_release_summaries else "NULL"
        application_rows = () if exact_project_id is not None else con.execute(
            f"""SELECT a.application_id,{candidate_payload} FROM application_index a WHERE {clause}
                ORDER BY {order_by} LIMIT ? OFFSET ?""", (*args, limit, offset),
        ).fetchall()
    application_ids = tuple(row[0] for row in application_rows)
    # Prepare only the display references of the selected page, in its
    # current membership cut. Exact-id fallback remains available if an
    # immutable summary is not prepared. Never enumerate release history.
    release_refs = set()
    if include_release_summaries:
        for app_id, raw in application_rows:
            header = json.loads(raw)
            digests = set((header.get("channels") or {}).values())
            digests.add((header.get("installation") or {}).get("installed_release_digest"))
            digests.add((header.get("selected_edition") or {}).get("release_digest"))
            release_refs.update((app_id, str(digest)) for digest in digests if digest)
    runtime_sources = None
    if include_runtime_sources and application_ids:
        installations = installation_facts(con, application_ids=application_ids, include_removed=False)
        installed_ids = {item.application_id for item in installations}
        empty_channels = empty_runtime_channels(con, application_ids)
        archived_ids = {channel.application_id for channel in empty_channels} - installed_ids
        channel_ids = {row[0] for row in con.execute(
            """WITH ids(value) AS (SELECT value FROM json_each(?))
               SELECT e.application_id FROM ids
               JOIN application_selected_edition_index e ON e.application_id=ids.value
               UNION SELECT n.application_id FROM ids
               JOIN application_navigation_intent n ON n.application_id=ids.value AND n.fact='selection'""",
            (json.dumps(application_ids),),
        )}
        runtime_sources = CatalogRuntimeSources(
            installations=installations,
            channel_application_ids=tuple(sorted((channel_ids | installed_ids) - archived_ids)),
            empty_channels=tuple(channel for channel in empty_channels if channel.application_id in archived_ids),
        )
    local_definition = None
    # The historical compatibility sequence follows aggregate models, and
    # is excluded by the catalog or managed-project filter. The Installed
    # browser has already selected both source kinds in one order.
    if exact_project_id is not None and include_workspace_compatibility:
        row = con.execute(
            f"""SELECT w.payload_json FROM application_index w
                WHERE w.source_kind=? AND w.application_id=? AND w.validation_status='valid'
                  AND w.visibility!='hidden' AND {unclaimed} LIMIT 1""",
            (WORKSPACE_PROJECT_SOURCE_KIND, exact_project_id, *claim_args),
        ).fetchone()
        projects = (json.loads(row[0]),) if row is not None else ()
    elif candidate_ids is not None and include_workspace_compatibility:
        # A development operation names its Application. A legacy Workspace
        # row at that address remains eligible only when no native definition
        # claims it, including a definition outside this development set.
        projects = tuple(json.loads(row[0]) for row in con.execute(
            f"""SELECT w.payload_json FROM application_index w
                WHERE w.source_kind=? AND w.validation_status='valid' AND w.visibility!='hidden'
                  AND w.application_id IN (SELECT value FROM json_each(?)) AND {unclaimed}
                ORDER BY w.application_id COLLATE NOCASE""",
            (WORKSPACE_PROJECT_SOURCE_KIND, candidate_json, *claim_args),
        ))
    elif (installed_presentation is None and include_workspace_compatibility and len(application_ids) < limit and not catalog_only
            and not owner_application_id and exact_application_id is None and exact_project_id is None):
        aggregate_count = con.execute(
            f"SELECT count(*) FROM application_index a WHERE {clause}", args,
        ).fetchone()[0]
        compat_offset = max(0, offset - aggregate_count)
        compat_where = [unclaimed]
        compat_args = list(claim_args)
        if query:
            compat_where.append(_substring_clause("w"))
            compat_args.extend([query] * 4)
        projects = tuple(json.loads(row[0]) for row in con.execute(
            f"""WITH workspace_rows AS (
                   SELECT * FROM application_index WHERE source_kind=?
                     AND validation_status='valid' AND visibility!='hidden'
                   ORDER BY application_id COLLATE NOCASE LIMIT 5000
               )
               SELECT w.payload_json FROM workspace_rows w
               WHERE {" AND ".join(compat_where)}
               ORDER BY w.application_id COLLATE NOCASE LIMIT ? OFFSET ?""",
            (WORKSPACE_PROJECT_SOURCE_KIND, *compat_args, limit - len(application_ids), compat_offset),
        ))
    if projects and exact_project_id is None:
        row = con.execute(
            f"""SELECT a.payload_json FROM application_index a WHERE {" AND ".join(common)}
                 AND a.publisher_ref=? COLLATE NOCASE ORDER BY a.application_id LIMIT 1""",
            (*common_args, local_publisher_ref),
        ).fetchone()
        if row is not None:
            local_definition = json.loads(row[0]).get("application")
    return CatalogCandidates(application_ids, projects, local_definition, generation,
                             tuple(sorted(release_refs)), record_order=record_order, runtime_sources=runtime_sources)


def desktop_projection_pending(con: sqlite3.Connection, application_id: str | None = None, *,
                               webspace_id: str = "") -> bool:
    """An unrelated unpublished definition/release is not a launcher change."""
    scope = "i.application_id=? AND " if application_id is not None else ""
    params = (application_id,) if application_id is not None else ()
    return con.execute(
        f"""SELECT 1 FROM application_navigation_intent i
           WHERE {scope}(i.fact='installation'
              OR (i.fact='selection' AND NOT EXISTS (
                  SELECT 1 FROM application_navigation_dirty_ref d
                  WHERE d.application_id=i.application_id AND d.fact=i.fact AND d.view='placement_only'
                    AND ?<>'' AND d.presentation_ref<>?))
              OR (i.fact IN ('definition','channels') AND (
                  EXISTS(SELECT 1 FROM application_installation_index a WHERE a.application_id=i.application_id)
                  OR EXISTS(SELECT 1 FROM application_selected_release_index s WHERE s.application_id=i.application_id)))
              OR (i.fact LIKE 'release:%' AND (
                  EXISTS(SELECT 1 FROM application_installation_index a WHERE a.application_id=i.application_id
                         AND i.fact='release:'||a.release_digest)
                  OR EXISTS(SELECT 1 FROM application_selected_release_index s WHERE s.application_id=i.application_id
                         AND i.fact='release:'||s.release_digest))))
           LIMIT 1""", (*params, webspace_id, webspace_id),
    ).fetchone() is not None


def workspace_selection_records(
    con: sqlite3.Connection, webspace_id: str, *, known_editions: Mapping[str, SelectedRuntimeEdition] | None = None,
    application_id: str | None = None,
) -> tuple[RuntimeSelection, ...]:
    """Hydrate only the matching row from each addressed current channel."""
    from .registry_navigation import NavigationProjectionUnavailable
    result = []
    seen: set[str] = set()
    # The placement relation carries its actual payload, not an index into
    # the entire channel's aggregate JSON. Both the SQL and domain read are
    # scoped to one Workspace.
    scope = " AND p.application_id=?" if application_id is not None else ""
    params = (webspace_id, application_id) if application_id is not None else (webspace_id,)
    for row in con.execute(f"""SELECT p.application_id,p.webspace_id AS placement_webspace_id,
        p.revision AS placement_revision,p.payload_json AS placement_json,s.release_digest,
        e.edition_revision,e.payload_json AS edition_json
        FROM application_selected_placement_index p
        LEFT JOIN application_selected_release_index s ON s.application_id=p.application_id
        LEFT JOIN application_selected_edition_index e ON e.application_id=p.application_id
        WHERE p.webspace_id=?{scope} ORDER BY p.application_id""", params):
        edition = (selected_edition_from_row(row) if known_editions is None
                   else known_editions.get(row["application_id"]))
        if edition is None or (edition.release_digest, edition.revision) != (row["release_digest"], row["edition_revision"]):
            raise NavigationProjectionUnavailable("workspace_selection_projection_inconsistent")
        value = selected_placement_from_row(row, edition)
        if value.application_id in seen or value.webspace_id != webspace_id:
            raise NavigationProjectionUnavailable("workspace_selection_projection_inconsistent")
        seen.add(value.application_id)
        result.append(value)
    return tuple(result)


def selected_edition_from_row(row: sqlite3.Row) -> SelectedRuntimeEdition:
    """Validate the derived header against the addressed release relation."""
    from .registry_navigation import NavigationProjectionUnavailable

    if row["edition_json"] is None:
        raise NavigationProjectionUnavailable("selected_edition_projection_incomplete")
    try:
        edition = SelectedRuntimeEdition.from_mapping(json.loads(row["edition_json"]))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise NavigationProjectionUnavailable("selected_edition_projection_invalid") from exc
    if (edition.application_id != row["application_id"] or edition.release_digest != row["release_digest"]
            or edition.revision != row["edition_revision"]):
        raise NavigationProjectionUnavailable("selected_edition_projection_inconsistent")
    return edition


def selected_placement_from_row(row: sqlite3.Row, edition: SelectedRuntimeEdition) -> RuntimeSelection:
    """Check the addressed row and its exact logical owner, not a grant."""
    from .registry_navigation import NavigationProjectionUnavailable

    if row["placement_json"] is None:
        raise NavigationProjectionUnavailable("selected_placement_projection_incomplete")
    try:
        value = RuntimeSelection.from_mapping(json.loads(row["placement_json"]))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise NavigationProjectionUnavailable("selected_placement_projection_invalid") from exc
    if (value.application_id != row["application_id"]
            or value.webspace_id != row["placement_webspace_id"]
            or value.revision != row["placement_revision"]
            or not edition.matches(value)):
        raise NavigationProjectionUnavailable("selected_placement_projection_inconsistent")
    return value


def _desktop_definitions(con: sqlite3.Connection, application_ids: set[str]) -> dict[str, DesktopDefinitionFact]:
    result = {}
    identities = tuple(sorted(application_ids))
    for start in range(0, len(identities), 500):
        batch = identities[start:start + 500]
        for row in con.execute("""SELECT application_id,legacy_project_id,definition_revision,
            json_extract(payload_json,'$.application.application_id') AS bound_id,
            json_extract(payload_json,'$.application.revision') AS bound_revision,
            json_extract(payload_json,'$.application.slug') AS slug,
            json_extract(payload_json,'$.application.lifecycle') AS lifecycle,
            json_extract(payload_json,'$.application.kind') AS kind,
            json_extract(payload_json,'$.application.entrypoints') AS entrypoints,
            json_extract(payload_json,'$.application.display.title') AS title,
            json_extract(payload_json,'$.application.display.icon') AS icon
            FROM application_index WHERE source_kind=? AND validation_status='valid'
            AND application_id IN (""" + ",".join("?" for _ in batch) + ")",
            (APPLICATION_STORE_SOURCE_KIND, *batch)):
            if (row["application_id"] != row["bound_id"]
                    or type(row["definition_revision"]) is not int
                    or row["definition_revision"] != row["bound_revision"]
                    or not isinstance(row["lifecycle"], str) or not row["lifecycle"]):
                raise ValueError("desktop definition identity differs from current header")
            entries = json.loads(row["entrypoints"] or "[]")
            if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                raise ValueError("invalid current desktop entrypoint declaration")
            result[row["application_id"]] = DesktopDefinitionFact(
                row["application_id"], str(row["legacy_project_id"] or row["application_id"]),
                row["lifecycle"], tuple(entries), {"title": row["title"], "icon": row["icon"]},
                str(row["kind"] or "application"), str(row["slug"] or row["application_id"]),
            )
    return result


def _desktop_releases(con: sqlite3.Connection, refs: set[tuple[str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
    from .release_interface import RELEASE_INTERFACE_COMPILER_VERSION
    result = {}
    identities = tuple(sorted(refs))
    for start in range(0, len(identities), 250):
        batch = identities[start:start + 250]
        placeholders = ",".join("(?,?)" for _ in batch)
        for row in con.execute(f"""WITH wanted(application_id,release_digest) AS (VALUES {placeholders})
            SELECT r.application_id,r.release_digest,r.descriptor_digest,r.source_record_digest,
                json_extract(r.payload_json,'$.application_id') AS bound_id,
                json_extract(r.payload_json,'$.release_digest') AS bound_release,
                json_extract(r.payload_json,'$.descriptor_digest') AS bound_descriptor,
                json_extract(r.payload_json,'$.source_record_digest') AS bound_source,
                json_extract(r.payload_json,'$.version') AS version,
                json_extract(r.payload_json,'$.entrypoint_status') AS entrypoint_status,
                json_extract(r.payload_json,'$.entrypoints') AS entrypoints,
                json_extract(r.payload_json,'$.desktop_launcher') AS launcher
            FROM wanted w JOIN application_release_interface r
              ON r.application_id=w.application_id AND r.release_digest=w.release_digest
            WHERE r.compiler_version=?""",
            (*(value for ref in batch for value in ref), RELEASE_INTERFACE_COMPILER_VERSION)):
            if (row["application_id"] != row["bound_id"] or row["release_digest"] != row["bound_release"]
                    or row["descriptor_digest"] != row["bound_descriptor"]
                    or row["source_record_digest"] != row["bound_source"]):
                raise ValueError("desktop release identity differs from prepared interface")
            launcher = json.loads(row["launcher"] or "null")
            entries = json.loads(row["entrypoints"] or "[]")
            if (not isinstance(launcher, dict) or not isinstance(entries, list)
                    or any(not isinstance(item, dict) for item in entries)
                    or not isinstance(launcher.get("scenario_components"), list)
                    or not isinstance(launcher.get("title"), str)
                    or not isinstance(launcher.get("icon"), str)
                    or row["entrypoint_status"] not in {"exact", "legacy", "invalid"}):
                raise ValueError("invalid prepared desktop release metadata")
            component_keys = []
            for component in launcher["scenario_components"]:
                if not isinstance(component, str) or not component.startswith("scenario:") or not component[9:]:
                    raise ValueError("invalid prepared desktop scenario membership")
                component_keys.append(("scenario", component[9:]))
            result[(row["application_id"], row["release_digest"])] = {
                "catalog": {"title": launcher.get("title"), "icon": launcher.get("icon")},
                "version": row["version"],
                "entrypoint_status": row["entrypoint_status"],
                "entrypoints": entries,
                "component_keys": tuple(component_keys),
            }
    return result


def installation_facts(
    con: sqlite3.Connection, *, application_id: str | None = None,
    application_ids: tuple[str, ...] | None = None, include_removed: bool = True,
    statuses: tuple[str, ...] | None = None,
) -> tuple[DesktopInstallationFact, ...]:
    scope, params = "", ()
    if application_ids is not None:
        scope, params = " WHERE application_id IN (SELECT value FROM json_each(?))", (json.dumps(application_ids),)
    elif application_id is not None:
        scope, params = " WHERE application_id=?", (application_id,)
    if not include_removed:
        scope += (" AND " if scope else " WHERE ") + "status!='removed'"
    if statuses is not None:
        scope += (" AND " if scope else " WHERE ") + "status IN (SELECT value FROM json_each(?))"
        params += (json.dumps(statuses),)
    return tuple(DesktopInstallationFact(*row) for row in con.execute(
        f"SELECT application_id,release_digest,revision,status FROM application_installation_index{scope} ORDER BY application_id",
        params,
    ))


def installed_home_entries(con: sqlite3.Connection) -> tuple[dict[str, str], ...]:
    """Observe choices for a Desktop's Home setting in one prepared read."""
    from .presentation import HOME_INSTALLATION_STATUSES, installed_home_entry
    from .registry_navigation import NavigationProjectionUnavailable

    pending = con.execute(
        """SELECT 1 FROM application_navigation_intent n
           WHERE n.fact='installation' OR EXISTS (
               SELECT 1 FROM application_installation_index i
               WHERE i.application_id=n.application_id
                 AND i.status IN (SELECT value FROM json_each(?))
                 AND (n.fact='definition' OR n.fact='release:'||i.release_digest))
           LIMIT 1""", (json.dumps(HOME_INSTALLATION_STATUSES),),
    ).fetchone()
    if pending is not None:
        raise NavigationProjectionUnavailable("home_application_catalog_pending")

    installations = installation_facts(con, statuses=HOME_INSTALLATION_STATUSES)
    definitions = _desktop_definitions(con, {item.application_id for item in installations})
    releases = _desktop_releases(con, {
        (item.application_id, item.installed_release_digest) for item in installations
    })
    entries = []
    for installation in installations:
        app = definitions.get(installation.application_id)
        release = releases.get((installation.application_id, installation.installed_release_digest))
        if app is None or release is None:
            continue
        entry = installed_home_entry(app.application_id, app.display.get("title") or app.slug,
                                     app.entrypoints, release)
        if entry is not None:
            entries.append(entry)
    return tuple(entries)


def desktop_launcher_basis(
    con: sqlite3.Connection, *, space: str, webspace_id: str, cut: str,
    application_id: str | None = None,
) -> DesktopLauncherBasis:
    """Discover installed/selected launcher identities without catalog payloads."""
    params = (application_id,) if application_id is not None else ()
    edition_scope = " WHERE s.application_id=?" if params else ""
    pending_scope = " AND application_id=?" if params else ""
    installations = installation_facts(con, application_id=application_id)
    # Trial admission is Application-wide. Only an actual addressed placement
    # is decoded as RuntimeSelection; no representative room is needed.
    editions = tuple(selected_edition_from_row(row) for row in con.execute(f"""
        SELECT s.application_id,s.release_digest,e.edition_revision,e.payload_json AS edition_json
        FROM application_selected_release_index s LEFT JOIN application_selected_edition_index e
          ON e.application_id=s.application_id{edition_scope} ORDER BY s.application_id""", params))
    selections = (workspace_selection_records(con, webspace_id,
                   known_editions={item.application_id: item for item in editions},
                   application_id=application_id) if webspace_id else ())
    visible_editions = tuple(item for item in editions
                             if not webspace_id or (space != "dev" and item.source == "local_trial"))
    channel_ids = tuple(item.application_id for item in editions)
    pending = frozenset(row[0] for row in con.execute(
        f"SELECT application_id FROM application_selected_edition_index WHERE transition_pending=1{pending_scope}", params,
    ))
    return DesktopLauncherBasis(installations, selections, visible_editions, channel_ids, pending, cut)


def desktop_inventory(con: sqlite3.Connection, *, space: str, webspace_id: str, cut: str,
                      include_projects: bool = True) -> DesktopInventory:
    basis = desktop_launcher_basis(con, space=space, webspace_id=webspace_id, cut=cut)
    application_ids = ({item.application_id for item in basis.installations}
                       | {item.application_id for item in (*basis.selected_editions, *basis.selections)})
    refs = {(item.application_id, item.installed_release_digest) for item in basis.installations
            if item.status in {"active", "updating", "degraded"}}
    refs.update((item.application_id, item.release_digest) for item in (*basis.selected_editions, *basis.selections))
    workspace_projects = tuple(json.loads(row[0]) for row in con.execute(
        """SELECT payload_json FROM application_index WHERE source_kind=? AND validation_status='valid'
           AND visibility!='hidden' ORDER BY application_id COLLATE NOCASE LIMIT 5000""",
        (WORKSPACE_PROJECT_SOURCE_KIND,))) if include_projects else ()
    development_projects = tuple(json.loads(row[0]) for row in con.execute(
        """SELECT ai.payload_json FROM application_index ai LEFT JOIN projection_source ps ON ps.source_id=ai.source_id
           WHERE ai.source_kind=? AND ai.validation_status='valid'
           ORDER BY COALESCE(ps.mtime_ns,0) DESC,ai.application_id COLLATE NOCASE LIMIT 5000""",
        (DEVELOPMENT_PROJECT_SOURCE_KIND,))) if include_projects and space == "dev" else ()
    return DesktopInventory(basis.installations, basis.selections, basis.selected_editions,
                            basis.channel_application_ids, basis.pending_application_ids, basis.cut,
                            _desktop_definitions(con, application_ids), _desktop_releases(con, refs),
                            workspace_projects, development_projects)


def application_launcher_witness(con: sqlite3.Connection, application_id: str) -> tuple | None:
    """One owner's launcher-affecting facts, compared at its commit boundary."""
    from .release_interface import RELEASE_INTERFACE_COMPILER_VERSION

    installation = con.execute(
        "SELECT release_digest,revision,status FROM application_installation_index WHERE application_id=?",
        (application_id,),
    ).fetchone()
    selection = con.execute(
        "SELECT release_digest,selection_digest,entrypoint_status FROM application_selected_release_index WHERE application_id=?",
        (application_id,),
    ).fetchone()
    if installation is None and selection is None:
        return None
    transition = con.execute(
        "SELECT transition_pending FROM application_selected_edition_index WHERE application_id=?",
        (application_id,),
    ).fetchone()
    header = con.execute(
        "SELECT payload_digest FROM application_index WHERE source_kind=? AND application_id=?",
        (APPLICATION_STORE_SOURCE_KIND, application_id),
    ).fetchone()
    refs = {selection[0]} if selection is not None else set()
    if installation is not None and installation[2] == "active":
        refs.add(installation[0])
    descriptors = []
    for ref in sorted(refs):
        descriptor = con.execute(
            """SELECT descriptor_digest FROM application_release_interface
               WHERE application_id=? AND release_digest=? AND compiler_version=?""",
            (application_id, ref, RELEASE_INTERFACE_COMPILER_VERSION),
        ).fetchone()
        descriptors.append((ref, descriptor[0] if descriptor else None))
    return (tuple(installation) if installation else None, tuple(selection) if selection else None,
            header[0] if header else None, tuple(descriptors), bool(transition and transition[0]))


def advance_desktop_cut(con: sqlite3.Connection, *, development: bool = False) -> None:
    column = "desktop_dev_generation" if development else "desktop_generation"
    con.execute(f"UPDATE application_navigation_state SET {column}={column}+1 WHERE singleton=1")


def advance_workspace_placement_cut(con: sqlite3.Connection, webspace_id: str) -> None:
    con.execute("""UPDATE application_navigation_state
                   SET generation=generation+1,placement_generation=placement_generation+1 WHERE singleton=1""")
    con.execute("""INSERT INTO application_workspace_placement_generation VALUES(?,1)
                   ON CONFLICT(webspace_id) DO UPDATE SET generation=generation+1""", (webspace_id,))


def workspace_placement_generation(con: sqlite3.Connection, webspace_id: str) -> int:
    row = con.execute("SELECT generation FROM application_workspace_placement_generation WHERE webspace_id=?",
                      (webspace_id,)).fetchone()
    return int(row[0]) if row is not None else 0


def project_launcher_witness(con: sqlite3.Connection, source_kind: str, *,
                             application_ids: tuple[str, ...] | None = None) -> tuple[tuple[str, str], ...]:
    """Observe the affected projection rows in the owner's write transaction."""
    visibility = " AND visibility!='hidden'" if source_kind == WORKSPACE_PROJECT_SOURCE_KIND else ""
    scope = " AND application_id IN (SELECT value FROM json_each(?))" if application_ids is not None else ""
    params = (source_kind,) if application_ids is None else (source_kind, json.dumps(application_ids))
    return tuple((row[0], row[1]) for row in con.execute(
        "SELECT application_id,payload_digest FROM application_index "
        "WHERE source_kind=? AND validation_status='valid'" + visibility + scope + " ORDER BY application_id",
        params,
    ))


def installed_project_changes(con: sqlite3.Connection, *,
                              before: tuple[tuple[str, str], ...],
                              after: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str | None], ...]:
    """Return the exact changed and departed unclaimed Projects."""
    if before == after:
        return ()
    affected = sorted({identity for identity, _ in set(before).symmetric_difference(after)})
    unclaimed = _unclaimed_workspace_project(
        f"{_VALID_APPLICATION_ROW} AND {_INSTALLED_CATALOG_MEMBER}",
    )
    rows = con.execute(
        f"""WITH changed(application_id) AS (SELECT value FROM json_each(?))
            SELECT w.application_id,
                   CASE WHEN p.application_id IS NOT NULL
                   THEN COALESCE(json_extract(p.payload_json,'$.manifest_digest'),'legacy-unversioned') END
            FROM changed w LEFT JOIN application_index p
              ON p.source_kind=? AND p.application_id=w.application_id
                 AND p.validation_status='valid' AND p.visibility!='hidden'
            WHERE {unclaimed} ORDER BY w.application_id""",
        (json.dumps(affected), WORKSPACE_PROJECT_SOURCE_KIND, APPLICATION_STORE_SOURCE_KIND, APPLICATION_STORE_SOURCE_KIND),
    )
    return tuple((row[0], row[1]) for row in rows)


def installed_project_claim_changes(con: sqlite3.Connection, application_id: str, *,
                                    before: str | None, after: str | None) -> tuple[tuple[str, str | None], ...]:
    """Observe the compatibility rows newly covered or exposed by one Application."""
    previous = {application_id, before} if before is not None else set()
    current = {application_id, after} if after is not None else set()
    affected = sorted(previous ^ current)
    if not affected:
        return ()
    unclaimed = _unclaimed_workspace_project(
        f"{_VALID_APPLICATION_ROW} AND {_INSTALLED_CATALOG_MEMBER} AND a.application_id!=?",
    )
    rows = con.execute(
        f"""SELECT w.application_id,COALESCE(json_extract(w.payload_json,'$.manifest_digest'),'legacy-unversioned')
            FROM application_index w WHERE w.source_kind=? AND w.validation_status='valid' AND w.visibility!='hidden'
            AND w.application_id IN (SELECT value FROM json_each(?))
            AND {unclaimed} ORDER BY w.application_id""",
        (WORKSPACE_PROJECT_SOURCE_KIND, json.dumps(affected),
         APPLICATION_STORE_SOURCE_KIND, application_id, APPLICATION_STORE_SOURCE_KIND, application_id),
    )
    return tuple((identity, None if identity in current else digest) for identity, digest in rows)


def desktop_catalog_cut(state: sqlite3.Row, *, space: str, profile_version: int,
                        workspace_placement_cut: tuple[str, int] | None = None) -> str:
    """Owner-maintained launcher checkpoint; no repeated active-inventory scan."""
    return canonical_payload_digest({
        "profile": profile_version, "epoch": state["epoch_id"],
        "generation": state["desktop_generation"],
        "development_generation": state["desktop_dev_generation"] if space == "dev" else None,
        "placements": workspace_placement_cut if workspace_placement_cut is not None else state["placement_generation"],
    })
