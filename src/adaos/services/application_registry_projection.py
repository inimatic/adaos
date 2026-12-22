from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping, Sequence
import uuid

from adaos.domain.application_access import (
    ApplicationPermissionProfile,
    normalize_application_roles,
)
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.storage import mutation_lock
from adaos.services.mutation_lock import MutationLockTimeout

if TYPE_CHECKING:
    from .applications.registry_development_cbs import DevelopmentCBSPage


APPLICATION_REGISTRY_PROJECTION_SCHEMA_VERSION = 1
APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION = "apreg.local/1"
DEVELOPMENT_PROJECT_SOURCE_KIND = "dev_project"
DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND = "dev_project_manifest"
WORKSPACE_PROJECT_SOURCE_KIND = "workspace_project"
WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND = "workspace_project_manifest"
_WORKSPACE_PROJECT_CATALOG_CUT_META_KEY = "workspace_project_catalog_cut"
_PROJECT_README_MAX_BYTES = 128 * 1024
APPLICATION_STORE_SOURCE_KIND = "application_store"
APPLICATION_STORE_RECORD_SOURCE_KIND = "application_store_record"
RUNTIME_START_SNAPSHOT_TRUST_META_KEY = "runtime_start_snapshot_trust"
SNAPSHOT_FAILURE_EVIDENCE_MAX_BYTES = 65_536
ApplicationRegistryStartupStatus = Literal[
    "ready", "warming", "untrusted_rebuild", "invalid", "degraded",
]


class ApplicationRegistryProjectionError(RuntimeError):
    pass


class SnapshotReplacementPending(ApplicationRegistryProjectionError):
    reason_code = "snapshot_replacement_pending"


class DevelopmentCatalogPreparing(ApplicationRegistryProjectionError):
    reason_code = "development_catalog_preparing"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def execute_projection_schema(con: sqlite3.Connection, script: str) -> None:
    """Apply static registry DDL without committing the owner's migration."""
    if not con.in_transaction:
        con.executescript(script)
        return
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            con.execute(statement)
            statement = ""
    if statement.strip():
        raise ValueError("incomplete Application registry schema statement")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_pretty(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _load_json(value: str | bytes | None, default: Any) -> Any:
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _digest_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _digest(value: Any) -> str:
    return _digest_bytes(_json(value).encode("utf-8"))


def _source_identity(source_kind: str, resolved_path: Path) -> str:
    token = f"{source_kind}:{resolved_path}"
    return "source." + hashlib.sha256(token.encode("utf-8")).hexdigest()


def _application_store_source_identity(application_id: str) -> str:
    # One local ApplicationStore owns this record. The path is provenance
    # and may differ between the current view and an explicit repair.
    token = f"{APPLICATION_STORE_RECORD_SOURCE_KIND}:application:{application_id}"
    return "source." + hashlib.sha256(token.encode("utf-8")).hexdigest()


def _operation_id(action: str) -> str:
    return f"apreg.{action}.{uuid.uuid4().hex}"


def _search_text(*values: Any) -> str:
    return " ".join(str(value or "") for value in values).casefold()


def _like_token(value: str) -> str:
    return (
        "%"
        + str(value or "")
        .casefold()
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
        + "%"
    )


def _fts_query(value: str) -> str:
    tokens = re.findall(r"[\w.-]+", str(value or "").casefold(), flags=re.UNICODE)
    return " ".join(
        f'"{token.replace(chr(34), chr(34) + chr(34))}"' for token in tokens
    )


def _bounded_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:2000]


def _application_registry_startup_status(
    snapshot_trust: Mapping[str, Any],
    runtime_start_trust: Mapping[str, Any],
    navigation: Mapping[str, Any],
) -> tuple[ApplicationRegistryStartupStatus, str | None]:
    """Summarize current navigation readiness without conflating snapshot trust."""
    if str(snapshot_trust.get("projection_status") or "") == "invalid":
        return "invalid", str(snapshot_trust.get("reason") or "projection_invalid")

    navigation_status = str(navigation.get("status") or "")
    if navigation_status == "ready":
        pending = navigation.get("pending_intents")
        if type(pending) is not int or pending < 0:
            return "degraded", "navigation_pending_state_invalid"
        if pending:
            return "degraded", "navigation_authority_obligations_pending"
        if navigation.get("operations_ready") is not True:
            return "degraded", "operation_projection_unprepared"
        # Older diagnostic readers may not provide native owner profiles.
        # In the current profile they are explicit, independent readiness
        # observations; the aggregate startup status must not hide either.
        if "owner_operations" in navigation:
            from .applications.registry_owner_operations import OWNER_OPERATION_FAMILIES
            owners = navigation["owner_operations"]
            if not isinstance(owners, Mapping) or any(
                not isinstance(owners.get(family), Mapping) or owners[family].get("ready") is not True
                for family in OWNER_OPERATION_FAMILIES
            ):
                return "degraded", "native_operation_projection_unprepared"
        return "ready", None

    if navigation_status in {"unprepared", "rebuilding"}:
        if runtime_start_trust.get("trusted_snapshot") is True:
            return "warming", "navigation_profile_not_ready"
        reason = str(runtime_start_trust.get("reason") or "").strip()
        return "untrusted_rebuild", reason or "prior_snapshot_untrusted"

    return "degraded", "navigation_status_unknown"


def _record_payload(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return deepcopy(dict(value))
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return deepcopy(dict(to_dict()))
    return None


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    observed = getattr(value, name, default)
    if observed is not default:
        return observed
    payload = _record_payload(value)
    if payload is not None:
        return payload.get(name, default)
    return default


def _project_manifest_digest(project: Mapping[str, Any]) -> str:
    return _digest(dict(project))


def _project_readme(resolved_manifest: Path) -> str | None:
    path = resolved_manifest.parent / "README.md"
    if not path.is_file() or path.is_symlink():
        return None
    with path.open("rb") as stream:
        payload = stream.read(_PROJECT_README_MAX_BYTES + 1)
    if len(payload) > _PROJECT_README_MAX_BYTES:
        raise ApplicationRegistryProjectionError("Project README exceeds 128 KiB")
    try:
        return payload.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as exc:
        raise ApplicationRegistryProjectionError(
            "Project README must be valid UTF-8"
        ) from exc


def _project_projection_source_digest(manifest: bytes, readme: str | None) -> str:
    return _digest(
        {
            "manifest_digest": _digest_bytes(manifest),
            "readme_digest": _digest_bytes(readme.encode("utf-8")) if readme else None,
        }
    )


def _project_row(
    project: Mapping[str, Any],
    *,
    source_path: Path,
    readme: str | None,
    source_kind: str = DEVELOPMENT_PROJECT_SOURCE_KIND,
) -> dict[str, Any]:
    payload = deepcopy(dict(project))
    project_id = str(payload.get("id") or "").strip()
    catalog = (
        payload.get("catalog") if isinstance(payload.get("catalog"), Mapping) else {}
    )
    components = (
        payload.get("components")
        if isinstance(payload.get("components"), Mapping)
        else {}
    )
    owned = [
        dict(item)
        for item in components.get("owned") or []
        if isinstance(item, Mapping)
    ]
    primary = next(
        (item for item in owned if str(item.get("role") or "") == "primary"),
        owned[0] if owned else {},
    )
    manifest_digest = _project_manifest_digest(payload)
    row = {
        **payload,
        "id": project_id,
        "ref": f"project:{project_id}",
        "title": str(catalog.get("title") or project_id),
        "description": str(catalog.get("description") or ""),
        "icon": str(catalog.get("icon") or "apps-outline"),
        "icon_defined": bool(str(catalog.get("icon") or "").strip()),
        "profiles": list(payload.get("profiles") or []),
        "categories": list(catalog.get("categories") or []),
        "tags": list(catalog.get("tags") or []),
        "publication": dict(payload.get("publication") or {}),
        "install": dict(payload.get("install") or {}),
        "stage": str((payload.get("publication") or {}).get("stage") or "alpha"),
        "visibility": str(
            (payload.get("publication") or {}).get("visibility") or "unlisted"
        ),
        "default_install": bool((payload.get("install") or {}).get("default") is True),
        "primary_ref": str(primary.get("ref") or "").strip() or None,
        "source_path": str(source_path.parent),
        "manifest_digest": manifest_digest,
        "source_kind": source_kind,
        "validation_status": "valid",
    }
    if readme:
        row["readme"] = readme
    for field in ("title_i18n", "description_i18n"):
        value = catalog.get(field)
        if isinstance(value, Mapping):
            row[field] = dict(value)
    return row


def _last_known_good_project_binding(
    project: Any, *, source_ref: str, source_digest: str | None,
) -> dict[str, Any] | None:
    """Keep the verified Project address and display fields for source diagnostics."""
    if not isinstance(project, Mapping) or not source_digest or project.get("ref") != source_ref:
        return None
    manifest_digest = project.get("manifest_digest")
    if not isinstance(manifest_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_digest):
        return None
    binding = {
        "status": "stale", "ref": source_ref, "source_digest": source_digest,
        "manifest_digest": manifest_digest,
    }
    for field, limit in (("title", 256), ("version", 128), ("primary_ref", 256)):
        value = project.get(field)
        if isinstance(value, str):
            binding[field] = value[:limit]
    return binding


class ApplicationRegistryProjection:
    """Private rebuildable Application registry projection.

    The projection is a query surface.  DEV project manifests, ApplicationStore
    records, packages, grants, and skill-owned stores remain authoritative.
    """

    def __init__(self, state_dir: Path) -> None:
        # AgentPaths supplies the local state directory. Navigation readers
        # need not realpath every registry construction on the request path.
        self.state_dir = Path(os.path.abspath(os.fspath(Path(state_dir).expanduser())))

    @property
    def navigation(self):
        from .applications.registry_navigation import ApplicationNavigationProjection

        return ApplicationNavigationProjection(self)

    @property
    def federation(self):
        from .applications.registry_federation import ApplicationFederationProjection

        return ApplicationFederationProjection(self)

    @property
    def root(self) -> Path:
        return self.state_dir / "applications"

    @property
    def db_path(self) -> Path:
        return self.root / "registry.sqlite3"

    @property
    def lock_path(self) -> Path:
        return self.root / ".registry-projection.lock"

    @property
    def snapshot_failure_evidence_path(self) -> Path:
        return self.root / "snapshot-failure-evidence.json"

    def _assert_no_snapshot_replacement(self) -> None:
        from .applications.registry_snapshot_evidence import registry_snapshot_replacement_pending

        if registry_snapshot_replacement_pending(self.state_dir):
            raise SnapshotReplacementPending("Application registry snapshot replacement is pending")

    def _open_snapshot_reader(self) -> sqlite3.Connection:
        self._assert_no_snapshot_replacement()
        connection = sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        return connection

    def _connect(self) -> sqlite3.Connection:
        from .applications.registry_navigation import navigation_schema_current

        self._assert_no_snapshot_replacement()
        self.root.mkdir(parents=True, exist_ok=True)

        def connect() -> sqlite3.Connection:
            con = sqlite3.connect(self.db_path)
            try:
                con.row_factory = sqlite3.Row
                con.execute("PRAGMA foreign_keys=ON")
                con.execute("PRAGMA busy_timeout=5000")
                return con
            except BaseException:
                con.close()
                raise

        def busy(exc: sqlite3.OperationalError) -> bool:
            return (int(getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}

        def finish(con: sqlite3.Connection, *, initialize: bool) -> sqlite3.Connection:
            try:
                if initialize:
                    deadline = time.monotonic() + 5.0
                    while True:
                        try:
                            mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                            if mode != "wal":
                                raise ApplicationRegistryProjectionError("Application registry requires WAL journal mode")
                            break
                        except sqlite3.OperationalError as exc:
                            if not busy(exc) or time.monotonic() >= deadline:
                                raise
                            time.sleep(0.05)
                    if not navigation_schema_current(con):
                        # The base and specialized profiles form one schema.
                        # A cold boot or migration commits them together.
                        con.execute("BEGIN IMMEDIATE")
                self._ensure_schema(con)
                return con
            except BaseException:
                con.close()
                raise

        if self.db_path.is_file():
            con = connect()
            try:
                current = navigation_schema_current(con) and con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            except sqlite3.DatabaseError as exc:
                con.close()
                if not isinstance(exc, sqlite3.OperationalError) or not busy(exc):
                    raise
                # Another local owner can be establishing WAL/schema on a
                # fresh database. Retry only under the initialization lock.
            else:
                if current:
                    return finish(con, initialize=False)
                con.close()
        # Opening a fresh DB and changing its journal mode is itself part
        # of schema initialization. Two first-open owners must not race it.
        with mutation_lock(self.lock_path):
            self._assert_no_snapshot_replacement()
            return finish(connect(), initialize=True)

    def _ensure_schema(self, con: sqlite3.Connection) -> None:
        execute_projection_schema(con,
            """
            CREATE TABLE IF NOT EXISTS projection_epoch(
                epoch_id TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                validator_version TEXT NOT NULL,
                runtime_instance_id TEXT,
                state TEXT NOT NULL,
                shutdown_kind TEXT,
                shutdown_request_id TEXT,
                seal_status TEXT,
                trusted INTEGER NOT NULL DEFAULT 0,
                source_watermark TEXT,
                projection_digest TEXT,
                started_at TEXT NOT NULL,
                sealed_at TEXT,
                completed_at TEXT,
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS projection_epoch_latest
                ON projection_epoch(started_at DESC, epoch_id DESC);

            CREATE TABLE IF NOT EXISTS projection_source(
                source_id TEXT PRIMARY KEY,
                source_kind TEXT NOT NULL,
                source_ref TEXT NOT NULL,
                source_path TEXT NOT NULL,
                mtime_ns INTEGER,
                ctime_ns INTEGER,
                size_bytes INTEGER,
                content_digest TEXT,
                schema_digest TEXT,
                parse_status TEXT NOT NULL,
                validation_status TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                validated_at TEXT,
                payload_digest TEXT,
                error TEXT,
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS projection_source_ref
                ON projection_source(source_kind, source_ref);
            CREATE INDEX IF NOT EXISTS projection_definition_source_path
                ON projection_source(source_path) WHERE source_kind='application_store_definition_record';
            CREATE INDEX IF NOT EXISTS projection_installation_source_path
                ON projection_source(source_path) WHERE source_kind='application_store_installation_record';
            CREATE INDEX IF NOT EXISTS projection_source_validation
                ON projection_source(source_kind, validation_status);

            CREATE TABLE IF NOT EXISTS application_index(
                source_kind TEXT NOT NULL,
                application_id TEXT NOT NULL,
                source_ref TEXT NOT NULL,
                source_id TEXT,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                version TEXT,
                publisher_ref TEXT,
                visibility TEXT,
                lifecycle TEXT,
                installed INTEGER NOT NULL DEFAULT 0,
                local_beta INTEGER NOT NULL DEFAULT 0,
                release_digest TEXT,
                stable_release_digest TEXT,
                prerelease_release_digest TEXT,
                source_path TEXT,
                search_text TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                validation_status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY(source_kind, application_id)
            );
            CREATE INDEX IF NOT EXISTS application_index_search
                ON application_index(source_kind, validation_status, title, application_id);
            CREATE INDEX IF NOT EXISTS application_index_installed
                ON application_index(source_kind, installed, application_id);
            CREATE INDEX IF NOT EXISTS application_index_release
                ON application_index(source_kind, release_digest);
            CREATE INDEX IF NOT EXISTS application_index_source
                ON application_index(source_kind, source_id);
            CREATE INDEX IF NOT EXISTS application_index_publisher_updates
                ON application_index(source_kind, publisher_ref,
                    (CASE WHEN json_valid(payload_json)
                        THEN json_extract(payload_json,'$.application.updated_at') END) DESC,
                    application_id DESC);

            CREATE TABLE IF NOT EXISTS application_component_index(
                source_kind TEXT NOT NULL,
                component_ref TEXT NOT NULL,
                application_id TEXT NOT NULL,
                component_role TEXT,
                lifecycle TEXT,
                exposure TEXT,
                package_digest TEXT,
                payload_digest TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY(source_kind, component_ref, application_id)
            );
            CREATE INDEX IF NOT EXISTS application_component_owner
                ON application_component_index(source_kind, component_ref);

            CREATE TABLE IF NOT EXISTS application_entrypoint_index(
                source_kind TEXT NOT NULL,
                application_id TEXT NOT NULL,
                entrypoint_id TEXT NOT NULL,
                presentation_ref TEXT,
                is_default INTEGER NOT NULL DEFAULT 0,
                supported_surfaces_json TEXT NOT NULL,
                binding_summary_json TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY(source_kind, application_id, entrypoint_id)
            );

            CREATE TABLE IF NOT EXISTS application_permission_profile_index(
                source_kind TEXT NOT NULL,
                application_id TEXT NOT NULL,
                release_digest TEXT,
                release_key TEXT NOT NULL DEFAULT '',
                permission_profile_digest TEXT,
                required_permissions_json TEXT NOT NULL,
                optional_permissions_json TEXT NOT NULL,
                flat_permissions_json TEXT NOT NULL,
                declaration_summary_json TEXT NOT NULL,
                validation_status TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY(source_kind, application_id, release_key)
            );

            CREATE TABLE IF NOT EXISTS application_role_index(
                source_kind TEXT NOT NULL,
                application_id TEXT NOT NULL,
                release_digest TEXT,
                release_key TEXT NOT NULL DEFAULT '',
                role_id TEXT NOT NULL,
                title TEXT,
                assignable INTEGER NOT NULL DEFAULT 0,
                default_rule TEXT,
                sensitive INTEGER NOT NULL DEFAULT 0,
                capabilities_json TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY(source_kind, application_id, release_key, role_id)
            );

            CREATE TABLE IF NOT EXISTS validation_report(
                report_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                validator_version TEXT NOT NULL,
                status TEXT NOT NULL,
                errors_json TEXT NOT NULL,
                warnings_json TEXT NOT NULL,
                checked_digest TEXT,
                checked_at TEXT NOT NULL,
                next_retry_at TEXT,
                last_known_good_digest TEXT,
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS validation_report_source
                ON validation_report(source_id, checked_at DESC);

            CREATE TABLE IF NOT EXISTS federated_application_fact(
                fact_id TEXT PRIMARY KEY,
                fact_family TEXT NOT NULL,
                origin_ref TEXT NOT NULL,
                authority_ref TEXT NOT NULL,
                application_id TEXT,
                release_digest TEXT,
                observed_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                trust_status TEXT NOT NULL,
                replay_key TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS federated_application_fact_freshness
                ON federated_application_fact(fact_family, application_id, trust_status, expires_at);
            CREATE INDEX IF NOT EXISTS federated_application_fact_authority
                ON federated_application_fact(authority_ref, fact_family, replay_key, trust_status);

            CREATE TABLE IF NOT EXISTS projection_journal(
                operation_id TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                status TEXT NOT NULL,
                source_path TEXT,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                source_watermark TEXT,
                projection_digest TEXT,
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS projection_journal_latest
                ON projection_journal(action, source_path, updated_at DESC);
            """
        )
        from .applications.registry_navigation import ensure_navigation_schema, navigation_schema_current

        if not navigation_schema_current(con):
            # Several local owners (Core/SDK/CLI) may open the projection at
            # upgrade time. Serialize the one profile migration, not reads of
            # an already prepared schema. Recheck after taking the barrier.
            with mutation_lock(self.lock_path):
                if not navigation_schema_current(con):
                    ensure_navigation_schema(con)
        self._ensure_fts(con)
        con.commit()

    def _ensure_fts(self, con: sqlite3.Connection) -> None:
        # A catalog read must not become a writer merely by opening a
        # connection. Repeated FTS metadata upserts serialize every reader
        # behind an unrelated projection writer (including Home refresh).
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_index_fts'"
        ).fetchone()
        if exists and self._get_meta(con, "fts5_available") is True:
            return
        try:
            con.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS application_index_fts
                USING fts5(application_id, title, description, search_text)
                """
            )
            available = True
        except sqlite3.OperationalError:
            available = False
        if self._get_meta(con, "fts5_available") is not available:
            self._set_meta(con, "fts5_available", available)

    def _set_meta(self, con: sqlite3.Connection, key: str, value: Any) -> None:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS projection_meta(
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            INSERT INTO projection_meta(key, value_json, updated_at)
            VALUES(?,?,?)
            ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
            """,
            (key, _json(value), _now()),
        )

    def _get_meta(self, con: sqlite3.Connection, key: str, default: Any = None) -> Any:
        try:
            row = con.execute(
                "SELECT value_json FROM projection_meta WHERE key=?", (key,)
            ).fetchone()
        except sqlite3.OperationalError:
            return default
        return _load_json(row["value_json"], default) if row else default

    def _project_source_generation(self, con: sqlite3.Connection, source_kind: str) -> int:
        row = con.execute(
            "SELECT value_json FROM projection_meta WHERE key=?", (f"project_source_generation:{source_kind}",),
        ).fetchone()
        value = _load_json(row[0], None) if row is not None else 0
        if type(value) is not int or value < 0:
            raise ApplicationRegistryProjectionError("Invalid Project source generation")
        return value

    def _workspace_project_catalog_cut(
        self, con: sqlite3.Connection, *, source_generation: int | None = None,
    ) -> tuple[int, int]:
        if source_generation is None:
            source_generation = self._project_source_generation(con, WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND)
        cut = self._get_meta(con, _WORKSPACE_PROJECT_CATALOG_CUT_META_KEY)
        if isinstance(cut, dict) and cut.get("source_generation") == source_generation:
            generation = cut.get("catalog_generation")
            if type(generation) is int and 0 <= generation <= source_generation:
                journal_generation = cut.get("journal_generation")
                if type(journal_generation) is not int or not 0 <= journal_generation <= generation:
                    journal_generation = generation
                return generation, journal_generation
        # A previous writer only advances the source generation. In that case
        # the previous catalog cut cannot certify the current compatibility view.
        return source_generation, source_generation

    def _advance_project_source_generation(
        self, con: sqlite3.Connection, source_kind: str, *, catalog_changed: bool = True,
        catalog_change_journaled: bool = False,
    ) -> None:
        current = self._project_source_generation(con, source_kind)
        next_generation = current + 1
        if source_kind == WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND:
            catalog_generation, journal_generation = self._workspace_project_catalog_cut(con, source_generation=current)
            if catalog_changed:
                catalog_generation = next_generation
                if not catalog_change_journaled:
                    journal_generation = next_generation
            self._set_meta(con, _WORKSPACE_PROJECT_CATALOG_CUT_META_KEY, {
                "source_generation": next_generation, "catalog_generation": catalog_generation,
                "journal_generation": journal_generation,
            })
        self._set_meta(con, f"project_source_generation:{source_kind}", next_generation)

    def _development_cbs_profile(self, con: sqlite3.Connection) -> str | None:
        from .applications.registry_development_cbs import BUILDER_CBS_COMPILER_VERSION, DEVELOPMENT_CBS_PROFILE_KEY

        profile = self._get_meta(con, DEVELOPMENT_CBS_PROFILE_KEY)
        if (isinstance(profile, dict) and isinstance(profile.get("root"), str)
                and profile.get("compiler_version") == BUILDER_CBS_COMPILER_VERSION
                and profile.get("source_generation") == self._project_source_generation(con, DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND)):
            return profile["root"]
        return None

    def _publish_development_cbs_profile(self, con: sqlite3.Connection, root: str) -> None:
        from .applications.registry_development_cbs import BUILDER_CBS_COMPILER_VERSION, DEVELOPMENT_CBS_PROFILE_KEY

        self._set_meta(con, DEVELOPMENT_CBS_PROFILE_KEY, {
            "root": root,
            "compiler_version": BUILDER_CBS_COMPILER_VERSION,
            "source_generation": self._project_source_generation(con, DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND),
        })

    def _index_accepted_development_cbs(
        self, con: sqlite3.Connection, root: Path, *,
        require_committed_source: bool = False, cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        from .applications import registry_development_cbs as development_cbs

        development_cbs.ensure_development_cbs_schema(con)
        accepted = con.execute("""
            SELECT a.application_id, a.payload_json, a.source_path AS project_path,
                   s.source_id, s.content_digest, s.source_path AS manifest_path
            FROM application_index a LEFT JOIN projection_source s
              ON s.source_id=a.source_id AND s.source_kind=? AND s.validation_status='valid'
              AND a.payload_digest=s.payload_digest
            WHERE a.source_kind=? AND a.validation_status='valid'
        """, (DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND, DEVELOPMENT_PROJECT_SOURCE_KIND))
        owned = set()
        for row in accepted:
            if cancelled is not None and cancelled():
                return False
            project_id = row["application_id"]
            directory = root / project_id
            if not row["project_path"] or Path(row["project_path"]) != directory:
                continue
            if not row["content_digest"] or not row["manifest_path"] or Path(row["manifest_path"]) != directory / "project.yaml":
                raise ApplicationRegistryProjectionError("DEV Project projection source is unavailable")
            project = _load_json(row["payload_json"], None)
            if not isinstance(project, dict) or project.get("id") != project_id:
                raise ApplicationRegistryProjectionError("DEV Project projection identity is invalid")
            development_cbs.put_development_cbs_project(
                con, project, source_id=row["source_id"], source_digest=row["content_digest"],
            )
            owned.add(project_id)
        if require_committed_source and not owned:
            committed = con.execute("""
                SELECT 1 FROM projection_journal
                WHERE action='rebuild_development_projects' AND source_path=? AND status='completed'
                LIMIT 1
            """, (str(root),)).fetchone()
            if committed is None:
                return False
        development_cbs.prune_development_cbs_projects(con, owned)
        return True

    def prepare_development_cbs(
        self, projects_root: Path, *, cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """Upgrade the accepted DEV projection without rereading mutable source files."""
        root = projects_root.resolve()
        if not self.db_path.is_file() or (cancelled is not None and cancelled()):
            return False
        with closing(self._open_snapshot_reader()) as con:
            con.execute("BEGIN")
            if self._development_cbs_profile(con) == str(root):
                return True
        try:
            with mutation_lock(self.lock_path, timeout_s=0.25), closing(self._connect()) as con:
                con.execute("BEGIN IMMEDIATE")
                if self._development_cbs_profile(con) == str(root):
                    return True
                if (not self._index_accepted_development_cbs(
                        con, root, require_committed_source=True, cancelled=cancelled)
                        or (cancelled is not None and cancelled())):
                    return False
                self._publish_development_cbs_profile(con, str(root))
                con.commit()
        except MutationLockTimeout:
            return False
        return True

    def start_epoch(
        self,
        *,
        runtime_instance_id: str | None = None,
        previous_snapshot_trust: Mapping[str, Any] | None = None,
        validator_version: str = APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION,
        startup_trust_sink: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        startup_trust = (
            deepcopy(dict(previous_snapshot_trust))
            if isinstance(previous_snapshot_trust, Mapping)
            else self.snapshot_trust_state(validator_version=validator_version, for_startup=True)
        )
        epoch_id = "apreg.epoch." + uuid.uuid4().hex
        payload = {
            "schema": "adaos.application.registry_projection_epoch.v1",
            "epoch_id": epoch_id,
            "schema_version": APPLICATION_REGISTRY_PROJECTION_SCHEMA_VERSION,
            "validator_version": validator_version,
            "runtime_instance_id": str(runtime_instance_id or "").strip() or None,
            "state": "open",
            "started_at": _now(),
        }
        with mutation_lock(self.lock_path):
            with closing(self._connect()) as con:
                closed_navigation_epoch = None
                if startup_trust.get("reason") in {"trusted", "seal_incomplete"}:
                    prior = self._latest_epoch_row(con)
                    same_epoch = prior is not None and prior["epoch_id"] == startup_trust.get("epoch_id")
                    if (same_epoch
                            and prior["state"] == "closed" and prior["shutdown_kind"] == "graceful"
                            and prior["schema_version"] == APPLICATION_REGISTRY_PROJECTION_SCHEMA_VERSION
                            and prior["validator_version"] == validator_version
                            and (prior["seal_status"] == "verification_deferred"
                                 or (prior["seal_status"] == "complete" and prior["trusted"]))):
                        closed_navigation_epoch = prior["epoch_id"]
                    else:
                        reason = self._snapshot_seal_rejection(prior, validator_version) if same_epoch else None
                        startup_trust.update(trusted_snapshot=False, reason=reason or "projection_epoch_changed",
                                             projection_status="untrusted_rebuild")
                start_trust_payload = {
                    "schema": "adaos.application.registry_projection.runtime_start_snapshot_trust.v1",
                    "epoch_id": epoch_id,
                    "runtime_instance_id": payload["runtime_instance_id"],
                    "started_at": payload["started_at"],
                    "trusted_snapshot": bool(startup_trust.get("trusted_snapshot")),
                    "reason": str(startup_trust.get("reason") or "").strip() or None,
                    "projection_status": str(startup_trust.get("projection_status") or "").strip() or None,
                    "trust": startup_trust,
                }
                con.execute(
                    """
                    INSERT INTO projection_epoch(
                        epoch_id, schema_version, validator_version, runtime_instance_id,
                        state, trusted, started_at, payload_json
                    ) VALUES(?,?,?,?,?,?,?,?)
                    """,
                    (
                        epoch_id,
                        APPLICATION_REGISTRY_PROJECTION_SCHEMA_VERSION,
                        validator_version,
                        payload["runtime_instance_id"],
                        "open",
                        0,
                        payload["started_at"],
                        _json_pretty(payload),
                    ),
                )
                self._set_meta(
                    con, RUNTIME_START_SNAPSHOT_TRUST_META_KEY, start_trust_payload
                )
                self.navigation.start_epoch(con, epoch_id, closed_epoch_id=closed_navigation_epoch)
                con.commit()
        if startup_trust_sink is not None:
            startup_trust_sink.update(startup_trust)
        return payload

    @staticmethod
    def _latest_epoch_row(con: sqlite3.Connection) -> sqlite3.Row | None:
        return con.execute(
            "SELECT * FROM projection_epoch ORDER BY started_at DESC, rowid DESC LIMIT 1"
        ).fetchone()

    def latest_epoch(self) -> dict[str, Any] | None:
        with self._connect() as con:
            row = self._latest_epoch_row(con)
        return _load_json(row["payload_json"], {}) if row else None

    def snapshot_trust_state(
        self,
        *,
        validator_version: str = APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION,
        for_startup: bool = False,
    ) -> dict[str, Any]:
        from .applications.registry_snapshot_evidence import registry_snapshot_replacement_pending

        started = time.perf_counter()
        replacement_pending = registry_snapshot_replacement_pending(self.state_dir)
        if replacement_pending or not self.db_path.exists():
            return {
                "trusted_snapshot": False,
                "reason": "snapshot_replacement_pending" if replacement_pending else "registry_projection_absent",
                "projection_status": "untrusted_rebuild",
                "sqlite_integrity_ms": 0.0,
                "sqlite_open_ms": 0.0,
                "sqlite_epoch_query_ms": 0.0,
                "sqlite_quick_check_ms": 0.0,
            }
        sqlite_open_ms = None
        sqlite_epoch_query_ms = None
        sqlite_quick_check_ms = None
        sqlite_seal_witness_ms = None
        open_started = time.perf_counter()
        try:
            connection = self._open_snapshot_reader()
            sqlite_open_ms = round((time.perf_counter() - open_started) * 1000.0, 3)
            with closing(connection) as con:
                if for_startup:
                    con.execute("BEGIN")
                phase_started = time.perf_counter()
                try:
                    try:
                        row = self._latest_epoch_row(con)
                    except sqlite3.OperationalError as exc:
                        if str(exc) != "no such table: projection_epoch":
                            raise
                        row = None
                finally:
                    sqlite_epoch_query_ms = round(
                        (time.perf_counter() - phase_started) * 1000.0, 3
                    )
                rejection = self._snapshot_seal_rejection(row, validator_version)
                integrity = None
                # An epoch that cannot be reused after a crash already requires
                # reconstruction. Only scan the database at boot to admit a seal.
                if not (for_startup and rejection):
                    phase_started = time.perf_counter()
                    try:
                        integrity = con.execute("PRAGMA quick_check(1)").fetchone()[0]
                    finally:
                        sqlite_quick_check_ms = round(
                            (time.perf_counter() - phase_started) * 1000.0, 3
                        )
                if for_startup and rejection is None and str(integrity) == "ok":
                    phase_started = time.perf_counter()
                    if ((row["source_watermark"] is not None and row["source_watermark"] != self._source_watermark(con))
                            or (row["projection_digest"] is not None and row["projection_digest"] != self._projection_digest(con))):
                        rejection = "snapshot_seal_witness_changed"
                    sqlite_seal_witness_ms = round((time.perf_counter() - phase_started) * 1000.0, 3)
        except sqlite3.DatabaseError as exc:
            if sqlite_open_ms is None:
                sqlite_open_ms = round((time.perf_counter() - open_started) * 1000.0, 3)
            integrity_ms = round((time.perf_counter() - started) * 1000.0, 3)
            error_reason = self._snapshot_database_error_reason(exc)
            evidence = self._record_snapshot_failure_evidence(
                reason=error_reason,
                error=exc,
            )
            return {
                "trusted_snapshot": False,
                "reason": error_reason,
                "projection_status": "invalid" if error_reason == "sqlite_database_invalid" else "untrusted_rebuild",
                "sqlite_integrity_ms": integrity_ms,
                "sqlite_open_ms": sqlite_open_ms,
                "sqlite_epoch_query_ms": sqlite_epoch_query_ms,
                "sqlite_quick_check_ms": sqlite_quick_check_ms,
                "sqlite_integrity_mode": "quick_check",
                "snapshot_failure_evidence": evidence,
            }
        integrity_ms = round((time.perf_counter() - started) * 1000.0, 3)
        if sqlite_quick_check_ms is not None and str(integrity) != "ok":
            evidence = self._record_snapshot_failure_evidence(
                reason="sqlite_integrity_failed",
                integrity_result=str(integrity),
            )
            return {
                "trusted_snapshot": False,
                "reason": "sqlite_integrity_failed",
                "projection_status": "invalid",
                "sqlite_integrity_ms": integrity_ms,
                "sqlite_open_ms": sqlite_open_ms,
                "sqlite_epoch_query_ms": sqlite_epoch_query_ms,
                "sqlite_quick_check_ms": sqlite_quick_check_ms,
                "sqlite_integrity_mode": "quick_check",
                "integrity": str(integrity),
                "snapshot_failure_evidence": evidence,
            }
        return {
            "trusted_snapshot": rejection is None,
            "reason": rejection or "trusted",
            "projection_status": "ready" if rejection is None else "untrusted_rebuild",
            **({key: row[key] for key in ("epoch_id", "runtime_instance_id", "shutdown_request_id",
                                         "source_watermark", "projection_digest")} if row is not None else {}),
            "sqlite_integrity_ms": integrity_ms,
            "sqlite_open_ms": sqlite_open_ms,
            "sqlite_epoch_query_ms": sqlite_epoch_query_ms,
            "sqlite_quick_check_ms": sqlite_quick_check_ms,
            "sqlite_seal_witness_ms": sqlite_seal_witness_ms,
            "sqlite_integrity_mode": "quick_check" if sqlite_quick_check_ms is not None else "skipped_untrusted_epoch",
        }

    @staticmethod
    def _snapshot_seal_rejection(row: sqlite3.Row | None, validator_version: str) -> str | None:
        if row is None:
            return "projection_epoch_absent"
        if int(row["schema_version"]) != APPLICATION_REGISTRY_PROJECTION_SCHEMA_VERSION:
            return "schema_incompatible"
        if str(row["validator_version"]) != str(validator_version):
            return "validator_incompatible"
        if row["seal_status"] == "discarded_by_operator":
            return "discarded_by_operator"
        if str(row["state"]) != "closed":
            return f"epoch_{row['state']}"
        if str(row["shutdown_kind"] or "") != "graceful":
            return "shutdown_not_graceful"
        if str(row["seal_status"] or "") != "complete":
            return "seal_incomplete"
        if not int(row["trusted"] or 0):
            return "seal_not_trusted"
        return None

    def runtime_start_snapshot_trust_state(self) -> dict[str, Any]:
        if not self.db_path.exists():
            return {
                "trusted_snapshot": False,
                "reason": "registry_projection_absent",
                "projection_status": "untrusted_rebuild",
            }
        with closing(self._open_snapshot_reader()) as con:
            payload = self._get_meta(con, RUNTIME_START_SNAPSHOT_TRUST_META_KEY, None)
        if not isinstance(payload, Mapping):
            return {
                "trusted_snapshot": False,
                "reason": "runtime_start_snapshot_trust_absent",
                "projection_status": "untrusted_rebuild",
            }
        trust = payload.get("trust")
        if isinstance(trust, Mapping):
            result = deepcopy(dict(trust))
        else:
            result = {
                "trusted_snapshot": bool(payload.get("trusted_snapshot")),
                "reason": str(payload.get("reason") or "").strip() or None,
                "projection_status": str(payload.get("projection_status") or "").strip()
                or None,
            }
        result.setdefault("trusted_snapshot", bool(payload.get("trusted_snapshot")))
        result.setdefault("reason", str(payload.get("reason") or "").strip() or None)
        result.setdefault(
            "projection_status",
            str(payload.get("projection_status") or "").strip() or None,
        )
        result["runtime_start_epoch_id"] = payload.get("epoch_id")
        result["runtime_start_instance_id"] = payload.get("runtime_instance_id")
        result["runtime_started_at"] = payload.get("started_at")
        return result

    def _completed_runtime_rebuild_after_untrusted_start(
        self,
        con: sqlite3.Connection,
        *,
        action: str = "rebuild_development_projects",
        source_path: str,
        runtime_started_at: str | None,
    ) -> bool:
        rows = con.execute(
            """
            SELECT payload_json, completed_at
            FROM projection_journal
            WHERE action=?
              AND source_path=?
              AND status='completed'
            ORDER BY updated_at DESC, rowid DESC
            LIMIT 25
            """,
            (action, source_path),
        ).fetchall()
        for row in rows:
            completed_at = str(row["completed_at"] or "").strip()
            if (
                runtime_started_at
                and completed_at
                and completed_at < runtime_started_at
            ):
                continue
            record = _load_json(row["payload_json"], {})
            if isinstance(record, Mapping) and record.get("allow_reuse") is False:
                return True
        return False

    def invalidate_closed_epoch(self, con: sqlite3.Connection) -> None:
        """Invalidate a previous seal in the same transaction as new facts."""
        row = self._latest_epoch_row(con)
        if (row is not None and row["state"] == "closed"
                and (row["trusted"] or row["seal_status"] == "verification_deferred")):
            self._invalidate_epoch_seal(con, row, seal_status="superseded_by_mutation")

    @staticmethod
    def _invalidate_epoch_seal(con: sqlite3.Connection, row: sqlite3.Row, *, seal_status: str) -> dict[str, Any]:
        payload = {
            **_load_json(row["payload_json"], {}),
            "state": "dirty",
            "trusted": False,
            "seal_status": seal_status,
            "invalidated_at": _now(),
        }
        con.execute(
            "UPDATE projection_epoch SET state='dirty',trusted=0,seal_status=?,payload_json=? WHERE epoch_id=?",
            (payload["seal_status"], _json_pretty(payload), row["epoch_id"]),
        )
        return payload

    def discard_snapshot(self, epoch_id: str) -> dict[str, Any]:
        """Revoke startup reuse of the addressed closed epoch and retain its rows."""
        if not str(epoch_id or "").strip():
            raise ValueError("An exact projection epoch id is required.")
        result = {"schema": "adaos.application.registry_snapshot_discard.v1", "epoch_id": epoch_id}
        if not self.db_path.exists():
            return {**result, "status": "unavailable", "reason": "registry_projection_absent"}
        with mutation_lock(self.lock_path):
            with closing(self._connect()) as con, con:
                row = self._latest_epoch_row(con)
                if row is None:
                    return {**result, "status": "unavailable", "reason": "projection_epoch_absent"}
                if row["epoch_id"] != epoch_id:
                    return {**result, "status": "conflict", "reason": "projection_epoch_changed",
                            "current_epoch_id": row["epoch_id"]}
                if row["seal_status"] == "discarded_by_operator":
                    epoch = _load_json(row["payload_json"], {})
                    return {**result, "status": "discarded", "changed": False, "invalidated_at": epoch.get("invalidated_at")}
                if row["state"] == "open":
                    return {**result, "status": "conflict", "reason": "projection_epoch_open"}
                if (row["state"] != "closed" or row["shutdown_kind"] != "graceful"
                        or not (row["trusted"] or row["seal_status"] == "verification_deferred")):
                    return {**result, "status": "unavailable", "reason": "snapshot_not_reusable"}
                epoch = self._invalidate_epoch_seal(con, row, seal_status="discarded_by_operator")
                return {**result, "status": "discarded", "changed": True, "invalidated_at": epoch["invalidated_at"]}

    def seal_epoch(
        self,
        epoch_id: str,
        *,
        shutdown_request_id: str | None = None,
        shutdown_reason: str | None = None,
        shutdown_scope: str | None = None,
        validator_version: str = APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION,
        verify_snapshot: bool = True,
        verification_budget_s: float | None = None,
    ) -> dict[str, Any]:
        lock_started = time.perf_counter()
        with mutation_lock(self.lock_path):
            mutation_lock_wait_ms = round((time.perf_counter() - lock_started) * 1000.0, 3)
            open_started = time.perf_counter()
            connection = self._connect()
            sqlite_open_ms = round((time.perf_counter() - open_started) * 1000.0, 3)
            with closing(connection) as con:
                row = con.execute(
                    "SELECT * FROM projection_epoch WHERE epoch_id=?",
                    (str(epoch_id or "").strip(),),
                ).fetchone()
                if row is None:
                    raise ApplicationRegistryProjectionError(
                        f"projection epoch not found: {epoch_id}"
                    )
                timings = {"mutation_lock_wait": mutation_lock_wait_ms, "sqlite_open": sqlite_open_ms}
                verification = self._verify_epoch_seal(con, timings, verification_budget_s) if verify_snapshot else None
                source_watermark, projection_digest, integrity, checkpoint = verification or (None, None, None, None)
                if verification is None:
                    # The projection can be rebuilt from its owners. Commit the
                    # shutdown receipt to WAL without making a full scan or
                    # truncating the WAL a condition for exiting Core.
                    con.execute("PRAGMA synchronous=FULL")
                    con.execute("PRAGMA wal_autocheckpoint=0")
                pending_started = time.perf_counter()
                pending_navigation = int(con.execute("SELECT count(*) FROM application_navigation_intent").fetchone()[0])
                timings["pending_navigation"] = round((time.perf_counter() - pending_started) * 1000.0, 3)
                if verification is None:
                    seal_status = "navigation_pending" if pending_navigation else "verification_deferred"
                elif str(integrity) != "ok":
                    seal_status = "integrity_failed"
                elif checkpoint is None or checkpoint[0] != 0:
                    seal_status = "checkpoint_incomplete"
                elif pending_navigation:
                    seal_status = "navigation_pending"
                else:
                    seal_status = "complete"
                trusted = seal_status == "complete"
                timestamp = _now()
                payload = {
                    **_load_json(row["payload_json"], {}),
                    "state": "closed",
                    "shutdown_kind": "graceful",
                    "shutdown_request_id": str(shutdown_request_id or "").strip()
                    or None,
                    "shutdown_reason": str(shutdown_reason or "").strip() or None,
                    "shutdown_scope": str(shutdown_scope or "").strip() or None,
                    "seal_status": seal_status,
                    "trusted": trusted,
                    "pending_navigation_intents": pending_navigation,
                    "source_watermark": source_watermark,
                    "projection_digest": projection_digest,
                    "integrity": str(integrity) if integrity is not None else None,
                    "checkpoint": list(checkpoint) if checkpoint is not None else None,
                    "timings_ms": timings,
                    "sealed_at": timestamp,
                    "completed_at": timestamp,
                }
                con.execute(
                    """
                    UPDATE projection_epoch
                    SET state=?, shutdown_kind=?, shutdown_request_id=?, seal_status=?,
                        trusted=?, source_watermark=?, projection_digest=?,
                        sealed_at=?, completed_at=?, payload_json=?
                    WHERE epoch_id=?
                    """,
                    (
                        "closed",
                        "graceful",
                        payload["shutdown_request_id"],
                        payload["seal_status"],
                        1 if trusted else 0,
                        source_watermark,
                        projection_digest,
                        timestamp,
                        timestamp,
                        _json_pretty(payload),
                        row["epoch_id"],
                    ),
                )
                con.commit()
        return payload

    def _verify_epoch_seal(self, con: sqlite3.Connection, timings: dict[str, float],
                           budget_s: float | None) -> tuple[str, str, str, sqlite3.Row | None] | None:
        deadline = time.perf_counter() + budget_s if budget_s is not None else None

        def budget_expired() -> bool:
            return deadline is not None and time.perf_counter() >= deadline

        if deadline is not None:
            # A contended checkpoint must yield to the existing deferred seal
            # rather than wait out the connection's ordinary busy timeout.
            con.execute("PRAGMA busy_timeout=0")
            con.set_progress_handler(budget_expired, 1000)
        try:
            values = []
            for name, observe in (
                ("source_watermark", lambda: self._source_watermark(con)),
                ("projection_digest", lambda: self._projection_digest(con)),
                ("integrity_check", lambda: con.execute("PRAGMA integrity_check").fetchone()[0]),
                ("checkpoint", lambda: con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()),
            ):
                if budget_expired():
                    return None
                started = time.perf_counter()
                try:
                    values.append(observe())
                finally:
                    timings[name] = round((time.perf_counter() - started) * 1000.0, 3)
            if budget_expired():
                return None
            source_watermark, projection_digest, integrity, checkpoint = values
            if deadline is not None and checkpoint is not None and checkpoint[0] != 0:
                return None
            return source_watermark, projection_digest, integrity, checkpoint
        except sqlite3.OperationalError as exc:
            if deadline is not None and getattr(exc, "sqlite_errorcode", 0) in {
                sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
            }:
                return None
            raise
        finally:
            if deadline is not None:
                con.set_progress_handler(None, 0)
                con.execute("PRAGMA busy_timeout=5000")

    def development_projects_ready(
        self,
        projects_root: Path,
        *,
        require_trusted_runtime_start: bool = False,
    ) -> bool:
        root = str(Path(projects_root).expanduser().resolve())
        try:
            connection = self._open_snapshot_reader()
        except sqlite3.OperationalError as exc:
            code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF
            if code == sqlite3.SQLITE_CANTOPEN and not self.db_path.is_file():
                return False
            raise
        with closing(connection) as con:
            con.execute("BEGIN")
            # The preparation command initializes an empty or partial
            # database. A catalog readiness read never enters that writer.
            if con.execute(
                """SELECT count(*) FROM sqlite_schema WHERE type='table'
                   AND name IN ('application_index','projection_source','projection_journal')"""
            ).fetchone()[0] != 3:
                return False
            if require_trusted_runtime_start:
                startup_payload = self._get_meta(
                    con, RUNTIME_START_SNAPSHOT_TRUST_META_KEY, None
                )
                startup_trust = (
                    startup_payload.get("trust")
                    if isinstance(startup_payload, Mapping)
                    else None
                )
                trusted_start = bool(
                    startup_trust.get("trusted_snapshot")
                    if isinstance(startup_trust, Mapping)
                    else startup_payload.get("trusted_snapshot")
                    if isinstance(startup_payload, Mapping)
                    else False
                )
                runtime_started_at = (
                    str(startup_payload.get("started_at") or "").strip()
                    if isinstance(startup_payload, Mapping)
                    else None
                )
                if (
                    not trusted_start
                    and not self._completed_runtime_rebuild_after_untrusted_start(
                        con,
                        action="rebuild_development_projects",
                        source_path=root,
                        runtime_started_at=runtime_started_at,
                    )
                ):
                    return False
            row = con.execute(
                """
                SELECT 1 FROM application_index
                WHERE source_kind=? AND source_path LIKE ?
                LIMIT 1
                """,
                (DEVELOPMENT_PROJECT_SOURCE_KIND, root + "%"),
            ).fetchone()
            if row is not None:
                return True
            journal = con.execute(
                """
                SELECT status
                FROM projection_journal
                WHERE action='rebuild_development_projects' AND source_path=?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (root,),
            ).fetchone()
        return bool(journal and journal["status"] == "completed")

    @staticmethod
    def _project_manifest_state(projects_root: Path) -> dict[str, list[int]]:
        root = Path(projects_root).expanduser().resolve()
        state: dict[str, list[int]] = {}
        if not root.is_dir():
            return state
        for manifest in sorted(
            root.glob("*/project.yaml"), key=lambda item: item.parent.name.casefold()
        ):
            try:
                stat = manifest.stat()
            except OSError:
                continue
            state[str(manifest.resolve())] = [
                int(stat.st_mtime_ns),
                int(stat.st_ctime_ns),
                int(stat.st_size),
            ]
        return state

    def workspace_projects_ready(
        self,
        projects_root: Path,
        *,
        require_trusted_runtime_start: bool = False,
    ) -> bool:
        root = str(Path(projects_root).expanduser().resolve())
        current_state = self._project_manifest_state(Path(root))
        with self._connect() as con:
            if require_trusted_runtime_start:
                startup_payload = self._get_meta(
                    con, RUNTIME_START_SNAPSHOT_TRUST_META_KEY, None
                )
                startup_trust = (
                    startup_payload.get("trust")
                    if isinstance(startup_payload, Mapping)
                    else None
                )
                trusted_start = bool(
                    startup_trust.get("trusted_snapshot")
                    if isinstance(startup_trust, Mapping)
                    else startup_payload.get("trusted_snapshot")
                    if isinstance(startup_payload, Mapping)
                    else False
                )
                runtime_started_at = (
                    str(startup_payload.get("started_at") or "").strip()
                    if isinstance(startup_payload, Mapping)
                    else None
                )
                if (
                    not trusted_start
                    and not self._completed_runtime_rebuild_after_untrusted_start(
                        con,
                        action="rebuild_workspace_projects",
                        source_path=root,
                        runtime_started_at=runtime_started_at,
                    )
                ):
                    return False
            source_rows = con.execute(
                """
                SELECT source_path, mtime_ns, ctime_ns, size_bytes
                FROM projection_source
                WHERE source_kind=? AND source_path LIKE ?
                ORDER BY source_path
                """,
                (WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND, root + "%"),
            ).fetchall()
            indexed_state = {
                str(row["source_path"]): [
                    int(row["mtime_ns"] or 0),
                    int(row["ctime_ns"] or 0),
                    int(row["size_bytes"] or 0),
                ]
                for row in source_rows
            }
            if indexed_state == current_state:
                if current_state:
                    return True
                journal = con.execute(
                    """
                    SELECT status
                    FROM projection_journal
                    WHERE action='rebuild_workspace_projects' AND source_path=?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (root,),
                ).fetchone()
                return bool(journal and journal["status"] == "completed")
        return False

    def _project_rebuild_cache(
        self,
        *,
        application_source_kind: str,
        manifest_source_kind: str,
        source_ids: Sequence[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        scope = " AND ps.source_id IN (SELECT value FROM json_each(?))" if source_ids is not None else ""
        params = (application_source_kind, manifest_source_kind)
        if source_ids is not None:
            params += (_json(source_ids),)
        with self._connect() as con:
            rows = con.execute(
                f"""
                SELECT ps.source_id, ps.content_digest, ps.schema_digest,
                       ps.validation_status, ps.payload_json AS source_payload_json,
                       ai.payload_digest AS application_payload_digest,
                       ai.payload_json AS application_payload_json,
                       vr.validator_version AS validation_validator_version,
                       vr.checked_digest AS validation_checked_digest,
                       vr.status AS validation_report_status,
                       json_extract(vr.payload_json, '$.exact_source_observation') AS exact_source_observation,
                       vr.last_known_good_digest AS validation_last_known_good_digest
                FROM projection_source ps
                LEFT JOIN application_index ai
                  ON ai.source_kind=? AND ai.source_id=ps.source_id
                LEFT JOIN validation_report vr
                  ON vr.report_id=(
                      SELECT report_id FROM validation_report
                      WHERE source_id=ps.source_id
                      ORDER BY checked_at DESC, rowid DESC LIMIT 1
                  )
                WHERE ps.source_kind=?{scope}
                """,
                params,
            ).fetchall()
        cache: dict[str, dict[str, Any]] = {}
        for row in rows:
            source_payload = _load_json(row["source_payload_json"], {})
            application_payload = _load_json(row["application_payload_json"], None)
            cache[str(row["source_id"])] = {
                "content_digest": row["content_digest"],
                "schema_digest": row["schema_digest"],
                "validation_status": row["validation_status"],
                "source": source_payload if isinstance(source_payload, Mapping) else {},
                "application": (
                    application_payload
                    if isinstance(application_payload, Mapping)
                    else None
                ),
                "payload_digest": row["application_payload_digest"],
                "validator_version": row["validation_validator_version"],
                "validation_checked_digest": row["validation_checked_digest"],
                "validation_report_status": row["validation_report_status"],
                "exact_source_observation": bool(row["exact_source_observation"]),
                "validation_last_known_good_digest": row["validation_last_known_good_digest"],
            }
        return cache

    def _development_project_rebuild_cache(self) -> dict[str, dict[str, Any]]:
        return self._project_rebuild_cache(
            application_source_kind=DEVELOPMENT_PROJECT_SOURCE_KIND,
            manifest_source_kind=DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND,
        )

    def rebuild_development_projects(
        self,
        projects_root: Path,
        *,
        parser: Callable[[bytes, bytes], Mapping[str, Any]],
        schema_bytes: bytes,
        operation_id: str | None = None,
        cancel: Callable[[], bool] | None = None,
        progress: Callable[[Mapping[str, Any]], None] | None = None,
        allow_reuse: bool = True,
        validator_version: str = APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION,
    ) -> dict[str, Any]:
        return self._rebuild_project_manifests(
            projects_root,
            parser=parser,
            schema_bytes=schema_bytes,
            operation_id=operation_id,
            cancel=cancel,
            progress=progress,
            allow_reuse=allow_reuse,
            validator_version=validator_version,
            action="rebuild_development_projects",
            application_source_kind=DEVELOPMENT_PROJECT_SOURCE_KIND,
            manifest_source_kind=DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND,
        )

    def prepare_development_catalog(
        self,
        projects_root: Path,
        *,
        parser: Callable[[bytes, bytes], Mapping[str, Any]],
        read_schema: Callable[[], bytes],
        require_trusted_runtime_start: bool,
    ) -> None:
        """Share one cold preparation among current DEV catalog consumers."""
        def ready() -> bool:
            return self.development_projects_ready(
                projects_root, require_trusted_runtime_start=require_trusted_runtime_start,
            )

        if ready():
            return
        # Source commits use their own admission and may continue during the
        # scan. The source generation fences the eventual projection commit.
        try:
            with mutation_lock(self.root / ".development-catalog-preparation.lock", timeout_s=30.0):
                if ready():
                    return
                trust = self.runtime_start_snapshot_trust_state()
                result = self.rebuild_development_projects(
                    projects_root, parser=parser, schema_bytes=read_schema(),
                    allow_reuse=not require_trusted_runtime_start or bool(trust.get("trusted_snapshot")),
                )
                if result.get("status") != "completed" and not ready():
                    raise DevelopmentCatalogPreparing("Development catalog sources changed during preparation")
        except MutationLockTimeout as exc:
            raise DevelopmentCatalogPreparing("Development catalog preparation is waiting for its owner") from exc

    def rebuild_workspace_projects(
        self,
        projects_root: Path,
        *,
        parser: Callable[[bytes, bytes], Mapping[str, Any]],
        schema_bytes: bytes,
        operation_id: str | None = None,
        cancel: Callable[[], bool] | None = None,
        progress: Callable[[Mapping[str, Any]], None] | None = None,
        allow_reuse: bool = True,
        validator_version: str = APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION,
    ) -> dict[str, Any]:
        result = self._rebuild_project_manifests(
            projects_root,
            parser=parser,
            schema_bytes=schema_bytes,
            operation_id=operation_id,
            cancel=cancel,
            progress=progress,
            allow_reuse=allow_reuse,
            validator_version=validator_version,
            action="rebuild_workspace_projects",
            application_source_kind=WORKSPACE_PROJECT_SOURCE_KIND,
            manifest_source_kind=WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND,
        )
        if result.get("status") == "completed" and result.get("installed_catalog_changed"):
            from .application_launcher_events import publish_application_catalog_changed

            publish_application_catalog_changed(self.state_dir, ("installed",))
        return result

    def _rebuild_project_manifests(
        self,
        projects_root: Path,
        *,
        parser: Callable[[bytes, bytes], Mapping[str, Any]],
        schema_bytes: bytes,
        operation_id: str | None,
        cancel: Callable[[], bool] | None,
        progress: Callable[[Mapping[str, Any]], None] | None,
        allow_reuse: bool,
        validator_version: str,
        action: str,
        application_source_kind: str,
        manifest_source_kind: str,
    ) -> dict[str, Any]:
        root = Path(projects_root).expanduser().resolve()
        op_id = str(operation_id or _operation_id("rebuild")).strip()
        started_at = _now()
        schema_digest = _digest_bytes(bytes(schema_bytes))
        with closing(self._connect()) as con:
            generation = self._project_source_generation(con, manifest_source_kind)
        self._record_journal(
            op_id,
            action=action,
            status="running",
            source_path=str(root),
            started_at=started_at,
            payload={
                "root": str(root),
                "schema_digest": schema_digest,
                "allow_reuse": bool(allow_reuse),
            },
        )
        rows: list[dict[str, Any]] = []
        source_rows: list[dict[str, Any]] = []
        invalid_sources: list[dict[str, Any]] = []
        validation_rows: list[dict[str, Any]] = []
        scanned = 0
        reused = 0
        changed = 0
        manifest_parse_validation_ms = 0.0
        cached_sources = (
            self._project_rebuild_cache(
                application_source_kind=application_source_kind,
                manifest_source_kind=manifest_source_kind,
            )
            if allow_reuse
            else {}
        )
        if root.is_dir():
            manifests = sorted(
                root.glob("*/project.yaml"),
                key=lambda item: item.parent.name.casefold(),
            )
        else:
            manifests = []
        for manifest_path in manifests:
            if cancel is not None and cancel():
                return self._finish_rebuild_journal(
                    op_id,
                    status="cancelled",
                    started_at=started_at,
                    source_path=str(root),
                    source_rows=source_rows,
                    rows=rows,
                    validation_rows=validation_rows,
                    payload={
                        "root": str(root),
                        "scanned": scanned,
                        "indexed": len(rows),
                        "reused": reused,
                        "changed": changed,
                        "allow_reuse": bool(allow_reuse),
                        "timings_ms": {
                            "manifest_parse_validation": round(
                                manifest_parse_validation_ms, 3
                            ),
                        },
                        "manifest_parse_validation_calls": changed,
                    },
                    action=action,
                    application_source_kind=application_source_kind,
                    manifest_source_kind=manifest_source_kind,
                    source_generation=generation,
                )
            scanned += 1
            resolved_path = manifest_path.resolve()
            source_id = _source_identity(manifest_source_kind, resolved_path)
            observed_at = _now()
            stat = None
            source_digest = None
            try:
                with resolved_path.open("rb") as manifest:
                    stat = os.fstat(manifest.fileno())
                    raw = manifest.read()
                readme = _project_readme(resolved_path)
                source_digest = _project_projection_source_digest(raw, readme)
                cached = cached_sources.get(source_id)
                if (
                    allow_reuse
                    and cached is not None
                    and cached.get("source")
                    and cached.get("content_digest") == source_digest
                    and cached.get("schema_digest") == schema_digest
                    and cached.get("validator_version") == validator_version
                    and cached.get("validation_checked_digest") == source_digest
                    and cached.get("validation_report_status")
                    == cached.get("validation_status")
                ):
                    source_payload = dict(cached.get("source") or {})
                    source_payload.update(
                        {
                            "mtime_ns": int(stat.st_mtime_ns),
                            "ctime_ns": int(stat.st_ctime_ns),
                            "size_bytes": int(stat.st_size),
                            "observed_at": observed_at,
                        }
                    )
                    if str(cached.get("validation_status") or "") == "valid":
                        cached_application = cached.get("application")
                        cached_payload_digest = str(
                            cached.get("payload_digest") or ""
                        ).strip()
                        if (
                            isinstance(cached_application, Mapping)
                            and cached_payload_digest
                            and cached_application.get("readme") == (readme or None)
                        ):
                            rows.append(
                                {
                                    "project": dict(cached_application),
                                    "payload": dict(cached_application),
                                    "source_id": source_id,
                                    "source_digest": source_digest,
                                    "payload_digest": cached_payload_digest,
                                }
                            )
                            source_payload["payload_digest"] = cached_payload_digest
                            source_payload["parse_status"] = "parsed"
                            source_payload["validation_status"] = "valid"
                            source_payload["error"] = None
                            source_rows.append(source_payload)
                            reused += 1
                            if progress is not None:
                                progress(
                                    {
                                        "operation_id": op_id,
                                        "scanned": scanned,
                                        "indexed": len(rows),
                                    }
                                )
                            continue
                    elif source_payload and cached.get("exact_source_observation"):
                        source_rows.append(source_payload)
                        reused += 1
                        if progress is not None:
                            progress(
                                {
                                    "operation_id": op_id,
                                    "scanned": scanned,
                                    "indexed": len(rows),
                                }
                            )
                        continue
                changed += 1
                parser_started = time.perf_counter()
                try:
                    project = dict(parser(raw, schema_bytes))
                finally:
                    manifest_parse_validation_ms += (
                        time.perf_counter() - parser_started
                    ) * 1000.0
                project_id = str(project.get("id") or manifest_path.parent.name).strip()
                row_payload = _project_row(
                    project,
                    source_path=resolved_path,
                    readme=readme,
                    source_kind=application_source_kind,
                )
                payload_digest = _digest(row_payload)
                source_payload = {
                    "schema": "adaos.application.registry_projection_source.v1",
                    "source_id": source_id,
                    "source_kind": manifest_source_kind,
                    "source_ref": f"project:{project_id}",
                    "source_path": str(manifest_path),
                    "mtime_ns": int(stat.st_mtime_ns),
                    "ctime_ns": int(stat.st_ctime_ns),
                    "size_bytes": int(stat.st_size),
                    "content_digest": source_digest,
                    "schema_digest": schema_digest,
                    "parse_status": "parsed",
                    "validation_status": "valid",
                    "observed_at": observed_at,
                    "validated_at": observed_at,
                    "payload_digest": payload_digest,
                    "error": None,
                }
                rows.append(
                    {
                        "project": project,
                        "payload": row_payload,
                        "source_id": source_id,
                        "source_digest": source_digest,
                        "payload_digest": payload_digest,
                    }
                )
                validation_rows.append(
                    self._validation_report(
                        source_id=source_id,
                        validator_version=validator_version,
                        status="valid",
                        checked_digest=source_digest,
                        checked_at=observed_at,
                        last_known_good_digest=source_digest,
                    )
                )
            except Exception as exc:
                error = _bounded_error(exc)
                source_ref = f"project:{manifest_path.parent.name}"
                source_payload = {
                    "schema": "adaos.application.registry_projection_source.v1",
                    "source_id": source_id,
                    "source_kind": manifest_source_kind,
                    "source_ref": source_ref,
                    "source_path": str(manifest_path),
                    "mtime_ns": int(stat.st_mtime_ns) if stat is not None else None,
                    "ctime_ns": int(stat.st_ctime_ns) if stat is not None else None,
                    "size_bytes": int(stat.st_size) if stat is not None else None,
                    "content_digest": source_digest,
                    "schema_digest": schema_digest,
                    "parse_status": "invalid",
                    "validation_status": "invalid",
                    "observed_at": observed_at,
                    "validated_at": observed_at,
                    "payload_digest": None,
                    "error": error,
                }
                invalid_sources.append(source_payload)
            source_rows.append(source_payload)
            if progress is not None:
                progress(
                    {"operation_id": op_id, "scanned": scanned, "indexed": len(rows)}
                )
        if invalid_sources and not allow_reuse:
            # Forced validation skips cached parsing. Preserve evidence only
            # for the exact sources that failed the fresh validation.
            cached_sources = self._project_rebuild_cache(
                application_source_kind=application_source_kind,
                manifest_source_kind=manifest_source_kind,
                source_ids=tuple(source["source_id"] for source in invalid_sources),
            )
        for source in invalid_sources:
            cached = cached_sources.get(source["source_id"], {})
            previous_source = cached.get("source", {})
            last_good = cached.get("validation_last_known_good_digest")
            binding = previous_source.get("last_known_good_binding")
            previous_valid = (
                cached.get("validation_status") == cached.get("validation_report_status") == "valid"
                and cached.get("validation_checked_digest") == cached.get("content_digest")
            )
            if previous_valid:
                last_good = cached.get("content_digest")
                payload_digest = cached.get("payload_digest")
                matching_projection = payload_digest and payload_digest == previous_source.get("payload_digest")
                binding = cached.get("application") if matching_projection else None
            elif isinstance(binding, Mapping) and binding.get("source_digest") != last_good:
                binding = None
            summary = _last_known_good_project_binding(binding, source_ref=source["source_ref"], source_digest=last_good)
            if summary is not None:
                source["last_known_good_binding"] = summary
            validation_rows.append(self._validation_report(
                source_id=source["source_id"], validator_version=validator_version,
                status="invalid", checked_digest=source["content_digest"], checked_at=source["validated_at"],
                errors=[source["error"]], last_known_good_digest=last_good,
                exact_source_observation=source["content_digest"] is not None,
            ))
        return self._finish_rebuild_journal(
            op_id,
            status="completed",
            started_at=started_at,
            source_path=str(root),
            source_rows=source_rows,
            rows=rows,
            validation_rows=validation_rows,
            payload={
                "root": str(root),
                "scanned": scanned,
                "indexed": len(rows),
                "reused": reused,
                "changed": changed,
                "allow_reuse": bool(allow_reuse),
                "timings_ms": {
                    "manifest_parse_validation": round(
                        manifest_parse_validation_ms, 3
                    ),
                },
                "manifest_parse_validation_calls": changed,
            },
            action=action,
            application_source_kind=application_source_kind,
            manifest_source_kind=manifest_source_kind,
            source_generation=generation,
        )

    def refresh_development_manifest(
        self, path: Path, *, parser: Callable[[bytes, bytes], Mapping[str, Any]], schema_bytes: bytes
    ) -> None:
        """Refresh one source under the caller's development-source write lock."""
        self._refresh_project_manifest(path, parser=parser, schema_bytes=schema_bytes,
                                       application_source_kind=DEVELOPMENT_PROJECT_SOURCE_KIND,
                                       manifest_source_kind=DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND)

    def refresh_workspace_manifest(
        self, path: Path, *, parser: Callable[[bytes, bytes], Mapping[str, Any]], schema_bytes: bytes,
    ) -> None:
        """Refresh the exact Workspace compatibility row and its derived relations."""
        changed = self._refresh_project_manifest(path, parser=parser, schema_bytes=schema_bytes,
                                                 application_source_kind=WORKSPACE_PROJECT_SOURCE_KIND,
                                                 manifest_source_kind=WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND)
        if changed:
            from .application_launcher_events import publish_application_catalog_changed

            publish_application_catalog_changed(self.state_dir, ("installed",))

    def _refresh_project_manifest(
        self, path: Path, *, parser: Callable[[bytes, bytes], Mapping[str, Any]], schema_bytes: bytes,
        application_source_kind: str, manifest_source_kind: str,
    ) -> bool:
        observed_path = path.expanduser().resolve()
        raw = observed_path.read_bytes()
        source_digest = _project_projection_source_digest(raw, _project_readme(observed_path))
        project = parser(raw, schema_bytes)
        if project.get("id") != path.parent.name:
            raise ValueError("The Project manifest identity differs from its source directory")
        _, changed = self._upsert_project_manifest(project, manifest_path=path, schema_bytes=schema_bytes,
                                                   application_source_kind=application_source_kind,
                                                   manifest_source_kind=manifest_source_kind,
                                                   validator_version=APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION,
                                                   expected_source_digest=source_digest)
        return changed

    def upsert_development_project(
        self,
        project: Mapping[str, Any],
        *,
        manifest_path: Path,
        schema_bytes: bytes,
        validator_version: str = APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION,
        expected_source_digest: str | None = None,
    ) -> dict[str, Any]:
        payload, _ = self._upsert_project_manifest(
            project, manifest_path=manifest_path, schema_bytes=schema_bytes,
            application_source_kind=DEVELOPMENT_PROJECT_SOURCE_KIND,
            manifest_source_kind=DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND,
            validator_version=validator_version, expected_source_digest=expected_source_digest,
        )
        return payload

    def _upsert_project_manifest(
        self, project: Mapping[str, Any], *, manifest_path: Path, schema_bytes: bytes,
        application_source_kind: str, manifest_source_kind: str, validator_version: str,
        expected_source_digest: str | None,
    ) -> tuple[dict[str, Any], bool]:
        path = Path(manifest_path).expanduser().resolve()
        schema_digest = _digest_bytes(bytes(schema_bytes))
        source_id = _source_identity(manifest_source_kind, path)
        with mutation_lock(self.lock_path):
            with path.open("rb") as manifest:
                stat = os.fstat(manifest.fileno())
                raw = manifest.read()
            readme = _project_readme(path)
            source_digest = _project_projection_source_digest(raw, readme)
            if expected_source_digest is not None and source_digest != expected_source_digest:
                raise ApplicationRegistryProjectionError("Project source changed during validation")
            payload = _project_row(project, source_path=path, readme=readme, source_kind=application_source_kind)
            payload_digest = _digest(payload)
            project_id = str(payload["id"])
            observed_at = _now()
            source_payload = {
                "schema": "adaos.application.registry_projection_source.v1",
                "source_id": source_id,
                "source_kind": manifest_source_kind,
                "source_ref": f"project:{project_id}",
                "source_path": str(path),
                "mtime_ns": int(stat.st_mtime_ns),
                "ctime_ns": int(stat.st_ctime_ns),
                "size_bytes": int(stat.st_size),
                "content_digest": source_digest,
                "schema_digest": schema_digest,
                "parse_status": "parsed",
                "validation_status": "valid",
                "observed_at": observed_at,
                "validated_at": observed_at,
                "payload_digest": payload_digest,
                "error": None,
            }
            with self._connect() as con:
                from .applications.registry_catalog import installed_project_changes, project_launcher_witness
                from .applications.registry_changes import append_project_catalog_changes
                from .applications import registry_development_cbs as development_cbs

                con.execute("BEGIN IMMEDIATE")
                self.invalidate_closed_epoch(con)
                development = application_source_kind == DEVELOPMENT_PROJECT_SOURCE_KIND
                if development:
                    cbs_root = self._development_cbs_profile(con)
                    development_cbs.ensure_development_cbs_schema(con)
                previous = con.execute(
                    "SELECT payload_digest,source_id FROM application_index WHERE source_kind=? AND application_id=?",
                    (application_source_kind, project_id),
                ).fetchone()
                previous_aliases = ()
                if expected_source_digest is not None:
                    if previous is not None and previous["source_id"] != source_id:
                        raise ApplicationRegistryProjectionError("Another manifest owns the projected Project identity")
                    previous_aliases = con.execute(
                        "SELECT application_id FROM application_index WHERE source_kind=? AND source_id=? AND application_id<>?",
                        (application_source_kind, source_id, project_id),
                    ).fetchall()
                for_workspace = application_source_kind == WORKSPACE_PROJECT_SOURCE_KIND
                addresses = (project_id, *(row["application_id"] for row in previous_aliases))
                if for_workspace:
                    previous_projects = project_launcher_witness(con, application_source_kind, application_ids=addresses)
                for alias in previous_aliases:
                    self._delete_project_row(con, alias["application_id"], source_kind=application_source_kind)
                    if development:
                        development_cbs.remove_development_cbs_project(con, alias["application_id"])
                self._delete_project_row(con, project_id, source_kind=application_source_kind)
                self._upsert_source(con, source_payload)
                self._insert_project(
                    con, payload, source_id=source_id, payload_digest=payload_digest
                )
                if development:
                    if path.parent.name == project_id and (cbs_root is None or cbs_root == str(path.parent.parent)):
                        development_cbs.put_development_cbs_project(con, project, source_id=source_id, source_digest=source_digest)
                    else:
                        development_cbs.remove_development_cbs_project(con, project_id)
                self._insert_project_components(
                    con,
                    project,
                    source_kind=application_source_kind,
                    payload_digest=payload_digest,
                )
                self._insert_project_entrypoints(
                    con,
                    project,
                    source_kind=application_source_kind,
                    payload_digest=payload_digest,
                )
                self._insert_project_permission_profile_and_roles(
                    con,
                    project,
                    source_kind=application_source_kind,
                    payload_digest=payload_digest,
                )
                self._insert_validation_report(
                    con,
                    self._validation_report(
                        source_id=source_id,
                        validator_version=validator_version,
                        status="valid",
                        checked_digest=source_digest,
                        checked_at=observed_at,
                        last_known_good_digest=source_digest,
                    ),
                )
                catalog_changed = (
                    previous is None or previous["payload_digest"] != payload_digest or bool(previous_aliases)
                )
                installed_changes = ()
                if for_workspace:
                    current_projects = project_launcher_witness(con, application_source_kind, application_ids=addresses)
                    installed_changes = installed_project_changes(
                        con, before=previous_projects, after=current_projects,
                    )
                    catalog_changed = catalog_changed or previous_projects != current_projects
                self._advance_project_source_generation(
                    con, manifest_source_kind, catalog_changed=bool(installed_changes) if for_workspace else catalog_changed,
                    catalog_change_journaled=append_project_catalog_changes(con, installed_changes),
                )
                if development and cbs_root is not None:
                    self._publish_development_cbs_profile(con, cbs_root)
                if catalog_changed:
                    self._advance_project_catalog_cut(con, application_source_kind=application_source_kind)
                con.commit()
        return payload, bool(installed_changes) if for_workspace else catalog_changed

    def remove_development_project(self, project_id: str) -> None:
        from .applications import registry_development_cbs as development_cbs

        token = str(project_id or "").strip()
        if not token:
            return
        with mutation_lock(self.lock_path):
            with self._connect() as con:
                con.execute("BEGIN IMMEDIATE")
                self.invalidate_closed_epoch(con)
                cbs_root = self._development_cbs_profile(con)
                development_cbs.ensure_development_cbs_schema(con)
                previous = con.execute(
                    "SELECT 1 FROM application_index WHERE source_kind=? AND application_id=?",
                    (DEVELOPMENT_PROJECT_SOURCE_KIND, token),
                ).fetchone()
                self._delete_project_row(con, token, source_kind=DEVELOPMENT_PROJECT_SOURCE_KIND)
                development_cbs.remove_development_cbs_project(con, token)
                con.execute(
                    """
                    DELETE FROM projection_source
                    WHERE source_kind=? AND source_ref=?
                    """,
                    (DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND, f"project:{token}"),
                )
                # The owner may remove a source before the first rebuild has
                # indexed it. Fence that in-flight observation as well.
                self._advance_project_source_generation(con, DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND)
                if cbs_root is not None:
                    self._publish_development_cbs_profile(con, cbs_root)
                if previous is not None:
                    self._advance_project_catalog_cut(con, application_source_kind=DEVELOPMENT_PROJECT_SOURCE_KIND)
                con.commit()

    def rebuild_application_store(
        self,
        store: Any,
        *,
        operation_id: str | None = None,
        validator_version: str = APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION,
    ) -> dict[str, Any]:
        # This repair also writes the shared definition/component indexes.
        # Do not replace newer owner-driven rows with an older file snapshot.
        lock_path = getattr(store, "lock_path", None)
        if lock_path is not None:
            with mutation_lock(lock_path, timeout_s=30.0):
                was_current = self.navigation.invalidate_for_repair()
                record = self._rebuild_application_store(
                    store, operation_id=operation_id, validator_version=validator_version,
                )
                if was_current:
                    # The legacy repair also expands route-independent
                    # permission/role history. Re-establish the compact
                    # current header/selection cut from actual owners.
                    self.navigation.rebuild(store)
                return record
        return self._rebuild_application_store(
            store, operation_id=operation_id, validator_version=validator_version,
        )

    def _rebuild_application_store(
        self,
        store: Any,
        *,
        operation_id: str | None,
        validator_version: str,
    ) -> dict[str, Any]:
        from .applications.store import ApplicationStore

        native_store = isinstance(store, ApplicationStore)
        op_id = str(operation_id or _operation_id("store_rebuild")).strip()
        started_at = _now()
        source_root = str(
            Path(getattr(store, "root", self.root)).expanduser().resolve()
        )
        phase_started = time.perf_counter()
        applications = list(store.list_applications())
        application_list_ms = round((time.perf_counter() - phase_started) * 1000.0, 3)
        phase_started = time.perf_counter()
        installations = {
            str(_field(item, "application_id") or ""): item
            for item in store.list_installations()
            if str(_field(item, "status") or "") != "removed"
        }
        installation_list_ms = round((time.perf_counter() - phase_started) * 1000.0, 3)
        runtime_selections: dict[str, list[Any]] = {}
        runtime_channels = {}
        phase_started = time.perf_counter()
        read_channels = getattr(store, "runtime_channel_catalog_snapshot", None)
        if callable(read_channels):
            snapshots, _ = read_channels(include_pending=False)
            runtime_channels = {item.application_id: item for item in snapshots}
            runtime_selections = {item.application_id: list(item.placements) for item in snapshots}
        else:
            # Historical importer adapters expose only actual placements.
            # The native store never infers current edition from this path.
            for selection in store.list_runtime_selections():
                runtime_selections.setdefault(
                    str(_field(selection, "application_id") or ""), []
                ).append(selection)
        runtime_selection_list_ms = round((time.perf_counter() - phase_started) * 1000.0, 3)
        rows: list[dict[str, Any]] = []
        source_rows: list[dict[str, Any]] = []
        validation_rows: list[dict[str, Any]] = []
        channel_read_ms = 0.0
        release_read_ms = 0.0
        releases_read = 0
        row_transform_started = time.perf_counter()
        for application in applications:
            application_payload = _record_payload(application)
            if application_payload is None:
                continue
            application_id = str(
                application_payload.get("application_id") or ""
            ).strip()
            if not application_id:
                continue
            installation = installations.get(application_id)
            installation_payload = _record_payload(installation)
            selections = [
                payload
                for payload in (
                    _record_payload(item)
                    for item in runtime_selections.get(application_id, [])
                )
                if payload is not None
            ]
            snapshot = runtime_channels.get(application_id)
            edition = (snapshot.selected_edition.to_dict()
                       if snapshot is not None and snapshot.selected_edition is not None else None)
            phase_started = time.perf_counter()
            try:
                channels_payload = store.get_channels(application_id)
                channels = dict(channels_payload.get("channels") or {})
            except Exception:
                channels = {}
            finally:
                channel_read_ms += (time.perf_counter() - phase_started) * 1000.0
            phase_started = time.perf_counter()
            release_source_digests: dict[str, str] = {}
            try:
                releases = (store.list_releases(application_id, source_digests=release_source_digests)
                            if native_store else store.list_releases(application_id))
                releases_payload = [
                    payload
                    for payload in (
                        _record_payload(item)
                        for item in releases
                    )
                    if payload is not None
                ]
            except Exception:
                releases_payload = []
            finally:
                release_read_ms += (time.perf_counter() - phase_started) * 1000.0
            releases_read += len(releases_payload)
            display = (
                application_payload.get("display")
                if isinstance(application_payload.get("display"), Mapping)
                else {}
            )
            title = str(display.get("title") or application_id)
            description = str(display.get("summary") or "")
            release_digest = (
                str(installation_payload.get("installed_release_digest") or "").strip()
                if installation_payload is not None
                else ""
            )
            payload = {
                "schema": "adaos.application.registry_application_summary.v1",
                "source_kind": APPLICATION_STORE_SOURCE_KIND,
                "application_id": application_id,
                "source_ref": f"application:{application_id}",
                "legacy_project_id": application_payload.get("legacy_project_id"),
                "kind": application_payload.get("kind") or "application",
                "owner_application_id": application_payload.get(
                    "owner_application_id"
                ),
                "publisher_ref": application_payload.get("publisher_ref"),
                "title": title,
                "description": description,
                "visibility": application_payload.get("visibility"),
                "lifecycle": application_payload.get("lifecycle"),
                "installed": installation_payload is not None,
                "local_beta_active": bool(edition and edition.get("source") == "local_trial") if callable(read_channels) else any(
                    str(item.get("source") or "") == "local_trial"
                    for item in selections
                ),
                "release_digest": release_digest or None,
                "channels": {
                    "stable": channels.get("stable"),
                    "prerelease": channels.get("prerelease"),
                },
                "application": application_payload,
                "installation": installation_payload,
                "runtime_selections": selections,
                "releases": releases_payload,
            }
            if callable(read_channels):
                payload.update(selected_edition=edition, edition_revision=snapshot.edition_revision if snapshot else 0,
                               placements_revision=snapshot.placements_revision if snapshot else 0)
            payload_digest = _digest(payload)
            source_digest = _digest(
                {
                    "application": application_payload,
                    "installation": installation_payload,
                    "channels": payload["channels"],
                    "runtime_selections": selections,
                    "selected_edition": edition,
                    "edition_revision": snapshot.edition_revision if snapshot else 0,
                    "placements_revision": snapshot.placements_revision if snapshot else 0,
                    "releases": releases_payload,
                }
            )
            source_path = Path(source_root) / f"application-{application_id}.json"
            source_id = _application_store_source_identity(application_id)
            timestamp = _now()
            source_rows.append(
                {
                    "schema": "adaos.application.registry_projection_source.v1",
                    "source_id": source_id,
                    "source_kind": APPLICATION_STORE_RECORD_SOURCE_KIND,
                    "source_ref": f"application:{application_id}",
                    "source_path": str(source_path),
                    "mtime_ns": None,
                    "ctime_ns": None,
                    "size_bytes": None,
                    "content_digest": source_digest,
                    "schema_digest": None,
                    "parse_status": "parsed",
                    "validation_status": "valid",
                    "observed_at": timestamp,
                    "validated_at": timestamp,
                    "payload_digest": payload_digest,
                    "error": None,
                }
            )
            validation_rows.append(
                self._validation_report(
                    source_id=source_id,
                    validator_version=validator_version,
                    status="valid",
                    checked_digest=source_digest,
                    checked_at=timestamp,
                    last_known_good_digest=source_digest,
                )
            )
            rows.append(
                {
                    "application": application_payload,
                    "installation": installation_payload,
                    "payload": payload,
                    "payload_digest": payload_digest,
                    "source_id": source_id,
                    "release_source_digests": release_source_digests,
                }
            )
        row_transform_inclusive_ms = round(
            (time.perf_counter() - row_transform_started) * 1000.0, 3
        )
        registry_lock_started = time.perf_counter()
        with mutation_lock(self.lock_path):
            registry_lock_wait_ms = round(
                (time.perf_counter() - registry_lock_started) * 1000.0, 3
            )
            sqlite_open_started = time.perf_counter()
            connection = self._connect()
            sqlite_open_ms = round(
                (time.perf_counter() - sqlite_open_started) * 1000.0, 3
            )
            with connection as con:
                con.execute("BEGIN IMMEDIATE")
                projection_materialization_started = time.perf_counter()
                with self._ignore_missing_fts(con):
                    con.execute(
                        """
                        DELETE FROM application_index_fts
                        WHERE rowid IN (
                            SELECT rowid FROM application_index WHERE source_kind=?
                        )
                        """,
                        (APPLICATION_STORE_SOURCE_KIND,),
                    )
                for table in (
                    "application_component_index",
                    "application_entrypoint_index",
                    "application_permission_profile_index",
                    "application_role_index",
                    "application_index",
                ):
                    con.execute(
                        f"DELETE FROM {table} WHERE source_kind=?",
                        (APPLICATION_STORE_SOURCE_KIND,),
                    )
                con.execute(
                    "DELETE FROM projection_source WHERE source_kind=?",
                    (APPLICATION_STORE_RECORD_SOURCE_KIND,),
                )
                for source in source_rows:
                    self._upsert_source(con, source)
                for row in rows:
                    self._insert_application_store_summary(
                        con,
                        row["payload"],
                        source_id=str(row["source_id"]),
                        payload_digest=str(row["payload_digest"]),
                    )
                    self._replace_application_store_components(
                        con,
                        row["payload"],
                        payload_digest=str(row["payload_digest"]),
                    )
                    self._replace_application_store_entrypoints(
                        con,
                        row["application"],
                        payload_digest=str(row["payload_digest"]),
                    )
                    self._replace_application_store_permission_profiles_and_roles(
                        con,
                        row["payload"],
                        payload_digest=str(row["payload_digest"]),
                        release_source_digests=row["release_source_digests"],
                    )
                for report in validation_rows:
                    self._insert_validation_report(con, report)
                projection_materialization_ms = round(
                    (time.perf_counter() - projection_materialization_started) * 1000.0,
                    3,
                )
                projection_seal_started = time.perf_counter()
                source_watermark = self._source_watermark(
                    con, APPLICATION_STORE_RECORD_SOURCE_KIND
                )
                projection_digest = self._projection_digest(con)
                projection_seal_ms = round(
                    (time.perf_counter() - projection_seal_started) * 1000.0, 3
                )
                completed_at = _now()
                record = {
                    "schema": "adaos.application.registry_projection_journal.v1",
                    "operation_id": op_id,
                    "action": "rebuild_application_store",
                    "status": "completed",
                    "source_path": source_root,
                    "started_at": started_at,
                    "updated_at": completed_at,
                    "completed_at": completed_at,
                    "source_watermark": source_watermark,
                    "projection_digest": projection_digest,
                    "scanned": len(applications),
                    "indexed": len(rows),
                    "releases_read": releases_read,
                    "invalid": 0,
                    "timings_ms": {
                        "application_list": application_list_ms,
                        "installation_list": installation_list_ms,
                        "runtime_selection_list": runtime_selection_list_ms,
                        "channel_reads": round(channel_read_ms, 3),
                        "release_reads": round(release_read_ms, 3),
                        "row_transform_inclusive": row_transform_inclusive_ms,
                        "registry_lock_wait": registry_lock_wait_ms,
                        "sqlite_open": sqlite_open_ms,
                        "projection_materialization": projection_materialization_ms,
                        "projection_seal": projection_seal_ms,
                    },
                }
                con.execute(
                    """
                    INSERT INTO projection_journal(
                        operation_id, action, status, source_path, started_at,
                        updated_at, completed_at, source_watermark,
                        projection_digest, payload_json
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(operation_id) DO UPDATE SET
                        status=excluded.status,
                        updated_at=excluded.updated_at,
                        completed_at=excluded.completed_at,
                        source_watermark=excluded.source_watermark,
                        projection_digest=excluded.projection_digest,
                        payload_json=excluded.payload_json
                    """,
                    (
                        op_id,
                        "rebuild_application_store",
                        "completed",
                        source_root,
                        started_at,
                        completed_at,
                        completed_at,
                        source_watermark,
                        projection_digest,
                        _json_pretty(record),
                    ),
                )
                con.commit()
        return record

    def list_development_projects(
        self,
        *,
        profile: str | None = None,
        query: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        return list(self._iter_development_projects(profile=profile, query=query, limit=limit))

    def iter_development_catalog_candidates(
        self, *, query: str, batch_size: int,
    ) -> Iterator[dict[str, Any]]:
        """Stream ordered DEV candidates for the Builder catalog's literal search."""
        # A literal match in the normalized Builder display must contain this
        # token. The display check still owns exact whitespace and archive rules.
        token = max(query.casefold().split(), key=len, default="")
        return self._iter_development_projects(
            query=token, limit=5000, batch_size=batch_size, literal_candidate=True,
        )

    def _iter_development_projects(
        self,
        *,
        limit: int,
        profile: str | None = None,
        query: str | None = None,
        batch_size: int = 100,
        literal_candidate: bool = False,
    ) -> Iterator[dict[str, Any]]:
        maximum = max(1, min(int(limit), 5000))
        batch_size = max(1, min(batch_size, 100))
        profile_token = str(profile or "").strip()
        query_token = str(query or "").strip()
        params: list[Any] = [DEVELOPMENT_PROJECT_SOURCE_KIND, "valid"]
        where = ["ai.source_kind=?", "ai.validation_status=?"]
        order = "COALESCE(ps.mtime_ns, 0) DESC, ai.application_id COLLATE NOCASE"
        # Builder candidates are consumed only after prepare_development_catalog.
        open_catalog = self._open_snapshot_reader if literal_candidate else self._connect
        with closing(open_catalog()) as con:
            con.execute("BEGIN")
            if query_token:
                if literal_candidate:
                    where.append("instr(ai.search_text, ?) > 0")
                    params.append(query_token)
                elif (fts := _fts_query(query_token)) and self._get_meta(con, "fts5_available", False):
                    where.append(
                        "(ai.rowid IN (SELECT rowid FROM application_index_fts WHERE application_index_fts MATCH ?) OR ai.search_text LIKE ? ESCAPE '\\')"
                    )
                    params.extend((fts, _like_token(query_token)))
                else:
                    where.append("ai.search_text LIKE ? ESCAPE '\\'")
                    params.append(_like_token(query_token))
            params.append(5000 if profile_token else maximum)
            # Sort the compact candidate columns once. Fetch bodies by their
            # exact row keys under the same SQLite observation as the ordering.
            candidates = con.execute(
                f"""
                SELECT ai.rowid AS row_key, ai.updated_at, ps.mtime_ns
                FROM application_index ai
                LEFT JOIN projection_source ps ON ps.source_id=ai.source_id
                WHERE {" AND ".join(where)}
                ORDER BY {order}
                LIMIT ?
                """,
                tuple(params),
            )
            returned = 0
            while rows := candidates.fetchmany(batch_size):
                row_keys = tuple(row["row_key"] for row in rows)
                placeholders = ",".join("?" for _ in row_keys)
                payloads = {row[0]: row[1] for row in con.execute(
                    f"SELECT rowid,payload_json FROM application_index WHERE rowid IN ({placeholders})", row_keys,
                )}
                for row in rows:
                    payload = _load_json(payloads[row["row_key"]], {})
                    if profile_token and profile_token not in set(payload.get("profiles") or []):
                        continue
                    if not str(payload.get("updated_at") or "").strip():
                        mtime_ns = int(row["mtime_ns"] or 0)
                        payload["updated_at"] = (
                            datetime.fromtimestamp(mtime_ns / 1_000_000_000, timezone.utc)
                            .isoformat()
                            .replace("+00:00", "Z")
                            if mtime_ns
                            else str(row["updated_at"] or "")
                        )
                    yield payload
                    returned += 1
                    if returned >= maximum:
                        return

    def list_workspace_projects(
        self,
        *,
        include_hidden: bool = False,
        query: str | None = None,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        maximum = max(1, min(int(limit), 5000))
        query_token = str(query or "").strip()
        params: list[Any] = [WORKSPACE_PROJECT_SOURCE_KIND, "valid"]
        where = ["source_kind=?", "validation_status=?"]
        if not include_hidden:
            where.append("visibility!='hidden'")
        with closing(self._connect()) as con, con:
            fts_available = bool(self._get_meta(con, "fts5_available", False))
            if query_token and fts_available:
                fts = _fts_query(query_token)
                if fts:
                    where.append(
                        "(rowid IN (SELECT rowid FROM application_index_fts WHERE application_index_fts MATCH ?) OR search_text LIKE ? ESCAPE '\\')"
                    )
                    params.append(fts)
                    params.append(_like_token(query_token))
            if query_token and (not fts_available or not _fts_query(query_token)):
                where.append("search_text LIKE ? ESCAPE '\\'")
                params.append(_like_token(query_token))
            params.append(maximum)
            rows = con.execute(
                f"""
                SELECT payload_json
                FROM application_index
                WHERE {" AND ".join(where)}
                ORDER BY application_id COLLATE NOCASE
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [deepcopy(_load_json(row["payload_json"], {})) for row in rows]

    def workspace_projects_by_ids(
        self, project_ids: Sequence[str], *, include_hidden: bool = False,
    ) -> list[dict[str, Any]]:
        """Exact projected project metadata for the already selected page."""
        identities = tuple(sorted({str(value).strip() for value in project_ids if str(value).strip()}))
        if not identities or not self.db_path.is_file():
            return []
        result = []
        try:
            with closing(sqlite3.connect(self.db_path.absolute().as_uri() + "?mode=ro",
                                         uri=True, timeout=0.25)) as con:
                con.row_factory = sqlite3.Row
                con.execute("BEGIN")
                for start in range(0, len(identities), 500):
                    batch = identities[start:start + 500]
                    placeholders = ",".join("?" for _ in batch)
                    visibility = "" if include_hidden else " AND visibility!='hidden'"
                    rows = con.execute(
                        f"""SELECT payload_json FROM application_index
                           WHERE source_kind=? AND validation_status='valid'
                             AND application_id IN ({placeholders}){visibility}""",
                        (WORKSPACE_PROJECT_SOURCE_KIND, *batch),
                    ).fetchall()
                    result.extend(_load_json(row["payload_json"], {}) for row in rows)
        except sqlite3.DatabaseError as exc:
            raise ApplicationRegistryProjectionError("workspace project projection unavailable") from exc
        return result

    def get_development_project(self, project_id: str) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                """
                SELECT payload_json
                FROM application_index
                WHERE source_kind=? AND application_id=? AND validation_status='valid'
                """,
                (DEVELOPMENT_PROJECT_SOURCE_KIND, str(project_id or "").strip()),
            ).fetchone()
        return deepcopy(_load_json(row["payload_json"], {})) if row else None

    def observe_development_cbs_page(
        self, projects_root: Path, *, project_id: str | None, capability_ref: str | None,
        source_digest: str | None, offset: int, limit: int,
    ) -> DevelopmentCBSPage:
        from .applications.registry_development_cbs import DevelopmentCBSPage, read_development_cbs_page

        root = projects_root.resolve()
        if not self.db_path.is_file():
            return DevelopmentCBSPage("unavailable")
        with closing(self._open_snapshot_reader()) as con:
            con.execute("BEGIN")
            if project_id is None and self._development_cbs_profile(con) != str(root):
                return DevelopmentCBSPage("unavailable")
            source_id = None
            if project_id is not None:
                # The exact forward read observes the addressed mutable source.
                # The reverse collection describes the owner's committed cut.
                path = (root / project_id / "project.yaml").resolve()
                if not path.is_relative_to(root):
                    return DevelopmentCBSPage("not_found")
                source_id = _source_identity(DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND, path)
                source = con.execute("""
                    SELECT content_digest, validation_status FROM projection_source
                    WHERE source_id=? AND source_ref=?
                """, (source_id, f"project:{project_id}")).fetchone()
                try:
                    current = _project_projection_source_digest(path.read_bytes(), _project_readme(path))
                except FileNotFoundError:
                    return DevelopmentCBSPage("resync_required" if source_digest is not None else "not_found")
                if source is None or source["content_digest"] != current:
                    return DevelopmentCBSPage("unavailable")
                if source_digest is not None and source_digest != current:
                    return DevelopmentCBSPage("resync_required")
                if source["validation_status"] != "valid":
                    return DevelopmentCBSPage("invalid")
                source_digest = current
            return read_development_cbs_page(
                con, project_id=project_id, capability_ref=capability_ref,
                source_id=source_id, source_digest=source_digest,
                offset=offset, limit=limit,
            )

    def inspect_development_project_source(
        self,
        manifest_path: Path,
        *,
        parser: Callable[[bytes, bytes], Mapping[str, Any]],
        schema_bytes: bytes,
        validator_version: str = APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION,
    ) -> dict[str, Any]:
        """Compare one current DEV manifest with its retained validation report."""
        return self._inspect_project_manifest_source(
            manifest_path, parser=parser, schema_bytes=schema_bytes, validator_version=validator_version,
            application_source_kind=DEVELOPMENT_PROJECT_SOURCE_KIND,
            manifest_source_kind=DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND,
        )

    def inspect_workspace_project_source(
        self, manifest_path: Path, *, parser: Callable[[bytes, bytes], Mapping[str, Any]], schema_bytes: bytes,
        validator_version: str = APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION,
    ) -> dict[str, Any]:
        """Compare one current Workspace manifest with its retained validation report."""
        return self._inspect_project_manifest_source(
            manifest_path, parser=parser, schema_bytes=schema_bytes, validator_version=validator_version,
            application_source_kind=WORKSPACE_PROJECT_SOURCE_KIND,
            manifest_source_kind=WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND,
        )

    def _inspect_project_manifest_source(
        self, manifest_path: Path, *, parser: Callable[[bytes, bytes], Mapping[str, Any]], schema_bytes: bytes,
        validator_version: str, application_source_kind: str, manifest_source_kind: str,
    ) -> dict[str, Any]:
        project_id = manifest_path.parent.name
        source_ref = f"project:{project_id}"
        resolved_path = manifest_path.expanduser().resolve()
        source_id = _source_identity(manifest_source_kind, resolved_path)
        projection: dict[str, Any] = {"status": "unavailable"}
        retained = None
        if self.db_path.exists():
            try:
                with closing(self._connect()) as con:
                    retained = con.execute(
                        """
                        SELECT ps.source_ref, ps.content_digest, ps.schema_digest, ps.validation_status,
                               vr.validator_version, vr.checked_digest, vr.status AS report_status,
                               json_extract(vr.payload_json, '$.exact_source_observation') AS exact_source_observation,
                               vr.errors_json, vr.last_known_good_digest,
                               json_extract(ps.payload_json, '$.last_known_good_binding') AS last_known_good_binding,
                               a.validation_status AS indexed_status, a.payload_digest AS indexed_digest,
                               ps.payload_digest AS projected_digest
                        FROM projection_source ps
                        LEFT JOIN application_index a ON a.source_kind=? AND a.application_id=? AND a.source_id=ps.source_id
                        LEFT JOIN validation_report vr ON vr.report_id=(
                            SELECT report_id FROM validation_report WHERE source_id=ps.source_id
                            ORDER BY checked_at DESC, rowid DESC LIMIT 1
                        )
                        WHERE ps.source_id=?
                        """,
                        (application_source_kind, project_id, source_id),
                    ).fetchone()
            except sqlite3.DatabaseError:
                projection["reason"] = "registry_projection_unavailable"
        if retained is not None:
            last_good = retained["last_known_good_digest"]
            if (not last_good and retained["validation_status"] == retained["report_status"] == "valid"
                    and retained["checked_digest"] == retained["content_digest"]):
                last_good = retained["checked_digest"]
            projection = {
                "status": "stale",
                "validation_status": retained["validation_status"],
                "checked_digest": retained["checked_digest"],
                "last_known_good_digest": last_good,
            }
            binding = _load_json(retained["last_known_good_binding"], None)
            if (retained["validation_status"] == retained["report_status"] == "invalid"
                    and isinstance(binding, Mapping) and binding.get("source_digest") == last_good):
                summary = _last_known_good_project_binding(binding, source_ref=source_ref, source_digest=last_good)
                if summary is not None:
                    projection["last_known_good_binding"] = summary
        result = {"schema": "adaos.application.registry_project_source_diagnostics.v1",
                  "source_kind": manifest_source_kind, "projection": projection}
        source: dict[str, Any] = {"basis": "source"}
        try:
            raw = resolved_path.read_bytes()
            digest = _project_projection_source_digest(raw, _project_readme(resolved_path))
        except FileNotFoundError:
            return {**result, "source": {**source, "status": "missing"}}
        except OSError as exc:
            return {**result, "source": {**source, "status": "unavailable", "errors": [_bounded_error(exc)]}}
        except ApplicationRegistryProjectionError as exc:
            return {**result, "source": {**source, "status": "invalid", "errors": [_bounded_error(exc)]}}
        source["content_digest"] = digest
        if (retained is not None and retained["source_ref"] == source_ref
                and retained["content_digest"] == digest and retained["checked_digest"] == digest
                and retained["schema_digest"] == _digest_bytes(schema_bytes)
                and retained["validator_version"] == validator_version
                and retained["report_status"] == retained["validation_status"]
                and ((retained["report_status"] == retained["indexed_status"] == "valid"
                      and retained["indexed_digest"] == retained["projected_digest"])
                     or (retained["report_status"] == "invalid" and retained["exact_source_observation"]
                         and retained["indexed_status"] is None))):
            projection["status"] = "current"
            source.update(status=retained["report_status"], basis="retained_report",
                          source_ref=retained["source_ref"], errors=_load_json(retained["errors_json"], []))
        else:
            try:
                project = parser(raw, schema_bytes)
                if project.get("id") != project_id:
                    raise ValueError("The Project manifest identity differs from its source directory")
            except Exception as exc:
                source.update(status="invalid", errors=[_bounded_error(exc)])
            else:
                source.update(status="valid", source_ref=source_ref, errors=[])
        return {**result, "source": source}

    def project_for_component(self, component_ref: str) -> list[dict[str, Any]]:
        token = str(component_ref or "").strip()
        if not token:
            return []
        with self._connect() as con:
            rows = con.execute(
                """
                SELECT ai.payload_json
                FROM application_component_index ac
                JOIN application_index ai
                  ON ai.source_kind=ac.source_kind AND ai.application_id=ac.application_id
                WHERE ac.source_kind=? AND ac.component_ref=? AND ai.validation_status='valid'
                ORDER BY ai.application_id COLLATE NOCASE
                """,
                (DEVELOPMENT_PROJECT_SOURCE_KIND, token),
            ).fetchall()
        return [deepcopy(_load_json(row["payload_json"], {})) for row in rows]

    def applications_for_component(
        self, component_ref: str, *, limit: int = 500
    ) -> list[dict[str, Any]]:
        token = str(component_ref or "").strip()
        if not token:
            return []
        maximum = max(1, min(int(limit), 5000))
        with self._connect() as con:
            rows = con.execute(
                """
                SELECT ai.payload_json
                FROM application_component_index ac
                JOIN application_index ai
                  ON ai.source_kind=ac.source_kind AND ai.application_id=ac.application_id
                WHERE ac.source_kind=? AND ac.component_ref=? AND ai.validation_status='valid'
                ORDER BY ai.title COLLATE NOCASE, ai.application_id COLLATE NOCASE
                LIMIT ?
                """,
                (APPLICATION_STORE_SOURCE_KIND, token, maximum),
            ).fetchall()
        return [deepcopy(_load_json(row["payload_json"], {})) for row in rows]

    def application_permission_profiles(
        self,
        application_id: str,
        *,
        release_digest: str | None = None,
        source_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        token = str(application_id or "").strip()
        if not token:
            return []
        where = ["application_id=?"]
        params: list[Any] = [token]
        if release_digest is not None:
            where.append("release_digest=?")
            params.append(release_digest)
        if source_kind is not None:
            where.append("source_kind=?")
            params.append(source_kind)
        with self._connect() as con:
            rows = con.execute(
                f"""
                SELECT source_kind, application_id, release_digest, release_key,
                       permission_profile_digest, required_permissions_json,
                       optional_permissions_json, flat_permissions_json,
                       declaration_summary_json, validation_status,
                       payload_digest, payload_json
                FROM application_permission_profile_index
                WHERE {" AND ".join(where)}
                ORDER BY source_kind, release_key
                """,
                tuple(params),
            ).fetchall()
        return [
            {
                "source_kind": row["source_kind"],
                "application_id": row["application_id"],
                "release_digest": row["release_digest"],
                "release_key": row["release_key"],
                "permission_profile_digest": row["permission_profile_digest"],
                "required_permissions": _load_json(row["required_permissions_json"], []),
                "optional_permissions": _load_json(row["optional_permissions_json"], []),
                "flat_permissions": _load_json(row["flat_permissions_json"], []),
                "declaration_summary": _load_json(row["declaration_summary_json"], {}),
                "validation_status": row["validation_status"],
                "payload_digest": row["payload_digest"],
                "permission_profile": deepcopy(_load_json(row["payload_json"], {})),
            }
            for row in rows
        ]

    def application_roles(
        self,
        application_id: str,
        *,
        release_digest: str | None = None,
        source_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        token = str(application_id or "").strip()
        if not token:
            return []
        where = ["application_id=?"]
        params: list[Any] = [token]
        if release_digest is not None:
            where.append("release_digest=?")
            params.append(release_digest)
        if source_kind is not None:
            where.append("source_kind=?")
            params.append(source_kind)
        with self._connect() as con:
            rows = con.execute(
                f"""
                SELECT source_kind, application_id, release_digest, release_key,
                       role_id, title, assignable, default_rule, sensitive,
                       capabilities_json, payload_digest, payload_json
                FROM application_role_index
                WHERE {" AND ".join(where)}
                ORDER BY source_kind, release_key, role_id
                """,
                tuple(params),
            ).fetchall()
        return [
            {
                "source_kind": row["source_kind"],
                "application_id": row["application_id"],
                "release_digest": row["release_digest"],
                "release_key": row["release_key"],
                "role_id": row["role_id"],
                "title": row["title"],
                "assignable": bool(row["assignable"]),
                "default_rule": _load_json(row["default_rule"], {}),
                "sensitive": bool(row["sensitive"]),
                "capabilities": _load_json(row["capabilities_json"], []),
                "payload_digest": row["payload_digest"],
                "role": deepcopy(_load_json(row["payload_json"], {})),
            }
            for row in rows
        ]

    def installed_summaries(self, *, limit: int = 500) -> list[dict[str, Any]]:
        maximum = max(1, min(int(limit), 5000))
        with self._connect() as con:
            rows = con.execute(
                """
                SELECT payload_json
                FROM application_index
                WHERE source_kind=? AND installed=1 AND validation_status='valid'
                ORDER BY title COLLATE NOCASE, application_id COLLATE NOCASE
                LIMIT ?
                """,
                (APPLICATION_STORE_SOURCE_KIND, maximum),
            ).fetchall()
        return [deepcopy(_load_json(row["payload_json"], {})) for row in rows]

    def release_channel_pointers(self, application_id: str) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                """
                SELECT application_id, release_digest, stable_release_digest,
                       prerelease_release_digest, payload_digest
                FROM application_index
                WHERE source_kind=? AND application_id=?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (APPLICATION_STORE_SOURCE_KIND, str(application_id or "").strip()),
            ).fetchone()
        if row is None:
            return None
        return {
            "application_id": row["application_id"],
            "release_digest": row["release_digest"],
            "channels": {
                "stable": row["stable_release_digest"],
                "prerelease": row["prerelease_release_digest"],
            },
            "payload_digest": row["payload_digest"],
        }

    def validation_counts(self) -> dict[str, int]:
        with self._connect() as con:
            rows = con.execute(
                """
                SELECT validation_status, COUNT(*) AS count
                FROM projection_source
                GROUP BY validation_status
                ORDER BY validation_status
                """
            ).fetchall()
        return {str(row["validation_status"]): int(row["count"]) for row in rows}

    def diagnostics(self) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            return self._diagnostics_payload(started=started)
        except (sqlite3.DatabaseError, SnapshotReplacementPending) as exc:
            return self._unavailable_diagnostics(exc, started=started)

    def _unavailable_diagnostics(
        self, exc: sqlite3.DatabaseError | SnapshotReplacementPending, *, started: float,
    ) -> dict[str, Any]:
        if isinstance(exc, SnapshotReplacementPending):
            reason = exc.reason_code
            evidence = self._load_snapshot_failure_evidence()
        else:
            reason = self._snapshot_database_error_reason(exc)
            evidence = self._record_snapshot_failure_evidence(reason=reason, error=exc)
        invalid = reason == "sqlite_database_invalid"
        status = "invalid" if invalid else "degraded"
        projection_status = "invalid" if invalid else "untrusted_rebuild"
        trust = {
            "trusted_snapshot": False,
            "reason": reason,
            "projection_status": projection_status,
        }
        return {
            "schema": "adaos.application.registry_projection.diagnostics.v1",
            "db_path": str(self.db_path),
            "schema_version": APPLICATION_REGISTRY_PROJECTION_SCHEMA_VERSION,
            "trusted_snapshot": trust,
            "runtime_start_snapshot_trust": dict(trust),
            "projection_status": projection_status,
            "startup_status": status,
            "startup_status_reason": reason,
            "diagnostics_available": False,
            "diagnostics_error": _bounded_error(exc),
            "snapshot_failure_evidence": evidence,
            "navigation": {
                "status": "unavailable",
                "pending_intents": None,
                "process_lookup_counts": {},
            },
            "epoch": None,
            "seal_receipt": None,
            "source_counts": [],
            "application_counts": [],
            "validation_counts": {},
            "builder_catalog_file_metadata": {"status": "not_read"},
            "stale_rows": [],
            "recent_operations": [],
            "query_sources": {
                "development_project_list": "unavailable",
                "development_project_detail": "unavailable",
                "development_component_owner": "unavailable",
                "workspace_project_list": "unavailable",
                "application_installed_summaries": "unavailable",
                "application_release_channels": "unavailable",
                "authoritative_sources": [
                    "dev_project_manifest",
                    "workspace_project_manifest",
                    "application_store_record",
                    "federated_application_fact",
                ],
            },
            "query_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }

    @staticmethod
    def _snapshot_database_error_reason(exc: sqlite3.DatabaseError) -> str:
        error_code = getattr(exc, "sqlite_errorcode", None)
        base_error_code = int(error_code) & 0xFF if error_code is not None else None
        error_text = str(exc).casefold()
        invalid = base_error_code in {
            getattr(sqlite3, "SQLITE_CORRUPT", -1),
            getattr(sqlite3, "SQLITE_NOTADB", -1),
        } or any(
            marker in error_text
            for marker in ("database disk image is malformed", "file is not a database")
        )
        return "sqlite_database_invalid" if invalid else "registry_projection_database_unavailable"

    def _load_snapshot_failure_evidence(self) -> dict[str, Any] | None:
        path = self.snapshot_failure_evidence_path
        if not path.is_file() or path.is_symlink():
            return None
        try:
            if path.stat().st_size > SNAPSHOT_FAILURE_EVIDENCE_MAX_BYTES:
                return {"status": "unavailable", "reason": "evidence_record_too_large"}
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return {"status": "unavailable", "reason": "evidence_record_unreadable"}
        if not isinstance(payload, Mapping) or payload.get("schema") != (
            "adaos.application.registry_snapshot_failure_evidence.v1"
        ):
            return {"status": "unavailable", "reason": "evidence_record_invalid"}
        observations = payload.get("observations")
        if not isinstance(observations, list):
            return {"status": "unavailable", "reason": "evidence_record_invalid"}
        return {
            "status": "retained",
            "observations": [
                dict(item) for item in observations[-8:] if isinstance(item, Mapping)
            ],
        }

    def _record_snapshot_failure_evidence(
        self,
        *,
        reason: str,
        error: sqlite3.DatabaseError | None = None,
        integrity_result: str | None = None,
    ) -> dict[str, Any]:
        path = self.snapshot_failure_evidence_path
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            stat = self.db_path.stat()
            database = {
                "file_name": self.db_path.name,
                "size_bytes": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            }
        except OSError as exc:
            database = {
                "file_name": self.db_path.name,
                "stat_error": type(exc).__name__,
            }

        error_code = getattr(error, "sqlite_errorcode", None) if error else None
        error_name = getattr(error, "sqlite_errorname", None) if error else None
        error_text = _bounded_error(error)[:256] if error else None
        fingerprint = _digest(
            {
                "reason": reason,
                "database": database,
                "sqlite_errorcode": error_code,
                "sqlite_errorname": error_name,
                "integrity_result": str(integrity_result or "")[:256],
            }
        )
        try:
            payload: dict[str, Any] = {
                "schema": "adaos.application.registry_snapshot_failure_evidence.v1",
                "observations": [],
            }
            if path.is_file() and not path.is_symlink():
                if path.stat().st_size > SNAPSHOT_FAILURE_EVIDENCE_MAX_BYTES:
                    return {
                        "status": "unavailable",
                        "record_id": fingerprint,
                        "reason": "evidence_record_too_large",
                    }
                try:
                    existing = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, ValueError):
                    existing = None
                if (
                    isinstance(existing, Mapping)
                    and existing.get("schema") == payload["schema"]
                    and isinstance(existing.get("observations"), list)
                ):
                    payload["observations"] = [
                        dict(item)
                        for item in existing["observations"]
                        if isinstance(item, Mapping)
                    ][-8:]

            observations = payload["observations"]
            if not any(item.get("record_id") == fingerprint for item in observations):
                observations.append(
                    {
                        "record_id": fingerprint,
                        "observed_at": _now(),
                        "reason": reason,
                        "database": database,
                        "sqlite_errorcode": error_code,
                        "sqlite_errorname": error_name,
                        "integrity_result": str(integrity_result or "")[:256] or None,
                        "error": error_text,
                    }
                )
                payload["observations"] = observations[-8:]
                temporary = self.root / f".snapshot-failure-evidence.{uuid.uuid4().hex}.tmp"
                descriptor = os.open(
                    temporary,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
                try:
                    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                        stream.write(_json_pretty(payload))
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, path)
                finally:
                    try:
                        temporary.unlink()
                    except FileNotFoundError:
                        pass
            retained = self._load_snapshot_failure_evidence()
            return {
                "status": "retained" if retained else "unavailable",
                "record_id": fingerprint,
                "observation_count": len(payload["observations"]),
                **({"reason": retained.get("reason")} if retained and retained.get("reason") else {}),
            }
        except OSError as exc:
            return {
                "status": "unavailable",
                "record_id": fingerprint,
                "reason": type(exc).__name__,
            }

    def _diagnostics_payload(self, *, started: float) -> dict[str, Any]:
        if not self.db_path.exists():
            with closing(self._connect()):
                pass
        with closing(self._open_snapshot_reader()) as con:
            source_counts = con.execute(
                """
                SELECT source_kind, validation_status, COUNT(*) AS count
                FROM projection_source
                GROUP BY source_kind, validation_status
                ORDER BY source_kind, validation_status
                """
            ).fetchall()
            app_counts = con.execute(
                """
                SELECT source_kind, validation_status, COUNT(*) AS count
                FROM application_index
                GROUP BY source_kind, validation_status
                ORDER BY source_kind, validation_status
                """
            ).fetchall()
            latest_journal = con.execute(
                """
                SELECT payload_json
                FROM projection_journal
                ORDER BY updated_at DESC, operation_id DESC
                LIMIT 5
                """
            ).fetchall()
            latest_epoch = con.execute(
                """
                SELECT payload_json
                FROM projection_epoch
                ORDER BY started_at DESC, rowid DESC
                LIMIT 1
                """
            ).fetchone()
            stale_rows = con.execute(
                """
                SELECT ai.source_kind, ai.application_id, ai.source_ref,
                       ai.validation_status, ai.updated_at, ai.source_id
                FROM application_index ai
                LEFT JOIN projection_source ps ON ps.source_id=ai.source_id
                WHERE ai.source_id IS NOT NULL AND ps.source_id IS NULL
                ORDER BY ai.updated_at DESC, ai.source_kind, ai.application_id
                LIMIT 50
                """
            ).fetchall()
        trust = self.snapshot_trust_state()
        runtime_start_trust = self.runtime_start_snapshot_trust_state()
        validation_counts: dict[str, int] = {}
        for observed in source_counts:
            status = observed["validation_status"]
            validation_counts[status] = validation_counts.get(status, 0) + observed["count"]
        epoch = _load_json(latest_epoch["payload_json"], {}) if latest_epoch else None
        seal_receipt = (
            epoch
            if isinstance(epoch, Mapping)
            and str(epoch.get("state") or "") == "closed"
            and str(epoch.get("shutdown_kind") or "") == "graceful"
            else None
        )
        navigation = self.navigation.diagnostics()
        startup_status, startup_status_reason = _application_registry_startup_status(
            trust, runtime_start_trust, navigation,
        )
        return {
            "schema": "adaos.application.registry_projection.diagnostics.v1",
            "db_path": str(self.db_path),
            "schema_version": APPLICATION_REGISTRY_PROJECTION_SCHEMA_VERSION,
            "trusted_snapshot": trust,
            "runtime_start_snapshot_trust": runtime_start_trust,
            "projection_status": trust.get("projection_status", "warming"),
            "startup_status": startup_status,
            "startup_status_reason": startup_status_reason,
            "diagnostics_available": True,
            "diagnostics_error": None,
            "snapshot_failure_evidence": self._load_snapshot_failure_evidence(),
            "navigation": navigation,
            "epoch": epoch,
            "seal_receipt": seal_receipt,
            "source_counts": [
                {
                    "source_kind": row["source_kind"],
                    "validation_status": row["validation_status"],
                    "count": int(row["count"]),
                }
                for row in source_counts
            ],
            "application_counts": [
                {
                    "source_kind": row["source_kind"],
                    "validation_status": row["validation_status"],
                    "count": int(row["count"]),
                }
                for row in app_counts
            ],
            "validation_counts": validation_counts,
            "builder_catalog_file_metadata": self._catalog_file_metadata_diagnostics(),
            "stale_rows": [
                {
                    "source_kind": row["source_kind"],
                    "application_id": row["application_id"],
                    "source_ref": row["source_ref"],
                    "validation_status": row["validation_status"],
                    "updated_at": row["updated_at"],
                    "source_id": row["source_id"],
                }
                for row in stale_rows
            ],
            "recent_operations": [
                _load_json(row["payload_json"], {}) for row in latest_journal
            ],
            "query_sources": {
                "development_project_list": "sqlite_projection",
                "development_project_detail": "sqlite_projection_preflight",
                "development_component_owner": "sqlite_projection",
                "workspace_project_list": "sqlite_projection",
                "application_installed_summaries": "sqlite_projection",
                "application_release_channels": "sqlite_projection",
                "authoritative_sources": [
                    "dev_project_manifest",
                    "workspace_project_manifest",
                    "application_store_record",
                    "federated_application_fact",
                ],
            },
            "query_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }

    def _catalog_file_metadata_diagnostics(self) -> dict[str, Any]:
        from adaos.services.builder.catalog_file_metadata import CatalogFileMetadata
        return CatalogFileMetadata(self.state_dir).diagnostics()

    def _record_journal(
        self,
        operation_id: str,
        *,
        action: str,
        status: str,
        source_path: str | None,
        started_at: str,
        payload: Mapping[str, Any],
        source_watermark: str | None = None,
        projection_digest: str | None = None,
        completed_at: str | None = None,
    ) -> None:
        timestamp = _now()
        record = {
            "schema": "adaos.application.registry_projection_journal.v1",
            "operation_id": operation_id,
            "action": action,
            "status": status,
            "source_path": source_path,
            "started_at": started_at,
            "updated_at": timestamp,
            "completed_at": completed_at,
            "source_watermark": source_watermark,
            "projection_digest": projection_digest,
            **dict(payload),
        }
        with mutation_lock(self.lock_path):
            with self._connect() as con:
                con.execute(
                    """
                    INSERT INTO projection_journal(
                        operation_id, action, status, source_path, started_at,
                        updated_at, completed_at, source_watermark,
                        projection_digest, payload_json
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(operation_id) DO UPDATE SET
                        status=excluded.status,
                        updated_at=excluded.updated_at,
                        completed_at=excluded.completed_at,
                        source_watermark=excluded.source_watermark,
                        projection_digest=excluded.projection_digest,
                        payload_json=excluded.payload_json
                    """,
                    (
                        operation_id,
                        action,
                        status,
                        source_path,
                        started_at,
                        timestamp,
                        completed_at,
                        source_watermark,
                        projection_digest,
                        _json_pretty(record),
                    ),
                )
                con.commit()

    def _finish_rebuild_journal(
        self,
        operation_id: str,
        *,
        status: str,
        started_at: str,
        source_path: str,
        source_rows: Sequence[Mapping[str, Any]],
        rows: Sequence[Mapping[str, Any]],
        validation_rows: Sequence[Mapping[str, Any]],
        payload: Mapping[str, Any],
        source_generation: int,
        action: str = "rebuild_development_projects",
        application_source_kind: str = DEVELOPMENT_PROJECT_SOURCE_KIND,
        manifest_source_kind: str = DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND,
    ) -> dict[str, Any]:
        with mutation_lock(self.lock_path):
            with self._connect() as con:
                con.execute("BEGIN IMMEDIATE")
                if status == "completed" and self._project_source_generation(con, manifest_source_kind) != source_generation:
                    # A newer addressed commit or another completed rebuild
                    # wins over the observations collected during this scan.
                    status = "superseded"
                    payload = {**payload, "reason": "project_registry_sources_changed", "indexed": 0}
                if status == "completed":
                    self.invalidate_closed_epoch(con)
                    from .applications.registry_catalog import (
                        index_catalog_search, installed_project_changes, project_launcher_witness,
                    )
                    from .applications.registry_changes import append_project_catalog_changes
                    from .applications import registry_development_cbs as development_cbs

                    previous_projects = project_launcher_witness(con, application_source_kind)
                    with self._ignore_missing_fts(con):
                        con.execute(
                            """
                            DELETE FROM application_index_fts
                            WHERE rowid IN (
                                SELECT rowid FROM application_index WHERE source_kind=?
                            )
                            """,
                            (application_source_kind,),
                        )
                    con.execute(
                        "DELETE FROM application_index WHERE source_kind=?",
                        (application_source_kind,),
                    )
                    con.execute(
                        "DELETE FROM application_component_index WHERE source_kind=?",
                        (application_source_kind,),
                    )
                    con.execute(
                        "DELETE FROM application_entrypoint_index WHERE source_kind=?",
                        (application_source_kind,),
                    )
                    con.execute(
                        "DELETE FROM application_permission_profile_index WHERE source_kind=?",
                        (application_source_kind,),
                    )
                    con.execute(
                        "DELETE FROM application_role_index WHERE source_kind=?",
                        (application_source_kind,),
                    )
                    con.execute(
                        "DELETE FROM projection_source WHERE source_kind=?",
                        (manifest_source_kind,),
                    )
                    for source in source_rows:
                        self._upsert_source(con, source)
                    # Preserve the last observed manifest for a legacy id
                    # collision. Its relations can be inserted once after
                    # clearing this source's old index rows.
                    projects = {row["payload"]["id"]: row for row in rows}
                    development = application_source_kind == DEVELOPMENT_PROJECT_SOURCE_KIND
                    owned = set()
                    if development:
                        development_cbs.ensure_development_cbs_schema(con)
                    for row in projects.values():
                        project = dict(row["project"])
                        self._insert_project(
                            con,
                            row["payload"],
                            source_id=str(row["source_id"]),
                            payload_digest=str(row["payload_digest"]),
                            index_search=False,
                        )
                        if development and Path(row["payload"]["source_path"]) == Path(source_path) / project["id"]:
                            development_cbs.put_development_cbs_project(
                                con, project, source_id=row["source_id"], source_digest=row["source_digest"],
                            )
                            owned.add(project["id"])
                        self._insert_project_components(
                            con,
                            project,
                            source_kind=application_source_kind,
                            payload_digest=str(row["payload_digest"]),
                        )
                        self._insert_project_entrypoints(
                            con,
                            project,
                            source_kind=application_source_kind,
                            payload_digest=str(row["payload_digest"]),
                        )
                        self._insert_project_permission_profile_and_roles(
                            con,
                            project,
                            source_kind=application_source_kind,
                            payload_digest=str(row["payload_digest"]),
                        )
                    for report in validation_rows:
                        self._insert_validation_report(con, report)
                    index_catalog_search(self, con, source_kind=application_source_kind)
                    current_projects = project_launcher_witness(con, application_source_kind)
                    catalog_changed = previous_projects != current_projects
                    installed_changes = ()
                    if application_source_kind == WORKSPACE_PROJECT_SOURCE_KIND:
                        installed_changes = installed_project_changes(
                            con, before=previous_projects, after=current_projects,
                        )
                        payload = {**payload, "installed_catalog_changed": bool(installed_changes)}
                    self._advance_project_source_generation(
                        con, manifest_source_kind, catalog_changed=bool(installed_changes),
                        catalog_change_journaled=append_project_catalog_changes(con, installed_changes),
                    )
                    if development:
                        development_cbs.prune_development_cbs_projects(con, owned)
                        self._publish_development_cbs_profile(con, source_path)
                    if catalog_changed:
                        self._advance_project_catalog_cut(con, application_source_kind=application_source_kind)
                    payload = {**payload, "catalog_changed": catalog_changed}
                source_watermark = self._source_watermark(con, manifest_source_kind)
                projection_digest = self._projection_digest(con)
                completed_at = _now()
                record = {
                    "schema": "adaos.application.registry_projection_journal.v1",
                    "operation_id": operation_id,
                    "action": action,
                    "status": status,
                    "source_path": source_path,
                    "started_at": started_at,
                    "updated_at": completed_at,
                    "completed_at": completed_at,
                    "source_watermark": source_watermark,
                    "projection_digest": projection_digest,
                    **dict(payload),
                    "invalid": sum(
                        1
                        for item in source_rows
                        if item.get("validation_status") == "invalid"
                    ),
                }
                con.execute(
                    """
                    INSERT INTO projection_journal(
                        operation_id, action, status, source_path, started_at,
                        updated_at, completed_at, source_watermark,
                        projection_digest, payload_json
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(operation_id) DO UPDATE SET
                        status=excluded.status,
                        updated_at=excluded.updated_at,
                        completed_at=excluded.completed_at,
                        source_watermark=excluded.source_watermark,
                        projection_digest=excluded.projection_digest,
                        payload_json=excluded.payload_json
                    """,
                    (
                        operation_id,
                        action,
                        status,
                        source_path,
                        started_at,
                        completed_at,
                        completed_at,
                        source_watermark,
                        projection_digest,
                        _json_pretty(record),
                    ),
                )
                con.commit()
        return record

    @staticmethod
    def _validation_report(
        *,
        source_id: str,
        validator_version: str,
        status: str,
        checked_digest: str | None,
        checked_at: str,
        errors: Sequence[str] = (),
        warnings: Sequence[str] = (),
        last_known_good_digest: str | None = None,
        exact_source_observation: bool = False,
    ) -> dict[str, Any]:
        payload = {
            "schema": "adaos.application.registry_validation_report.v1",
            "source_id": source_id,
            "validator_version": validator_version,
            "status": status,
            "errors": list(errors),
            "warnings": list(warnings),
            "checked_digest": checked_digest,
            "checked_at": checked_at,
            "next_retry_at": None,
            "last_known_good_digest": last_known_good_digest,
            **({"exact_source_observation": True} if exact_source_observation else {}),
        }
        return {
            "report_id": "apreg.validation."
            + hashlib.sha256(_json(payload).encode("utf-8")).hexdigest(),
            **payload,
        }

    @staticmethod
    def _upsert_source(con: sqlite3.Connection, source: Mapping[str, Any]) -> None:
        con.execute(
            """
            INSERT INTO projection_source(
                source_id, source_kind, source_ref, source_path, mtime_ns,
                ctime_ns, size_bytes, content_digest, schema_digest,
                parse_status, validation_status, observed_at, validated_at,
                payload_digest, error, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source_id) DO UPDATE SET
                source_ref=excluded.source_ref,
                source_path=excluded.source_path,
                mtime_ns=excluded.mtime_ns,
                ctime_ns=excluded.ctime_ns,
                size_bytes=excluded.size_bytes,
                content_digest=excluded.content_digest,
                schema_digest=excluded.schema_digest,
                parse_status=excluded.parse_status,
                validation_status=excluded.validation_status,
                observed_at=excluded.observed_at,
                validated_at=excluded.validated_at,
                payload_digest=excluded.payload_digest,
                error=excluded.error,
                payload_json=excluded.payload_json
            """,
            (
                source["source_id"],
                source["source_kind"],
                source["source_ref"],
                source["source_path"],
                source.get("mtime_ns"),
                source.get("ctime_ns"),
                source.get("size_bytes"),
                source.get("content_digest"),
                source.get("schema_digest"),
                source["parse_status"],
                source["validation_status"],
                source["observed_at"],
                source.get("validated_at"),
                source.get("payload_digest"),
                source.get("error"),
                _json(dict(source)),
            ),
        )

    def _insert_project(
        self,
        con: sqlite3.Connection,
        payload: Mapping[str, Any],
        *,
        source_id: str,
        payload_digest: str,
        index_search: bool = True,
    ) -> None:
        source_kind = str(payload.get("source_kind") or DEVELOPMENT_PROJECT_SOURCE_KIND)
        application_id = str(payload["id"])
        title = str(payload.get("title") or application_id)
        description = str(payload.get("description") or "")
        search_text = _search_text(application_id, title, description)
        row_values = (
            source_kind,
            application_id,
            f"project:{application_id}",
            source_id,
            "project",
            title,
            description,
            str(payload.get("version") or ""),
            None,
            str(payload.get("visibility") or "unlisted"),
            str((payload.get("lifecycle") or {}).get("status") or "development"),
            0,
            0,
            None,
            None,
            None,
            str(payload.get("source_path") or ""),
            search_text,
            payload_digest,
            "valid",
            _now(),
            _json(dict(payload)),
            application_id,
            title.casefold(),
            description.casefold(),
        )
        con.execute(
            """
            INSERT INTO application_index(
                source_kind, application_id, source_ref, source_id, kind, title,
                description, version, publisher_ref, visibility, lifecycle,
                installed, local_beta, release_digest, stable_release_digest,
                prerelease_release_digest, source_path, search_text,
                payload_digest, validation_status, updated_at, payload_json,
                legacy_project_id, title_folded, description_folded
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source_kind, application_id) DO UPDATE SET
                source_ref=excluded.source_ref,
                source_id=excluded.source_id,
                kind=excluded.kind,
                title=excluded.title,
                description=excluded.description,
                version=excluded.version,
                publisher_ref=excluded.publisher_ref,
                visibility=excluded.visibility,
                lifecycle=excluded.lifecycle,
                installed=excluded.installed,
                local_beta=excluded.local_beta,
                release_digest=excluded.release_digest,
                stable_release_digest=excluded.stable_release_digest,
                prerelease_release_digest=excluded.prerelease_release_digest,
                source_path=excluded.source_path,
                search_text=excluded.search_text,
                payload_digest=excluded.payload_digest,
                validation_status=excluded.validation_status,
                updated_at=excluded.updated_at,
                payload_json=excluded.payload_json,
                legacy_project_id=excluded.legacy_project_id,
                owner_application_id=NULL,
                definition_revision=NULL,
                title_folded=excluded.title_folded,
                description_folded=excluded.description_folded
            """,
            row_values,
        )
        if not index_search:
            return
        rowid = con.execute(
            "SELECT rowid FROM application_index WHERE source_kind=? AND application_id=?",
            (source_kind, application_id),
        ).fetchone()["rowid"]
        with self._ignore_missing_fts(con):
            con.execute("DELETE FROM application_index_fts WHERE rowid=?", (rowid,))
            con.execute(
                """
                INSERT INTO application_index_fts(rowid, application_id, title, description, search_text)
                VALUES(?,?,?,?,?)
                """,
                (
                    rowid,
                    application_id,
                    title,
                    description,
                    search_text,
                ),
            )

    def _insert_application_store_summary(
        self,
        con: sqlite3.Connection,
        payload: Mapping[str, Any],
        *,
        source_id: str,
        payload_digest: str,
        index_search: bool = True,
    ) -> None:
        application_id = str(payload["application_id"])
        title = str(payload.get("title") or application_id)
        description = str(payload.get("description") or "")
        definition = payload.get("application") or {}
        search_text = _search_text(application_id, title, description)
        channels = (
            payload.get("channels")
            if isinstance(payload.get("channels"), Mapping)
            else {}
        )
        con.execute(
            """
            INSERT INTO application_index(
                source_kind, application_id, source_ref, source_id, kind, title,
                description, version, publisher_ref, visibility, lifecycle,
                installed, local_beta, release_digest, stable_release_digest,
                prerelease_release_digest, source_path, search_text,
                payload_digest, validation_status, updated_at, payload_json,
                legacy_project_id, owner_application_id, definition_revision,
                title_folded, description_folded
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source_kind, application_id) DO UPDATE SET
                source_ref=excluded.source_ref,
                source_id=excluded.source_id,
                kind=excluded.kind,
                title=excluded.title,
                description=excluded.description,
                version=excluded.version,
                publisher_ref=excluded.publisher_ref,
                visibility=excluded.visibility,
                lifecycle=excluded.lifecycle,
                installed=excluded.installed,
                local_beta=excluded.local_beta,
                release_digest=excluded.release_digest,
                stable_release_digest=excluded.stable_release_digest,
                prerelease_release_digest=excluded.prerelease_release_digest,
                source_path=excluded.source_path,
                search_text=excluded.search_text,
                payload_digest=excluded.payload_digest,
                validation_status=excluded.validation_status,
                updated_at=excluded.updated_at,
                payload_json=excluded.payload_json,
                legacy_project_id=excluded.legacy_project_id,
                owner_application_id=excluded.owner_application_id,
                definition_revision=excluded.definition_revision,
                title_folded=excluded.title_folded,
                description_folded=excluded.description_folded
            """,
            (
                APPLICATION_STORE_SOURCE_KIND,
                application_id,
                f"application:{application_id}",
                source_id,
                str(payload.get("kind") or "application"),
                title,
                description,
                str(definition.get("version") or ""),
                payload.get("publisher_ref"),
                str(payload.get("visibility") or ""),
                str(payload.get("lifecycle") or ""),
                1 if payload.get("installed") else 0,
                1 if payload.get("local_beta_active") else 0,
                payload.get("release_digest"),
                channels.get("stable"),
                channels.get("prerelease"),
                None,
                search_text,
                payload_digest,
                "valid",
                _now(),
                _json_pretty(dict(payload)),
                definition.get("legacy_project_id") or application_id,
                definition.get("owner_application_id"),
                definition.get("revision"),
                title.casefold(),
                description.casefold(),
            ),
        )
        if not index_search:
            return
        rowid = con.execute(
            "SELECT rowid FROM application_index WHERE source_kind=? AND application_id=?",
            (APPLICATION_STORE_SOURCE_KIND, application_id),
        ).fetchone()["rowid"]
        with self._ignore_missing_fts(con):
            con.execute("DELETE FROM application_index_fts WHERE rowid=?", (rowid,))
            con.execute(
                """
                INSERT INTO application_index_fts(rowid, application_id, title, description, search_text)
                VALUES(?,?,?,?,?)
                """,
                (
                    rowid,
                    application_id,
                    title,
                    description,
                    search_text,
                ),
            )

    @staticmethod
    def _replace_application_store_components(
        con: sqlite3.Connection,
        payload: Mapping[str, Any],
        *,
        payload_digest: str,
    ) -> None:
        application_id = str(payload.get("application_id") or "").strip()
        con.execute(
            "DELETE FROM application_component_index WHERE source_kind=? AND application_id=?",
            (APPLICATION_STORE_SOURCE_KIND, application_id),
        )
        installation = (
            payload.get("installation")
            if isinstance(payload.get("installation"), Mapping)
            else {}
        )
        for raw in installation.get("component_refs") or []:
            if not isinstance(raw, Mapping):
                continue
            component_ref = str(raw.get("component_ref") or "").strip()
            if not component_ref:
                continue
            con.execute(
                """
                INSERT INTO application_component_index(
                    source_kind, component_ref, application_id, component_role,
                    lifecycle, exposure, package_digest, payload_digest, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    APPLICATION_STORE_SOURCE_KIND,
                    component_ref,
                    application_id,
                    "installed",
                    str(raw.get("lifecycle") or ""),
                    "application",
                    raw.get("package_digest"),
                    payload_digest,
                    _json_pretty(dict(raw)),
                ),
            )

    @staticmethod
    def _replace_application_store_entrypoints(
        con: sqlite3.Connection,
        application: Mapping[str, Any],
        *,
        payload_digest: str,
        previous: tuple[tuple[Any, ...], ...] | None = None,
    ) -> None:
        application_id = str(application.get("application_id") or "").strip()
        rows = []
        for raw in application.get("entrypoints") or []:
            if not isinstance(raw, Mapping):
                continue
            entrypoint_id = str(raw.get("entrypoint_id") or raw.get("id") or "").strip()
            if not entrypoint_id:
                continue
            payload = dict(raw)
            rows.append((
                entrypoint_id,
                str(payload.get("presentation_ref") or payload.get("presentation") or ""),
                1 if payload.get("default") is True else 0,
                _json_pretty(payload.get("surfaces") or []),
                _json_pretty(payload.get("bindings") or {}),
                payload_digest,
                _json_pretty(payload),
            ))
        if previous is not None and tuple(sorted(rows, key=lambda row: row[0])) == previous:
            return
        if previous != ():
            con.execute(
                "DELETE FROM application_entrypoint_index WHERE source_kind=? AND application_id=?",
                (APPLICATION_STORE_SOURCE_KIND, application_id),
            )
        con.executemany("""
            INSERT INTO application_entrypoint_index(
                source_kind, application_id, entrypoint_id, presentation_ref,
                is_default, supported_surfaces_json, binding_summary_json,
                payload_digest, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?)
        """, ((APPLICATION_STORE_SOURCE_KIND, application_id, *row) for row in rows))

    @staticmethod
    def _insert_project_components(
        con: sqlite3.Connection,
        project: Mapping[str, Any],
        *,
        source_kind: str = DEVELOPMENT_PROJECT_SOURCE_KIND,
        payload_digest: str,
    ) -> None:
        project_id = str(project.get("id") or "").strip()
        components = (
            project.get("components")
            if isinstance(project.get("components"), Mapping)
            else {}
        )
        for raw in components.get("owned") or []:
            if not isinstance(raw, Mapping):
                continue
            component_ref = str(raw.get("ref") or "").strip()
            if not component_ref:
                continue
            payload = dict(raw)
            con.execute(
                """
                INSERT INTO application_component_index(
                    source_kind, component_ref, application_id, component_role,
                    lifecycle, exposure, package_digest, payload_digest, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    source_kind,
                    component_ref,
                    project_id,
                    str(payload.get("role") or ""),
                    str(payload.get("lifecycle") or ""),
                    str(payload.get("exposure") or ""),
                    payload.get("package_digest"),
                    payload_digest,
                    _json(payload),
                ),
            )

    @staticmethod
    def _insert_project_entrypoints(
        con: sqlite3.Connection,
        project: Mapping[str, Any],
        *,
        source_kind: str = DEVELOPMENT_PROJECT_SOURCE_KIND,
        payload_digest: str,
    ) -> None:
        project_id = str(project.get("id") or "").strip()
        for raw in project.get("entrypoints") or []:
            if not isinstance(raw, Mapping):
                continue
            entrypoint_id = str(raw.get("id") or raw.get("entrypoint_id") or "").strip()
            if not entrypoint_id:
                continue
            payload = dict(raw)
            con.execute(
                """
                INSERT INTO application_entrypoint_index(
                    source_kind, application_id, entrypoint_id, presentation_ref,
                    is_default, supported_surfaces_json, binding_summary_json,
                    payload_digest, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    source_kind,
                    project_id,
                    entrypoint_id,
                    str(
                        payload.get("presentation")
                        or payload.get("presentation_ref")
                        or ""
                    ),
                    1 if payload.get("default") is True else 0,
                    _json(payload.get("surfaces") or []),
                    _json(payload.get("bindings") or {}),
                    payload_digest,
                    _json(payload),
                ),
            )

    @staticmethod
    def _insert_permission_profile(
        con: sqlite3.Connection,
        *,
        source_kind: str,
        application_id: str,
        release_digest: str | None,
        release_key: str,
        profile: ApplicationPermissionProfile,
        payload_digest: str,
        validation_status: str = "valid",
    ) -> None:
        profile_payload = profile.to_dict()
        digest = canonical_payload_digest(profile_payload)
        summary = {
            "permission_profile_digest": digest,
            "data_practices": dict(profile.data_practices),
            "privacy_labels": dict(profile.privacy_labels),
            "secrets": list(profile.secrets),
            "llm_model_use": list(profile.llm_model_use),
            "notifications": list(profile.notifications),
            "background_actions": list(profile.background_actions),
            "external_providers": list(profile.external_providers),
        }
        con.execute(
            """
            INSERT INTO application_permission_profile_index(
                source_kind, application_id, release_digest, release_key,
                permission_profile_digest, required_permissions_json,
                optional_permissions_json, flat_permissions_json,
                declaration_summary_json, validation_status,
                payload_digest, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source_kind, application_id, release_key) DO UPDATE SET
                release_digest=excluded.release_digest,
                permission_profile_digest=excluded.permission_profile_digest,
                required_permissions_json=excluded.required_permissions_json,
                optional_permissions_json=excluded.optional_permissions_json,
                flat_permissions_json=excluded.flat_permissions_json,
                declaration_summary_json=excluded.declaration_summary_json,
                validation_status=excluded.validation_status,
                payload_digest=excluded.payload_digest,
                payload_json=excluded.payload_json
            """,
            (
                source_kind,
                application_id,
                release_digest,
                release_key,
                digest,
                _json([item.permission_id for item in profile.required]),
                _json([item.permission_id for item in profile.optional]),
                _json(list(profile.flat_permissions)),
                _json(summary),
                validation_status,
                payload_digest,
                _json(profile_payload),
            ),
        )

    @staticmethod
    def _insert_invalid_permission_profile(
        con: sqlite3.Connection,
        *,
        source_kind: str,
        application_id: str,
        release_digest: str | None,
        release_key: str,
        raw_profile: Mapping[str, Any] | None,
        legacy_permissions: Sequence[Any],
        payload_digest: str,
        error: Exception,
    ) -> None:
        profile = dict(raw_profile or {})

        def declared_ids(name: str) -> list[str]:
            values = profile.get(name) if isinstance(profile.get(name), list) else []
            return sorted(
                {
                    str(item.get("id") or "").strip()
                    for item in values
                    if isinstance(item, Mapping) and str(item.get("id") or "").strip()
                }
            )

        required = declared_ids("required")
        optional = declared_ids("optional")
        flat = sorted(
            {
                *required,
                *optional,
                *(str(item or "").strip() for item in legacy_permissions if str(item or "").strip()),
            }
        )
        diagnostic = {
            "repair_required": True,
            "error": _bounded_error(error),
            "permission_profile_digest": None,
        }
        con.execute(
            """
            INSERT INTO application_permission_profile_index(
                source_kind, application_id, release_digest, release_key,
                permission_profile_digest, required_permissions_json,
                optional_permissions_json, flat_permissions_json,
                declaration_summary_json, validation_status,
                payload_digest, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source_kind, application_id, release_key) DO UPDATE SET
                release_digest=excluded.release_digest,
                permission_profile_digest=NULL,
                required_permissions_json=excluded.required_permissions_json,
                optional_permissions_json=excluded.optional_permissions_json,
                flat_permissions_json=excluded.flat_permissions_json,
                declaration_summary_json=excluded.declaration_summary_json,
                validation_status='invalid',
                payload_digest=excluded.payload_digest,
                payload_json=excluded.payload_json
            """,
            (
                source_kind,
                application_id,
                release_digest,
                release_key,
                None,
                _json_pretty(required),
                _json_pretty(optional),
                _json_pretty(flat),
                _json_pretty(diagnostic),
                "invalid",
                payload_digest,
                _json_pretty(profile),
            ),
        )

    @staticmethod
    def _insert_application_roles(
        con: sqlite3.Connection,
        *,
        source_kind: str,
        application_id: str,
        release_digest: str | None,
        release_key: str,
        roles: Sequence[Any],
        payload_digest: str,
    ) -> None:
        for role in roles:
            payload = role.to_dict()
            con.execute(
                """
                INSERT INTO application_role_index(
                    source_kind, application_id, release_digest, release_key,
                    role_id, title, assignable, default_rule, sensitive,
                    capabilities_json, payload_digest, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source_kind, application_id, release_key, role_id) DO UPDATE SET
                    release_digest=excluded.release_digest,
                    title=excluded.title,
                    assignable=excluded.assignable,
                    default_rule=excluded.default_rule,
                    sensitive=excluded.sensitive,
                    capabilities_json=excluded.capabilities_json,
                    payload_digest=excluded.payload_digest,
                    payload_json=excluded.payload_json
                """,
                (
                    source_kind,
                    application_id,
                    release_digest,
                    release_key,
                    role.role_id,
                    role.title,
                    1 if role.assignable_to else 0,
                    _json_pretty(dict(role.default_for)),
                    1 if role.sensitive else 0,
                    _json_pretty(list(role.grants)),
                    payload_digest,
                    _json_pretty(payload),
                ),
            )

    @staticmethod
    def _insert_project_permission_profile_and_roles(
        con: sqlite3.Connection,
        project: Mapping[str, Any],
        *,
        source_kind: str = DEVELOPMENT_PROJECT_SOURCE_KIND,
        payload_digest: str,
    ) -> None:
        project_id = str(project.get("id") or "").strip()
        raw_profile = (
            project.get("permission_profile")
            if isinstance(project.get("permission_profile"), Mapping)
            else None
        )
        legacy_permissions = tuple(project.get("permissions") or ())
        try:
            profile = ApplicationPermissionProfile.from_mapping(
                raw_profile,
                legacy_permissions=legacy_permissions,
            )
            roles = normalize_application_roles(
                tuple(project.get("application_roles") or ()),
                known_permissions=profile.flat_permissions,
            )
        except ValueError as exc:
            ApplicationRegistryProjection._insert_invalid_permission_profile(
                con,
                source_kind=source_kind,
                application_id=project_id,
                release_digest=None,
                release_key="",
                raw_profile=raw_profile,
                legacy_permissions=legacy_permissions,
                payload_digest=payload_digest,
                error=exc,
            )
            return
        ApplicationRegistryProjection._insert_permission_profile(
            con,
            source_kind=source_kind,
            application_id=project_id,
            release_digest=None,
            release_key="",
            profile=profile,
            payload_digest=payload_digest,
        )
        ApplicationRegistryProjection._insert_application_roles(
            con,
            source_kind=source_kind,
            application_id=project_id,
            release_digest=None,
            release_key="",
            roles=roles,
            payload_digest=payload_digest,
        )

    @staticmethod
    def _replace_application_store_permission_profiles_and_roles(
        con: sqlite3.Connection,
        payload: Mapping[str, Any],
        *,
        payload_digest: str,
        release_source_digests: Mapping[str, str],
    ) -> None:
        application_id = str(payload.get("application_id") or "").strip()
        con.execute(
            "DELETE FROM application_permission_profile_index WHERE source_kind=? AND application_id=?",
            (APPLICATION_STORE_SOURCE_KIND, application_id),
        )
        con.execute(
            "DELETE FROM application_role_index WHERE source_kind=? AND application_id=?",
            (APPLICATION_STORE_SOURCE_KIND, application_id),
        )
        for raw in payload.get("releases") or []:
            if not isinstance(raw, Mapping):
                continue
            release_digest = str(raw.get("release_digest") or "").strip() or None
            project_release = raw.get("project_release") if isinstance(raw.get("project_release"), Mapping) else {}
            profile = ApplicationPermissionProfile.from_mapping(
                raw.get("permission_profile") if isinstance(raw.get("permission_profile"), Mapping) else None,
                legacy_permissions=project_release.get("permissions") or (),
            )
            roles = normalize_application_roles(
                tuple(raw.get("application_roles") or ()),
                known_permissions=profile.flat_permissions,
            )
            release_key = release_digest or ""
            declaration_source_digest = release_source_digests.get(release_key, payload_digest)
            ApplicationRegistryProjection._insert_permission_profile(
                con,
                source_kind=APPLICATION_STORE_SOURCE_KIND,
                application_id=application_id,
                release_digest=release_digest,
                release_key=release_key,
                profile=profile,
                payload_digest=declaration_source_digest,
            )
            ApplicationRegistryProjection._insert_application_roles(
                con,
                source_kind=APPLICATION_STORE_SOURCE_KIND,
                application_id=application_id,
                release_digest=release_digest,
                release_key=release_key,
                roles=roles,
                payload_digest=declaration_source_digest,
            )

    @staticmethod
    def _insert_validation_report(
        con: sqlite3.Connection, report: Mapping[str, Any]
    ) -> None:
        con.execute(
            """
            INSERT OR REPLACE INTO validation_report(
                report_id, source_id, validator_version, status, errors_json,
                warnings_json, checked_digest, checked_at, next_retry_at,
                last_known_good_digest, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                report["report_id"],
                report["source_id"],
                report["validator_version"],
                report["status"],
                _json_pretty(report.get("errors") or []),
                _json_pretty(report.get("warnings") or []),
                report.get("checked_digest"),
                report["checked_at"],
                report.get("next_retry_at"),
                report.get("last_known_good_digest"),
                _json_pretty(dict(report)),
            ),
        )

    @staticmethod
    def _advance_project_catalog_cut(con: sqlite3.Connection, *, application_source_kind: str) -> None:
        from .applications.registry_catalog import advance_desktop_cut

        advance_desktop_cut(con, development=application_source_kind == DEVELOPMENT_PROJECT_SOURCE_KIND)
        if application_source_kind == WORKSPACE_PROJECT_SOURCE_KIND:
            # The compact Application page merges Workspace compatibility rows.
            con.execute("UPDATE application_navigation_state SET generation=generation+1 WHERE singleton=1")

    @staticmethod
    def _delete_project_row(con: sqlite3.Connection, project_id: str, *, source_kind: str) -> None:
        con.execute(
            "DELETE FROM application_component_index WHERE source_kind=? AND application_id=?",
            (source_kind, project_id),
        )
        con.execute(
            "DELETE FROM application_entrypoint_index WHERE source_kind=? AND application_id=?",
            (source_kind, project_id),
        )
        con.execute(
            "DELETE FROM application_permission_profile_index WHERE source_kind=? AND application_id=?",
            (source_kind, project_id),
        )
        con.execute(
            "DELETE FROM application_role_index WHERE source_kind=? AND application_id=?",
            (source_kind, project_id),
        )
        rows = con.execute(
            "SELECT rowid FROM application_index WHERE source_kind=? AND application_id=?",
            (source_kind, project_id),
        ).fetchall()
        for row in rows:
            try:
                con.execute(
                    "DELETE FROM application_index_fts WHERE rowid=?", (row["rowid"],)
                )
            except sqlite3.OperationalError:
                pass
        con.execute(
            "DELETE FROM application_index WHERE source_kind=? AND application_id=?",
            (source_kind, project_id),
        )

    @staticmethod
    def _source_watermark(
        con: sqlite3.Connection, source_kind: str | None = None
    ) -> str:
        if source_kind is None:
            rows = con.execute(
                """
                SELECT source_kind, source_ref, content_digest, schema_digest, validation_status
                FROM projection_source
                ORDER BY source_kind, source_ref, source_path
                """
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT source_kind, source_ref, content_digest, schema_digest, validation_status
                FROM projection_source
                WHERE source_kind=?
                ORDER BY source_kind, source_ref, source_path
                """,
                (source_kind,),
            ).fetchall()
        return _digest(
            [
                {
                    "source_kind": row["source_kind"],
                    "source_ref": row["source_ref"],
                    "content_digest": row["content_digest"],
                    "schema_digest": row["schema_digest"],
                    "validation_status": row["validation_status"],
                }
                for row in rows
            ]
        )

    @staticmethod
    def _projection_digest(con: sqlite3.Connection) -> str:
        rows = con.execute(
            """
            SELECT source_kind, application_id, payload_digest, validation_status
            FROM application_index
            ORDER BY source_kind, application_id
            """
        ).fetchall()
        return _digest(
            [
                {
                    "source_kind": row["source_kind"],
                    "application_id": row["application_id"],
                    "payload_digest": row["payload_digest"],
                    "validation_status": row["validation_status"],
                }
                for row in rows
            ]
        )

    @staticmethod
    def _ignore_missing_fts(con: sqlite3.Connection):
        class _Guard:
            def __enter__(self):
                return None

            def __exit__(self, exc_type, exc, _traceback):
                return (
                    exc_type is sqlite3.OperationalError
                    and "application_index_fts" in str(exc)
                )

        return _Guard()


__all__ = [
    "APPLICATION_REGISTRY_PROJECTION_SCHEMA_VERSION",
    "APPLICATION_REGISTRY_PROJECTION_VALIDATOR_VERSION",
    "APPLICATION_STORE_RECORD_SOURCE_KIND",
    "APPLICATION_STORE_SOURCE_KIND",
    "ApplicationRegistryProjection",
    "ApplicationRegistryProjectionError",
    "DEVELOPMENT_PROJECT_MANIFEST_SOURCE_KIND",
    "DEVELOPMENT_PROJECT_SOURCE_KIND",
]
