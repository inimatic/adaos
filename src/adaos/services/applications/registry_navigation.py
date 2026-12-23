"""Addressed Application navigation facts in the existing APREG database.

The file ApplicationStore and each RuntimeChannel remain the authorities.
This profile holds derived identity/delivery/placement edges, exact immutable
release interfaces, compact catalog and latest-operation observations. The
ordinary prepared lookups do not enumerate source files, historical releases
or unrelated channel databases.

Owner lock order: the ApplicationStore mutation lock or the channel's
exclusive transaction comes first; APREG transactions are short and never
hold a registry write lock while acquiring an authority lock. A durable
addressed intent precedes an authority commit. Projection application and
intent removal share one APREG transaction. The latest intent for a fact
fences a delayed older application. Unsealed startup requires an explicit
authority rebuild; there is no hot-path repair scan.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
from collections import Counter, OrderedDict, defaultdict, deque
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import logging
from math import ceil
from pathlib import Path
import sqlite3
from threading import Lock
import time
from typing import Any, Callable, Iterable, Iterator, Literal, Mapping, Sequence, TYPE_CHECKING
import uuid

from adaos.domain.application import (
    APPLICATION_INSTALLATION_SCHEMA, APPLICATION_SCHEMA, Application, ApplicationInstallation,
    ApplicationOperation, ApplicationRelease, RuntimeSelection, SelectedRuntimeEdition, utc_now,
)
from adaos.domain.application_access import ApplicationAccessGrant, canonical_payload_digest
from adaos.ports.resource_registry import MAX_REGISTRY_CHANGE_BATCH_ITEMS
from adaos.services.artifact_pipeline.storage import atomic_json_file_identity, mutation_lock
from adaos.services.mutation_lock import MutationLockTimeout
from adaos.services.application_registry_projection import (
    APPLICATION_STORE_SOURCE_KIND,
    ApplicationRegistryProjection,
    ApplicationRegistryProjectionError,
    execute_projection_schema,
)
from .release_interface import (
    RELEASE_INTERFACE_COMPILER_VERSION,
    prepare_release_interface,
    prepared_release_summary_payload,
    valid_prepared_interface,
)
from .read_observation import observe_read, read_phase
from .runtime_channel import RuntimeChannelConflict, RuntimeChannelSnapshot, runtime_channel_record_key
from .registry_channel_set_sources import (
    ChannelSetSource, ensure_channel_set_source_schema, prepared_channel_set_sources,
    prune_channel_set_sources, publish_channel_set_sources,
)
from .registry_grants import (
    AccessGrantReference, AccessGrantReferenceCut, GrantReferenceSource, apply_grant_reference, ensure_grant_schema,
    grant_references, grant_references_by_application, prepared_grant_sources,
)
from .registry_owner_operations import (
    AUTHORING_COUNT_TRIGGERS,
    AUTHORING_SOURCE_INDEX,
    AUTHORING_UPDATED_INDEX,
    OWNER_OPERATION_FAMILIES,
    OperationSource,
    OwnerOperationQuery,
    PreparedOperationSource,
    advance_owner_operation,
    apply_owner_operation,
    authoring_development_states,
    ensure_owner_operations_schema,
    owner_for_family,
    owner_operation_candidates,
    owner_operation_family,
    owner_operation_ready,
    owner_operation_summary,
    prepared_operation_sources,
    reset_owner_operation_epoch,
)
from .registry_source_validation import (
    CURRENT_VALIDATION_REPORT_JOIN, ApplicationRecordFact, InstallationProjectionRecord, NativeSourceValidation,
)
from .registry_runtime_channel_sources import (
    RuntimeChannelCatalogPreparation, ensure_runtime_channel_source_schema, publish_runtime_channel_sources,
    reuse_runtime_channel_sources,
)

if TYPE_CHECKING:
    from .registry_catalog import DesktopInstallationFact, LifecycleDefinitionFact, LifecycleDefinitionView, LifecycleRuntimeCut
    from .store import ReleaseAccessDeclarations


_log = logging.getLogger("adaos.applications.registry_navigation")
NAVIGATION_PROFILE_VERSION = 22
_CATALOG_FACTS = ("definition", "installation", "selection", "channels")
_CARD_CATALOG_INTENTS = """ AND NOT EXISTS (
    SELECT 1 FROM application_navigation_dirty_ref d
    WHERE d.application_id=n.application_id AND d.fact=n.fact AND d.view='placement_only')"""
_NAVIGATION_WITNESS_META_KEY = "application_navigation.startup_witness.v1"
_NAVIGATION_PREPARATION_META_KEY = "application_navigation.preparation.v1"
_CACHEABLE_INTERFACE_LENGTH = 128 * 1024
_CACHEABLE_LARGE_INTERFACE_LENGTH = 4 * 1024 * 1024
_OWNER_OPERATION_PREPARATION_META_PREFIX = "application_navigation.owner_operations_preparation.v1:"
_UPSERT_SELECTED_EDITION = """INSERT INTO application_selected_edition_index(
    application_id,edition_revision,placements_revision,payload_json,transition_pending) VALUES(?,?,?,?,?)
    ON CONFLICT(application_id) DO UPDATE SET edition_revision=excluded.edition_revision,
    placements_revision=excluded.placements_revision,payload_json=excluded.payload_json,
    transition_pending=excluded.transition_pending"""
_WRITE_TIMEOUT_SEC = 1.0
_READ_TIMEOUT_SEC = 0.25
_LOOKUP_COUNTS: Counter[tuple[str, str, str]] = Counter()
_LOOKUP_LOCK = Lock()
_RECOVERY_TIMINGS: OrderedDict[tuple[str, str | None], deque[dict[str, Any]]] = OrderedDict()
_RECOVERY_TIMING_PROFILES = 32
_RECOVERY_TIMING_SAMPLES = 32


def record_application_inventory_fallback(state: Path, profile: str) -> None:
    db_path = str(ApplicationRegistryProjection(state).db_path)
    with _LOOKUP_LOCK:
        _LOOKUP_COUNTS[(db_path, profile, "unprepared_fallback")] += 1


class NavigationProjectionUnavailable(ApplicationRegistryProjectionError):
    """A current addressed read could not be proved."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(f"Application registry navigation unavailable: {reason_code}")


@dataclass(frozen=True, slots=True)
class NavigationIntent:
    application_id: str
    fact: str
    token: str
    placement_webspace_id: str | None = None


@dataclass(frozen=True, slots=True)
class InstallationCandidate:
    application_id: str
    release_digest: str
    revision: int


@dataclass(frozen=True, slots=True)
class PublisherDefinitionCandidate:
    application_id: str
    revision: int
    updated_at: str
    legacy_project_id: str
    title: str


@dataclass(frozen=True, slots=True)
class ComponentCandidates:
    selections: tuple[RuntimeSelection, ...]
    installations: tuple[InstallationCandidate, ...]
    generation: int
    epoch_id: str | None = None
    # Optional expansion for exact scenario Open. None means unrequested;
    # empty means the same owner cut contained no global selected channel.
    runtime_entrypoint_ids: tuple[str, ...] | None = None
    selected_editions: tuple[SelectedRuntimeEdition, ...] = ()
    component_ref: str = ""
    webspace_id: str = ""
    installed_compatibility: bool = True
    trial_only: bool = False
    include_placements: bool = True


@dataclass(frozen=True, slots=True)
class MaterializationReadCut:
    """One derived navigation/launcher observation, not an admission grant."""

    generation: int
    epoch_id: str | None
    desktop_cut: str
    shared_render_cut: str | None = None

    def same_identity(self, other: MaterializationReadCut) -> bool:
        return (self.generation, self.epoch_id, self.desktop_cut) == (
            other.generation, other.epoch_id, other.desktop_cut,
        )


@dataclass(frozen=True, slots=True)
class ScenarioOpenCandidateBatch:
    records: tuple[ComponentCandidates, ...]
    unavailable_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeliveryAuthorityCandidate:
    """Both current edition witnesses for one matching delivery relation."""

    application_id: str
    installed_digest: str | None
    installation_revision: int | None
    installation_status: str | None
    selected_digest: str | None
    selection_digest: str | None


@dataclass(frozen=True, slots=True)
class DeliveryCandidates:
    """Exact selected/installed delivery candidates; never a policy result."""

    authorities: tuple[DeliveryAuthorityCandidate, ...]
    membership_digest: str

    @property
    def application_ids(self) -> tuple[str, ...]:
        return tuple(item.application_id for item in self.authorities)


@dataclass(frozen=True, slots=True)
class InstalledApplicationImpactPage:
    epoch_id: str
    generation: int
    applications: tuple[dict[str, Any], ...]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _validate_interface_json(payload: str) -> bool:
    value = json.loads(payload)
    return isinstance(value, dict) and valid_prepared_interface(value)


_validate_identical_interface_json = lru_cache(maxsize=32)(_validate_interface_json)
_validate_large_identical_interface_json = lru_cache(maxsize=1)(_validate_interface_json)


def ensure_navigation_schema(con: sqlite3.Connection) -> None:
    """Add the navigation profile to APREG; no independent persistence root."""
    execute_projection_schema(con,
        """
        CREATE TABLE IF NOT EXISTS application_navigation_state(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            profile_version INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            ready INTEGER NOT NULL,
            epoch_id TEXT
        );
        CREATE TABLE IF NOT EXISTS application_navigation_intent(
            application_id TEXT NOT NULL,
            fact TEXT NOT NULL,
            token TEXT NOT NULL,
            started_at TEXT NOT NULL,
            last_attempt_at TEXT,
            PRIMARY KEY(application_id, fact)
        );
        CREATE TABLE IF NOT EXISTS application_navigation_dirty_ref(
            application_id TEXT NOT NULL,
            fact TEXT NOT NULL,
            view TEXT NOT NULL,
            presentation_ref TEXT NOT NULL,
            PRIMARY KEY(application_id, fact, view, presentation_ref),
            FOREIGN KEY(application_id, fact)
                REFERENCES application_navigation_intent(application_id, fact)
                ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS application_navigation_dirty_lookup
            ON application_navigation_dirty_ref(view, presentation_ref);
        CREATE INDEX IF NOT EXISTS application_navigation_intent_age
            ON application_navigation_intent(started_at, application_id, fact);
        CREATE INDEX IF NOT EXISTS application_navigation_intent_fact
            ON application_navigation_intent(fact, application_id);
        CREATE INDEX IF NOT EXISTS application_entrypoint_presentation
            ON application_entrypoint_index(source_kind, presentation_ref, application_id);
        CREATE TABLE IF NOT EXISTS application_release_interface(
            application_id TEXT NOT NULL,
            release_digest TEXT NOT NULL,
            compiler_version INTEGER NOT NULL,
            descriptor_digest TEXT NOT NULL,
            source_record_digest TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            source_mtime_ns INTEGER,
            source_ctime_ns INTEGER,
            source_size_bytes INTEGER,
            PRIMARY KEY(application_id, release_digest, compiler_version)
        );
        CREATE TABLE IF NOT EXISTS application_skill_package_interface(
            package_digest TEXT PRIMARY KEY,
            interface_schema TEXT NOT NULL,
            component_ref TEXT NOT NULL,
            package_version TEXT NOT NULL,
            package_manifest_digest TEXT NOT NULL,
            interface_digest TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS application_skill_tool_interface(
            package_digest TEXT NOT NULL REFERENCES application_skill_package_interface(package_digest) ON DELETE CASCADE,
            tool_name TEXT NOT NULL,
            tool_digest TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            logical_operation_json TEXT,
            PRIMARY KEY(package_digest,tool_name)
        );
        CREATE TABLE IF NOT EXISTS application_selected_release_index(
            application_id TEXT PRIMARY KEY,
            release_digest TEXT NOT NULL,
            selection_digest TEXT NOT NULL,
            entrypoint_status TEXT NOT NULL,
            selections_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS application_selected_edition_index(
            application_id TEXT PRIMARY KEY,
            edition_revision INTEGER NOT NULL,
            placements_revision INTEGER NOT NULL,
            payload_json TEXT,
            transition_pending INTEGER NOT NULL DEFAULT 0 CHECK(transition_pending IN (0,1))
        );
        CREATE TABLE IF NOT EXISTS application_selected_entrypoint_index(
            presentation_ref TEXT NOT NULL,
            application_id TEXT NOT NULL,
            release_digest TEXT NOT NULL,
            descriptor_digest TEXT NOT NULL,
            PRIMARY KEY(presentation_ref, application_id)
        );
        CREATE INDEX IF NOT EXISTS application_selected_entrypoint_owner
            ON application_selected_entrypoint_index(application_id);
        CREATE TABLE IF NOT EXISTS application_active_delivery_index(
            source TEXT NOT NULL,
            component_ref TEXT NOT NULL,
            application_id TEXT NOT NULL,
            relation TEXT NOT NULL,
            PRIMARY KEY(source, component_ref, application_id)
        );
        CREATE INDEX IF NOT EXISTS application_active_delivery_owner
            ON application_active_delivery_index(source, application_id);
        CREATE INDEX IF NOT EXISTS application_active_delivery_component
            ON application_active_delivery_index(component_ref, source, application_id);
        CREATE TABLE IF NOT EXISTS application_selected_placement_index(
            application_id TEXT NOT NULL,
            webspace_id TEXT NOT NULL,
            revision INTEGER NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY(application_id, webspace_id)
        );
        CREATE INDEX IF NOT EXISTS application_selected_placement_scope
            ON application_selected_placement_index(webspace_id, application_id);
        CREATE INDEX IF NOT EXISTS application_selected_release_status
            ON application_selected_release_index(entrypoint_status, application_id);
        CREATE TABLE IF NOT EXISTS application_installation_index(
            application_id TEXT PRIMARY KEY,
            release_digest TEXT NOT NULL,
            revision INTEGER NOT NULL,
            status TEXT NOT NULL,
            delivery_status TEXT NOT NULL DEFAULT 'unresolved'
        );
        CREATE TABLE IF NOT EXISTS application_installation_source(
            application_id TEXT PRIMARY KEY REFERENCES application_installation_index(application_id) ON DELETE CASCADE,
            content_digest TEXT NOT NULL,
            record_digest TEXT NOT NULL,
            witness TEXT NOT NULL
        );
        """
    )
    # The earlier component-only derived pilot is superseded by exact
    # component/dependency edges. Authority records are never affected.
    con.execute("DROP TABLE IF EXISTS application_selected_component_index")
    for table, columns in (
        ("application_navigation_state", (
            ("non_definition_generation", "INTEGER NOT NULL DEFAULT 0"),
            ("publisher_channels_ready", "INTEGER NOT NULL DEFAULT 0"),
            ("publisher_channel_generation", "INTEGER NOT NULL DEFAULT 0"),
        )),
        ("application_navigation_intent", (("last_attempt_at", "TEXT"),)),
        ("application_release_interface", (
            ("source_mtime_ns", "INTEGER"), ("source_ctime_ns", "INTEGER"),
            ("source_size_bytes", "INTEGER"),
        )),
        # A legacy header has no exact version witness. Keep its rows readable
        # for migration, but require preparation from the package before use.
        ("application_skill_package_interface", (("package_version", "TEXT NOT NULL DEFAULT ''"),)),
        ("application_skill_tool_interface", (("logical_operation_json", "TEXT"),)),
        ("application_installation_index", (("delivery_status", "TEXT NOT NULL DEFAULT 'unresolved'"),)),
        # Old rows are not publication-ready. The profile migration below
        # invalidates them until the ordinary native-owner rebuild finishes.
        ("application_selected_placement_index", (("payload_json", "TEXT"),)),
        ("application_selected_edition_index", (
            ("transition_pending", "INTEGER NOT NULL DEFAULT 0 CHECK(transition_pending IN (0,1))"),
        )),
    ):
        existing = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        for name, declaration in columns:
            if name not in existing:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
    con.execute(
        "CREATE INDEX IF NOT EXISTS application_installation_delivery_status "
        "ON application_installation_index(status,delivery_status,application_id)"
    )
    from .registry_catalog import ensure_catalog_schema
    from .registry_changes import ensure_change_schema
    from .registry_operations import ensure_operations_schema

    ensure_catalog_schema(con)
    ensure_operations_schema(con)
    ensure_owner_operations_schema(con)
    ensure_change_schema(con)
    ensure_grant_schema(con)
    ensure_channel_set_source_schema(con)
    ensure_runtime_channel_source_schema(con)
    if not con.execute("SELECT 1 FROM application_navigation_state WHERE singleton=1").fetchone():
        con.execute(
            """INSERT OR IGNORE INTO application_navigation_state(
                   singleton,profile_version,generation,ready,epoch_id
               ) VALUES(1, ?, 0, 0, NULL)""",
            (NAVIGATION_PROFILE_VERSION,),
        )
    else:
        migrated = con.execute(
            """UPDATE application_navigation_state
               SET profile_version=?,ready=0,generation=generation+1,
                   operations_ready=0,operation_generation=operation_generation+1,
                   access_generation=access_generation+1,publisher_channels_ready=0
               WHERE singleton=1 AND profile_version!=?""",
            (NAVIGATION_PROFILE_VERSION, NAVIGATION_PROFILE_VERSION),
        )
        if migrated.rowcount:
            reset_owner_operation_epoch(con)
            con.execute("DELETE FROM application_operation_source")


def navigation_schema_current(con: sqlite3.Connection) -> bool:
    from .registry_catalog import CATALOG_TITLE_INDEX, INSTALLED_RECENCY_INDEX, MARKETPLACE_RECENCY_INDEX

    try:
        row = con.execute(
            """SELECT profile_version, non_definition_generation,publisher_channels_ready,publisher_channel_generation,
                      (SELECT 1 FROM application_operation_source LIMIT 0),
                      (SELECT 1 FROM application_owner_operation_source LIMIT 0),
                      (SELECT 1 FROM application_authoring_operation_count LIMIT 0),
                      (SELECT 1 FROM application_access_grant_source LIMIT 0),
                      (SELECT package_version FROM application_skill_package_interface LIMIT 0),
                      (SELECT logical_operation_json FROM application_skill_tool_interface LIMIT 0),
                      (SELECT 1 FROM application_installation_source LIMIT 0),
                      (SELECT 1 FROM application_runtime_channel_source LIMIT 0),
                      (SELECT record_key FROM application_channel_set_source LIMIT 0),
                      (SELECT 1 FROM application_catalog_card_change_title LIMIT 0),
                      (SELECT 1 FROM application_catalog_card_change_project LIMIT 0)
               FROM application_navigation_state WHERE singleton=1
               AND (SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name IN (?,?,?,?,?))=5
               AND (SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name IN (?,?,?))=3""",
            (AUTHORING_UPDATED_INDEX, AUTHORING_SOURCE_INDEX, INSTALLED_RECENCY_INDEX, MARKETPLACE_RECENCY_INDEX,
             CATALOG_TITLE_INDEX, *AUTHORING_COUNT_TRIGGERS),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        # Older databases can have the current profile and indexes while
        # still requiring an additive source migration.
        if "no such table" in str(exc) or str(exc) in {
            "no such column: non_definition_generation", "no such column: publisher_channels_ready",
            "no such column: publisher_channel_generation", "no such column: record_key",
            "no such column: package_version", "no such column: logical_operation_json",
        }:
            return False
        raise
    return row is not None and row[0] == NAVIGATION_PROFILE_VERSION


def _definition_refs(application: Application | None) -> set[str]:
    return {
        str(entry["presentation_ref"])
        for entry in application.entrypoints
    } if application is not None else set()


def _interface_refs(descriptor: Mapping[str, Any] | None) -> set[str]:
    if descriptor is None:
        return set()
    return {str(item["presentation_ref"]) for item in descriptor["entrypoints"]}


def _component_refs(descriptor: Mapping[str, Any] | None) -> set[str]:
    return {str(item["component_ref"]) for item in descriptor["components"]} if descriptor is not None else set()


def _delivery_edges(descriptor: Mapping[str, Any] | None) -> dict[str, str]:
    if descriptor is None:
        return {}
    return {
        **{str(item["component_ref"]): "dependency" for item in descriptor["dependencies"]},
        **{str(item["component_ref"]): "component" for item in descriptor["components"]},
    }


class ApplicationNavigationProjection:
    def __init__(self, registry: ApplicationRegistryProjection) -> None:
        self.registry = registry

    def start_epoch(self, con: sqlite3.Connection, epoch_id: str, *, closed_epoch_id: str | None) -> None:
        previous = self._state(con)
        witness = self.registry._get_meta(con, _NAVIGATION_WITNESS_META_KEY)
        closed_profile = (closed_epoch_id is not None and previous["epoch_id"] == closed_epoch_id
                          and previous["ready"] == 1 and previous["profile_version"] == NAVIGATION_PROFILE_VERSION)
        if closed_profile:
            if not (isinstance(witness, dict) and witness.get("epoch_id") == closed_epoch_id
                    and witness.get("definition_validator_version") == APPLICATION_SCHEMA
                    and witness.get("compiler_version") == RELEASE_INTERFACE_COMPILER_VERSION):
                witness = {}
            else:
                source_changed = any(
                    type(witness.get(key)) is int and witness[key] != previous[key]
                    for key in ("placement_generation", "non_definition_generation", "access_generation")
                )
                if source_changed or witness.get("generation") != previous["generation"]:
                    # Preserve independent definition validation. A known
                    # native change goes directly to current owner reconciliation.
                    witness = {key: witness[key] for key in ("non_definition_digest", "release_refs") if key in witness}
                    if source_changed:
                        witness.pop("non_definition_digest", None)
            witness = {**witness, "epoch_id": epoch_id, "generation": previous["generation"] + 1,
                       "compiler_version": RELEASE_INTERFACE_COMPILER_VERSION}
        else:
            witness = None
        self.registry._set_meta(con, _NAVIGATION_WITNESS_META_KEY, witness)
        con.execute(
            """UPDATE application_navigation_state
               SET ready=0, epoch_id=?, generation=generation+1,
                   operations_ready=0, operation_generation=operation_generation+1,
                   access_generation=access_generation+1 WHERE singleton=1""",
            (epoch_id,),
        )
        reset_owner_operation_epoch(con, preserve_sources=closed_profile)
        if not closed_profile:
            con.execute("DELETE FROM application_operation_source")
            con.execute("DELETE FROM application_access_grant_source")
            con.execute("DELETE FROM application_runtime_channel_source")
            con.execute("DELETE FROM application_channel_set_source")

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        path = self.registry.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        con = None
        try:
            # Participate in the existing projection seal/repair barrier.
            # Readers stay on WAL; this lock never covers authority reads.
            with mutation_lock(self.registry.lock_path, timeout_s=_WRITE_TIMEOUT_SEC):
                self.registry._assert_no_snapshot_replacement()
                con = sqlite3.connect(path, timeout=_WRITE_TIMEOUT_SEC)
                con.row_factory = sqlite3.Row
                if not navigation_schema_current(con):
                    # Initialize through the existing projection schema owner.
                    con.close()
                    con = self.registry._connect()
                con.execute("PRAGMA foreign_keys=ON")
                con.execute("PRAGMA busy_timeout=1000")
                con.execute("PRAGMA synchronous=FULL")
                con.execute("BEGIN IMMEDIATE")
                try:
                    # Another process may legitimately mutate an authority
                    # while Core is stopped. Its previous graceful seal is
                    # then no longer evidence of an unchanged snapshot.
                    self.registry.invalidate_closed_epoch(con)
                    yield con
                    con.commit()
                except BaseException:
                    con.rollback()
                    raise
        except (sqlite3.DatabaseError, MutationLockTimeout) as exc:
            raise NavigationProjectionUnavailable("registry_write_failed") from exc
        finally:
            if con is not None:
                con.close()

    @contextmanager
    def _read_connection(self) -> Iterator[sqlite3.Connection | None]:
        path = self.registry.db_path
        try:
            with read_phase("apreg.sqlite_open", measure_thread_cpu=True):
                try:
                    connection = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True,
                                                 timeout=_READ_TIMEOUT_SEC)
                except sqlite3.OperationalError as exc:
                    # Preserve the unprepared case without a metadata probe on
                    # every successful addressed read. A present but unusable
                    # registry still fails the projection read.
                    code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF
                    if code != sqlite3.SQLITE_CANTOPEN or path.is_file():
                        raise
                    connection = None
            if connection is None:
                yield None
                return
            with closing(connection) as con:
                con.row_factory = sqlite3.Row
                yield con
        except sqlite3.DatabaseError as exc:
            raise NavigationProjectionUnavailable("registry_read_failed") from exc

    @staticmethod
    @contextmanager
    def _read_transaction(con: sqlite3.Connection | None) -> Iterator[sqlite3.Connection | None]:
        if con is None:
            yield None
            return
        with read_phase("apreg.sqlite_read", measure_thread_cpu=True):
            con.execute("BEGIN")
            try:
                exists = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_navigation_state'"
                ).fetchone()
                yield con if exists else None
            finally:
                con.rollback()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection | None]:
        with self._read_connection() as connection, self._read_transaction(connection) as current:
            yield current

    @staticmethod
    def _state(con: sqlite3.Connection) -> sqlite3.Row:
        row = con.execute("SELECT * FROM application_navigation_state WHERE singleton=1").fetchone()
        if row is None:
            raise NavigationProjectionUnavailable("state_missing")
        return row

    @staticmethod
    def _advance(con: sqlite3.Connection, fact: str, *, placement_webspace_id: str | None = None,
                 committed: bool = False) -> None:
        if placement_webspace_id is not None:
            from .registry_catalog import advance_workspace_placement_cut

            advance_workspace_placement_cut(con, placement_webspace_id)
            return
        # Operation status ticks change an operation observation cut, not
        # the membership/ordering of the Application catalog.
        family = owner_operation_family(fact)
        if family is not None:
            advance_owner_operation(con, family)
            return
        column = (
            "operation_generation" if fact.startswith("operation:")
            else "access_generation" if fact.startswith("grant:")
            else "generation"
        )
        assignment = f"{column}={column}+1"
        if committed and fact in {"installation", "selection", "channels"}:
            assignment += ",non_definition_generation=non_definition_generation+1"
        if fact == "channels":
            assignment += ",publisher_channel_generation=publisher_channel_generation+1"
        con.execute(f"UPDATE application_navigation_state SET {assignment} WHERE singleton=1")

    @staticmethod
    def _entrypoint_refs(con: sqlite3.Connection, application_id: str) -> set[str]:
        return {row[0] for row in con.execute(
            """SELECT presentation_ref FROM application_entrypoint_index
               WHERE source_kind=? AND application_id=? AND presentation_ref IS NOT NULL""",
            (APPLICATION_STORE_SOURCE_KIND, application_id),
        )}

    @staticmethod
    def _selected_refs(con: sqlite3.Connection, application_id: str) -> set[str]:
        return {row[0] for row in con.execute(
            "SELECT presentation_ref FROM application_selected_entrypoint_index WHERE application_id=?",
            (application_id,),
        )}

    def _begin(
        self, application_id: str, fact: str, *,
        definition_refs: set[str] | None = None, runtime_refs: set[str] | None = None,
        selected_components: set[str] | None = None, installed_components: set[str] | None = None,
        definition_relations: tuple[str | None, str | None, str | None] | None = None,
        delivery_refs: set[str] | None = None,
        access_subject_ref: str | None = None,
        placement_refs: set[str] | None = None,
        external_definition: bool = False,
    ) -> NavigationIntent:
        intent = NavigationIntent(application_id, fact, uuid.uuid4().hex)
        with self._write() as con:
            native_family = owner_operation_family(fact)
            if native_family:
                native_id = fact.split(":", 1)[1]
                previous = con.execute("""SELECT application_id FROM application_owner_operation_index
                    WHERE family=? AND operation_id=?""", (native_family, native_id)).fetchone()
                if previous is not None and previous[0] != application_id:
                    raise NavigationProjectionUnavailable("owner_operation_identity_mismatch")
            current = self._entrypoint_refs(con, application_id) if (
                definition_refs is not None or runtime_refs is not None) else set()
            # The old and proposed relevant reverse edges are dirty. A
            # different Application's unrelated entrypoints remain readable.
            affected: list[tuple[str, str]] = []
            if external_definition:
                affected.append(("external_definition", application_id))
            if access_subject_ref is not None:
                affected.append(("access_grant_subject", access_subject_ref))
            if placement_refs is not None:
                old_placements = {row[0] for row in con.execute(
                    "SELECT webspace_id FROM application_selected_placement_index WHERE application_id=?",
                    (application_id,),
                )}
                affected.extend(("placement", room) for room in old_placements | placement_refs)
                # An explicitly empty scope is not the absence of a scope
                # from a legacy writer. Never invent a placement sentinel.
                affected.append(("placement_scope", "explicit"))
            if definition_refs is not None:
                affected.extend(("definition", ref) for ref in current | definition_refs)
            if definition_relations is not None:
                previous_definition = con.execute(
                    """SELECT legacy_project_id,owner_application_id,publisher_ref FROM application_index
                       WHERE source_kind=? AND application_id=?""",
                    (APPLICATION_STORE_SOURCE_KIND, application_id),
                ).fetchone()
                old_values = tuple(previous_definition) if previous_definition is not None else (None, None, None)
                for view, old, new in zip(("legacy_project", "managed_owner", "definition_publisher"),
                                          old_values, definition_relations):
                    affected.extend((view, ref) for ref in {old, new} if ref)
            if runtime_refs is not None:
                affected.extend(
                    ("runtime", ref) for ref in
                    current | self._selected_refs(con, application_id) | runtime_refs
                )
            if selected_components is not None:
                old = {row[0] for row in con.execute(
                    """SELECT component_ref FROM application_active_delivery_index
                       WHERE source='selected' AND application_id=? AND relation='component'""",
                    (application_id,),
                )}
                affected.extend(("selected_component", ref) for ref in old | selected_components)
            if installed_components is not None:
                old = {row[0] for row in con.execute(
                    """SELECT component_ref FROM application_component_index
                       WHERE source_kind=? AND application_id=?""",
                    (APPLICATION_STORE_SOURCE_KIND, application_id),
                )}
                affected.extend(("installed_component", ref) for ref in old | installed_components)
            if delivery_refs is not None:
                previous_delivery = {row[0] for row in con.execute(
                    "SELECT component_ref FROM application_active_delivery_index WHERE application_id=?",
                    (application_id,),
                )}
                affected.extend(("delivery", ref) for ref in previous_delivery | delivery_refs)
            # Superseding a failed/crashed intent is safe only while preserving
            # its affected refs until the new authoritative witness is applied.
            previous = [(row["view"], row["presentation_ref"]) for row in con.execute(
                """SELECT view,presentation_ref FROM application_navigation_dirty_ref
                   WHERE application_id=? AND fact=?""", (application_id, fact)
            )]
            if (fact == "selection" and placement_refs is not None
                    and con.execute("SELECT 1 FROM application_navigation_intent WHERE application_id=? AND fact='selection'",
                                    (application_id,)).fetchone()
                    and not any(view in {"placement", "placement_scope"} for view, _ in previous)):
                # An unresolved pre-scoped obligation could have changed an
                # unknown room. Its global fence survives supersession.
                affected.append(("placement", "*"))
            if (definition_relations is not None
                    and not any(view == "definition_publisher" for view, _ in previous)
                    and con.execute("SELECT 1 FROM application_navigation_intent WHERE application_id=? AND fact='definition'",
                                    (application_id,)).fetchone()):
                # The earlier writer could have affected an unknown publisher.
                affected.append(("definition_publisher", "*"))
            self._record_intent(con, intent, affected + [(view, ref) for view, ref in previous
                                                         if view != "placement_only"])
        return intent

    def _record_intent(self, con: sqlite3.Connection, intent: NavigationIntent, scopes: Sequence[tuple[str, str]]) -> None:
        application_id, fact = intent.application_id, intent.fact
        con.execute("DELETE FROM application_navigation_intent WHERE application_id=? AND fact=?",
                    (application_id, fact))
        con.execute(
            "INSERT INTO application_navigation_intent(application_id,fact,token,started_at) VALUES(?,?,?,?)",
            (application_id, fact, intent.token, utc_now()))
        con.executemany("INSERT INTO application_navigation_dirty_ref VALUES(?,?,?,?)",
                        [(application_id, fact, view, ref) for view, ref in sorted(set(scopes))])
        self._advance(con, fact, placement_webspace_id=intent.placement_webspace_id)

    @staticmethod
    def _owns_intent(con: sqlite3.Connection, intent: NavigationIntent) -> bool:
        row = con.execute(
            "SELECT token FROM application_navigation_intent WHERE application_id=? AND fact=?",
            (intent.application_id, intent.fact),
        ).fetchone()
        return row is not None and row[0] == intent.token

    def _apply_addressed_fact(self, con: sqlite3.Connection, application_id: str, fact: str, apply, *,
                              placement_webspace_id: str | None = None) -> tuple[str, ...]:
        from .registry_catalog import advance_desktop_cut, application_launcher_witness, installed_project_claim_changes
        from .registry_changes import append_catalog_change, append_project_catalog_changes, catalog_header_witness

        launcher_fact = not fact.startswith(("operation:", "grant:")) and owner_operation_family(fact) is None
        shared_launcher = launcher_fact and placement_webspace_id is None
        launcher_before = application_launcher_witness(con, application_id) if shared_launcher else None
        catalog_before = catalog_header_witness(con, application_id) if launcher_fact else None
        apply(con)
        if shared_launcher and application_launcher_witness(con, application_id) != launcher_before:
            advance_desktop_cut(con)
        catalog_views = ()
        if launcher_fact:
            catalog_after = catalog_header_witness(con, application_id)
            catalog_views = append_catalog_change(con, application_id, catalog_before, catalog_after,
                                                  placement_only=placement_webspace_id is not None)
            if "installed" in catalog_views:
                previous_claim = ((catalog_before.legacy_project_id or application_id)
                                  if catalog_before is not None and catalog_before.installed else None)
                current_claim = ((catalog_after.legacy_project_id or application_id)
                                 if catalog_after is not None and catalog_after.installed else None)
                if previous_claim != current_claim:
                    append_project_catalog_changes(con, installed_project_claim_changes(
                        con, application_id, before=previous_claim, after=current_claim,
                    ))
        if fact in _CATALOG_FACTS:
            # Preserve a monotonic address even when the header returns to its former payload.
            con.execute("""UPDATE application_index SET catalog_generation=(
                SELECT generation+1 FROM application_navigation_state WHERE singleton=1
                ) WHERE source_kind=? AND application_id=?""", (APPLICATION_STORE_SOURCE_KIND, application_id))
        return catalog_views

    def _finish(self, intent: NavigationIntent, apply) -> bool:
        try:
            with self._write() as con:
                if not self._owns_intent(con, intent):
                    return False
                catalog_views = self._apply_addressed_fact(con, intent.application_id, intent.fact, apply,
                                                           placement_webspace_id=intent.placement_webspace_id)
                con.execute("DELETE FROM application_navigation_intent WHERE application_id=? AND fact=?",
                            (intent.application_id, intent.fact))
                self._advance(con, intent.fact, placement_webspace_id=intent.placement_webspace_id, committed=True)
        except Exception:
            # The caller has already durably committed its domain effect.
            # Never report it as a failed mutation or clear its dirty intent
            # just because a rebuildable observation could not be committed.
            _log.warning("Application registry projection pending app=%s fact=%s",
                         intent.application_id, intent.fact, exc_info=True)
            return False
        if catalog_views:
            from adaos.services.application_launcher_events import publish_application_catalog_changed

            publish_application_catalog_changed(self.registry.state_dir, catalog_views)
        if intent.fact == "channels":
            from adaos.services.application_launcher_events import publish_application_dashboard_changed

            publish_application_dashboard_changed(self.registry.state_dir, intent.application_id)
        return True

    def begin_definition(self, application_id: str, value: Application | None, *,
                         external_observation: bool = False) -> NavigationIntent:
        refs = _definition_refs(value)
        return self._begin(
            application_id, "definition", definition_refs=refs, runtime_refs=refs,
            definition_relations=(
                (value.legacy_project_id, value.owner_application_id, value.publisher_ref)
                if value else (None, None, None)
            ),
            external_definition=external_observation,
        )

    def _apply_definition(self, con: sqlite3.Connection, application_id: str,
                          payload: Mapping[str, Any] | None, *, update_catalog: bool = True,
                          source_bytes_digest: str | None = None, verify_existing: bool = False,
                          previous_entrypoints: tuple[tuple[Any, ...], ...] | None = None) -> bool:
        if payload is None:
            con.execute(
                "DELETE FROM application_entrypoint_index WHERE source_kind=? AND application_id=?",
                (APPLICATION_STORE_SOURCE_KIND, application_id),
            )
        else:
            record_digest = canonical_payload_digest(payload)
            self.registry._replace_application_store_entrypoints(
                con, payload, payload_digest=record_digest, previous=previous_entrypoints,
            )
            if source_bytes_digest is not None:
                source = self.current_record_validation_source(application_id, ApplicationRecordFact.DEFINITION)
                source.record(self.registry, con, status="valid", checked_digest=source_bytes_digest,
                              binding={"source_record_digest": record_digest, "revision": payload["revision"]})
        if update_catalog:
            from .registry_catalog import update_catalog_definition

            return update_catalog_definition(self.registry, con, application_id, payload, verify_existing=verify_existing)
        return False

    def finish_definition(self, intent: NavigationIntent, value: Application | None,
                          source_bytes_digest: str | None = None) -> bool:
        def apply(con):
            self._apply_definition(con, intent.application_id, value.to_dict() if value is not None else None,
                                   source_bytes_digest=source_bytes_digest)
            if value is None:
                source = self.current_record_validation_source(intent.application_id, ApplicationRecordFact.DEFINITION)
                source.record(self.registry, con, status="removed")
        return self._finish(intent, apply)

    def apply_discovered_definition(self, value: Application, source_bytes_digest: str, *, epoch_id: str | None) -> str:
        """Publish an already observed native creation in one projection transaction."""
        from adaos.services.application_launcher_events import publish_application_catalog_changed
        from .registry_catalog import _existing
        from .registry_definition_watch import native_record_digest

        application_id = value.application_id
        source = self.current_record_validation_source(application_id, ApplicationRecordFact.DEFINITION)

        def apply(con):
            self._apply_definition(con, application_id, value.to_dict(), source_bytes_digest=source_bytes_digest)

        with self._write() as con:
            state = self._current_state(con)
            if state is None or state["epoch_id"] != epoch_id:
                return "deferred"
            if (_existing(con, application_id) or {}).get("application") is not None:
                return "known"
            if con.execute("""SELECT 1 FROM application_navigation_intent
                WHERE application_id=? AND fact='definition'""", (application_id,)).fetchone():
                return "deferred"
            if native_record_digest(source.path) != source_bytes_digest:
                return "deferred"
            views = self._apply_addressed_fact(con, application_id, "definition", apply)
            self._advance(con, "definition", committed=True)
        if views:
            publish_application_catalog_changed(self.registry.state_dir, views)
        return "reconciled"

    def _recover_installation_definition(self, con: sqlite3.Connection, application_id: str) -> dict | None:
        """Settle a new definition at the installation address in the same cut."""
        from .registry_definition_watch import native_record_digest, read_discovered_definition
        from .store import ApplicationStore, ApplicationStoreError

        source = self.current_record_validation_source(application_id, ApplicationRecordFact.DEFINITION)
        if self._current_state(con) is None or source.read(con) is not None or con.execute(
            "SELECT 1 FROM application_navigation_intent WHERE application_id=? AND fact='definition'",
            (application_id,),
        ).fetchone():
            return None
        store = ApplicationStore(self.registry.state_dir)
        try:
            value, digest = read_discovered_definition(store, source.path)
            if self._definition_relation_ids(con, value.legacy_project_id, None):
                return None
            store._validate_application_relationships(value)
        except (OSError, ApplicationStoreError, KeyError, TypeError, ValueError):
            return None
        if native_record_digest(source.path) != digest:
            raise NavigationProjectionUnavailable("external_definition_changed_during_recovery")
        definition = value.to_dict()
        self._apply_definition(con, application_id, definition, source_bytes_digest=digest, update_catalog=False)
        return definition

    def begin_release(self, descriptor: Mapping[str, Any]) -> NavigationIntent:
        return self._begin(str(descriptor["application_id"]), "release:" + str(descriptor["release_digest"]),
                           runtime_refs=_interface_refs(descriptor), selected_components=_component_refs(descriptor),
                           delivery_refs=set(_delivery_edges(descriptor)))

    def _source_stamp(self, application_id: str, release_digest: str) -> tuple[int, int, int] | None:
        from .store import application_release_record_path

        try:
            stat = application_release_record_path(self.registry.state_dir, application_id, release_digest).stat()
        except OSError:
            return None
        return (int(stat.st_mtime_ns), int(stat.st_ctime_ns), int(stat.st_size))

    def _put_interface(self, con: sqlite3.Connection, descriptor: Mapping[str, Any]) -> None:
        if not valid_prepared_interface(descriptor):
            raise NavigationProjectionUnavailable("invalid_prepared_interface")
        app_id, release_digest = str(descriptor["application_id"]), str(descriptor["release_digest"])
        stamp = self._source_stamp(app_id, release_digest)
        if stamp is None:
            raise NavigationProjectionUnavailable("release_source_unavailable")
        payload = _json(descriptor)
        previous = con.execute(
            """SELECT descriptor_digest,source_record_digest,source_mtime_ns,source_ctime_ns,source_size_bytes,payload_json
               FROM application_release_interface WHERE application_id=? AND release_digest=? AND compiler_version=?""",
            (app_id, release_digest, RELEASE_INTERFACE_COMPILER_VERSION),
        ).fetchone()
        if previous is not None and tuple(previous) == (
            descriptor["descriptor_digest"], descriptor["source_record_digest"], *stamp, payload,
        ):
            return
        con.execute(
            """INSERT INTO application_release_interface(
                   application_id,release_digest,compiler_version,descriptor_digest,
                   source_record_digest,payload_json,source_mtime_ns,source_ctime_ns,source_size_bytes
               ) VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(application_id,release_digest,compiler_version) DO UPDATE SET
               descriptor_digest=excluded.descriptor_digest,
               source_record_digest=excluded.source_record_digest,payload_json=excluded.payload_json,
               source_mtime_ns=excluded.source_mtime_ns,source_ctime_ns=excluded.source_ctime_ns,
               source_size_bytes=excluded.source_size_bytes""",
            (
                descriptor["application_id"], descriptor["release_digest"],
                descriptor["compiler_version"], descriptor["descriptor_digest"],
                descriptor["source_record_digest"], payload, *stamp,
            ),
        )

    def _get_interface(self, con: sqlite3.Connection, application_id: str,
                       release_digest: str, *, current_source: bool) -> dict[str, Any] | None:
        row = con.execute(
            """SELECT payload_json,descriptor_digest,source_record_digest,source_mtime_ns,source_ctime_ns,source_size_bytes
               FROM application_release_interface
               WHERE application_id=? AND release_digest=? AND compiler_version=?""",
            (application_id, release_digest, RELEASE_INTERFACE_COMPILER_VERSION),
        ).fetchone()
        if row is None:
            return None
        payload = row["payload_json"]
        try:
            value = json.loads(payload)
            if isinstance(payload, str) and len(payload) <= _CACHEABLE_INTERFACE_LENGTH:
                verified = _validate_identical_interface_json(payload)
            elif isinstance(payload, str) and len(payload) <= _CACHEABLE_LARGE_INTERFACE_LENGTH:
                verified = _validate_large_identical_interface_json(payload)
            else:
                verified = isinstance(value, dict) and valid_prepared_interface(value)
        except (TypeError, ValueError) as exc:
            raise NavigationProjectionUnavailable("invalid_prepared_interface") from exc
        # Reused verification is for identical immutable JSON only. The row,
        # request identity, native source stamp and pending intent remain current.
        if (not verified
                or value.get("application_id") != application_id
                or value.get("release_digest") != release_digest
                or value.get("descriptor_digest") != row["descriptor_digest"]
                or value.get("source_record_digest") != row["source_record_digest"]):
            raise NavigationProjectionUnavailable("invalid_prepared_interface")
        if current_source:
            recorded_stamp = (row["source_mtime_ns"], row["source_ctime_ns"], row["source_size_bytes"])
            if self._source_stamp(application_id, release_digest) != recorded_stamp:
                return None
        return value

    def release_interface(
        self, application_id: str, release_digest: str, *,
        current_source: bool = False, require_ready: bool = False,
    ) -> dict[str, Any] | None:
        """Exact private declaration view, not a current authorization result."""
        with self._read() as con:
            if con is None:
                return None
            if require_ready and self._current_state(con) is None:
                return None
            return self._release_interface_in_cut(con, application_id, release_digest, current_source=current_source)

    def _release_interface_in_cut(self, con: sqlite3.Connection, application_id: str,
                                  release_digest: str, *, current_source: bool) -> dict[str, Any] | None:
        if con.execute(
            "SELECT 1 FROM application_navigation_intent WHERE application_id=? AND fact=?",
            (application_id, "release:" + release_digest),
        ).fetchone():
            raise NavigationProjectionUnavailable("release_projection_pending")
        return self._get_interface(con, application_id, release_digest, current_source=current_source)

    def skill_tool_interface(
        self, *, package_digest: str, component_ref: str, version: str,
        manifest_digest: str | None, tool_name: str,
    ) -> dict[str, Any] | None:
        from .release_tool_interfaces import SKILL_PACKAGE_INTERFACE_SCHEMA, read_logical_tool_operation, read_tool_interface

        with self._read() as con:
            if con is None or self._current_state(con) is None:
                return None
            row = con.execute(
                """SELECT p.interface_digest,p.package_manifest_digest,t.*
                   FROM application_skill_package_interface p
                   LEFT JOIN application_skill_tool_interface t ON t.package_digest=p.package_digest AND t.tool_name=?
                   WHERE p.package_digest=? AND p.interface_schema=? AND p.component_ref=? AND p.package_version=?""",
                (tool_name, package_digest, SKILL_PACKAGE_INTERFACE_SCHEMA, component_ref, version),
            ).fetchone()
        if row is None or (manifest_digest is not None and row["package_manifest_digest"] != manifest_digest):
            return None
        if row["payload_json"] is None:
            raise FileNotFoundError("Tool is absent from the exact Skill package")
        tool = read_tool_interface(row["payload_json"], row["interface_digest"], tool_name, row["tool_digest"])
        if tool is None:
            raise NavigationProjectionUnavailable("invalid_skill_tool_interface")
        # A pre-extension projection remains readable before its next write.
        logical = row["logical_operation_json"] if "logical_operation_json" in row.keys() else None
        if logical is not None and logical != "null":
            operation = read_logical_tool_operation(logical, row["tool_digest"])
            if operation is None:
                raise NavigationProjectionUnavailable("invalid_skill_logical_operation")
            tool["logical_operation"] = operation
        return {"package_manifest_digest": row["package_manifest_digest"],
                "package_interface_digest": row["interface_digest"], "tool_interface_digest": row["tool_digest"], **tool}

    def prepared_skill_package_digests(self, package_digests: tuple[str, ...]) -> frozenset[str]:
        from .release_tool_interfaces import SKILL_PACKAGE_INTERFACE_SCHEMA

        if not package_digests:
            return frozenset()
        with self._read() as con:
            if con is None:
                return frozenset()
            return frozenset(row[0] for row in con.execute(
                """SELECT p.package_digest FROM application_skill_package_interface p
                   WHERE p.interface_schema=? AND p.package_digest IN (SELECT value FROM json_each(?))
                     AND p.package_version != ''
                     AND NOT EXISTS (SELECT 1 FROM application_skill_tool_interface t
                                     WHERE t.package_digest=p.package_digest AND t.logical_operation_json IS NULL)""",
                (SKILL_PACKAGE_INTERFACE_SCHEMA, _json(package_digests)),
            ))

    def put_skill_package_interfaces(self, interfaces: Iterable[Mapping[str, Any]]) -> None:
        from .release_tool_interfaces import tool_interface_digest

        rows = []
        for value in interfaces:
            digest, interface_digest = value["package_digest"], value["interface_digest"]
            header = (digest, value["schema"], value["component_ref"], value["package_version"],
                      value["package_manifest_digest"], interface_digest)
            tools = []
            for name, tool in sorted(value["tools"].items()):
                declaration_digest = tool_interface_digest(interface_digest, name, tool)
                operation = value["logical_operations"].get(name)
                logical = None
                if operation:
                    logical = {"operation": operation, "digest": canonical_payload_digest([declaration_digest, operation])}
                tools.append((digest, name, declaration_digest, _json(tool), _json(logical)))
            rows.append((header, tools))
        if not rows:
            return
        with self._write() as con:
            for header, tools in rows:
                con.execute("DELETE FROM application_skill_package_interface WHERE package_digest=?", (header[0],))
                con.execute(
                    """INSERT INTO application_skill_package_interface(package_digest,interface_schema,
                         component_ref,package_version,package_manifest_digest,interface_digest) VALUES(?,?,?,?,?,?)""",
                    header,
                )
                con.executemany(
                    """INSERT INTO application_skill_tool_interface(package_digest,tool_name,tool_digest,payload_json,
                         logical_operation_json) VALUES(?,?,?,?,?)""",
                    tools,
                )

    def prepared_release_summary(self, application_id: str, release_digest: str) -> dict[str, Any] | None:
        """Exact display metadata; source stat is not admission integrity proof."""
        outcome = "exact_authority_fallback"
        try:
            descriptor = self.release_interface(application_id, release_digest,
                                                current_source=True, require_ready=True)
            if descriptor is None:
                return None
            outcome = "indexed"
            return prepared_release_summary_payload(descriptor)
        except (sqlite3.DatabaseError, ValueError, KeyError, NavigationProjectionUnavailable):
            # The compatible exact-id authority read may still be available.
            return None
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "release_summary", outcome)] += 1

    def prepared_release_access_declarations(
        self, application_id: str, release_digest: str, *, source_bytes_digest: str,
        source_record_digest: str | None = None, require_ready: bool = True,
    ) -> ReleaseAccessDeclarations | None:
        """Use the existing permission and role rows only for the freshly observed native bytes."""
        from adaos.domain.application_access import ApplicationPermissionProfile, normalize_application_roles
        from .store import ReleaseAccessDeclarations

        outcome = "exact_authority_fallback"
        try:
            with self._read() as con:
                if con is None or (require_ready and self._current_state(con) is None):
                    return None
                address = (APPLICATION_STORE_SOURCE_KIND, application_id, release_digest, release_digest, source_bytes_digest)
                profile_row = con.execute(
                    """SELECT permission_profile_digest,payload_json FROM application_permission_profile_index
                       WHERE source_kind=? AND application_id=? AND release_key=? AND release_digest=?
                         AND payload_digest=? AND validation_status='valid'""", address,
                ).fetchone()
                if profile_row is None:
                    return None
                descriptor = self._release_interface_in_cut(con, application_id, release_digest,
                                                            current_source=source_record_digest is not None)
                if (descriptor is None or profile_row["permission_profile_digest"] != descriptor["permission_profile_digest"]
                        or source_record_digest is not None and descriptor["source_record_digest"] != source_record_digest):
                    return None
                role_rows = con.execute(
                    """SELECT role_id,payload_json FROM application_role_index
                       WHERE source_kind=? AND application_id=? AND release_key=? AND release_digest=?
                         AND payload_digest=? ORDER BY role_id""", address,
                ).fetchall()
                if [row["role_id"] for row in role_rows] != descriptor["role_ids"]:
                    return None
            profile = ApplicationPermissionProfile.from_mapping(json.loads(profile_row["payload_json"]))
            roles = normalize_application_roles((json.loads(row["payload_json"]) for row in role_rows),
                                                known_permissions=profile.flat_permissions)
            if (profile.digest != descriptor["permission_profile_digest"]
                    or canonical_payload_digest([role.to_dict() for role in roles]) != descriptor["role_model_digest"]):
                return None
            outcome = "indexed"
            return ReleaseAccessDeclarations(profile, roles, descriptor["version"])
        except (sqlite3.DatabaseError, ValueError, TypeError, KeyError, NavigationProjectionUnavailable):
            return None
        finally:
            if require_ready:
                with _LOOKUP_LOCK:
                    _LOOKUP_COUNTS[(str(self.registry.db_path), "release_access_declarations", outcome)] += 1

    def _replace_selected_edges(self, con: sqlite3.Connection, application_id: str,
                                release_digest: str, descriptor: Mapping[str, Any] | None) -> None:
        mode = str(descriptor["entrypoint_status"]) if descriptor is not None else "unresolved"
        con.execute("DELETE FROM application_selected_entrypoint_index WHERE application_id=?",
                    (application_id,))
        self._replace_delivery_edges(con, "selected", application_id, descriptor)
        con.execute("UPDATE application_selected_release_index SET entrypoint_status=? WHERE application_id=?",
                    (mode, application_id))
        if descriptor is not None and mode in {"exact", "invalid"}:
            con.executemany(
                "INSERT INTO application_selected_entrypoint_index VALUES(?,?,?,?)",
                [(ref, application_id, release_digest, descriptor["descriptor_digest"])
                 for ref in sorted(_interface_refs(descriptor))],
            )
    @staticmethod
    def _replace_delivery_edges(con: sqlite3.Connection, source: str, application_id: str,
                                descriptor: Mapping[str, Any] | None) -> None:
        con.execute("DELETE FROM application_active_delivery_index WHERE source=? AND application_id=?",
                    (source, application_id))
        con.executemany(
            "INSERT INTO application_active_delivery_index VALUES(?,?,?,?)",
            [(source, ref, application_id, relation) for ref, relation in sorted(_delivery_edges(descriptor).items())],
        )

    def _refresh_referenced_delivery(self, con: sqlite3.Connection, application_id: str,
                                    release_digest: str, descriptor: Mapping[str, Any] | None) -> None:
        row = con.execute(
            "SELECT release_digest FROM application_selected_release_index WHERE application_id=?",
            (application_id,),
        ).fetchone()
        if row is not None and row[0] == release_digest:
            self._replace_selected_edges(con, application_id, release_digest, descriptor)
        installed = con.execute(
            "SELECT release_digest,status FROM application_installation_index WHERE application_id=?",
            (application_id,),
        ).fetchone()
        if installed is not None and installed[0] == release_digest:
            self._replace_delivery_edges(con, "installed", application_id,
                                         descriptor if installed[1] == "active" else None)
            con.execute(
                "UPDATE application_installation_index SET delivery_status=? WHERE application_id=?",
                ("inactive" if installed[1] != "active" else "ready" if descriptor is not None else "unresolved",
                 application_id),
            )

    def _apply_release(self, con: sqlite3.Connection, descriptor: Mapping[str, Any],
                       release: ApplicationRelease, source_bytes_digest: str) -> None:
        self._put_interface(con, descriptor)
        address = {"source_kind": APPLICATION_STORE_SOURCE_KIND, "application_id": release.application_id,
                   "release_digest": release.release_digest, "release_key": release.release_digest,
                   "payload_digest": source_bytes_digest}
        self.registry._insert_permission_profile(con, profile=release.permission_profile, **address)
        con.execute("DELETE FROM application_role_index WHERE source_kind=? AND application_id=? AND release_key=?",
                    (APPLICATION_STORE_SOURCE_KIND, release.application_id, release.release_digest))
        self.registry._insert_application_roles(con, roles=release.application_roles, **address)
        self._refresh_referenced_delivery(con, release.application_id, release.release_digest, descriptor)
        source = self.release_validation_source(release.application_id, release.release_digest)
        self._record_verified_release(con, source, source_bytes_digest, descriptor)

    def finish_release(self, intent: NavigationIntent, descriptor: Mapping[str, Any], *,
                       release: ApplicationRelease, source_bytes_digest: str) -> bool:
        return self._finish(intent, lambda con: self._apply_release(con, descriptor, release, source_bytes_digest))

    def release_validation_source(self, application_id: str, release_digest: str) -> NativeSourceValidation:
        from .store import application_release_record_path

        return NativeSourceValidation(
            "release", f"application:{application_id}/release:{release_digest}",
            application_release_record_path(self.registry.state_dir, application_id, release_digest),
            f"application_release:{RELEASE_INTERFACE_COMPILER_VERSION}",
            ("descriptor_digest", "permission_profile_digest"),
        )

    def current_record_validation_source(self, application_id: str, fact: ApplicationRecordFact) -> NativeSourceValidation:
        from .store import application_definition_record_path, application_installation_record_path

        resource_ref = f"application:{application_id}/{fact}"
        if fact == ApplicationRecordFact.DEFINITION:
            return NativeSourceValidation(fact, resource_ref,
                                          application_definition_record_path(self.registry.state_dir, application_id),
                                          APPLICATION_SCHEMA)
        return NativeSourceValidation(fact, resource_ref,
                                      application_installation_record_path(self.registry.state_dir, application_id),
                                      APPLICATION_INSTALLATION_SCHEMA, ("installed_release_digest",))

    def _reconciled_definition_sources(
        self, con: sqlite3.Connection, check_cancelled: Callable[[], None],
    ) -> dict[Path, tuple[str, dict[str, Any]]]:
        from .store import application_definition_record_path

        prepared = {}
        # Probe each catalog address through projection_source_ref. Starting
        # with validation rows can turn the join into a second catalog walk.
        for row in con.execute(
            f"""SELECT a.application_id,r.checked_digest,
                       json_extract(a.payload_json,'$.application') AS definition,
                       json_extract(s.payload_json,'$.last_known_good_binding.source_record_digest') AS record_digest,
                       json_extract(s.payload_json,'$.last_known_good_binding.revision') AS revision
                FROM application_index a CROSS JOIN projection_source s
                  ON s.source_kind='application_store_definition_record'
                 AND s.source_ref='application:'||a.application_id||'/definition'
                {CURRENT_VALIDATION_REPORT_JOIN}
                WHERE a.source_kind=? AND a.validation_status='valid' AND json_valid(a.payload_json)
                  AND r.status='valid' AND r.validator_version=? AND json_valid(s.payload_json)
                  AND r.checked_digest=r.last_known_good_digest
                  AND r.checked_digest=CASE WHEN json_valid(s.payload_json)
                       THEN json_extract(s.payload_json,'$.last_known_good_binding.source_bytes_digest') END""",
            (APPLICATION_STORE_SOURCE_KIND, APPLICATION_SCHEMA),
        ):
            check_cancelled()
            if row["definition"] is None:
                continue
            try:
                payload = json.loads(row["definition"])
            except (TypeError, ValueError):
                continue
            if (isinstance(payload, dict) and payload.get("schema") == APPLICATION_SCHEMA
                    and payload.get("application_id") == row["application_id"]
                    and payload.get("revision") == row["revision"]
                    and canonical_payload_digest(payload) == row["record_digest"]):
                path = application_definition_record_path(self.registry.state_dir, row["application_id"])
                prepared[path] = (row["checked_digest"].removeprefix("sha256:"), payload)
        return prepared

    def _reconciled_installation_sources(
        self, con: sqlite3.Connection, check_cancelled: Callable[[], None],
    ) -> dict[Path, tuple[str, InstallationProjectionRecord]]:
        from .store import application_installation_record_path

        prepared = {}
        for row in con.execute("""
            SELECT i.application_id,i.revision,i.release_digest,i.status,s.content_digest,s.record_digest,s.witness,
                   CASE WHEN i.status!='removed' THEN a.payload_json END AS catalog_json
            FROM application_installation_source s JOIN application_installation_index i USING(application_id)
            LEFT JOIN application_index a ON a.source_kind=? AND a.application_id=i.application_id
            WHERE i.status!='removed' OR i.delivery_status='inactive'
        """, (APPLICATION_STORE_SOURCE_KIND,)):
            check_cancelled()
            app_id = row["application_id"]
            digest = row["content_digest"]
            record_digest = row["record_digest"]
            if (type(row["revision"]) is not int
                    or not all(isinstance(value, str) for value in (app_id, digest, record_digest,
                                                                   row["release_digest"], row["status"]))):
                continue
            try:
                payload = None
                if row["status"] != "removed":
                    catalog = json.loads(row["catalog_json"])
                    payload = catalog.get("installation") if isinstance(catalog, dict) else None
                    if (not isinstance(payload, dict) or payload.get("schema") != APPLICATION_INSTALLATION_SCHEMA
                            or payload.get("application_id") != app_id or payload.get("revision") != row["revision"]
                            or payload.get("installed_release_digest") != row["release_digest"]
                            or payload.get("status") != row["status"] or canonical_payload_digest(payload) != record_digest):
                        continue
            except (TypeError, ValueError):
                continue
            record = InstallationProjectionRecord(
                app_id, row["release_digest"], row["revision"], row["status"], record_digest, payload, digest,
            )
            if record.source_witness == row["witness"]:
                path = application_installation_record_path(self.registry.state_dir, app_id)
                prepared[path] = (digest.removeprefix("sha256:"), record)
        return prepared

    def record_rejected_source(self, source: NativeSourceValidation, source_bytes_digest: str | None) -> None:
        with self._read() as con:
            existing = source.read(con) if con is not None else None
        status = "missing" if source_bytes_digest is None else "invalid"
        if existing is not None:
            if status == "missing" and existing["validation_status"] == "removed":
                return
            if (existing["validation_status"] == status and existing["checked_digest"] == source_bytes_digest
                    and existing["validator_version"] == source.validator_version):
                return
        with self._write() as con:
            source.record(self.registry, con, status=status, checked_digest=source_bytes_digest)

    def observe_source_validation(self, source: NativeSourceValidation,
                                  current_bytes_digest: str | None) -> dict[str, Any]:
        with self._read() as con:
            record = source.read(con) if con is not None else None
        return source.view(record, current_bytes_digest)

    def pending_external_definition(self, application_id: str) -> tuple[bool, dict[str, Any] | None]:
        from .registry_catalog import _existing

        with self._read() as con:
            if con is None or not con.execute(
                """SELECT 1 FROM application_navigation_dirty_ref
                   WHERE application_id=? AND fact='definition' AND view='external_definition'""",
                (application_id,),
            ).fetchone():
                return False, None
            return True, (_existing(con, application_id) or {}).get("application")

    def _record_verified_release(self, con: sqlite3.Connection, source: NativeSourceValidation,
                                 source_bytes_digest: str, descriptor: Mapping[str, Any]) -> bool:
        return source.record(self.registry, con, status="valid", checked_digest=source_bytes_digest, binding={
            "source_record_digest": descriptor["source_record_digest"],
            "descriptor_digest": descriptor["descriptor_digest"],
            "permission_profile_digest": descriptor["permission_profile_digest"],
        })

    def _reconciled_release_interface(self, con: sqlite3.Connection, release: ApplicationRelease,
                                      source_bytes_digest: str) -> dict[str, Any] | None:
        source = self.release_validation_source(release.application_id, release.release_digest)
        observed = source.view(source.read(con), source_bytes_digest)
        if observed["status"] != "current":
            return None
        try:
            descriptor = self._get_interface(con, release.application_id, release.release_digest, current_source=True)
        except NavigationProjectionUnavailable:
            return None
        binding = observed["last_known_good_binding"]
        if (descriptor is None or descriptor["source_record_digest"] != binding["source_record_digest"]
                or descriptor["descriptor_digest"] != binding["descriptor_digest"]
                or descriptor["permission_profile_digest"] != binding["permission_profile_digest"]
                or descriptor["permission_profile_digest"] != release.permission_profile_digest):
            return None
        return descriptor

    def retain_verified_release_validation(self, application_id: str, release_digest: str,
                                           source_bytes_digest: str) -> bool:
        source = self.release_validation_source(application_id, release_digest)
        existing = self.observe_source_validation(source, source_bytes_digest)
        if existing["status"] == "current":
            return False
        with self._write() as con:
            descriptor = self._release_interface_in_cut(con, application_id, release_digest, current_source=True)
            if descriptor is None:
                raise NavigationProjectionUnavailable("release_interface_unavailable")
            return self._record_verified_release(con, source, source_bytes_digest, descriptor)

    def prepare_selection_interface(
        self, snapshot: RuntimeChannelSnapshot,
    ) -> dict[str, Any] | None:
        edition = snapshot.selected_edition
        if edition is None:
            return None
        return self.prepare_release_reference(snapshot.application_id, edition.release_digest)

    def prepare_release_reference(self, application_id: str, release_digest: str) -> dict[str, Any] | None:
        try:
            existing = self.release_interface(application_id, release_digest, current_source=True)
        except NavigationProjectionUnavailable:
            existing = None
        if existing is not None:
            return existing
        # Upgrade/admission boundary for releases predating this compiler.
        # Do not inspect release history or substitute a mutable DEV release.
        from .store import ApplicationStore
        try:
            release = ApplicationStore(self.registry.state_dir).get_release(application_id, release_digest)
        except FileNotFoundError:
            # Legacy/synthetic unresolved selections remain candidates only;
            # the owning admission path still requires the exact release.
            return None
        return prepare_release_interface(release)

    def begin_selection(
        self, snapshot: RuntimeChannelSnapshot, descriptor: Mapping[str, Any] | None,
    ) -> NavigationIntent:
        presentations = _interface_refs(descriptor)
        components = _component_refs(descriptor)
        delivery = set(_delivery_edges(descriptor))
        if snapshot.selected_edition is not None and descriptor is None:
            # Missing exact authority has unknown component membership. It
            # must not be silently interpreted as an installed fallback.
            components.add("*")
            delivery.add("*")
            presentations.add("*")
        return self._begin(snapshot.application_id, "selection", runtime_refs=presentations,
                           selected_components=components, delivery_refs=delivery,
                           placement_refs={item.webspace_id for item in snapshot.placements})

    def begin_placement_change(self, prior: RuntimeChannelSnapshot, webspace_id: str) -> NavigationIntent | None:
        """Fence one placement when the prepared edition and complete prior cut agree."""
        edition = prior.selected_edition
        if edition is None or prior.legacy:
            return None
        intent = NavigationIntent(prior.application_id, "selection", uuid.uuid4().hex, placement_webspace_id=webspace_id)
        with self._write() as con:
            state = self._state(con)
            if state["ready"] != 1 or state["profile_version"] != NAVIGATION_PROFILE_VERSION or con.execute(
                "SELECT 1 FROM application_navigation_intent WHERE application_id=? AND fact='selection'",
                (prior.application_id,),
            ).fetchone():
                return None
            row = con.execute(
                """SELECT s.release_digest,s.selection_digest,e.edition_revision,e.placements_revision,
                          e.payload_json,e.transition_pending
                   FROM application_selected_edition_index e
                   JOIN application_selected_release_index s ON s.application_id=e.application_id
                   WHERE e.application_id=? AND s.entrypoint_status IN ('exact','legacy')""", (prior.application_id,),
            ).fetchone()
            if row is None or tuple(row) != (
                edition.release_digest, prior.observation_digest(), prior.edition_revision,
                prior.placements_revision, _json(edition.to_dict()), 0,
            ):
                return None
            self._record_intent(con, intent, [("placement", webspace_id), ("placement_only", webspace_id)])
        return intent

    def _apply_placement_change(self, con: sqlite3.Connection, snapshot: RuntimeChannelSnapshot, webspace_id: str) -> None:
        from .registry_catalog import update_catalog_selection

        application_id = snapshot.application_id
        placement = snapshot.placement(webspace_id)
        if placement is None:
            con.execute("DELETE FROM application_selected_placement_index WHERE application_id=? AND webspace_id=?",
                        (application_id, webspace_id))
        else:
            con.execute(
                """INSERT INTO application_selected_placement_index(application_id,webspace_id,revision,payload_json)
                   VALUES(?,?,?,?) ON CONFLICT(application_id,webspace_id)
                   DO UPDATE SET revision=excluded.revision,payload_json=excluded.payload_json""",
                (application_id, webspace_id, placement.revision, _json(placement.to_dict())),
            )
        con.execute("UPDATE application_selected_edition_index SET placements_revision=? WHERE application_id=?",
                    (snapshot.placements_revision, application_id))
        con.execute("UPDATE application_selected_release_index SET selection_digest=? WHERE application_id=?",
                    (snapshot.observation_digest(), application_id))
        update_catalog_selection(self.registry, con, snapshot)

    def _matches_placement_recovery(self, snapshot: RuntimeChannelSnapshot, webspace_id: str) -> bool:
        """Verify that the native cut either kept the prior state or changed only this placement."""
        if snapshot.legacy or snapshot.selected_edition is None:
            return False
        with self._read() as con:
            previous = con.execute(
                """SELECT s.selection_digest,e.placements_revision,p.payload_json
                   FROM application_selected_edition_index e
                   JOIN application_selected_release_index s ON s.application_id=e.application_id
                   LEFT JOIN application_selected_placement_index p
                     ON p.application_id=e.application_id AND p.webspace_id=?
                   WHERE e.application_id=? AND e.transition_pending=0""",
                (webspace_id, snapshot.application_id),
            ).fetchone() if con is not None else None
        if previous is None:
            return False
        prior_digest, prior_revision, prior_placement = previous
        if snapshot.placements_revision == prior_revision:
            return snapshot.observation_digest() == prior_digest
        if snapshot.placements_revision != prior_revision + 1:
            return False
        placements = tuple(item for item in snapshot.placements if item.webspace_id != webspace_id)
        try:
            if prior_placement is not None:
                placements += (RuntimeSelection.from_mapping(json.loads(prior_placement)),)
            prior = replace(snapshot, placements=placements, placements_revision=prior_revision,
                            placement_generations=None)
        except (RuntimeChannelConflict, TypeError, ValueError):
            return False
        return prior.observation_digest() == prior_digest

    @staticmethod
    def _reconcile_placement_rows(con: sqlite3.Connection, snapshot: RuntimeChannelSnapshot) -> None:
        """Reconcile the owner's exact set without rewriting unchanged rooms."""
        application_id = snapshot.application_id
        existing = {row["webspace_id"]: (row["revision"], row["payload_json"]) for row in con.execute(
            """SELECT webspace_id,revision,payload_json
               FROM application_selected_placement_index WHERE application_id=?""", (application_id,),
        )}
        desired = {item.webspace_id: (item.revision, _json(item.to_dict())) for item in snapshot.placements}
        con.executemany(
            "DELETE FROM application_selected_placement_index WHERE application_id=? AND webspace_id=?",
            [(application_id, room) for room in sorted(existing.keys() - desired.keys())],
        )
        con.executemany(
            """INSERT INTO application_selected_placement_index(
                   application_id,webspace_id,revision,payload_json) VALUES(?,?,?,?)
               ON CONFLICT(application_id,webspace_id) DO UPDATE SET
                   revision=excluded.revision,payload_json=excluded.payload_json""",
            [(application_id, room, *value) for room, value in sorted(desired.items())
             if existing.get(room) != value],
        )

    def _apply_selection(self, con: sqlite3.Connection, snapshot: RuntimeChannelSnapshot,
                         descriptor: Mapping[str, Any] | None, *, transition_pending: bool,
                         update_catalog: bool = True) -> None:
        application_id = snapshot.application_id
        edition = snapshot.selected_edition
        con.execute("DELETE FROM application_selected_entrypoint_index WHERE application_id=?",
                    (application_id,))
        con.execute("DELETE FROM application_selected_release_index WHERE application_id=?",
                    (application_id,))
        self._replace_delivery_edges(con, "selected", application_id, None)
        self._reconcile_placement_rows(con, snapshot)
        con.execute(_UPSERT_SELECTED_EDITION,
            (application_id, snapshot.edition_revision, snapshot.placements_revision,
             _json(edition.to_dict()) if edition is not None else None, int(transition_pending)))
        if update_catalog:
            from .registry_catalog import update_catalog_selection

            update_catalog_selection(self.registry, con, snapshot)
        if edition is None:
            return
        digest = edition.release_digest
        if descriptor is not None:
            if (descriptor["application_id"], descriptor["release_digest"]) != (application_id, digest):
                raise NavigationProjectionUnavailable("selection_interface_identity_mismatch")
            self._put_interface(con, descriptor)
        # A release import may have committed after selection preparation.
        # Apply the latest prepared exact descriptor in this transaction.
        current = self._get_interface(con, application_id, digest, current_source=True)
        # The complete owner-cut digest still covers every actual placement.
        # The former aggregate JSON column is a compatibility schema column,
        # not another placement payload. Store each row only in its addressed
        # placement relation.
        con.execute("INSERT INTO application_selected_release_index VALUES(?,?,?,?,?)",
                    (application_id, digest, snapshot.observation_digest(), "unresolved", "[]"))
        self._replace_selected_edges(con, application_id, digest, current)

    def finish_selection(self, intent: NavigationIntent, snapshot: RuntimeChannelSnapshot,
                         descriptor: Mapping[str, Any] | None, *, transition_pending: bool,
                         placement_webspace_id: str | None = None) -> None:
        if snapshot.application_id != intent.application_id:
            raise NavigationProjectionUnavailable("selection_authority_identity_mismatch")
        if intent.placement_webspace_id != placement_webspace_id:
            raise NavigationProjectionUnavailable("selection_placement_scope_mismatch")
        if placement_webspace_id is not None:
            self._finish(intent, lambda con: self._apply_placement_change(con, snapshot, placement_webspace_id))
            return
        self._finish(intent, lambda con: self._apply_selection(
            con, snapshot, descriptor, transition_pending=transition_pending,
        ))

    def runtime_channel_observation_status(self, snapshot: RuntimeChannelSnapshot | None, *, transition_pending: bool) -> str:
        """Compare a current native channel with the settled registry address."""
        if snapshot is None:
            return "unchanged"
        app_id = snapshot.application_id
        return self.runtime_channel_observation_statuses({app_id: snapshot}, {app_id} if transition_pending else set())[app_id]

    def runtime_channel_observation_statuses(
        self, snapshots: Mapping[str, RuntimeChannelSnapshot], transitioning: set[str],
    ) -> dict[str, str]:
        if not snapshots:
            return {}
        application_ids = json.dumps(list(snapshots))
        with self._read() as con:
            if self._current_state(con) is None:
                return dict.fromkeys(snapshots, "deferred")
            previous = {row["application_id"]: row for row in con.execute("""
                SELECT a.application_id,e.edition_revision,e.placements_revision,e.payload_json,e.transition_pending,r.selection_digest
                FROM application_index a LEFT JOIN application_selected_edition_index e USING(application_id)
                LEFT JOIN application_selected_release_index r USING(application_id)
                WHERE a.source_kind=? AND a.validation_status='valid'
                AND a.application_id IN (SELECT value FROM json_each(?))
            """, (APPLICATION_STORE_SOURCE_KIND, application_ids))}
            pending = defaultdict(set)
            for app_id, fact in con.execute("""
                SELECT application_id,fact FROM application_navigation_intent
                WHERE application_id IN (SELECT value FROM json_each(?))
                AND (fact IN ('definition','selection') OR fact LIKE 'release:%')
            """, (application_ids,)):
                pending[app_id].add(fact)
        result = {}
        for app_id, snapshot in snapshots.items():
            edition = snapshot.selected_edition
            release_fact = "release:" + edition.release_digest if edition is not None else ""
            if app_id not in previous or pending[app_id].intersection(("definition", "selection", release_fact)):
                result[app_id] = "deferred"
            else:
                result[app_id] = self._compare_runtime_channel_source(snapshot, previous[app_id], app_id in transitioning)
        return result

    @staticmethod
    def _compare_runtime_channel_source(snapshot: RuntimeChannelSnapshot, previous: sqlite3.Row, transition_pending: bool) -> str:
        if previous["edition_revision"] is None:
            return "changed"
        edition = snapshot.selected_edition
        edition_revision, placements_revision = previous["edition_revision"], previous["placements_revision"]
        if snapshot.edition_revision < edition_revision or snapshot.placements_revision < placements_revision:
            return "rejected"
        if snapshot.edition_revision == edition_revision:
            payload = _json(edition.to_dict()) if edition is not None else None
            if payload != previous["payload_json"]:
                return "rejected"
            if snapshot.placements_revision == placements_revision:
                digest = snapshot.observation_digest() if edition is not None else None
                if digest != previous["selection_digest"]:
                    return "rejected"
                if transition_pending == bool(previous["transition_pending"]):
                    return "unchanged"
        return "changed"

    def begin_installation(self, value: ApplicationInstallation,
                            descriptor: Mapping[str, Any] | None = None) -> NavigationIntent:
        return self._begin(
            value.application_id, "installation",
            installed_components={
                str(item["component_ref"]) for item in value.component_refs
            } if value.status != "removed" else set(),
            delivery_refs=(
                set(_delivery_edges(descriptor)) if descriptor is not None else {"*"}
            ) if value.status == "active" else set(),
        )

    def _apply_installation(self, con: sqlite3.Connection, value: ApplicationInstallation,
                            *, update_catalog: bool = True, source_bytes_digest: str | None = None) -> None:
        self._apply_installation_record(
            con, InstallationProjectionRecord.from_installation(value, source_bytes_digest), update_catalog=update_catalog,
        )

    def _apply_installation_record(self, con: sqlite3.Connection, value: InstallationProjectionRecord,
                                   *, update_catalog: bool, record_validation: bool = True) -> None:
        descriptor = self._get_interface(con, value.application_id, value.installed_release_digest, current_source=True) if (
            value.status == "active") else None
        delivery_status = ("inactive" if value.status != "active" else
                           "ready" if descriptor is not None else "unresolved")
        con.execute(
            """INSERT INTO application_installation_index(
                   application_id,release_digest,revision,status,delivery_status) VALUES(?,?,?,?,?)
               ON CONFLICT(application_id) DO UPDATE SET
               release_digest=excluded.release_digest,revision=excluded.revision,status=excluded.status,
               delivery_status=excluded.delivery_status""",
            (value.application_id, value.installed_release_digest, value.revision, value.status, delivery_status),
        )
        self.registry._replace_application_store_components(
            con, {"application_id": value.application_id, "installation": value.payload},
            payload_digest=value.record_digest,
        )
        if record_validation and value.source_bytes_digest is not None:
            source = self.current_record_validation_source(value.application_id, ApplicationRecordFact.INSTALLATION)
            source.record(self.registry, con, status="valid", checked_digest=value.source_bytes_digest,
                          binding={"source_record_digest": value.record_digest, "revision": value.revision,
                                   "installed_release_digest": value.installed_release_digest})
            con.execute("""INSERT INTO application_installation_source VALUES(?,?,?,?)
                           ON CONFLICT(application_id) DO UPDATE SET content_digest=excluded.content_digest,
                               record_digest=excluded.record_digest,witness=excluded.witness""",
                        (value.application_id, value.source_bytes_digest, value.record_digest, value.source_witness))
        self._replace_delivery_edges(con, "installed", value.application_id, descriptor)
        if update_catalog:
            from .registry_catalog import update_catalog_fact

            update_catalog_fact(self.registry, con, value.application_id, "installation", value.payload,
                recover_definition=(lambda: self._recover_installation_definition(con, value.application_id))
                if value.status != "removed" else None)

    def finish_installation(self, intent: NavigationIntent, value: ApplicationInstallation,
                            descriptor: Mapping[str, Any] | None = None, source_bytes_digest: str | None = None) -> bool:
        def apply(con):
            if descriptor is not None:
                self._put_interface(con, descriptor)
            self._apply_installation(con, value, source_bytes_digest=source_bytes_digest)
        return self._finish(intent, apply)

    def apply_observed_installation(
        self, value: ApplicationInstallation, source_bytes_digest: str,
        verified_release: tuple[ApplicationRelease, str] | None, *, epoch_id: str | None,
    ) -> str:
        """Publish one already committed native installation under the owner's lock."""
        from adaos.services.application_launcher_events import publish_application_catalog_changed
        from .registry_catalog import _existing
        from .registry_definition_watch import native_record_digest

        application_id = value.application_id
        validation = self.current_record_validation_source(application_id, ApplicationRecordFact.INSTALLATION)
        release_fact = "release:" + value.installed_release_digest
        with self._write() as con:
            state = self._current_state(con)
            if state is None or state["epoch_id"] != epoch_id or con.execute("""
                SELECT 1 FROM application_navigation_intent WHERE application_id=?
                AND fact IN ('definition','installation',?) LIMIT 1
            """, (application_id, release_fact)).fetchone():
                return "deferred"
            previous = con.execute("SELECT revision FROM application_installation_index WHERE application_id=?",
                                   (application_id,)).fetchone()
            prior = validation.read(con)
            binding = prior["binding"] if prior is not None else None
            if prior is not None and prior["validation_status"] == "valid" and (
                prior["validator_version"] == validation.validator_version and prior["checked_digest"] == source_bytes_digest
            ):
                return "unchanged"
            if previous is not None and value.revision <= previous["revision"]:
                if value.revision != previous["revision"]:
                    return "rejected"
                if binding is not None and binding.get("revision") == value.revision:
                    same_record = binding["source_record_digest"] == canonical_payload_digest(value.to_dict())
                else:
                    same_record = (_existing(con, application_id) or {}).get("installation") == value.to_dict()
                if not same_record:
                    return "rejected"

            descriptor = None
            if verified_release is not None:
                release, release_source_digest = verified_release
                release_source = self.release_validation_source(application_id, value.installed_release_digest)
                if native_record_digest(release_source.path) != release_source_digest:
                    return "deferred"
                if self._reconciled_release_interface(con, release, release_source_digest) is None:
                    descriptor = prepare_release_interface(release)
            if native_record_digest(validation.path) != source_bytes_digest:
                return "deferred"

            def apply(con):
                if descriptor is not None:
                    self._apply_release(con, descriptor, release, release_source_digest)
                self._apply_installation(con, value, source_bytes_digest=source_bytes_digest)

            catalog_views = self._apply_addressed_fact(con, application_id, "installation", apply)
            self._advance(con, "installation", committed=True)
        if catalog_views:
            publish_application_catalog_changed(self.registry.state_dir, catalog_views)
        return "reconciled"

    def begin_channels(self, application_id: str) -> NavigationIntent:
        return self._begin(application_id, "channels")

    def finish_channels(self, intent: NavigationIntent, value: Mapping[str, Any],
                        descriptors: Sequence[Mapping[str, Any]] = (), source_digest: str | None = None) -> None:
        self._finish(intent, lambda con: self._apply_channels(con, intent.application_id, value, descriptors, source_digest))

    def _apply_channels(
        self, con: sqlite3.Connection, application_id: str, value: Mapping[str, Any],
        descriptors: Sequence[Mapping[str, Any]], source_digest: str | None,
    ) -> None:
        from .registry_catalog import update_catalog_fact

        for descriptor in descriptors:
            self._put_interface(con, descriptor)
        update_catalog_fact(self.registry, con, application_id, "channels", dict(value.get("channels") or {}))
        if source_digest is not None:
            publish_channel_set_sources(con, (ChannelSetSource.observe(value, source_digest),))
        else:
            con.execute("DELETE FROM application_channel_set_source WHERE application_id=?", (application_id,))

    def apply_observed_channel_set(
        self, application_id: str, source: ChannelSetSource | None,
        verified_releases: Sequence[tuple[ApplicationRelease, str]], *, epoch_id: str | None,
    ) -> str:
        """Publish current native publisher pointers under the existing owner lock."""
        from adaos.services.application_launcher_events import (
            publish_application_catalog_changed, publish_application_dashboard_changed,
        )
        from .registry_definition_watch import native_record_digest
        from .store import ApplicationStore

        if source is not None and source.application_id != application_id:
            return "rejected"

        facts = ["definition", "channels", *("release:" + value.release_digest for value, _ in verified_releases)]
        with self._write() as con:
            state = self._current_state(con)
            if state is None or state["epoch_id"] != epoch_id or con.execute("""
                SELECT 1 FROM application_navigation_intent WHERE application_id=?
                AND fact IN (SELECT value FROM json_each(?)) LIMIT 1
            """, (application_id, json.dumps(facts))).fetchone():
                return "deferred"
            previous = con.execute("""
                SELECT s.revision,s.content_digest,a.stable_release_digest,a.prerelease_release_digest
                FROM application_index a LEFT JOIN application_channel_set_source s USING(application_id)
                WHERE a.source_kind=? AND a.application_id=? AND a.validation_status='valid'
            """, (APPLICATION_STORE_SOURCE_KIND, application_id)).fetchone()
            if previous is None:
                return "deferred"
            path = ApplicationStore(self.registry.state_dir)._channel_path(application_id)
            if source is None:
                if previous["content_digest"] is None:
                    return "unchanged"
                try:
                    path.lstat()
                    return "deferred"
                except FileNotFoundError:
                    if not path.parent.is_dir():
                        return "deferred"
                value = {}
            else:
                if previous["content_digest"] == source.content_digest:
                    return "unchanged"
                if previous["revision"] is not None and (
                    source.revision is None or source.revision < previous["revision"] or (
                        source.revision == previous["revision"] and (
                            source.stable != previous["stable_release_digest"]
                            or source.prerelease != previous["prerelease_release_digest"]
                        )
                    )
                ):
                    return "rejected"
                value = {"application_id": application_id, "revision": source.revision, "channels": source.channels}

            descriptors = []
            for release, digest in verified_releases:
                native = self.release_validation_source(application_id, release.release_digest)
                if native_record_digest(native.path) != digest:
                    return "deferred"
                if self._reconciled_release_interface(con, release, digest) is None:
                    descriptors.append((prepare_release_interface(release), release, digest))
            if source is not None and native_record_digest(path) != source.content_digest:
                return "deferred"

            def apply(con):
                for descriptor, release, digest in descriptors:
                    self._apply_release(con, descriptor, release, digest)
                self._apply_channels(con, application_id, value, (), source.content_digest if source else None)

            catalog_views = self._apply_addressed_fact(con, application_id, "channels", apply)
            self._advance(con, "channels", committed=True)
        if catalog_views:
            publish_application_catalog_changed(self.registry.state_dir, catalog_views)
        publish_application_dashboard_changed(self.registry.state_dir, application_id)
        return "reconciled"

    def begin_operation(self, value: ApplicationOperation) -> NavigationIntent:
        return self._begin(value.application_id, "operation:" + value.operation_id)

    def begin_owner_operation(self, family: str, value: Mapping[str, Any]) -> NavigationIntent:
        summary = owner_operation_summary(family, value)
        return self._begin(summary["application_id"], family + ":" + summary["operation_id"])

    def finish_owner_operation(self, intent: NavigationIntent, family: str, value: Mapping[str, Any]) -> None:
        def apply(con):
            summary = owner_operation_summary(family, value)
            if (intent.application_id != summary["application_id"]
                    or intent.fact != family + ":" + summary["operation_id"]):
                raise NavigationProjectionUnavailable("owner_operation_identity_mismatch")
            apply_owner_operation(con, family, summary)
        self._finish(intent, apply)

    @observe_read("application_registry.owner_operation_candidates")
    def owner_operation_candidates(self, family: str, query: OwnerOperationQuery):
        if family not in OWNER_OPERATION_FAMILIES:
            raise ValueError("unknown Application operation owner family")
        outcome = "unavailable"
        try:
            with self._read() as con:
                if (con is None or self._state(con)["profile_version"] != NAVIGATION_PROFILE_VERSION
                        or not owner_operation_ready(con, family)):
                    outcome = "profile_unprepared"
                    return None
                result = owner_operation_candidates(con, family, query)
                outcome = "indexed_with_pending" if result.pending else "indexed"
                return result
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError) as exc:
            raise NavigationProjectionUnavailable(family + "_operation_projection_read_failed") from exc
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), family + "_operation", outcome)] += 1

    @observe_read("application_registry.authoring_development_states")
    def authoring_development_states(
        self, subnet_ref: str, application_id: str | None = None, *, application_ids: tuple[str, ...] | None = None,
    ) -> dict[str, dict[str, Any]] | None:
        if application_id is not None:
            if application_ids is not None:
                raise ValueError("choose a single Application or a set of Applications")
            application_ids = (application_id,)
        with self._read() as con:
            if con is None or not navigation_schema_current(con) or not owner_operation_ready(con, "authoring"):
                return None
            return authoring_development_states(con, subnet_ref, application_ids)

    def begin_access_grant(self, value: ApplicationAccessGrant) -> NavigationIntent:
        return self._begin(
            value.application_id, "grant:" + value.grant_id, access_subject_ref=value.subject_ref,
        )

    def finish_access_grant(self, intent: NavigationIntent, value: ApplicationAccessGrant, source_digest: str) -> None:
        source = GrantReferenceSource.observe(value, source_digest)
        self._finish(intent, lambda con: apply_grant_reference(con, source))

    def access_grant_references(
        self, application_id: str, subject_ref: str | None = None, *, subject_refs: tuple[str, ...] | None = None,
    ) -> tuple[AccessGrantReference, ...] | None:
        """Read one Application's grant references within the supplied subject scope."""
        cut = self.access_grant_reference_cut(application_id, subject_ref, subject_refs=subject_refs)
        return cut.references if cut is not None else None

    def access_grant_reference_cut(
        self, application_id: str, subject_ref: str | None = None, *, subject_refs: tuple[str, ...] | None = None,
        previous: AccessGrantReferenceCut | None = None,
    ) -> AccessGrantReferenceCut | None:
        """Recheck a prepared scope against the committed grant generation."""
        if subject_ref is not None:
            if subject_refs is not None:
                raise ValueError("choose a single grant subject or a subject set")
            subject_refs = (subject_ref,)
        with self._read() as con:
            return self._access_grant_cut_in_transaction(con, application_id, subject_refs, previous)

    def _access_grant_cut_in_transaction(
        self, con: sqlite3.Connection | None, application_id: str, subject_refs: tuple[str, ...] | None,
        previous: AccessGrantReferenceCut | None = None,
    ) -> AccessGrantReferenceCut | None:
        outcome = "unavailable"
        try:
            state = self._current_state(con)
            if state is None:
                outcome = "profile_unprepared"
                return None
            epoch, generation = str(state["change_epoch_id"] or ""), int(state["access_generation"])
            if (previous is not None and epoch and previous.epoch_id == epoch and previous.generation == generation
                    and previous.application_id == application_id and previous.subject_refs == subject_refs):
                # The intent and commit each advance this generation. A
                # fresh header can confirm the same verified references.
                outcome = "indexed"
                return previous
            if subject_refs is None:
                pending = con.execute(
                    """SELECT 1 FROM application_navigation_intent
                       WHERE application_id=? AND fact LIKE 'grant:%' LIMIT 1""",
                    (application_id,),
                ).fetchone()
            else:
                pending = con.execute(
                    """SELECT 1 FROM application_navigation_dirty_ref
                       WHERE application_id=? AND view='access_grant_subject'
                         AND presentation_ref IN (SELECT value FROM json_each(?)) LIMIT 1""",
                    (application_id, _json(subject_refs)),
                ).fetchone()
            if pending:
                raise NavigationProjectionUnavailable("addressed_grant_projection_pending")
            references = grant_references(con, application_id, subject_refs)
            outcome = "indexed"
            return AccessGrantReferenceCut(application_id, subject_refs, epoch, generation, references)
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "access_grant", outcome)] += 1

    def observe_verified_access_grants(
        self, application_id: str, subject_refs: tuple[str, ...] | None,
        verify: Callable[[tuple[AccessGrantReference, ...]], tuple[ApplicationAccessGrant, ...]],
    ) -> tuple[ApplicationAccessGrant, ...] | None:
        """Verify native grants between two fresh transactions on this registry file."""
        path = self.registry.db_path

        def file_identity():
            try:
                device, inode = atomic_json_file_identity(path)[:2]
            except OSError:
                return None
            return (device, inode) if inode else None

        identity = file_identity()
        with self._read_connection() as connection:
            with read_phase("indexed_references"), self._read_transaction(connection) as con:
                observed = self._access_grant_cut_in_transaction(con, application_id, subject_refs)
            if observed is None:
                return None
            with read_phase("native_grant_verification", measure_thread_cpu=True):
                grants = verify(observed.references)
            with read_phase("reference_recheck"):
                with self._read_transaction(connection) as con:
                    current = self._access_grant_cut_in_transaction(con, application_id, subject_refs, observed)
                # The open handle pins this instance while we check the path.
                # A replacement needs the latest file's own references.
                if identity is None or file_identity() != identity:
                    current = self.access_grant_reference_cut(application_id, subject_refs=subject_refs)
                if current is None or current.references != observed.references:
                    raise NavigationProjectionUnavailable("access_grant_membership_changed")
        return grants

    @observe_read("application_registry.access_grant_references_by_application")
    def access_grant_references_by_application(
        self, application_ids: tuple[str, ...], subject_refs: tuple[str, ...],
    ) -> dict[str, tuple[AccessGrantReference, ...]]:
        """Read exact subject scopes and omit changing or unprepared Applications."""
        if not application_ids or not subject_refs:
            return {}
        with self._read() as con:
            if self._current_state(con) is None:
                return {}
            pending = {row[0] for row in con.execute(
                """SELECT DISTINCT application_id FROM application_navigation_dirty_ref
                   WHERE view='access_grant_subject'
                     AND application_id IN (SELECT value FROM json_each(?))
                     AND presentation_ref IN (SELECT value FROM json_each(?))""",
                (_json(application_ids), _json(subject_refs)),
            )}
            available = tuple(application_id for application_id in application_ids if application_id not in pending)
            return grant_references_by_application(con, available, subject_refs)

    @observe_read("application_registry.access_grant_application_ids")
    def access_grant_application_ids(
        self, subjects: frozenset[str], applications: frozenset[str],
    ) -> frozenset[str] | None:
        """Find grant-bearing Applications within the requested subject and Application scopes."""
        arguments = (_json(sorted(subjects)), _json(sorted(applications)))
        with self._read() as con:
            if self._current_state(con) is None:
                return None
            if con.execute(
                """SELECT 1 FROM application_navigation_dirty_ref
                   WHERE view='access_grant_subject'
                     AND presentation_ref IN (SELECT value FROM json_each(?))
                     AND application_id IN (SELECT value FROM json_each(?)) LIMIT 1""",
                arguments,
            ).fetchone():
                raise NavigationProjectionUnavailable("addressed_grant_projection_pending")
            return frozenset(row[0] for row in con.execute(
                """SELECT DISTINCT application_id FROM application_access_grant_ref
                   WHERE subject_ref IN (SELECT value FROM json_each(?))
                     AND application_id IN (SELECT value FROM json_each(?))""",
                arguments,
            ))

    def invocation_launch_profile(
        self, webspace_id: str, scenario_id: str, identity: Mapping[str, Any],
        surfaces: list[dict[str, str]],
    ) -> dict[str, Any] | None:
        return self.observe_invocation_launch_profile(webspace_id, scenario_id, identity, surfaces)[0]

    @observe_read("application_registry.invocation_launch_profile")
    def observe_invocation_launch_profile(
        self, webspace_id: str, scenario_id: str, identity: Mapping[str, Any],
        surfaces: list[dict[str, str]],
    ) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
        """Observe this non-authorizing launch hint and its actual discovery cut."""
        from .registry_catalog import workspace_placement_generation
        from .registry_launch_profiles import launch_profile

        with self._read() as con:
            state = self._current_state(con)
            if state is None:
                return None, None
            # Compare with the same Workspace-scoped component cut as the
            # subsequent native admission of this presentation.
            placements = workspace_placement_generation(con, webspace_id) if webspace_id else None
            cut = (self._component_generation(state, placements), state["epoch_id"]) if state["epoch_id"] else None
            return launch_profile(con, webspace_id, scenario_id, identity, surfaces), cut

    def finish_operation(self, intent: NavigationIntent, value: ApplicationOperation, *,
                         source_bytes_digest: str | None = None) -> None:
        from .registry_operations import apply_operation_summary, operation_summary_payload

        summary = operation_summary_payload(value.to_dict())
        source_digest = bytes.fromhex(source_bytes_digest.removeprefix("sha256:")) if source_bytes_digest else None
        self._finish(intent, lambda con: apply_operation_summary(con, summary, source_digest=source_digest))

    @observe_read("application_registry.operation_candidates")
    def operation_candidates(self, application_ids: Sequence[str] | None):
        from .registry_operations import operation_candidates

        outcome = "unavailable"
        try:
            with self._read() as con:
                if con is None:
                    outcome = "profile_unprepared"
                    return None
                state = self._state(con)
                if state["profile_version"] != NAVIGATION_PROFILE_VERSION or state["operations_ready"] != 1:
                    outcome = "profile_unprepared"
                    return None
                result = operation_candidates(con, application_ids)
                outcome = "indexed_with_pending" if result.pending else "indexed"
                return result
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "operation", outcome)] += 1

    @observe_read("application_registry.operation_record_candidates")
    def operation_record_candidates(
        self, application_id: str | None, *, statuses: Sequence[str] | None, actions: Sequence[str] | None,
        release_digest: str | None, latest_only: bool, recent_limit: int | None = None,
        application_ids: Sequence[str] | None = None,
    ):
        from .registry_operations import operation_record_candidates

        outcome = "unavailable"
        try:
            with self._read() as con:
                if con is None:
                    outcome = "profile_unprepared"
                    return None
                state = self._state(con)
                if state["profile_version"] != NAVIGATION_PROFILE_VERSION or state["operations_ready"] != 1:
                    outcome = "profile_unprepared"
                    return None
                result = operation_record_candidates(con, application_id, statuses=statuses, actions=actions,
                                                     release_digest=release_digest, latest_only=latest_only,
                                                     recent_limit=recent_limit, application_ids=application_ids)
                outcome = "indexed_with_pending" if result.pending else "indexed"
                return result
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError) as exc:
            raise NavigationProjectionUnavailable("operation_projection_read_failed") from exc
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "addressed_operation", outcome)] += 1

    def _current_state(self, con: sqlite3.Connection | None) -> sqlite3.Row | None:
        if con is None:
            return None
        state = self._state(con)
        if state["ready"] == 0 or state["profile_version"] != NAVIGATION_PROFILE_VERSION:
            return None
        if state["ready"] != 1:
            raise NavigationProjectionUnavailable("registry_rebuilding")
        return state

    @staticmethod
    def _catalog_projection_pending(con: sqlite3.Connection, application_id: str | None = None, *,
                                    catalog_cards_only: bool = False) -> bool:
        scope = " AND n.application_id=?" if application_id is not None else ""
        visible_intents = _CARD_CATALOG_INTENTS if catalog_cards_only else ""
        params = (*_CATALOG_FACTS, application_id) if application_id is not None else _CATALOG_FACTS
        return con.execute(
            "SELECT 1 FROM application_navigation_intent n WHERE n.fact IN (?,?,?,?)"
            + scope + visible_intents + " LIMIT 1",
            params,
        ).fetchone() is not None

    @staticmethod
    def _installed_catalog_projection_pending(con: sqlite3.Connection, *, catalog_cards_only: bool = False) -> bool:
        """Fence possible membership changes and edits to current installed-catalog rows."""
        visible_intents = _CARD_CATALOG_INTENTS if catalog_cards_only else ""
        return con.execute(f"""
            SELECT 1 FROM application_navigation_intent n
            WHERE (n.fact IN ('installation','selection')
               OR (n.fact IN ('definition','channels') AND (
                   EXISTS(SELECT 1 FROM application_index a
                          WHERE a.source_kind=? AND a.application_id=n.application_id
                            AND (a.installed=1 OR a.local_beta=1))
                   OR EXISTS(SELECT 1 FROM application_installation_index i
                             WHERE i.application_id=n.application_id AND i.status!='removed')
                   OR EXISTS(SELECT 1 FROM application_selected_edition_index e
                             WHERE e.application_id=n.application_id
                               AND json_extract(e.payload_json,'$.source')='local_trial'))))
              {visible_intents}
            LIMIT 1
            """, (APPLICATION_STORE_SOURCE_KIND,)).fetchone() is not None

    @staticmethod
    def _development_catalog_projection_pending(con: sqlite3.Connection, candidate_ids: tuple[str, ...], *,
                                                installed_only: bool) -> bool:
        addresses = _json(candidate_ids)
        if con.execute(
            """SELECT 1 FROM application_navigation_intent WHERE fact IN (?,?,?,?)
               AND application_id IN (SELECT value FROM json_each(?)) LIMIT 1""",
            (*_CATALOG_FACTS, addresses),
        ).fetchone() is not None:
            return True
        if con.execute(
            """SELECT 1 FROM application_navigation_dirty_ref WHERE view='legacy_project'
               AND presentation_ref IN (SELECT value FROM json_each(?)) LIMIT 1""", (addresses,),
        ).fetchone() is not None:
            return True
        return installed_only and con.execute(
            """SELECT 1 FROM application_index a
               JOIN application_navigation_intent i ON i.application_id=a.application_id
               WHERE a.source_kind=? AND a.legacy_project_id IN (SELECT value FROM json_each(?))
                 AND i.fact IN ('installation','selection') LIMIT 1""",
            (APPLICATION_STORE_SOURCE_KIND, addresses),
        ).fetchone() is not None

    @staticmethod
    def _catalog_read_cut(con: sqlite3.Connection, state: sqlite3.Row,
                          exact_application_id: str | None, *, catalog_cards_only: bool = False) -> tuple[int, str]:
        if exact_application_id is None:
            generation = int(state["generation"])
            if catalog_cards_only:
                generation -= int(state["placement_generation"])
            return generation, str(state["epoch_id"] or "")
        row = con.execute(
            """SELECT catalog_generation FROM application_index
               WHERE source_kind=? AND application_id=? AND validation_status='valid'""",
            (APPLICATION_STORE_SOURCE_KIND, exact_application_id),
        ).fetchone()
        # A rebuild replaces the address rows. The aggregate epoch also
        # changes on rebuilds within the same serving runtime epoch.
        return (int(row[0]) if row is not None else 0), str(state["change_epoch_id"] or "")

    @observe_read("application_registry.catalog_candidates")
    def catalog_candidates(self, *, catalog_cards_only: bool = False, **request):
        """Internal bounded catalog page under one committed index cut."""
        from .registry_catalog import catalog_candidates

        outcome = "unavailable"
        try:
            with self._read() as con:
                state = self._current_state(con)
                if state is None:
                    outcome = "profile_unprepared"
                    return None
                exact_id = request.get("exact_application_id")
                candidate_ids = request.get("candidate_ids")
                include_compatibility = request.get("include_workspace_compatibility", True)
                if candidate_ids is not None:
                    pending = self._development_catalog_projection_pending(con, candidate_ids,
                                                                           installed_only=request["installed_only"])
                elif exact_id is None and request.get("exact_project_id") is None and request.get("installed_only"):
                    # In the Installed view, only an installed Application or
                    # local Beta claims a compatibility Project alias.
                    pending = self._installed_catalog_projection_pending(con, catalog_cards_only=catalog_cards_only)
                else:
                    pending = self._catalog_projection_pending(con, exact_id, catalog_cards_only=catalog_cards_only)
                if pending:
                    raise NavigationProjectionUnavailable("catalog_projection_pending")
                address = exact_id if not include_compatibility else None
                generation, epoch_id = self._catalog_read_cut(con, state, address, catalog_cards_only=catalog_cards_only)
                result = catalog_candidates(con, generation=generation, **request)
                # Read all exact display summaries used by this page on this
                # same WAL cut. Opening one SQLite connection per summary
                # otherwise overwhelms a small page's useful work.
                summaries = {}
                for app_id, release_digest in result.release_refs:
                    try:
                        descriptor = self._release_interface_in_cut(
                            con, app_id, release_digest, current_source=True,
                        )
                        if descriptor is not None:
                            summaries[(app_id, release_digest)] = prepared_release_summary_payload(descriptor)
                    except (ValueError, KeyError, NavigationProjectionUnavailable):
                        # The existing model builder can read that exact
                        # authority record; no broad fallback is introduced.
                        continue
                with _LOOKUP_LOCK:
                    _LOOKUP_COUNTS[(str(self.registry.db_path), "release_summary_batch", "indexed_records")] += len(summaries)
                    _LOOKUP_COUNTS[(str(self.registry.db_path), "release_summary_batch", "exact_fallback_records")] += len(result.release_refs) - len(summaries)
                workspace_generation, project_journal_generation = (
                    self.registry._workspace_project_catalog_cut(con)
                    if request["installed_only"] and include_compatibility else (None, None)
                )
                outcome = "indexed"
                return replace(result, release_summaries=summaries, epoch_id=epoch_id,
                               change_epoch_id=str(state["change_epoch_id"] or ""),
                               change_sequence=int(state["change_sequence"]), workspace_project_generation=workspace_generation,
                               card_change_sequence=int(state["card_change_sequence"]),
                               workspace_project_journal_generation=project_journal_generation)
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise NavigationProjectionUnavailable("registry_catalog_read_failed") from exc
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "catalog", outcome)] += 1

    def catalog_cut_current(self, generation: int, *, epoch_id: str | None = None,
                            exact_application_id: str | None = None, catalog_cards_only: bool = False) -> bool:
        with self._read() as con:
            state = self._current_state(con)
            if state is None:
                return False
            if exact_application_id is not None and self._catalog_projection_pending(
                con, exact_application_id, catalog_cards_only=catalog_cards_only,
            ):
                return False
            current_generation, current_epoch = self._catalog_read_cut(con, state, exact_application_id,
                                                                       catalog_cards_only=catalog_cards_only)
            return current_generation == generation and (epoch_id is None or current_epoch == epoch_id)

    @staticmethod
    def _component_generation(state: sqlite3.Row, workspace_placements: int | None) -> int:
        # Scoped discovery depends on shared Application facts and this room's
        # placement history. The aggregate cut includes every placement.
        generation = int(state["generation"])
        if workspace_placements is not None:
            generation += workspace_placements - int(state["placement_generation"])
        return generation

    def component_cut_current(self, generation: int, *, epoch_id: str | None, webspace_id: str) -> bool:
        from .registry_catalog import workspace_placement_generation

        with self._read() as con:
            state = self._current_state(con)
            if state is None or (epoch_id is not None and state["epoch_id"] != epoch_id):
                return False
            placements = workspace_placement_generation(con, webspace_id) if webspace_id else None
            return self._component_generation(state, placements) == generation

    def current_generation(self) -> int | None:
        with self._read() as con:
            state = self._current_state(con)
            return int(state["generation"]) if state is not None else None

    @observe_read("application_registry.navigation_admission")
    def interactive_navigation_readiness(
        self, *, require_prepared: bool = False,
    ) -> Literal["ready", "preparing", "compatibility"]:
        """Observe the current profile before a normal desktop Open.

        A runtime epoch deliberately starts with an unprepared projection.
        That is a transient owner state, not permission to synchronously
        rediscover its catalog on every request. Standalone/migration stores
        without an open runtime epoch retain their explicit compatibility
        path. A ready profile still requires its addressed fact/owner checks.
        """
        with self._read() as con:
            if con is None:
                return "preparing" if require_prepared else "compatibility"
            state = self._state(con)
            if state["ready"] == 1 and state["profile_version"] == NAVIGATION_PROFILE_VERSION:
                return "ready"
            if require_prepared or state["ready"] not in (0, 1):
                return "preparing"
            if state["epoch_id"] and con.execute(
                "SELECT 1 FROM projection_epoch WHERE epoch_id=? AND state='open'",
                (state["epoch_id"],),
            ).fetchone():
                return "preparing"
            return "compatibility"

    def catalog_wake_checkpoint(self, after):
        from .registry_changes import CatalogWakeCheckpoint, catalog_wake_views

        with self._read() as con:
            state = self._current_state(con)
            if state is None or not state["change_epoch_id"]:
                return None
            _, project_generation = self.registry._workspace_project_catalog_cut(con)
            current = CatalogWakeCheckpoint(state["change_epoch_id"], state["card_change_sequence"], project_generation)
            return current, catalog_wake_views(con, after, current)

    def catalog_changes(self, *, after: int, limit: int, installed_only: bool = False, catalog_only: bool = False,
                        include_workspace_projects: bool = False, catalog_cards_only: bool = False,
                        continuation_title: str = ""):
        """One bounded committed aggregate-catalog change slice."""
        from .registry_changes import read_catalog_changes

        with self._read() as con:
            state = self._current_state(con)
            if state is None:
                return None
            pending = (self._installed_catalog_projection_pending(con, catalog_cards_only=catalog_cards_only)
                       if installed_only else self._catalog_projection_pending(con, catalog_cards_only=catalog_cards_only))
            if pending:
                raise NavigationProjectionUnavailable("catalog_projection_pending")
            batch = read_catalog_changes(
                con, state, after=after, limit=max(1, min(int(limit), MAX_REGISTRY_CHANGE_BATCH_ITEMS)),
                installed_only=installed_only, catalog_only=catalog_only, catalog_cards_only=catalog_cards_only,
                continuation_title=continuation_title, include_workspace_projects=include_workspace_projects,
            )
            if include_workspace_projects:
                generation, journal_generation = self.registry._workspace_project_catalog_cut(con)
                return replace(batch, workspace_project_generation=generation,
                               workspace_project_journal_generation=journal_generation)
            return batch

    @staticmethod
    def _launcher_cut(con: sqlite3.Connection, state: sqlite3.Row, *, space: str,
                      application_id: str | None = None, webspace_id: str = "") -> str:
        from .registry_catalog import (application_launcher_witness, desktop_catalog_cut, desktop_projection_pending,
                                       workspace_placement_generation)

        if desktop_projection_pending(con, application_id, webspace_id=webspace_id):
            raise NavigationProjectionUnavailable("desktop_catalog_projection_pending")
        if application_id is None:
            placements = (webspace_id, workspace_placement_generation(con, webspace_id)) if webspace_id else None
            return desktop_catalog_cut(state, space=space, profile_version=NAVIGATION_PROFILE_VERSION,
                                       workspace_placement_cut=placements)
        return canonical_payload_digest({
            "profile": NAVIGATION_PROFILE_VERSION,
            "epoch": state["epoch_id"],
            "application_id": application_id,
            "launcher": application_launcher_witness(con, application_id),
        })

    def desktop_catalog_cut(self, *, space: str, application_id: str | None = None,
                            webspace_id: str = "") -> str | None:
        outcome = "unavailable"
        try:
            with self._read() as con:
                state = self._current_state(con)
                if state is None:
                    outcome = "profile_unprepared"
                    return None
                result = self._launcher_cut(con, state, space=space, application_id=application_id, webspace_id=webspace_id)
                outcome = "indexed"
                return result
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "desktop_cut", outcome)] += 1

    def _materialization_cut_in_read(self, con: sqlite3.Connection, state: sqlite3.Row, *, space: str,
                                     webspace_id: str, include_shared: bool = False) -> MaterializationReadCut:
        from .registry_catalog import desktop_catalog_cut, workspace_placement_generation

        scope_generation = workspace_placement_generation(con, webspace_id) if webspace_id else None
        placements = (webspace_id, scope_generation) if scope_generation is not None else None
        desktop = desktop_catalog_cut(state, space=space, profile_version=NAVIGATION_PROFILE_VERSION,
                                      workspace_placement_cut=placements)
        shared = None
        if include_shared and space == "workspace":
            try:
                shared_desktop = desktop_catalog_cut(state, space=space, profile_version=NAVIGATION_PROFILE_VERSION)
                shared = self._shared_render_cut_in_read(con, state, shared_desktop)
            except (sqlite3.DatabaseError, ValueError):
                pass  # Shared retention is only an optimization.
        return MaterializationReadCut(self._component_generation(state, scope_generation), state["epoch_id"], desktop, shared)

    def materialization_cut(self, *, space: str, include_shared: bool = False,
                            webspace_id: str = "") -> MaterializationReadCut | None:
        """Read this Workspace's discovery, launcher and optional retention cut together."""
        from .registry_catalog import desktop_projection_pending

        with self._read() as con:
            state = self._current_state(con)
            if state is None:
                return None
            if desktop_projection_pending(con, webspace_id=webspace_id):
                raise NavigationProjectionUnavailable("desktop_catalog_projection_pending")
            return self._materialization_cut_in_read(con, state, space=space, webspace_id=webspace_id,
                                                     include_shared=include_shared)

    def materialization_cut_current(self, cut: MaterializationReadCut, *, space: str, webspace_id: str = "") -> bool:
        current = self.materialization_cut(space=space, webspace_id=webspace_id)
        return current is not None and cut.same_identity(current)

    def _desktop_launcher_view(self, *, space: str, webspace_id: str, include_inventory: bool,
                               application_id: str | None = None, include_projects: bool = True):
        from .registry_catalog import desktop_inventory, desktop_launcher_basis

        try:
            with self._read() as con:
                state = self._current_state(con)
                if state is None:
                    return None
                cut = self._launcher_cut(con, state, space=space, application_id=application_id, webspace_id=webspace_id)
                if include_inventory:
                    return desktop_inventory(con, space=space, webspace_id=webspace_id, cut=cut,
                                             include_projects=include_projects)
                return desktop_launcher_basis(con, space=space, webspace_id=webspace_id, cut=cut,
                                              application_id=application_id)
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError) as exc:
            raise NavigationProjectionUnavailable("desktop_inventory_inconsistent") from exc

    @observe_read("application_registry.desktop_inventory")
    def desktop_inventory(self, *, space: str = "workspace", webspace_id: str = "", include_projects: bool = True):
        return self._desktop_launcher_view(space=space, webspace_id=webspace_id, include_inventory=True,
                                           include_projects=include_projects)

    @observe_read("application_registry.desktop_launcher_basis")
    def desktop_launcher_basis(self, *, space: str = "workspace", webspace_id: str = "",
                               application_id: str | None = None):
        """Current candidate membership only; no authority grant or Project hydration."""
        return self._desktop_launcher_view(space=space, webspace_id=webspace_id, include_inventory=False,
                                           application_id=application_id)

    @observe_read("application_registry.home_application_catalog")
    def home_application_catalog(self) -> tuple[dict[str, str], ...] | None:
        """Read the exact installed Home choices without unrelated owners."""
        from .registry_catalog import installed_home_entries

        outcome = "unavailable"
        try:
            with self._read() as con:
                if self._current_state(con) is None:
                    outcome = "profile_unprepared"
                    return None
                result = installed_home_entries(con)
                outcome = "indexed"
                return result
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError) as exc:
            raise NavigationProjectionUnavailable("home_application_catalog_inconsistent") from exc
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "home_application_catalog", outcome)] += 1

    def lifecycle_definition_facts(self):
        view = self.lifecycle_definition_view()
        return view.facts if view is not None else None

    @observe_read("application_registry.lifecycle_definition_facts")
    def lifecycle_definition_view(self, previous: LifecycleDefinitionView | None = None) -> LifecycleDefinitionView | None:
        """Apply the catalog's committed change cut to the lifecycle observer's definition facts."""
        from .registry_catalog import LifecycleDefinitionView, lifecycle_definition_facts
        from .registry_changes import read_catalog_changes

        with self._read() as con:
            state = self._current_state(con)
            if state is None:
                return None
            if con.execute("SELECT 1 FROM application_navigation_intent WHERE fact='definition' LIMIT 1").fetchone():
                raise NavigationProjectionUnavailable("lifecycle_definition_projection_pending")
            epoch = str(state["change_epoch_id"] or "")
            sequence = int(state["change_sequence"])
            if epoch and previous is not None and previous.change_epoch_id == epoch:
                changes = read_catalog_changes(con, state, after=previous.sequence, limit=MAX_REGISTRY_CHANGE_BATCH_ITEMS)
                if not changes.resync_required and not changes.has_more:
                    if not changes.changes:
                        return previous
                    affected = {change.application_id: change for change in changes.changes}
                    upserts = {app_id: change.revision for app_id, change in affected.items() if change.kind == "upsert"}
                    updated = lifecycle_definition_facts(con, application_ids=tuple(upserts)) if upserts else ()
                    if {fact.application_id: fact.revision for fact in updated} != upserts:
                        raise NavigationProjectionUnavailable("lifecycle_definition_projection_inconsistent")
                    retained = (fact for fact in previous.facts if fact.application_id not in affected)
                    facts = tuple(sorted((*retained, *updated), key=lambda fact: fact.application_id))
                    return LifecycleDefinitionView(epoch, sequence, facts)
            return LifecycleDefinitionView(epoch, sequence, lifecycle_definition_facts(con))

    @observe_read("application_registry.lifecycle_installations")
    def lifecycle_runtime_cut(
        self, definition_ids: tuple[str, ...], *, include_publisher_channels: bool = False,
        include_removed_installations: bool = True, include_all_empty_channels: bool = False,
    ) -> LifecycleRuntimeCut | None:
        """Locate live channels and return the settled lifecycle observations."""
        from .registry_catalog import LifecycleRuntimeCut, installation_facts

        with self._read() as con:
            state = self._current_state(con)
            if state is None:
                return None
            pending = frozenset(row[0] for row in con.execute(
                "SELECT application_id FROM application_navigation_intent WHERE fact='installation'",
            ))
            channels = tuple(row[0] for row in con.execute(
                """SELECT application_id FROM application_selected_edition_index
                   WHERE payload_json IS NOT NULL OR transition_pending=1
                   UNION SELECT application_id FROM application_navigation_intent WHERE fact='selection'
                   ORDER BY application_id""",
            ))
            empty_scope = ("application_selected_edition_index e" if include_all_empty_channels else
                           "json_each(?) ids JOIN application_selected_edition_index e ON e.application_id=ids.value")
            empty_params = () if include_all_empty_channels else (json.dumps(definition_ids),)
            empty_channels = tuple(RuntimeChannelSnapshot(row[0], row[1], None, (), row[2]) for row in con.execute(
                f"""SELECT e.application_id,e.edition_revision,e.placements_revision FROM {empty_scope}
                   WHERE e.payload_json IS NULL AND e.transition_pending=0
                     AND NOT EXISTS (SELECT 1 FROM application_navigation_intent n
                                     WHERE n.application_id=e.application_id AND n.fact='selection')
                   ORDER BY e.application_id""",
                empty_params,
            ))
            publisher_revisions = None
            pending_channels = frozenset()
            publisher_generation = 0
            if include_publisher_channels and "publisher_channels_ready" in state.keys() and state["publisher_channels_ready"]:
                publisher_revisions = {row[0]: row[1] for row in con.execute("""
                    SELECT s.application_id,s.revision FROM json_each(?) ids
                    JOIN application_channel_set_source s ON s.application_id=ids.value
                """, (json.dumps(definition_ids),))}
                pending_channels = frozenset(row[0] for row in con.execute(
                    "SELECT application_id FROM application_navigation_intent WHERE fact='channels'",
                ))
                publisher_generation = int(state["publisher_channel_generation"])
            installations = installation_facts(con, include_removed=include_removed_installations)
            return LifecycleRuntimeCut(installations, pending, channels, empty_channels,
                                       int(state["generation"]), state["epoch_id"], publisher_revisions, pending_channels,
                                       publisher_generation)

    @observe_read("application_registry.lifecycle_runtime_cut_current")
    def lifecycle_runtime_cut_current(self, cut: LifecycleRuntimeCut) -> bool:
        with self._read() as con:
            state = self._current_state(con)
            if state is None or state["epoch_id"] != cut.epoch_id:
                return False
            if cut.publisher_channel_revisions is not None and (
                not state["publisher_channels_ready"] or state["publisher_channel_generation"] != cut.publisher_channel_generation
            ):
                return False
            if int(state["generation"]) == cut.generation:
                return True
            observed = [(item.application_id, item.edition_revision, item.placements_revision) for item in cut.empty_channels]
            return con.execute(
                """SELECT 1 FROM json_each(?) observed
                   LEFT JOIN application_selected_edition_index e ON e.application_id=json_extract(observed.value,'$[0]')
                   LEFT JOIN application_navigation_intent n ON n.application_id=e.application_id AND n.fact='selection'
                   WHERE e.application_id IS NULL OR e.payload_json IS NOT NULL OR e.transition_pending<>0
                      OR n.application_id IS NOT NULL
                      OR e.edition_revision<>json_extract(observed.value,'$[1]')
                      OR e.placements_revision<>json_extract(observed.value,'$[2]') LIMIT 1""",
                (json.dumps(observed),),
            ).fetchone() is None

    @observe_read("application_registry.lifecycle_deadline_scope")
    def lifecycle_deadline_scope(
        self, application_ids: tuple[str, ...],
    ) -> tuple[tuple[LifecycleDefinitionFact, ...], tuple[DesktopInstallationFact, ...], frozenset[str]] | None:
        """Read the settled owner inputs for the Applications with a due deadline."""
        from .registry_catalog import installation_facts, lifecycle_definition_facts

        with self._read() as con:
            if self._current_state(con) is None:
                return None
            pending = frozenset(row[0] for row in con.execute(
                "SELECT application_id FROM application_navigation_intent"
                " WHERE application_id IN (SELECT value FROM json_each(?)) AND fact IN ('definition','installation','channels')",
                (json.dumps(application_ids),),
            ))
            ready = tuple(application_id for application_id in application_ids if application_id not in pending)
            return (lifecycle_definition_facts(con, application_ids=ready),
                    installation_facts(con, application_ids=ready), pending)

    @observe_read("application_registry.workspace_materialization_recovery_scope")
    def workspace_materialization_recovery_scope(
        self, deleted_webspaces: tuple[str, ...],
    ) -> tuple[tuple[str, ...], frozenset[str]] | None:
        """Find current Workspace placements eligible for durable queue recovery."""
        with self._read() as con:
            if self._current_state(con) is None:
                return None
            pending = frozenset(row[0] for row in con.execute(
                "SELECT application_id FROM application_navigation_intent WHERE fact='selection'",
            ))
            rows = con.execute(
                """SELECT e.application_id FROM application_selected_edition_index e
                   WHERE json_extract(e.payload_json,'$.source')='stable_installation'
                     AND json_extract(e.payload_json,'$.runtime_root_ref')='workspace'
                     AND EXISTS(SELECT 1 FROM application_selected_placement_index p
                                WHERE p.application_id=e.application_id
                                  AND p.webspace_id NOT IN (SELECT value FROM json_each(?)))
                   ORDER BY e.application_id""",
                (json.dumps(deleted_webspaces),),
            )
            return tuple(row[0] for row in rows if row[0] not in pending), pending

    @observe_read("application_registry.workspace_promotion_candidates")
    def workspace_promotion_candidates(self, publisher_ref: str) -> tuple[str, ...] | None:
        """Find installed Workspace editions whose completed promotions may need settlement."""
        try:
            with self._read() as con:
                if self._current_state(con) is None:
                    return None
                return tuple(row[0] for row in con.execute("""
                    SELECT a.application_id FROM application_index a
                    JOIN application_installation_index i ON i.application_id=a.application_id
                    JOIN application_selected_release_index s
                      ON s.application_id=i.application_id AND s.release_digest=i.release_digest
                    JOIN application_selected_edition_index e ON e.application_id=s.application_id
                    WHERE a.source_kind=? AND a.publisher_ref=? AND a.validation_status='valid'
                      AND i.status='active' AND a.stable_release_digest IS NOT i.release_digest
                      AND (a.prerelease_release_digest IS NULL OR a.prerelease_release_digest=i.release_digest)
                      AND json_extract(e.payload_json,'$.source')='stable_installation'
                      AND json_extract(e.payload_json,'$.runtime_root_ref')='workspace'
                      AND NOT EXISTS (SELECT 1 FROM application_navigation_intent n
                                      WHERE n.application_id=a.application_id AND n.fact IN (?,?,?,?))
                    ORDER BY a.application_id
                    """, (APPLICATION_STORE_SOURCE_KIND, publisher_ref, *_CATALOG_FACTS)))
        except sqlite3.DatabaseError as exc:
            raise NavigationProjectionUnavailable("workspace_promotion_projection_read_failed") from exc

    def shared_render_cut(self) -> str | None:
        """Current shared-desktop content/policy fence, not a navigation grant.

        It excludes operation ticks and unpublished definition/release edits.
        A pending launcher or access obligation cannot qualify retained views.
        The caller still checks actual launcher/lease dependencies and exact
        target identity/payload before selecting a retained scenario.
        """
        from .registry_catalog import desktop_catalog_cut, desktop_projection_pending

        with self._read() as con:
            state = self._current_state(con)
            if state is None or desktop_projection_pending(con):
                return None
            return self._shared_render_cut_in_read(
                con, state, desktop_catalog_cut(state, space="workspace", profile_version=NAVIGATION_PROFILE_VERSION),
            )

    @staticmethod
    def _shared_render_cut_in_read(con: sqlite3.Connection, state: sqlite3.Row, desktop: str) -> str | None:
        if con.execute("SELECT 1 FROM application_navigation_intent WHERE fact LIKE 'grant:%' LIMIT 1").fetchone():
            return None
        return canonical_payload_digest({
            "schema": "adaos.shared_render_cut.v1",
            "desktop": desktop,
            "access_generation": int(state["access_generation"]),
        })

    def definition_ids(self, *, legacy_project_id: str | None = None,
                       owner_application_id: str | None = None) -> tuple[str, ...] | None:
        """Indexed identity/owner lookup; mutations may use authority scan if unprepared."""
        if (legacy_project_id is None) == (owner_application_id is None):
            raise ValueError("choose one definition relation")
        with self._read() as con:
            if self._current_state(con) is None:
                return None
            return self._definition_relation_ids(con, legacy_project_id, owner_application_id)

    @staticmethod
    def _definition_relation_ids(con: sqlite3.Connection, legacy_project_id: str | None,
                                 owner_application_id: str | None) -> tuple[str, ...]:
        if legacy_project_id is not None:
            where, value, view = "legacy_project_id=?", legacy_project_id, "legacy_project"
        else:
            where, value, view = "kind='project' AND owner_application_id=?", owner_application_id, "managed_owner"
        if con.execute(
            """SELECT 1 FROM application_navigation_dirty_ref
               WHERE view=? AND presentation_ref=? LIMIT 1""", (view, value),
        ).fetchone():
            raise NavigationProjectionUnavailable("addressed_projection_pending")
        return tuple(row[0] for row in con.execute(
            f"""SELECT application_id FROM application_index WHERE source_kind=? AND {where}
                AND validation_status='valid' ORDER BY application_id""",
            (APPLICATION_STORE_SOURCE_KIND, value),
        ))

    @observe_read("application_registry.definition_identity_candidates")
    def definition_identity_candidates(self, tokens: tuple[str, ...]) -> tuple[tuple[str, str], ...] | None:
        """Current definition addresses matching declared names and presentations."""
        with self._read() as con:
            if self._current_state(con) is None:
                return None
            if con.execute("SELECT 1 FROM application_navigation_intent WHERE fact='definition' LIMIT 1").fetchone():
                raise NavigationProjectionUnavailable("definition_identity_projection_pending")
            return tuple(tuple(row) for row in con.execute("""
                WITH wanted AS (SELECT value FROM json_each(?)),
                named_presentations AS (
                    SELECT application_id FROM application_entrypoint_index
                    WHERE source_kind=?
                      AND lower(substr(presentation_ref,instr(presentation_ref,':')+1)) IN wanted
                )
                SELECT a.application_id,json_extract(a.payload_json,'$.application')
                FROM application_index a
                WHERE a.source_kind=? AND a.validation_status='valid'
                  AND (a.application_id IN wanted OR a.legacy_project_id IN wanted
                       OR json_extract(a.payload_json,'$.application.slug') IN wanted
                       OR a.application_id IN named_presentations)
                ORDER BY a.application_id
            """, (json.dumps(tokens), APPLICATION_STORE_SOURCE_KIND, APPLICATION_STORE_SOURCE_KIND)))

    def public_publisher_catalog(self, publisher_ref: str) -> tuple[tuple[str, int], ...]:
        """Membership and definition revisions for one publisher's signed export."""
        with self._read() as con:
            if self._current_state(con) is None:
                raise NavigationProjectionUnavailable("registry_profile_unprepared")
            # A pending new definition or publisher change may change membership.
            if con.execute("SELECT 1 FROM application_navigation_intent WHERE fact='definition' LIMIT 1").fetchone():
                raise NavigationProjectionUnavailable("publisher_catalog_projection_pending")
            rows = con.execute(
                """SELECT application_id,definition_revision,validation_status FROM application_index
                   WHERE source_kind=? AND kind='application' AND publisher_ref=?
                     AND lifecycle='active' AND visibility='public' ORDER BY application_id""",
                (APPLICATION_STORE_SOURCE_KIND, publisher_ref),
            ).fetchall()
            if any(row["validation_status"] != "valid" or type(row["definition_revision"]) is not int for row in rows):
                raise NavigationProjectionUnavailable("publisher_catalog_definition_invalid")
            return tuple((row["application_id"], row["definition_revision"]) for row in rows)

    def publisher_definition_page(
        self, publisher_ref: str, *, offset: int, limit: int | None,
    ) -> tuple[PublisherDefinitionCandidate, ...] | None:
        """Definition witnesses for the current publisher's planning scope."""
        with self._read() as con:
            if self._current_state(con) is None:
                return None
            if con.execute(
                """SELECT 1 FROM application_navigation_dirty_ref
                   WHERE view='definition_publisher' AND presentation_ref IN (?, '*')
                   UNION ALL
                   SELECT 1 FROM application_navigation_intent i WHERE i.fact='definition'
                     AND NOT EXISTS(SELECT 1 FROM application_navigation_dirty_ref d
                       WHERE d.application_id=i.application_id AND d.fact=i.fact AND d.view='definition_publisher')
                   LIMIT 1""", (publisher_ref,),
            ).fetchone():
                raise NavigationProjectionUnavailable("publisher_catalog_projection_pending")
            rows = con.execute(
                """SELECT application_id,definition_revision,legacy_project_id,title,validation_status,
                          CASE WHEN json_valid(payload_json)
                            THEN json_extract(payload_json,'$.application.updated_at') END AS definition_updated_at
                   FROM application_index WHERE source_kind=? AND publisher_ref=?
                   ORDER BY definition_updated_at DESC, application_id DESC LIMIT ? OFFSET ?""",
                (APPLICATION_STORE_SOURCE_KIND, publisher_ref, -1 if limit is None else limit, min(offset, (1 << 63) - 1)),
            )
            result = []
            for row in rows:
                if (row["validation_status"] != "valid" or type(row["definition_revision"]) is not int
                        or not isinstance(row["definition_updated_at"], str) or not row["legacy_project_id"]):
                    raise NavigationProjectionUnavailable("publisher_catalog_definition_invalid")
                result.append(PublisherDefinitionCandidate(
                    row["application_id"], row["definition_revision"], row["definition_updated_at"],
                    row["legacy_project_id"], row["title"],
                ))
            return tuple(result)

    def selections_for_application(self, application_id: str) -> tuple[RuntimeSelection, ...] | None:
        return self.selections_for_applications((application_id,))

    def selections_for_applications(self, application_ids: tuple[str, ...]) -> tuple[RuntimeSelection, ...] | None:
        """Verify the prepared placement rows of the addressed Application channels."""
        from .registry_catalog import selected_edition_from_row, selected_placement_from_row

        if not application_ids:
            return ()
        addresses = (_json(application_ids),)
        with self._read() as con:
            if self._current_state(con) is None:
                return None
            if con.execute(
                """SELECT 1 FROM application_navigation_intent WHERE fact='selection'
                   AND application_id IN (SELECT value FROM json_each(?)) LIMIT 1""", addresses,
            ).fetchone():
                raise NavigationProjectionUnavailable("addressed_projection_pending")
            headers = con.execute(
                """SELECT e.application_id,e.edition_revision,e.placements_revision,e.payload_json AS edition_json,
                          s.release_digest,s.selection_digest
                   FROM application_selected_edition_index e
                   LEFT JOIN application_selected_release_index s ON s.application_id=e.application_id
                   WHERE e.application_id IN (SELECT value FROM json_each(?))
                   ORDER BY e.application_id""", addresses,
            ).fetchall()
            placements_by_application = defaultdict(list)
            for row in con.execute(
                """SELECT application_id,webspace_id AS placement_webspace_id,revision AS placement_revision,
                          payload_json AS placement_json
                   FROM application_selected_placement_index
                   WHERE application_id IN (SELECT value FROM json_each(?))
                   ORDER BY application_id,webspace_id""", addresses,
            ):
                placements_by_application[row["application_id"]].append(row)
            missing = set(application_ids) - {header["application_id"] for header in headers}
            if missing:
                if placements_by_application.keys() & missing or con.execute(
                    """SELECT 1 FROM application_selected_release_index
                       WHERE application_id IN (SELECT value FROM json_each(?)) LIMIT 1""",
                    (_json(sorted(missing)),),
                ).fetchone():
                    raise NavigationProjectionUnavailable("application_selection_projection_incomplete")
            result = []
            for header in headers:
                application_id = header["application_id"]
                rows = placements_by_application.get(application_id, ())
                if header["edition_json"] is None:
                    if rows or header["release_digest"] is not None:
                        raise NavigationProjectionUnavailable("application_selection_projection_inconsistent")
                    continue
                edition = selected_edition_from_row(header)
                placements = tuple(selected_placement_from_row(row, edition) for row in rows)
                try:
                    snapshot = RuntimeChannelSnapshot(application_id, header["edition_revision"], edition,
                                                      placements, header["placements_revision"])
                except RuntimeChannelConflict as exc:
                    raise NavigationProjectionUnavailable("application_selection_projection_inconsistent") from exc
                if snapshot.observation_digest() != header["selection_digest"]:
                    raise NavigationProjectionUnavailable("application_selection_projection_inconsistent")
                result.extend(placements)
            return tuple(result)

    @observe_read("application_registry.workspace_selections")
    def selections_for_webspace(self, webspace_id: str) -> tuple[RuntimeSelection, ...] | None:
        """One addressed placement read; no unrelated channel or history scan.

        A pending selection dirties both old and proposed placement scopes.
        Older writers without scoped obligations remain fail-closed, because
        their unfinished mutation could add a previously absent placement.
        """
        outcome = "unavailable"
        try:
            with self._read() as con:
                if self._current_state(con) is None:
                    outcome = "profile_unprepared"
                    return None
                if con.execute(
                    """SELECT 1 FROM application_navigation_dirty_ref
                       WHERE view='placement' AND presentation_ref IN (?, '*') LIMIT 1""", (webspace_id,),
                ).fetchone() or con.execute(
                    """SELECT 1 FROM application_navigation_intent i WHERE i.fact='selection'
                       AND NOT EXISTS(SELECT 1 FROM application_navigation_dirty_ref d
                           WHERE d.application_id=i.application_id AND d.fact=i.fact
                             AND d.view IN ('placement','placement_scope')) LIMIT 1""",
                ).fetchone():
                    raise NavigationProjectionUnavailable("workspace_selection_projection_pending")
                from .registry_catalog import workspace_selection_records
                result = workspace_selection_records(con, webspace_id)
                outcome = "indexed"
                return result
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise NavigationProjectionUnavailable("workspace_selection_read_failed") from exc
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "workspace_selections", outcome)] += 1

    @observe_read("application_registry.delivery_candidates")
    def delivery_candidates(
        self, component_ref: str, *, webspace_id: str = "", application_id: str = "",
    ) -> DeliveryCandidates | None:
        """Discover exact-release component/dependency delivery relations.

        An installed Stable and a selected Beta can both match here: the
        invocation owner still resolves the effective channel, grants and
        execution lease. This is not an ownership assertion or an allow.
        """
        outcome = "unavailable"
        try:
            with self._read() as con:
                if self._current_state(con) is None:
                    outcome = "profile_unprepared"
                    return None
                app_filter = " AND application_id=?" if application_id else ""
                app_args = (application_id,) if application_id else ()
                self._require_current_delivery_edges(con, component_ref, application_id=application_id)
                selected_scope = (
                    """ AND EXISTS(SELECT 1 FROM application_selected_placement_index p
                                    WHERE p.application_id=s.application_id AND p.webspace_id=?)"""
                    if webspace_id else ""
                )
                scope_args = (webspace_id,) if webspace_id else ()
                selected_filter = " AND s.application_id=?" if application_id else ""
                if con.execute(
                    "SELECT 1 FROM application_selected_release_index s WHERE s.entrypoint_status='unresolved'"
                    + selected_filter + selected_scope + " LIMIT 1", (*app_args, *scope_args),
                ).fetchone() or con.execute(
                    "SELECT 1 FROM application_installation_index WHERE status='active' AND delivery_status='unresolved'"
                    + app_filter + " LIMIT 1", app_args,
                ).fetchone():
                    raise NavigationProjectionUnavailable("active_release_unresolved")
                # Include both authority witnesses for a matching Application,
                # even if only one edition delivers the requested component.
                # A selected edition may suppress the installed one at effect.
                delivery_scope = (
                    """ AND (d.source='installed' OR EXISTS(
                           SELECT 1 FROM application_selected_placement_index p
                           WHERE p.application_id=d.application_id AND p.webspace_id=?))"""
                    if webspace_id else ""
                )
                delivery_filter = " AND d.application_id=?" if application_id else ""
                rows = con.execute(
                    """WITH matching AS (
                           SELECT DISTINCT d.application_id FROM application_active_delivery_index d
                           WHERE d.component_ref=?""" + delivery_filter + delivery_scope + """
                       )
                       SELECT m.application_id,i.release_digest AS installed_digest,i.revision,i.status,
                              s.release_digest AS selected_digest,s.selection_digest,
                              EXISTS(SELECT 1 FROM application_navigation_intent n
                                     WHERE n.application_id=m.application_id AND
                                      (n.fact IN ('selection','installation') OR
                                       n.fact IN ('release:'||i.release_digest,'release:'||s.release_digest))) AS pending
                       FROM matching m
                       LEFT JOIN application_installation_index i ON i.application_id=m.application_id
                       LEFT JOIN application_selected_release_index s ON s.application_id=m.application_id
                       ORDER BY m.application_id""",
                    (component_ref, *app_args, *scope_args),
                ).fetchall()
                if any(row["pending"] for row in rows):
                    raise NavigationProjectionUnavailable("addressed_projection_pending")
                outcome = "indexed"
                return DeliveryCandidates(
                    tuple(DeliveryAuthorityCandidate(
                        row["application_id"], row["installed_digest"], row["revision"],
                        row["status"], row["selected_digest"], row["selection_digest"],
                    ) for row in rows),
                    canonical_payload_digest([dict(row) for row in rows]),
                )
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "delivery", outcome)] += 1

    @staticmethod
    def _require_current_delivery_edges(con: sqlite3.Connection, component_ref: str, *, application_id: str = "") -> None:
        app_filter = " AND application_id=?" if application_id else ""
        args = (component_ref, application_id) if application_id else (component_ref,)
        if con.execute(
            """SELECT 1 FROM application_navigation_dirty_ref
               WHERE view='delivery' AND presentation_ref IN (?, '*')""" + app_filter + " LIMIT 1", args,
        ).fetchone():
            raise NavigationProjectionUnavailable("addressed_projection_pending")

    @observe_read("application_registry.installed_package_impact")
    def installed_package_impact(
        self, component_ref: str, package_digest: str, *, offset: int, limit: int,
    ) -> InstalledApplicationImpactPage | None:
        """Page current installed references from the existing component delivery relation."""
        try:
            with self._read() as con:
                state = self._current_state(con)
                if state is None:
                    return None
                self._require_current_delivery_edges(con, component_ref)
                if con.execute(
                    """SELECT 1 FROM application_installation_index
                       WHERE status='active' AND delivery_status='unresolved' LIMIT 1""",
                ).fetchone():
                    raise NavigationProjectionUnavailable("active_release_unresolved")
                # The indexed component relation supplies candidates. Only a
                # candidate's exact installed descriptor is joined and examined.
                rows = con.execute(
                    """SELECT d.application_id,d.relation,i.release_digest,i.revision,
                              p.descriptor_digest AS interface_digest
                       FROM application_active_delivery_index d
                       CROSS JOIN application_installation_index i ON i.application_id=d.application_id
                       LEFT JOIN application_release_interface p ON p.application_id=i.application_id
                           AND p.release_digest=i.release_digest AND p.compiler_version=?
                       WHERE d.component_ref=? AND d.source='installed' AND i.status='active'
                       AND (p.descriptor_digest IS NULL OR EXISTS(
                           SELECT 1 FROM json_each(p.payload_json,
                               CASE d.relation WHEN 'component' THEN '$.components' ELSE '$.dependencies' END) member
                           WHERE json_extract(member.value,'$.component_ref')=d.component_ref
                             AND json_extract(member.value,'$.package_digest')=?
                       ))
                       ORDER BY d.application_id LIMIT ? OFFSET ?""",
                    (RELEASE_INTERFACE_COMPILER_VERSION, component_ref, package_digest, limit, offset),
                ).fetchall()
                if any(row["interface_digest"] is None for row in rows):
                    raise NavigationProjectionUnavailable("active_release_unresolved")
                return InstalledApplicationImpactPage(
                    state["epoch_id"], int(state["generation"]), tuple({
                        "application_id": row["application_id"], "release_digest": row["release_digest"],
                        "installation_revision": row["revision"], "relation": row["relation"],
                    } for row in rows),
                )
        except sqlite3.DatabaseError as exc:
            raise NavigationProjectionUnavailable("registry_read_failed") from exc

    @observe_read("application_registry.installed_cbs_dependency_impact")
    def installed_cbs_dependency_impact(
        self, members: Mapping[str, tuple[str, str]], *, offset: int, limit: int,
    ) -> InstalledApplicationImpactPage | None:
        """Join matching committed CBS members with exact active installations."""
        releases = json.dumps({application_id: value[0] for application_id, value in members.items()})
        try:
            with self._read() as con:
                state = self._current_state(con)
                if state is None:
                    return None
                if members and con.execute(
                    """SELECT 1 FROM json_each(?) m CROSS JOIN application_navigation_intent n
                       ON n.application_id=m.key AND n.fact='installation' LIMIT 1""", (releases,),
                ).fetchone():
                    raise NavigationProjectionUnavailable("addressed_projection_pending")
                rows = con.execute(
                    """SELECT i.application_id,i.release_digest,i.revision
                       FROM json_each(?) m CROSS JOIN application_installation_index i
                       ON i.application_id=m.key AND i.release_digest=m.value AND i.status='active'
                       ORDER BY i.application_id LIMIT ? OFFSET ?""", (releases, limit, offset),
                ).fetchall() if members else ()
                return InstalledApplicationImpactPage(
                    state["epoch_id"], int(state["generation"]), tuple({
                        "application_id": row["application_id"], "release_digest": row["release_digest"],
                        "installation_revision": row["revision"], "admission_digest": members[row["application_id"]][1],
                    } for row in rows),
                )
        except sqlite3.DatabaseError as exc:
            raise NavigationProjectionUnavailable("registry_read_failed") from exc

    @observe_read("application_registry.installed_component_candidates")
    def installed_component_candidates(
        self, component_refs: frozenset[str],
    ) -> tuple[tuple[str, InstallationCandidate], ...] | None:
        """Find current installed references for the requested components."""
        requested = _json(sorted(component_refs))
        with self._read() as con:
            if self._current_state(con) is None:
                return None
            if con.execute(
                """SELECT 1 FROM application_navigation_dirty_ref
                   WHERE view='installed_component'
                     AND presentation_ref IN (SELECT value FROM json_each(?)) LIMIT 1""",
                (requested,),
            ).fetchone():
                raise NavigationProjectionUnavailable("addressed_projection_pending")
            rows = con.execute(
                """SELECT c.component_ref,i.application_id,i.release_digest,i.revision
                   FROM json_each(?) requested
                   CROSS JOIN application_component_index c
                     ON c.source_kind=? AND c.component_ref=requested.value
                   JOIN application_installation_index i ON i.application_id=c.application_id
                   WHERE i.status<>'removed' ORDER BY c.component_ref,i.application_id""",
                (requested, APPLICATION_STORE_SOURCE_KIND),
            )
            return tuple((row["component_ref"], InstallationCandidate(
                row["application_id"], row["release_digest"], row["revision"],
            )) for row in rows)

    @observe_read("application_registry.component_candidates")
    def component_candidates(
        self, component_ref: str, *, webspace_id: str = "", installed_compatibility: bool = True,
        trial_only: bool = False, include_runtime_entrypoints: bool = False,
        include_placements: bool = True,
    ) -> ComponentCandidates | None:
        """Addressed component discovery from one SQLite read cut.

        The returned records are candidates, not execution leases or policy
        results. A real consumer rechecks one matching authority before use.
        """
        from .registry_catalog import workspace_placement_generation

        outcome = "unavailable"
        try:
            with self._read() as con:
                state = self._current_state(con)
                if state is None:
                    outcome = "profile_unprepared"
                    return None
                placements = workspace_placement_generation(con, webspace_id) if webspace_id else None
                result = self._component_candidates_in_cut(
                    con, state, component_ref, webspace_id=webspace_id,
                    installed_compatibility=installed_compatibility, trial_only=trial_only,
                    include_runtime_entrypoints=include_runtime_entrypoints, include_placements=include_placements,
                    generation=self._component_generation(state, placements),
                )
                outcome = "indexed"
                return result
        except (sqlite3.DatabaseError, ValueError, KeyError) as exc:
            raise NavigationProjectionUnavailable("registry_read_failed") from exc
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "component", outcome)] += 1

    @observe_read("application_registry.component_candidates_batch")
    def scenario_open_candidates(
        self, component_refs: Sequence[str], *, webspace_id: str, expected_cut: MaterializationReadCut,
    ) -> ScenarioOpenCandidateBatch:
        """Observe bounded menu candidates under one exact Workspace owner cut.

        Each returned item has the same scoped discovery law as the ordinary
        exact Open. An unreadable candidate is not an empty result or a
        permission. A changed shared cut invalidates the entire observation.
        """
        from .registry_catalog import desktop_projection_pending

        refs = tuple(component_refs)
        if (not webspace_id or not refs or len(refs) > 16
                or any(not isinstance(ref, str) or not ref.startswith("scenario:") or not ref[9:] for ref in refs)
                or len(set(refs)) != len(refs)):
            raise ValueError("bounded addressed scenario candidates are required")
        outcome = "unavailable"
        try:
            with self._read() as con:
                state = self._current_state(con)
                if state is None or desktop_projection_pending(con, webspace_id=webspace_id):
                    raise NavigationProjectionUnavailable("component_projection_changed")
                current = self._materialization_cut_in_read(con, state, space="workspace", webspace_id=webspace_id)
                if not expected_cut.same_identity(current):
                    raise NavigationProjectionUnavailable("component_projection_changed")
                records = []
                unavailable = []
                for ref in refs:
                    try:
                        records.append(self._component_candidates_in_cut(
                            con, state, ref, webspace_id=webspace_id, installed_compatibility=True,
                            trial_only=False, include_runtime_entrypoints=True, include_placements=True,
                            generation=current.generation,
                        ))
                    except (NavigationProjectionUnavailable, ValueError, KeyError, TypeError, AttributeError):
                        unavailable.append(ref)
                outcome = "indexed" if not unavailable else "indexed_with_unavailable"
                return ScenarioOpenCandidateBatch(tuple(records), tuple(unavailable))
        except sqlite3.DatabaseError as exc:
            raise NavigationProjectionUnavailable("registry_read_failed") from exc
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), "scenario_open_batch", outcome)] += 1

    def _component_candidates_in_cut(
        self, con: sqlite3.Connection, state: sqlite3.Row, component_ref: str, *,
        webspace_id: str, installed_compatibility: bool, trial_only: bool,
        include_runtime_entrypoints: bool, include_placements: bool, generation: int,
    ) -> ComponentCandidates:
        """The single addressed discovery implementation, including dirty fences."""
        if con.execute(
            """SELECT 1 FROM application_navigation_dirty_ref
               WHERE view='selected_component' AND presentation_ref IN (?, '*') LIMIT 1""",
            (component_ref,),
        ).fetchone():
            raise NavigationProjectionUnavailable("addressed_projection_pending")
        if (webspace_id or include_placements) and con.execute(
            """SELECT 1 FROM application_navigation_dirty_ref d
               JOIN application_active_delivery_index c ON c.application_id=d.application_id
               WHERE d.view='placement_only' AND (?='' OR d.presentation_ref=?)
                 AND c.source='selected' AND c.relation='component' AND c.component_ref=? LIMIT 1""",
            (webspace_id, webspace_id, component_ref),
        ).fetchone():
            raise NavigationProjectionUnavailable("addressed_projection_pending")
        scope = (
            """ AND EXISTS(SELECT 1 FROM application_selected_placement_index p
                            WHERE p.application_id=s.application_id AND p.webspace_id=?)"""
            if webspace_id else ""
        )
        scope_args = (webspace_id,) if webspace_id else ()
        from .registry_catalog import selected_edition_from_row, selected_placement_from_row
        edition_columns = "s.application_id,s.release_digest,e.edition_revision,e.payload_json AS edition_json"
        edition_join = " LEFT JOIN application_selected_edition_index e ON e.application_id=s.application_id"
        unresolved = con.execute(
            "SELECT " + edition_columns + " FROM application_selected_release_index s"
            + edition_join + " WHERE s.entrypoint_status='unresolved'" +
            scope + ("" if trial_only else " LIMIT 1"), scope_args,
        ).fetchall()
        if any(
            not trial_only or selected_edition_from_row(row).runtime_root_ref != "workspace"
            for row in unresolved
        ):
            raise NavigationProjectionUnavailable("selected_release_unresolved")
        placement_columns = """,p.webspace_id AS placement_webspace_id,
            p.revision AS placement_revision,p.payload_json AS placement_json"""
        # Scoped discovery joins the exact room row. Do not fetch or
        # decode an application-wide placement array on this path.
        placement_join = (
            " JOIN application_selected_placement_index p ON p.application_id=s.application_id AND p.webspace_id=?"
            if webspace_id else ""
        )
        rows = con.execute(
            "SELECT " + edition_columns + (placement_columns if webspace_id else "")
            + """ FROM application_active_delivery_index c
               JOIN application_selected_release_index s ON s.application_id=c.application_id"""
            + edition_join + placement_join + """
               WHERE c.source='selected' AND c.relation='component' AND c.component_ref=?""" +
            " ORDER BY s.application_id",
            (*scope_args, component_ref),
        ).fetchall()
        editions = []
        placement_values = []
        for row in rows:
            edition = selected_edition_from_row(row)
            if trial_only and edition.runtime_root_ref == "workspace":
                continue
            editions.append(edition)
            if webspace_id:
                placement_values.append(selected_placement_from_row(row, edition))
        if include_placements and not webspace_id and editions:
            # A caller explicitly requesting all actual placements
            # hydrates one header per logical owner and one payload
            # per room in this same cut. Logical-only reads never
            # open the placement relation.
            by_id = {edition.application_id: edition for edition in editions}
            for row in con.execute(
                "SELECT p.application_id" + placement_columns + """
                   FROM application_active_delivery_index c
                   JOIN application_selected_release_index s ON s.application_id=c.application_id
                   JOIN application_selected_placement_index p ON p.application_id=s.application_id
                   WHERE c.source='selected' AND c.relation='component' AND c.component_ref=?
                   ORDER BY p.application_id,p.webspace_id""", (component_ref,),
            ):
                edition = by_id.get(row["application_id"])
                if edition is not None:  # trial_only may exclude a Workspace edition
                    placement_values.append(selected_placement_from_row(row, edition))
        selections = tuple(placement_values)
        installations: tuple[InstallationCandidate, ...] = ()
        if not editions and installed_compatibility and not trial_only:
            if con.execute(
                """SELECT 1 FROM application_navigation_dirty_ref
                   WHERE view='installed_component' AND presentation_ref=? LIMIT 1""",
                (component_ref,),
            ).fetchone():
                raise NavigationProjectionUnavailable("addressed_projection_pending")
            installations = tuple(InstallationCandidate(
                row["application_id"], row["release_digest"], row["revision"],
            ) for row in con.execute(
                """SELECT i.application_id,i.release_digest,i.revision
                   FROM application_component_index c
                   JOIN application_installation_index i ON i.application_id=c.application_id
                   WHERE c.source_kind=? AND c.component_ref=? AND i.status='active'
                   ORDER BY i.application_id""",
                (APPLICATION_STORE_SOURCE_KIND, component_ref),
            ))
        runtime_ids = None
        if include_runtime_entrypoints:
            # Open consults the existing global channel only when
            # there is no explicit placement in this room. Discover
            # both relevant relations in the same transaction.
            runtime_ids = () if editions else self._runtime_entrypoint_ids(con, component_ref)
        return ComponentCandidates(
            selections, installations, generation, state["epoch_id"],
            runtime_ids, tuple(editions), component_ref, webspace_id,
            installed_compatibility, trial_only, include_placements,
        )

    @observe_read("application_registry.lookup")
    def lookup(self, presentation_ref: str, *, runtime: bool) -> tuple[str, ...] | None:
        """Ready empty result is distinct from an unprepared compatibility profile.

        This is private candidate discovery. The caller must still verify the
        selected release, channel, admission and current policy at the owner.
        """
        view = "runtime" if runtime else "definition"
        outcome = "unavailable"
        try:
            with self._read() as con:
                if con is None:
                    outcome = "profile_unprepared"
                    return None
                state = self._state(con)
                if state["ready"] == 0 or state["profile_version"] != NAVIGATION_PROFILE_VERSION:
                    outcome = "profile_unprepared"
                    return None
                if state["ready"] != 1:
                    raise NavigationProjectionUnavailable("registry_rebuilding")
                if runtime:
                    result = self._runtime_entrypoint_ids(con, presentation_ref)
                    outcome = "indexed"
                    return result
                if con.execute(
                    """SELECT 1 FROM application_navigation_dirty_ref
                       WHERE view=? AND presentation_ref IN (?, '*') LIMIT 1""",
                    (view, presentation_ref),
                ).fetchone():
                    raise NavigationProjectionUnavailable("addressed_projection_pending")
                rows = con.execute(
                    """SELECT DISTINCT application_id FROM application_entrypoint_index
                       WHERE source_kind=? AND presentation_ref=? ORDER BY application_id""",
                    (APPLICATION_STORE_SOURCE_KIND, presentation_ref),
                ).fetchall()
                outcome = "indexed"
                return tuple(row[0] for row in rows)
        except sqlite3.DatabaseError as exc:
            raise NavigationProjectionUnavailable("registry_read_failed") from exc
        finally:
            with _LOOKUP_LOCK:
                _LOOKUP_COUNTS[(str(self.registry.db_path), view, outcome)] += 1

    @staticmethod
    def _runtime_entrypoint_ids(con: sqlite3.Connection, presentation_ref: str) -> tuple[str, ...]:
        if con.execute(
            """SELECT 1 FROM application_navigation_dirty_ref
               WHERE view='runtime' AND presentation_ref IN (?, '*') LIMIT 1""", (presentation_ref,),
        ).fetchone():
            raise NavigationProjectionUnavailable("addressed_projection_pending")
        # A definition can change concurrently with a different fact family.
        if con.execute(
            """SELECT 1 FROM application_entrypoint_index e
               JOIN application_navigation_intent i ON i.application_id=e.application_id
               WHERE e.source_kind=? AND e.presentation_ref=?
                 AND (i.fact='definition' OR i.fact LIKE 'release:%'
                   OR (i.fact='selection' AND NOT EXISTS (
                       SELECT 1 FROM application_navigation_dirty_ref d WHERE d.application_id=i.application_id
                         AND d.fact=i.fact AND d.view='placement_only'))) LIMIT 1""",
            (APPLICATION_STORE_SOURCE_KIND, presentation_ref),
        ).fetchone():
            raise NavigationProjectionUnavailable("addressed_projection_pending")
        rows = con.execute(
            """SELECT e.application_id AS application_id, s.entrypoint_status AS entrypoint_status
               FROM application_selected_entrypoint_index e
               JOIN application_selected_release_index s ON s.application_id=e.application_id
               WHERE e.presentation_ref=?
               UNION
               SELECT e.application_id AS application_id, s.entrypoint_status AS entrypoint_status
               FROM application_entrypoint_index e
               JOIN application_selected_release_index s ON s.application_id=e.application_id
               WHERE e.source_kind=? AND e.presentation_ref=?
                 AND s.entrypoint_status IN ('legacy','unresolved','invalid')
               ORDER BY application_id""",
            (presentation_ref, APPLICATION_STORE_SOURCE_KIND, presentation_ref),
        ).fetchall()
        if any(row["entrypoint_status"] == "invalid" for row in rows):
            raise NavigationProjectionUnavailable("invalid_release_entrypoint")
        if any(row["entrypoint_status"] == "unresolved" for row in rows):
            raise NavigationProjectionUnavailable("selected_release_unresolved")
        return tuple(row["application_id"] for row in rows)

    def rebuild(self, store, *, cancelled: Callable[[], bool] = lambda: False,
                only_if_unprepared: bool = False, owner_lock_timeout_s: float = 30.0) -> dict[str, Any]:
        """Explicit current-source reconciliation, never invoked by lookup.

        File owners are frozen by the existing mutation lock. Channel writes
        publish their intent *inside* an exclusive channel transaction before
        commit; the channel snapshot either sees the settled authority or
        fails on its lock. The generation CAS excludes mutations started or
        projected while the authority snapshot was gathered.
        """
        from adaos.services.runtime_boot_progress import observe_application_registry_preparation
        from .registry_catalog import _existing
        from .registry_definition_watch import external_definition_matches, native_record_digest
        from .store import NavigationSourceObservation

        def check_cancelled() -> None:
            if cancelled():
                raise NavigationProjectionUnavailable("rebuild_cancelled")

        phases_ms: dict[str, float] = {}

        def finish_phase(name: str, started: float) -> float:
            now = time.perf_counter()
            phases_ms[name] = round((now - started) * 1000, 3)
            return now

        phase = time.perf_counter()
        with (mutation_lock(store.lock_path, timeout_s=owner_lock_timeout_s),
              observe_application_registry_preparation(self.registry.state_dir)):
            phase = finish_phase("owner_lock_wait", phase)
            check_cancelled()
            with self._write() as con:
                state = self._state(con)
                publisher_channels_prepared = bool(state["publisher_channels_ready"])
                if state["ready"] == 1:
                    if only_if_unprepared and state["profile_version"] == NAVIGATION_PROFILE_VERSION and publisher_channels_prepared:
                        return {"status": "ready", "generation": int(state["generation"]), "reused": True}
                    con.execute(
                        "UPDATE application_navigation_state SET ready=-1,generation=generation+1 WHERE singleton=1"
                    )
                generation = int(self._state(con)["generation"])
                witness = self.registry._get_meta(con, _NAVIGATION_WITNESS_META_KEY) if only_if_unprepared else None
                pending_releases = [
                    (row["application_id"], row["fact"].removeprefix("release:"))
                    for row in con.execute(
                        "SELECT application_id,fact FROM application_navigation_intent WHERE fact LIKE 'release:%'"
                    )
                ]
                pending_records = {
                    (row["application_id"], row["fact"])
                    for row in con.execute("""SELECT application_id,fact FROM application_navigation_intent
                                             WHERE fact IN ('definition','installation')""")
                }
                external_definitions = {
                    row[0]: (_existing(con, row[0]) or {}).get("application")
                    for row in con.execute("""SELECT application_id FROM application_navigation_dirty_ref
                                              WHERE view='external_definition' AND fact='definition'""")
                }
                reconcile_catalog = (
                    isinstance(witness, dict) and witness.get("epoch_id") == state["epoch_id"]
                    and witness.get("generation") == generation
                    and not con.execute("SELECT 1 FROM application_navigation_intent LIMIT 1").fetchone()
                )
                reusable = (
                    reconcile_catalog and bool(witness.get("source_digest") or witness.get("non_definition_digest"))
                    and isinstance(witness.get("release_refs"), list)
                    and all(isinstance(ref, list) and len(ref) == 2 and all(isinstance(value, str) for value in ref)
                            for ref in witness["release_refs"])
                )
            phase = finish_phase("initial_projection_cut", phase)
            observed_definitions = None
            verified_definitions = None
            observed_installations = None
            observed_grants = None
            observed_channel_sets = None
            runtime_preparation = RuntimeChannelCatalogPreparation()
            if reusable:
                observation = NavigationSourceObservation()
                source_digest = store.navigation_source_digest(witness["release_refs"], observation=observation)
                if source_digest is not None:
                    observed_definitions = observation.definition_digests
                    observed_installations = observation.installation_digests
                    observed_grants = observation.grant_digests
                    observed_channel_sets = observation.channel_set_digests
                    runtime_preparation.observed_digests = observation.runtime_channel_digests
                phase = finish_phase("source_witness_verification", phase)
                reuse_mode = None
                definition_updates = {}
                if source_digest is not None and source_digest == witness.get("source_digest"):
                    reuse_mode = "source_witness_reused"
                elif source_digest is not None and observation.non_definition_digest == witness.get("non_definition_digest"):
                    with self._read() as con:
                        if con is not None:
                            verified_definitions = self._reconciled_definition_sources(con, check_cancelled)
                    if verified_definitions is not None and verified_definitions.keys() == observation.definition_digests.keys():
                        if all(verified_definitions[path][0] == digest for path, digest in observation.definition_digests.items()):
                            reuse_mode = "definition_witnesses_reused"
                        else:
                            with self._read() as con:
                                preferred_applications = {row[0] for row in con.execute("""
                                    SELECT application_id FROM application_selected_edition_index WHERE payload_json IS NOT NULL
                                    UNION SELECT application_id FROM application_installation_index WHERE status!='removed'
                                """)} if con is not None else set()
                            definition_updates = self._reconcile_definition_edits(
                                store, verified_definitions, observation.definition_digests,
                                preferred_applications=preferred_applications, check_cancelled=check_cancelled,
                            )
                            if definition_updates is not None:
                                reuse_mode = "definition_edits_reconciled"
                    phase = finish_phase("definition_witness_verification", phase)
                if reuse_mode is not None and publisher_channels_prepared:
                    check_cancelled()
                    with self._write() as con:
                        phase = finish_phase("projection_write_wait", phase)
                        if int(self._state(con)["generation"]) != generation:
                            raise NavigationProjectionUnavailable("authority_changed_during_rebuild")
                        catalog_writes = 0
                        for app_id, (payload, digest) in definition_updates.items():
                            check_cancelled()
                            if self._apply_definition(con, app_id, payload, source_bytes_digest=digest, verify_existing=True):
                                catalog_writes += 1
                        finish_phase("projection_materialization", phase)
                        definitions_validated = len(definition_updates)
                        definitions_reused = len(observation.definition_digests) - definitions_validated
                        self._publish_navigation_generation(
                            con, source_digest=source_digest, release_refs=witness["release_refs"],
                            non_definition_digest=observation.non_definition_digest,
                            preparation={"mode": reuse_mode, "catalog_headers_written": catalog_writes,
                                         "definitions_validated": definitions_validated, "definitions_reused": definitions_reused,
                                         "phases_ms": phases_ms},
                        )
                    return {"status": "ready", "generation": generation + 1, "reused": not definition_updates,
                            "catalog_headers_written": catalog_writes, "definitions_validated": definitions_validated,
                            "definitions_reused": definitions_reused}
            prepared_grants = ()
            prepared_installations = {}
            prepared_channels = ()
            preferred_channels = set()
            if reconcile_catalog:
                with self._read() as con:
                    if con is not None:
                        prepared_grants = prepared_grant_sources(con)
                        prepared_installations = self._reconciled_installation_sources(con, check_cancelled)
                        runtime_preparation.prepared_sources = reuse_runtime_channel_sources(con, check_cancelled)
                        prepared_channels = prepared_channel_set_sources(con)
                        preferred_channels.update(row[0] for row in con.execute("""
                            SELECT application_id FROM application_selected_edition_index
                            WHERE payload_json IS NOT NULL OR transition_pending=1
                        """))
            native_sources_started = phase
            owners = store.read_navigation_installations_and_grants(
                prepared_installations=prepared_installations, observed_installations=observed_installations,
                prepared_grants=prepared_grants, observed_grants=observed_grants, check_cancelled=check_cancelled,
            )
            installation_by_id = owners.installations
            installations = tuple(installation_by_id[key] for key in sorted(installation_by_id))
            grants = owners.grants
            for app_id, fact in pending_records:
                if fact != "installation" or app_id not in installation_by_id:
                    continue
                validation = self.current_record_validation_source(app_id, ApplicationRecordFact.INSTALLATION)
                source, observed = store.observe_current_record(app_id, ApplicationRecordFact.INSTALLATION, validation)
                current = installation_by_id[app_id]
                if (observed is None or canonical_payload_digest(observed.to_dict()) != current.record_digest
                        or source["content_digest"] != current.source_bytes_digest):
                    raise NavigationProjectionUnavailable("installation_source_changed_during_rebuild")
            phase = finish_phase("installation_and_grant_reads", phase)
            preferred_channels.update(item.application_id for item in installations if item.status != "removed")
            runtime_preparation.preferred_keys = frozenset(runtime_channel_record_key(app_id) for app_id in preferred_channels)
            channel_sets, channel_set_digests, reused_channel_sets = store.read_navigation_channel_sets(
                prepared_sources=prepared_channels, observed_digests=observed_channel_sets,
                preferred_applications=preferred_channels, check_cancelled=check_cancelled,
            )
            check_cancelled()
            try:
                pending_runtime_fences: set[str] = set()
                snapshots, _ = store.runtime_channel_catalog_snapshot(
                    include_pending=False, pending_application_ids=pending_runtime_fences,
                    preparation=runtime_preparation,
                )
            except RuntimeChannelConflict as exc:
                raise NavigationProjectionUnavailable("selection_authority_unavailable") from exc
            phase = finish_phase("channel_reads", phase)
            grouped = {snapshot.application_id: snapshot for snapshot in snapshots}
            selected = {app_id: snapshot.selected_edition for app_id, snapshot in grouped.items()
                        if snapshot.selected_edition is not None}
            preferred_applications = set(selected) | {item.application_id for item in installations if item.status != "removed"}
            if reconcile_catalog and verified_definitions is None:
                with self._read() as con:
                    if con is not None:
                        verified_definitions = self._reconciled_definition_sources(con, check_cancelled)
            definitions, definition_digests, reused_definitions = store.read_navigation_definitions(
                prepared=verified_definitions or {}, preferred_applications=preferred_applications,
                check_cancelled=check_cancelled, observed_digests=observed_definitions,
            )
            for app_id, previous in external_definitions.items():
                current = definitions.get(app_id)
                if current is None or not external_definition_matches(store, previous, Application.from_mapping(current)):
                    raise NavigationProjectionUnavailable("external_definition_requires_owner_repair")
            phase = finish_phase("definition_reads", phase)
            descriptors: dict[tuple[str, str], dict[str, Any] | None] = {}
            pending_release_refs = set(pending_releases)
            pending_release_values = {}
            for app_id, edition in selected.items():
                if app_id not in definitions:
                    raise NavigationProjectionUnavailable("selection_definition_missing")
                pending_releases.append((app_id, edition.release_digest))
            pending_releases.extend((item.application_id, item.installed_release_digest)
                                    for item in installations if item.status != "removed")
            pending_releases.extend(
                (app_id, release_digest) for app_id, channel_set in channel_sets.items()
                for release_digest in channel_set.channels.values() if release_digest
            )
            release_refs = sorted(set(pending_releases))
            release_record_digests = {}
            reconciled_interfaces = set()
            with (self._read() if reconcile_catalog and release_refs else nullcontext()) as prepared:
                for app_id, release_digest in release_refs:
                    check_cancelled()
                    address = (app_id, release_digest)
                    if (not release_digest.startswith("sha256:") or len(release_digest) != 71
                            or any(char not in "0123456789abcdef" for char in release_digest[7:])):
                        raise NavigationProjectionUnavailable("invalid_release_identity")
                    descriptor = None
                    try:
                        release, record_digest = store._verified_release_record(app_id, release_digest)
                    except FileNotFoundError:
                        pass
                    else:
                        release_record_digests[address] = record_digest
                        if prepared is not None:
                            descriptor = self._reconciled_release_interface(prepared, release, record_digest)
                        if descriptor is not None:
                            reconciled_interfaces.add(address)
                        else:
                            descriptor = prepare_release_interface(release)
                        if address in pending_release_refs:
                            store._require_release_owner(release)
                            pending_release_values[address] = release
                    descriptors[address] = descriptor
            phase = finish_phase("release_and_interface_reads", phase)
            observation = NavigationSourceObservation()
            source_digest = store.navigation_source_digest(
                release_refs, definition_digests=definition_digests, owner_record_digests=owners.digests | channel_set_digests,
                release_record_digests=release_record_digests, observation=observation,
                runtime_channel_digests={
                    key: value.content_digest.removeprefix("sha256:")
                    for key, value in runtime_preparation.current_sources.items()
                },
            )
            for app_id in external_definitions:
                check_cancelled()
                path = self.current_record_validation_source(app_id, ApplicationRecordFact.DEFINITION).path
                expected = definition_digests.get(path)
                if expected is None or native_record_digest(path) != "sha256:" + expected:
                    raise NavigationProjectionUnavailable("external_definition_changed_during_recovery")
            phase = finish_phase("source_digest_verification", phase)
            phases_ms["native_sources"] = round((phase - native_sources_started) * 1000, 3)
            retained_installations = {
                app_id for app_id in owners.reused_installations
                if installation_by_id[app_id].status == "removed"
            }
            retained_installation_ids = _json(sorted(retained_installations))
            retained_empty_channels = {
                app_id for app_id in runtime_preparation.reused if grouped[app_id].selected_edition is None
            }
            with self._write() as con:
                phase = finish_phase("projection_write_wait", phase)
                check_cancelled()
                if int(self._state(con)["generation"]) != generation:
                    raise NavigationProjectionUnavailable("authority_changed_during_rebuild")
                prior_entrypoints = {}
                if reconcile_catalog:
                    # Check the complete prepared row against freshly verified
                    # definitions so unchanged rows can survive reconciliation.
                    for row in con.execute("""
                        SELECT application_id,entrypoint_id,presentation_ref,is_default,supported_surfaces_json,
                               binding_summary_json,payload_digest,payload_json
                        FROM application_entrypoint_index WHERE source_kind=? ORDER BY application_id,entrypoint_id
                    """, (APPLICATION_STORE_SOURCE_KIND,)):
                        if row[0] in definitions:
                            prior_entrypoints.setdefault(row[0], []).append(row[1:])
                    con.execute("""
                        DELETE FROM application_entrypoint_index WHERE source_kind=?
                        AND application_id NOT IN (SELECT value FROM json_each(?))
                    """, (APPLICATION_STORE_SOURCE_KIND, _json(list(definitions))))
                else:
                    con.execute("DELETE FROM application_entrypoint_index WHERE source_kind=?", (APPLICATION_STORE_SOURCE_KIND,))
                con.execute("DELETE FROM application_selected_entrypoint_index")
                con.execute("DELETE FROM application_selected_release_index")
                if retained_empty_channels:
                    con.execute("""DELETE FROM application_selected_edition_index
                                   WHERE application_id NOT IN (SELECT value FROM json_each(?))""",
                                (_json(sorted(retained_empty_channels)),))
                else:
                    con.execute("DELETE FROM application_selected_edition_index")
                con.execute("DELETE FROM application_active_delivery_index")
                con.execute("DELETE FROM application_selected_placement_index")
                if retained_installations:
                    con.execute("""DELETE FROM application_installation_index
                                   WHERE application_id NOT IN (SELECT value FROM json_each(?))""",
                                (retained_installation_ids,))
                else:
                    con.execute("DELETE FROM application_installation_index")
                if reconcile_catalog:
                    con.execute("""DELETE FROM application_access_grant_ref
                                   WHERE grant_id NOT IN (SELECT value FROM json_each(?))""", (_json(list(grants)),))
                else:
                    con.execute("DELETE FROM application_access_grant_ref")
                con.execute(
                    "DELETE FROM application_component_index WHERE source_kind=?",
                    (APPLICATION_STORE_SOURCE_KIND,),
                )
                from .registry_catalog import (
                    catalog_header_witnesses, clear_catalog_headers, index_catalog_search, prune_catalog_headers,
                    write_catalog_header,
                )

                if reconcile_catalog:
                    prune_catalog_headers(self.registry, con, definitions.keys())
                    prior_headers = catalog_header_witnesses(con)
                else:
                    clear_catalog_headers(self.registry, con)
                    prior_headers = None
                for (app_id, release_digest), descriptor in descriptors.items():
                    address = (app_id, release_digest)
                    if descriptor is None:
                        # A before-effect crash or a missing exact release
                        # cannot inherit a stale prepared descriptor.
                        con.execute(
                            """DELETE FROM application_release_interface
                               WHERE application_id=? AND release_digest=? AND compiler_version=?""",
                            (app_id, release_digest, RELEASE_INTERFACE_COMPILER_VERSION),
                        )
                        if address in pending_release_refs:
                            validation = self.release_validation_source(*address)
                            validation.record(self.registry, con, status="missing")
                    elif address in pending_release_values:
                        self._apply_release(con, descriptor, pending_release_values[address], release_record_digests[address])
                    elif address not in reconciled_interfaces:
                        self._put_interface(con, descriptor)
                for app_id, payload in definitions.items():
                    check_cancelled()
                    digest = None
                    if app_id not in reused_definitions:
                        validation = self.current_record_validation_source(app_id, ApplicationRecordFact.DEFINITION)
                        digest = "sha256:" + definition_digests[validation.path]
                    self._apply_definition(
                        con, app_id, payload, update_catalog=False, source_bytes_digest=digest,
                        previous_entrypoints=tuple(prior_entrypoints.get(app_id, ())),
                    )
                for installation in installations:
                    check_cancelled()
                    if installation.application_id in retained_installations:
                        continue
                    self._apply_installation_record(
                        con, installation, update_catalog=False,
                        record_validation=installation.application_id not in owners.reused_installations,
                    )
                for app_id, fact in pending_records:
                    current_ids = definitions if fact == "definition" else installation_by_id
                    if app_id not in current_ids:
                        validation = self.current_record_validation_source(app_id, ApplicationRecordFact(fact))
                        validation.record(self.registry, con, status="missing")
                for grant_id, source in grants.items():
                    if grant_id not in owners.reused_grants:
                        check_cancelled()
                        apply_grant_reference(con, source)
                empty_channels = []
                for snapshot in snapshots:
                    check_cancelled()
                    pending = snapshot.application_id in pending_runtime_fences
                    if snapshot.selected_edition is None:
                        if snapshot.application_id not in retained_empty_channels:
                            empty_channels.append((snapshot.application_id, snapshot.edition_revision,
                                                   snapshot.placements_revision, None, int(pending)))
                    else:
                        self._apply_selection(con, snapshot, None, update_catalog=False, transition_pending=pending)
                con.executemany(_UPSERT_SELECTED_EDITION, empty_channels)
                publish_runtime_channel_sources(con, runtime_preparation.current_sources, runtime_preparation.reused)
                catalog_writes = 0
                for app_id, payload in definitions.items():
                    check_cancelled()
                    installation_value = installation_by_id.get(app_id)
                    snapshot = grouped.get(app_id)
                    channel_set = channel_sets.get(app_id)
                    if write_catalog_header(
                        self.registry, con, payload,
                        installation=installation_value.payload if installation_value else None,
                        selections=[item.to_dict() for item in snapshot.placements] if snapshot else (),
                        selected_edition=(snapshot.selected_edition.to_dict()
                                          if snapshot and snapshot.selected_edition else None),
                        edition_revision=snapshot.edition_revision if snapshot else 0,
                        placements_revision=snapshot.placements_revision if snapshot else 0,
                        channels=channel_set.channels if channel_set is not None else None,
                        catalog_cleared=not reconcile_catalog,
                        verify_existing=app_id not in reused_definitions,
                        prior_headers=prior_headers,
                    ):
                        catalog_writes += 1
                prune_channel_set_sources(con, channel_sets)
                publish_channel_set_sources(con, (source for app_id, source in channel_sets.items()
                                                  if not publisher_channels_prepared or app_id not in reused_channel_sets))
                check_cancelled()
                if not reconcile_catalog:
                    index_catalog_search(self.registry, con)
                    check_cancelled()
                # Every definition and selection witness has now been read
                # under its authority barrier, including every pending
                # release's exact immutable witness (not its history).
                con.execute("""DELETE FROM application_navigation_intent
                    WHERE fact NOT LIKE 'operation:%' AND fact NOT LIKE 'authoring:%'
                    AND fact NOT LIKE 'distribution:%'""")
                finish_phase("projection_materialization", phase)
                self._publish_navigation_generation(
                    con, source_digest=source_digest, release_refs=release_refs,
                    non_definition_digest=observation.non_definition_digest,
                    preparation={"mode": "reconciled_catalog" if reconcile_catalog else "full_rebuild",
                                 "definitions_checked": len(definitions), "catalog_headers_written": catalog_writes,
                                 "definitions_validated": len(definitions) - len(reused_definitions),
                                 "definitions_reused": len(reused_definitions),
                                 "installations_validated": len(installations) - len(owners.reused_installations),
                                 "installations_reused": len(owners.reused_installations),
                                 "installation_rows_retained": len(retained_installations),
                                 "runtime_channels_validated": runtime_preparation.validated,
                                 "runtime_channels_reused": len(runtime_preparation.reused),
                                 "runtime_channel_rows_retained": len(retained_empty_channels),
                                 "channel_sets_validated": len(channel_sets) - len(reused_channel_sets),
                                 "channel_sets_reused": len(reused_channel_sets),
                                 "grants_validated": len(grants) - len(owners.reused_grants),
                                 "grants_reused": len(owners.reused_grants),
                                 "reused_release_interfaces": len(reconciled_interfaces),
                                 "phases_ms": phases_ms},
                )
            return {
                "status": "ready", "generation": generation + 1, "definitions": len(definitions),
                "definitions_validated": len(definitions) - len(reused_definitions),
                "definitions_reused": len(reused_definitions),
                "selected_applications": len(selected),
                "pending_runtime_fences": len(pending_runtime_fences),
                "installations": len(installations),
                "installations_validated": len(installations) - len(owners.reused_installations),
                "installations_reused": len(owners.reused_installations),
                "installation_rows_retained": len(retained_installations),
                "access_grants": len(grants),
                "grants_validated": len(grants) - len(owners.reused_grants),
                "grants_reused": len(owners.reused_grants),
                "runtime_channels_validated": runtime_preparation.validated,
                "runtime_channels_reused": len(runtime_preparation.reused),
                "runtime_channel_rows_retained": len(retained_empty_channels),
                "channel_sets_validated": len(channel_sets) - len(reused_channel_sets),
                "channel_sets_reused": len(reused_channel_sets),
                "catalog_headers_written": catalog_writes,
                "reused_release_interfaces": len(reconciled_interfaces),
                "prepared_selected_releases": sum(
                    descriptors[(app_id, edition.release_digest)] is not None
                    for app_id, edition in selected.items()
                ),
                "prepared_referenced_releases": sum(value is not None for value in descriptors.values()),
            }

    @staticmethod
    def _reconcile_definition_edits(
        store, prepared: Mapping[Path, tuple[str, dict[str, Any]]], observed: Mapping[Path, str],
        *, preferred_applications: Iterable[str], check_cancelled: Callable[[], None],
    ) -> dict[str, tuple[dict[str, Any], str]] | None:
        """Prepare only content edits with the same Application ownership and source membership."""
        definitions, digests, _ = store.read_navigation_definitions(
            prepared=prepared, preferred_applications=preferred_applications,
            check_cancelled=check_cancelled, observed_digests=observed,
        )
        if digests != observed:
            return None
        updates = {}
        identity_fields = ("publisher_ref", "legacy_project_id", "kind", "owner_application_id")
        for path, (digest, prior) in prepared.items():
            if digest == observed[path]:
                continue
            app_id = prior["application_id"]
            payload = definitions.get(app_id)
            if payload is None or any(payload.get(field) != prior.get(field) for field in identity_fields):
                return None
            updates[app_id] = (payload, "sha256:" + observed[path])
        return updates

    def _publish_navigation_generation(self, con: sqlite3.Connection, *, source_digest: str | None,
                                       non_definition_digest: str | None, release_refs: Sequence[tuple[str, str]],
                                       preparation: Mapping[str, Any]) -> None:
        from .registry_changes import reset_change_epoch

        reset_change_epoch(con)
        con.execute(
            """UPDATE application_navigation_state
               SET profile_version=?,ready=1,generation=generation+1,
                   desktop_generation=desktop_generation+1,access_generation=access_generation+1,
                   publisher_channels_ready=1,publisher_channel_generation=publisher_channel_generation+1,
                   epoch_id=COALESCE(epoch_id,?) WHERE singleton=1""",
            (NAVIGATION_PROFILE_VERSION, "apreg.catalog." + uuid.uuid4().hex),
        )
        state = self._state(con)
        self.registry._set_meta(con, _NAVIGATION_WITNESS_META_KEY, {
            "epoch_id": state["epoch_id"], "generation": state["generation"],
            "placement_generation": state["placement_generation"],
            "non_definition_generation": state["non_definition_generation"],
            "access_generation": state["access_generation"],
            "definition_validator_version": APPLICATION_SCHEMA,
            "compiler_version": RELEASE_INTERFACE_COMPILER_VERSION,
            "source_digest": source_digest, "non_definition_digest": non_definition_digest,
            "release_refs": release_refs,
        } if source_digest is not None else None)
        self.registry._set_meta(con, _NAVIGATION_PREPARATION_META_KEY, {
            **preparation, "schema": "adaos.application.navigation_preparation.v1",
            "epoch_id": state["epoch_id"], "generation": state["generation"], "prepared_at": utc_now(),
        })

    def recover_pending(self, store, *, limit: int = 16, older_than_seconds: float = 2.0,
                        cancelled: Callable[[], bool] = lambda: False) -> dict[str, int]:
        """Recover only addressed interrupted facts from their current owner.

        The intent token is rechecked in the projection transaction. The
        authority lock/read transaction settles an in-flight owner commit
        before observing it; a newer begin fences the old recovery. Recovery
        does not retry an effect or execute user code.
        """
        started = time.perf_counter()
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(seconds=max(0, older_than_seconds))).isoformat()
        with self._read() as con:
            state = self._state(con) if con is not None else None
            if state is None or state["ready"] != 1:
                return {"examined": 0, "recovered": 0, "pending": 0}
            epoch_id = state["epoch_id"]
            pending = tuple((NavigationIntent(row["application_id"], row["fact"], row["token"], row["placement_webspace_id"]),
                             row["queue_age_ms"], row["external_definition"]) for row in con.execute(
                """SELECT i.application_id,i.fact,i.token,(
                       SELECT MIN(d.presentation_ref) FROM application_navigation_dirty_ref d
                       WHERE d.application_id=i.application_id AND d.fact=i.fact AND d.view='placement_only'
                       HAVING COUNT(*)=1
                   ) AS placement_webspace_id, (julianday(?) - julianday(i.started_at))*86400000 AS queue_age_ms,
                   CASE WHEN i.fact='definition' THEN EXISTS(
                       SELECT 1 FROM application_navigation_dirty_ref d
                       WHERE d.application_id=i.application_id AND d.fact=i.fact AND d.view='external_definition'
                   ) ELSE 0 END AS external_definition
                   FROM application_navigation_intent i
                   WHERE i.started_at<=? AND (i.last_attempt_at IS NULL OR i.last_attempt_at<=?)
                   ORDER BY COALESCE(i.last_attempt_at,i.started_at),i.application_id,i.fact LIMIT ?""",
                (now.isoformat(), cutoff, cutoff, max(1, min(int(limit), 100))),
            ))
        phases = {"select_intents": time.perf_counter() - started, "owner_lock_wait": 0.0,
                  "native_observation": 0.0, "projection_apply": 0.0, "retry_checkpoint": 0.0}
        deferred_reasons: Counter[str] = Counter()
        max_queue_wait_ms = 0.0
        examined = recovered = 0
        for intent, queue_age_ms, external_definition in pending:
            if cancelled():
                break
            examined += 1
            max_queue_wait_ms = max(max_queue_wait_ms, (queue_age_ms or 0) + (time.perf_counter() - started) * 1000)
            finished = False
            lock_started = native_started = None
            reason = "cancelled"
            try:
                family = owner_operation_family(intent.fact)
                # Authoring writes append progress through the Application
                # owner. Never invert its owner -> Application lock order.
                native_owner = owner_for_family(store.state_dir, family) if family else None
                lock_path = native_owner.lock_path if native_owner is not None else store.lock_path
                lock_started = time.perf_counter()
                with mutation_lock(lock_path, timeout_s=0.25):
                    native_started = time.perf_counter()
                    phases["owner_lock_wait"] += native_started - lock_started
                    lock_started = None
                    if cancelled():
                        break
                    app_id = intent.application_id
                    if native_owner is not None:
                        operation_id = intent.fact.split(":", 1)[1]
                        try:
                            operation = native_owner.get(operation_id)
                        except FileNotFoundError:
                            operation = None
                        def apply(con):
                            if operation is None:
                                existing = con.execute("""SELECT 1 FROM application_owner_operation_index
                                    WHERE family=? AND operation_id=?""", (family, operation_id)).fetchone()
                                if existing is not None:
                                    raise NavigationProjectionUnavailable("owner_operation_source_missing")
                            else:
                                summary = owner_operation_summary(family, operation)
                                if summary["application_id"] != app_id:
                                    raise NavigationProjectionUnavailable("owner_operation_identity_mismatch")
                                apply_owner_operation(con, family, summary)
                    elif intent.fact in ("definition", "installation"):
                        fact = ApplicationRecordFact(intent.fact)
                        validation = self.current_record_validation_source(app_id, fact)
                        source, value = store.observe_current_record(app_id, fact, validation)
                        source_status = source["status"]
                        digest = source.get("content_digest")
                        if source_status == "invalid":
                            self.record_rejected_source(validation, digest)
                        if source_status in ("invalid", "unavailable"):
                            raise NavigationProjectionUnavailable(source["reason"])
                        if external_definition:
                            from .registry_catalog import _existing
                            from .registry_definition_watch import external_definition_matches, native_record_digest

                            with self._read() as con:
                                previous = (_existing(con, app_id) or {}).get("application") if con is not None else None
                            if not isinstance(value, Application) or not external_definition_matches(store, previous, value):
                                self.record_rejected_source(validation, digest)
                                raise NavigationProjectionUnavailable("external_definition_requires_owner_repair")
                            if native_record_digest(validation.path) != digest:
                                raise NavigationProjectionUnavailable("external_definition_changed_during_recovery")
                        descriptor = self.prepare_release_reference(app_id, value.installed_release_digest) if (
                            isinstance(value, ApplicationInstallation) and value.status != "removed") else None

                        def apply(con):
                            if fact == ApplicationRecordFact.DEFINITION:
                                self._apply_definition(con, app_id, value.to_dict() if value is not None else None,
                                                       source_bytes_digest=digest)
                            elif value is None:
                                con.execute("DELETE FROM application_installation_index WHERE application_id=?", (app_id,))
                                con.execute(
                                    "DELETE FROM application_component_index WHERE source_kind=? AND application_id=?",
                                    (APPLICATION_STORE_SOURCE_KIND, app_id),
                                )
                                self._replace_delivery_edges(con, "installed", app_id, None)
                                from .registry_catalog import update_catalog_fact
                                update_catalog_fact(self.registry, con, app_id, "installation", None)
                            else:
                                if descriptor is not None:
                                    self._put_interface(con, descriptor)
                                self._apply_installation(con, value, source_bytes_digest=digest)
                            if source_status == "missing":
                                previous = validation.read(con)
                                if previous is None or previous["validation_status"] != "removed":
                                    validation.record(self.registry, con, status="missing")
                    elif intent.fact == "selection":
                        # For a channel, its exclusive commit has settled
                        # before this read. The legacy lookup is a bounded
                        # recovery-only compatibility path.
                        observed = store.observe_application_runtime_channel(app_id, authority_only=True)
                        snapshot = observed.snapshot
                        webspace_id = intent.placement_webspace_id
                        if (webspace_id is not None and not observed.transition_pending
                                and self._matches_placement_recovery(snapshot, webspace_id)):
                            def apply(con):
                                self._apply_placement_change(con, snapshot, webspace_id)
                        else:
                            if webspace_id is not None:
                                # An unexpected native change needs full selection reconciliation.
                                intent = replace(intent, placement_webspace_id=None)
                            edition = snapshot.selected_edition
                            descriptor = None
                            if edition is not None:
                                try:
                                    release = store.get_release(app_id, edition.release_digest)
                                except FileNotFoundError:
                                    pass
                                else:
                                    descriptor = prepare_release_interface(release)
                            def apply(con):
                                if edition is not None and descriptor is None:
                                    con.execute(
                                        """DELETE FROM application_release_interface
                                           WHERE application_id=? AND release_digest=? AND compiler_version=?""",
                                        (app_id, edition.release_digest, RELEASE_INTERFACE_COMPILER_VERSION),
                                    )
                                self._apply_selection(con, snapshot, descriptor,
                                                      transition_pending=observed.transition_pending)
                    elif intent.fact == "channels":
                        digests = {}
                        try:
                            channel_set = store._read_channel_set(app_id, source_digests=digests)
                        except FileNotFoundError:
                            channel_set = {}
                        channels = dict(channel_set.get("channels") or {})
                        descriptors = [
                            descriptor for release_digest in set(channels.values()) if release_digest
                            if (descriptor := self.prepare_release_reference(app_id, release_digest)) is not None
                        ]
                        digest = "sha256:" + next(iter(digests.values())) if digests else None

                        def apply(con):
                            self._apply_channels(con, app_id, channel_set, descriptors, digest)
                    elif intent.fact.startswith("operation:"):
                        from .registry_operations import apply_operation_summary, operation_summary_payload
                        operation_id = intent.fact.removeprefix("operation:")
                        try:
                            operation = store.get_operation(operation_id)
                        except FileNotFoundError:
                            operation = None
                        if operation is not None:
                            if operation.application_id != app_id:
                                raise NavigationProjectionUnavailable("operation_identity_mismatch")
                            store._settle_committed_operation_receipts_unlocked(operation)
                        def apply(con):
                            if operation is None:
                                row = con.execute("""SELECT 1 FROM application_operation_index
                                    WHERE application_id=? AND operation_id=?
                                    UNION ALL SELECT 1 FROM application_latest_operation_index
                                    WHERE application_id=? AND operation_id=? LIMIT 1""",
                                    (app_id, operation_id, app_id, operation_id)).fetchone()
                                if row is not None:
                                    raise NavigationProjectionUnavailable("operation_source_missing")
                            else:
                                apply_operation_summary(con, operation_summary_payload(operation.to_dict()))
                    elif intent.fact.startswith("grant:"):
                        grant_id = intent.fact.removeprefix("grant:")
                        digests = {}
                        try:
                            grant = store._read_application_access_grant(grant_id, source_digests=digests)
                        except FileNotFoundError:
                            source = None
                        else:
                            if grant.application_id != app_id:
                                raise NavigationProjectionUnavailable("grant_identity_mismatch")
                            source = GrantReferenceSource.observe(grant, "sha256:" + next(iter(digests.values())))

                        def apply(con):
                            if source is None:
                                con.execute("DELETE FROM application_access_grant_ref WHERE grant_id=?", (grant_id,))
                            else:
                                apply_grant_reference(con, source)
                    elif intent.fact.startswith("release:"):
                        release_digest = intent.fact.removeprefix("release:")
                        if (not release_digest.startswith("sha256:") or len(release_digest) != 71
                                or any(char not in "0123456789abcdef" for char in release_digest[7:])):
                            raise NavigationProjectionUnavailable("invalid_release_identity")
                        try:
                            release, source_digest = store._verified_release_record(app_id, release_digest)
                        except FileNotFoundError:
                            def apply(con):
                                con.execute(
                                    """DELETE FROM application_release_interface
                                       WHERE application_id=? AND release_digest=? AND compiler_version=?""",
                                    (app_id, release_digest, RELEASE_INTERFACE_COMPILER_VERSION),
                                )
                                address = (APPLICATION_STORE_SOURCE_KIND, app_id, release_digest)
                                con.execute("""DELETE FROM application_permission_profile_index
                                               WHERE source_kind=? AND application_id=? AND release_key=?""", address)
                                con.execute("""DELETE FROM application_role_index
                                               WHERE source_kind=? AND application_id=? AND release_key=?""", address)
                                self._refresh_referenced_delivery(con, app_id, release_digest, None)
                        else:
                            descriptor = prepare_release_interface(release)
                            def apply(con):
                                self._apply_release(con, descriptor, release, source_digest)
                    else:
                        reason = "unsupported_fact"
                        continue
                    apply_started = time.perf_counter()
                    phases["native_observation"] += apply_started - native_started
                    native_started = None
                    if not cancelled():
                        finished = self._finish(intent, apply)
                        phases["projection_apply"] += time.perf_counter() - apply_started
                        if finished:
                            recovered += 1
                        else:
                            reason = "projection_not_settled"
            except Exception as exc:
                reason = exc.reason_code if isinstance(exc, NavigationProjectionUnavailable) else type(exc).__name__
                _log.debug("Application registry recovery deferred fact=%s reason=%s",
                           intent.fact.split(":", 1)[0], reason)
            finally:
                completed = time.perf_counter()
                if lock_started is not None:
                    phases["owner_lock_wait"] += completed - lock_started
                if native_started is not None:
                    phases["native_observation"] += completed - native_started
                if not finished:
                    deferred_reasons[reason] += 1
                # Rotate failures through bounded recovery rather than
                # letting one permanently unavailable fact starve the rest.
                if not finished and not cancelled():
                    try:
                        with self._write() as con:
                            con.execute(
                                """UPDATE application_navigation_intent SET last_attempt_at=?
                                   WHERE application_id=? AND fact=? AND token=?""",
                                (utc_now(), intent.application_id, intent.fact, intent.token),
                            )
                    except (sqlite3.DatabaseError, NavigationProjectionUnavailable):
                        pass
                    finally:
                        phases["retry_checkpoint"] += time.perf_counter() - completed
        if examined:
            key = (str(self.registry.db_path), epoch_id)
            with _LOOKUP_LOCK:
                reports = _RECOVERY_TIMINGS.setdefault(key, deque(maxlen=_RECOVERY_TIMING_SAMPLES))
                reports.append({
                    "completed_at": utc_now(), "examined": examined, "recovered": recovered,
                    "deferred_reasons": dict(deferred_reasons), "max_queue_wait_ms": round(max_queue_wait_ms, 3),
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
                    "phases_ms": {name: round(duration * 1000, 3) for name, duration in phases.items()},
                })
                _RECOVERY_TIMINGS.move_to_end(key)
                if len(_RECOVERY_TIMINGS) > _RECOVERY_TIMING_PROFILES:
                    _RECOVERY_TIMINGS.popitem(last=False)
        return {"examined": examined, "recovered": recovered, "pending": examined - recovered}

    def work_state(self) -> str:
        """Cheap worker decision, without inventory counts or source reads."""
        with self._read() as con:
            if con is None:
                return "unprepared"
            state = self._state(con)
            if (state["ready"] != 1 or state["profile_version"] != NAVIGATION_PROFILE_VERSION
                    or "publisher_channels_ready" not in state.keys() or not state["publisher_channels_ready"]):
                return "unprepared"
            if con.execute(
                """SELECT 1 FROM application_navigation_intent WHERE fact NOT LIKE 'operation:%'
                   AND fact NOT LIKE 'authoring:%' AND fact NOT LIKE 'distribution:%' LIMIT 1"""
            ).fetchone():
                return "pending"
            if state["operations_ready"] != 1:
                return "operations_unprepared"
            if any(not owner_operation_ready(con, family) for family in OWNER_OPERATION_FAMILIES):
                return "owner_operations_unprepared"
            if con.execute("SELECT 1 FROM application_navigation_intent LIMIT 1").fetchone():
                return "pending"
            return "ready"

    def rebuild_operations(self, store, *, reuse_sources: bool = False,
                           cancelled: Callable[[], bool] = lambda: False) -> dict[str, Any]:
        """Separate explicit recovery of latest status, never scan history on a page."""
        from .registry_operations import (
            apply_operation_record, pending_operation_references, prepared_application_operation_sources,
        )

        with mutation_lock(store.lock_path, timeout_s=30.0):
            with self._write() as con:
                # Read the cut after preparing any additive schema changes.
                state = self._state(con)
                cut = (state["epoch_id"], state["operation_generation"])
                interrupted = pending_operation_references(con)
                prepared = prepared_application_operation_sources(con) if reuse_sources else {}
            unavailable = []
            for intent in interrupted:
                if cancelled():
                    raise NavigationProjectionUnavailable("rebuild_cancelled")
                try:
                    operation = store.get_operation(intent.operation_id)
                except FileNotFoundError:
                    if intent.previously_indexed:
                        unavailable.append(intent.operation_id)
                    continue
                if operation.application_id != intent.application_id:
                    raise NavigationProjectionUnavailable("operation_identity_mismatch")
                store._settle_committed_operation_receipts_unlocked(operation)
            records = []
            reused = []
            with closing(store.observe_navigation_operation_sources(prepared)) as sources:
                for source in sources:
                    if cancelled():
                        raise NavigationProjectionUnavailable("rebuild_cancelled")
                    if source.summary is None:
                        reused.append(source.operation_id)
                    else:
                        records.append((source.summary, source.source_digest))
            with self._write() as con:
                if cancelled():
                    raise NavigationProjectionUnavailable("rebuild_cancelled")
                state = self._state(con)
                if cut != (state["epoch_id"], state["operation_generation"]):
                    raise NavigationProjectionUnavailable("operation_rebuild_cut_changed")
                con.execute("DELETE FROM application_latest_operation_index")
                if reused or unavailable:
                    # Preserve the last observation only as a fence under the
                    # unresolved intent. Byte-verified rows are also retained.
                    con.execute("""DELETE FROM application_operation_index
                        WHERE operation_id NOT IN (SELECT value FROM json_each(?))""", (_json(reused + unavailable),))
                else:
                    con.execute("DELETE FROM application_operation_index")
                for summary, source_digest in records:
                    if cancelled():
                        raise NavigationProjectionUnavailable("rebuild_cancelled")
                    apply_operation_record(con, summary, source_digest=source_digest)
                con.execute("""INSERT INTO application_latest_operation_index
                    SELECT application_id,operation_id,created_at,revision,payload_json FROM (
                        SELECT application_id,operation_id,created_at,revision,payload_json,
                               row_number() OVER (PARTITION BY application_id ORDER BY created_at DESC,operation_id DESC) AS rank
                        FROM application_operation_index
                        WHERE operation_id NOT IN (SELECT value FROM json_each(?))
                    ) WHERE rank=1""", (_json(unavailable),))
                con.execute("""DELETE FROM application_navigation_intent WHERE fact LIKE 'operation:%'
                    AND substr(fact,11) NOT IN (SELECT value FROM json_each(?))""", (_json(unavailable),))
                con.execute(
                    """UPDATE application_navigation_state SET operations_ready=1,
                       operation_generation=operation_generation+1 WHERE singleton=1"""
                )
                latest_count = con.execute("SELECT COUNT(*) FROM application_latest_operation_index").fetchone()[0]
            return {"status": "ready", "operations_examined": len(records) + len(reused),
                    "latest_operations": latest_count, "operations_unavailable": len(unavailable),
                    "operations_reused": len(reused), "operations_validated": len(records)}

    def unprepared_owner_operation_families(self) -> tuple[str, ...]:
        with self._read() as con:
            if con is None or self._state(con)["profile_version"] != NAVIGATION_PROFILE_VERSION:
                return OWNER_OPERATION_FAMILIES
            return tuple(family for family in OWNER_OPERATION_FAMILIES if not owner_operation_ready(con, family))

    def rebuild_owner_operations(self, store, family: str, *,
                                 reuse_sources: bool = False,
                                 cancelled: Callable[[], bool] = lambda: False) -> dict[str, Any]:
        """Observe native operation history and commit it against the current owner generation."""
        owner = owner_for_family(store.state_dir, family)
        owner_lock = owner.lock_path

        def check_cancelled() -> None:
            if cancelled():
                raise NavigationProjectionUnavailable("rebuild_cancelled")

        def source_stamp() -> tuple[int, int, int] | None:
            try:
                # Native record replacement also changes the directory
                # observation when it comes from an older writer.
                directory = owner.operation_directory.stat()
                return directory.st_ino, directory.st_mtime_ns, directory.st_ctime_ns
            except FileNotFoundError:
                return None

        def operation_cut(con: sqlite3.Connection) -> tuple[str | None, int, tuple[int, int, int] | None]:
            row = con.execute("SELECT generation FROM application_owner_operation_state WHERE family=?",
                              (family,)).fetchone()
            return self._state(con)["epoch_id"], int(row["generation"]), source_stamp()

        def collect(
            prepared: Mapping[str, PreparedOperationSource],
            expected_source: tuple[int, int, int] | None = None,
        ) -> tuple[list[OperationSource], bool]:
            records: list[OperationSource] = []
            with closing(owner.observe_operation_sources(prepared)) as observations:
                for index, observation in enumerate(observations):
                    check_cancelled()
                    if expected_source is not None and index % 64 == 0 and source_stamp() != expected_source:
                        return records, True
                    records.append(observation)
            return records, False

        started = time.perf_counter()
        with mutation_lock(owner_lock.with_name(".registry-owner-preparation.lock"), timeout_s=30.0):
            with mutation_lock(owner_lock, timeout_s=30.0):
                locked = time.perf_counter()
                owner_lock_wait = locked - started
                check_cancelled()
                # This fence belongs only to the family under preparation.
                with self._write() as con:
                    con.execute("UPDATE application_owner_operation_state SET ready=0 WHERE family=?", (family,))
                    advance_owner_operation(con, family)
                    initial_cut = operation_cut(con)
                    prepared = prepared_operation_sources(con, family) if reuse_sources else {}
            source_started = time.perf_counter()
            source_error = None
            try:
                records, source_changed = collect(prepared, initial_cut[2])
            except Exception as exc:
                check_cancelled()
                records, source_changed, source_error = [], False, exc
            source_elapsed = time.perf_counter() - source_started

            waiting = time.perf_counter()
            with mutation_lock(owner_lock, timeout_s=30.0):
                owner_lock_wait += time.perf_counter() - waiting
                check_cancelled()
                with self._read() as con:
                    current_cut = operation_cut(con) if con is not None else None
                if current_cut is None or current_cut[0] != initial_cut[0]:
                    return {"status": "deferred", "reason": "owner_operation_epoch_changed"}
                source_retries = int(source_changed or current_cut != initial_cut)
                if source_retries:
                    # The normal scan allows authoring writes. If it crossed
                    # a native commit, retry under the owner lock for progress
                    # even when the Application is being updated frequently.
                    retry_started = time.perf_counter()
                    records, _ = collect(prepared)
                    source_elapsed += time.perf_counter() - retry_started
                elif source_error is not None:
                    raise source_error

                projection_requested = time.perf_counter()
                with self._write() as con:
                    projection_started = time.perf_counter()
                    check_cancelled()
                    if operation_cut(con) != current_cut:
                        return {"status": "deferred", "reason": "owner_operation_cut_changed"}
                    if prepared:
                        operation_ids = _json([record.operation_id for record in records])
                        con.execute("""DELETE FROM application_owner_operation_index WHERE family=?
                                      AND operation_id NOT IN (SELECT value FROM json_each(?))""", (family, operation_ids))
                    else:
                        con.execute("DELETE FROM application_owner_operation_index WHERE family=?", (family,))
                    validated = 0
                    for record in records:
                        check_cancelled()
                        if record.summary is not None:
                            apply_owner_operation(con, family, record.summary, source_digest=record.source_digest)
                            validated += 1
                    con.execute("DELETE FROM application_navigation_intent WHERE fact LIKE ?", (family + ":%",))
                    con.execute("UPDATE application_owner_operation_state SET ready=1 WHERE family=?", (family,))
                    advance_owner_operation(con, family)
                    projection_finished = time.perf_counter()
                    preparation = {
                        "schema": "adaos.application.registry_owner_operation_preparation.v1",
                        "epoch_id": current_cut[0], "prepared_at": utc_now(),
                        "operations_examined": len(records), "source_retries": source_retries,
                        "operations_validated": validated, "operations_reused": len(records) - validated,
                        "phases_ms": {
                            "owner_lock_wait": round(owner_lock_wait * 1000, 3),
                            "projection_fence": round((source_started - locked) * 1000, 3),
                            "native_source": round(source_elapsed * 1000, 3),
                            "projection_acquire": round((projection_started - projection_requested) * 1000, 3),
                            "projection_rows": round((projection_finished - projection_started) * 1000, 3),
                        },
                    }
                    self.registry._set_meta(con, _OWNER_OPERATION_PREPARATION_META_PREFIX + family, preparation)
                return {"status": "ready", "operations_examined": len(records)}

    def invalidate_for_repair(self) -> bool:
        """Fence current reads while an explicit legacy repair rewrites rows."""
        with self._write() as con:
            if self._state(con)["ready"] != 1:
                return False
            con.execute(
                "UPDATE application_navigation_state SET ready=-1,generation=generation+1 WHERE singleton=1"
            )
            return True

    @observe_read("application_registry.navigation_diagnostics")
    def diagnostics(self) -> dict[str, Any]:
        with _LOOKUP_LOCK:
            counts = {
                f"{view}.{outcome}": count
                for (path, view, outcome), count in _LOOKUP_COUNTS.items()
                if path == str(self.registry.db_path)
            }
        with self._read() as con:
            if con is None:
                return {"status": "unprepared", "pending_intents": 0, "process_lookup_counts": counts}
            state = self._state(con)
            if state["profile_version"] != NAVIGATION_PROFILE_VERSION:
                return {"status": "unprepared", "profile_version": state["profile_version"],
                        "process_lookup_counts": counts}
            pending = con.execute(
                """SELECT CASE WHEN instr(fact,':')>0 THEN substr(fact,1,instr(fact,':')-1) ELSE fact END AS family,
                          count(*) AS count,min(started_at) AS oldest
                   FROM application_navigation_intent GROUP BY family ORDER BY family"""
            ).fetchall()
            owner_operations = {}
            for row in con.execute("""SELECT s.family,s.ready,s.generation,
                (SELECT count(*) FROM application_owner_operation_index o
                 WHERE o.family=s.family) AS current_records
                FROM application_owner_operation_state s ORDER BY s.family"""):
                family = row["family"]
                summary: dict[str, Any] = {"ready": row["ready"] == 1, "generation": row["generation"],
                                           "current_records": row["current_records"]}
                preparation = self.registry._get_meta(con, _OWNER_OPERATION_PREPARATION_META_PREFIX + family)
                if isinstance(preparation, dict) and preparation.get("epoch_id") == state["epoch_id"]:
                    summary["last_preparation"] = preparation
                owner_operations[family] = summary
            with _LOOKUP_LOCK:
                recovery = tuple(_RECOVERY_TIMINGS.get((str(self.registry.db_path), state["epoch_id"]), ()))
            recovery_queue: dict[str, Any] = {"recent_passes": len(recovery)}
            if recovery:
                recovery_queue["last_pass"] = deepcopy(recovery[-1])
                recovery_queue["p95_ms"] = {
                    metric: sorted(row[metric] for row in recovery)[ceil(.95 * len(recovery)) - 1]
                    for metric in ("elapsed_ms", "max_queue_wait_ms")
                }
            return {
                "status": {1: "ready", 0: "unprepared"}.get(state["ready"], "rebuilding"),
                "profile_version": state["profile_version"],
                "generation": state["generation"],
                "epoch_id": state["epoch_id"],
                "last_preparation": self.registry._get_meta(con, _NAVIGATION_PREPARATION_META_KEY),
                "pending_intents": sum(row["count"] for row in pending),
                "pending_by_family": {row["family"]: row["count"] for row in pending},
                "oldest_pending_at": min((row["oldest"] for row in pending), default=None),
                "recovery_queue": recovery_queue,
                "prepared_release_interfaces": con.execute("SELECT count(*) FROM application_release_interface").fetchone()[0],
                "selected_entrypoint_edges": con.execute("SELECT count(*) FROM application_selected_entrypoint_index").fetchone()[0],
                "pending_runtime_fences": con.execute(
                    "SELECT count(*) FROM application_selected_edition_index WHERE transition_pending=1"
                ).fetchone()[0],
                "active_delivery_edges": con.execute("SELECT count(*) FROM application_active_delivery_index").fetchone()[0],
                "operations_ready": bool(state["operations_ready"]),
                "latest_operations": con.execute("SELECT count(*) FROM application_latest_operation_index").fetchone()[0],
                "current_operation_records": con.execute("SELECT count(*) FROM application_operation_index").fetchone()[0],
                "operation_generation": state["operation_generation"],
                "owner_operations": owner_operations,
                "access_generation": state["access_generation"],
                "access_grant_references": con.execute("SELECT count(*) FROM application_access_grant_ref").fetchone()[0],
                "desktop_generation": state["desktop_generation"],
                "desktop_dev_generation": state["desktop_dev_generation"],
                "change_epoch_id": state["change_epoch_id"],
                "change_sequence": state["change_sequence"],
                "card_change_sequence": state["card_change_sequence"],
                "process_lookup_counts": counts,
            }
