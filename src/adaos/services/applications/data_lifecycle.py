"""Release-pinned, private data/configuration effects for local channel cutover.

The local adapter admits request/response skills and native lifecycle runtimes
whose complete local SQLite ownership is declared and whose drain/rehydrate
hooks are real exported tools. External stores and undeclared mutable files
still require explicit adapters; an empty or undeclared hook must never
authorize their migration.
"""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping
import hashlib
import json
import re
import sqlite3

from adaos.domain.application import RuntimeSelection, SelectedRuntimeEdition
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.relational_storage import RelationalMigration
from adaos.services.artifact_pipeline.storage import atomic_write_bytes, atomic_write_json, mutation_lock
from .configuration import ApplicationConfigurationStore, ConfigurationConflict, _digest
from .blob_data_transition import BlobDataTransition
from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict, decode_runtime_target, same_runtime_selections
from .runtime_transition import ApplicationRuntimeTransition, TransitionStep, reviewed_source_channel
from .sqlite_data_transition import SQLiteDataTransition, _MAX_MIGRATION_GROWTH_BYTES
from .recovery_storage import ApplicationRecoveryStorage, recovery_access
from .recovery_budget import reserve_recovery, tree_bytes


class StableDataDiverged(RuntimeChannelConflict):
    """Stable has writes absent from the Beta's original data snapshot."""

    def __init__(self, component_ref: str, database: str):
        self.component_ref = component_ref
        self.database = database
        super().__init__("Stable data changed after Beta started. Both data branches are retained; "
                         "acceptance stopped to protect newer Stable changes.")


class RuntimeDataInventoryError(ValueError):
    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


STABLE_DATA_PREPARATION_STEP = "prepare_stable_data"


def stable_preparation_only(record: Mapping[str, Any]) -> bool:
    """The retained cutover has not entered an Application-writing step."""
    steps = (record.get("intent") or {}).get("steps") or []
    return bool(steps and steps[0] == STABLE_DATA_PREPARATION_STEP
                and not record.get("completed") and not record.get("aborted")
                and record.get("running_step") in {None, STABLE_DATA_PREPARATION_STEP}
                and set(record.get("receipts") or {}) <= {STABLE_DATA_PREPARATION_STEP})


@dataclass(frozen=True)
class OwnedDataComponent:
    component_ref: str
    stable_root: Path | None
    beta_root: Path
    target_root: Path
    stable_manifest: Mapping[str, Any]
    target_manifest: Mapping[str, Any]
    beta_source_root: Path | None = None


_SKILL_MEMORY_PATH = "db/skill_env.json"
_SKILL_MEMORY_MAX_BYTES = 16 * 1024 * 1024
_STATE_FILE_MAX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class StateFileContract:
    path: str
    format: str
    max_bytes: int


@dataclass(frozen=True)
class DatabaseTemplateContract:
    path_template: str
    max_matches: int
    migrations: tuple[RelationalMigration, ...]
    pattern: re.Pattern[str]


_DATABASE_TEMPLATE_TOKENS = {
    "{hex8}": r"[0-9a-f]{8}",
    "{hex16}": r"[0-9a-f]{16}",
    "{hex32}": r"[0-9a-f]{32}",
    "{uuid}": r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
}


def _uses_skill_memory(manifest: Mapping[str, Any]) -> bool:
    budget = manifest.get("memory_budget")
    caches = budget.get("caches") if isinstance(budget, Mapping) else None
    return bool(
        isinstance(caches, list)
        and any(
            isinstance(item, Mapping)
            and str(item.get("storage") or "").strip() == "skill_memory"
            for item in caches
        )
    )


def _bounded_json_bytes(path: Path) -> tuple[bytes, str]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > _SKILL_MEMORY_MAX_BYTES:
        raise ValueError("Core skill memory must be one bounded regular JSON file")
    payload = path.read_bytes()
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Core skill memory must contain valid UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("Core skill memory must contain a JSON object")
    return payload, "sha256:" + hashlib.sha256(payload).hexdigest()


class _SkillMemoryTransition:
    """Checksum-pinned transfer for Core's bounded skill-memory envelope."""

    def __init__(self, private_root: Path):
        self.root = private_root.resolve()

    def _path(self, path: Path) -> Path:
        return ApplicationRecoveryStorage(self.root).path(path)

    @recovery_access
    def snapshot(self, source: Path, destination: Path, *, operation_key: str) -> dict[str, Any]:
        source, destination = self._path(source), self._path(destination)
        if source == destination or not operation_key or len(operation_key) > 256:
            raise ValueError("Skill memory snapshot requires distinct paths and a bounded operation key")
        identity = {
            "kind": "core_skill_memory_snapshot",
            "operation_key": operation_key,
            "source": str(source.relative_to(self.root)),
        }
        receipt_path = destination.with_suffix(destination.suffix + ".receipt.json")
        with mutation_lock(receipt_path.with_suffix(".lock")):
            if receipt_path.is_file():
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                _payload, digest = _bounded_json_bytes(destination)
                if receipt.get("identity") != identity or receipt.get("digest") != digest:
                    raise ValueError("Retained skill-memory staging evidence changed")
                return receipt
            if destination.exists():
                raise ValueError("Unrecognized skill-memory staging file requires explicit recovery")
            payload, digest = _bounded_json_bytes(source)
            receipt = {
                "ok": True,
                "identity": identity,
                "digest": digest,
                "bytes": len(payload),
            }
            with reserve_recovery(ApplicationRecoveryStorage(self.root), destination, len(payload) + 65536):
                atomic_write_bytes(destination, payload)
                atomic_write_json(receipt_path, receipt)
            return receipt

    @recovery_access
    def install(self, staged: Path, target: Path, *, staged_digest: str) -> dict[str, Any]:
        staged, target = self._path(staged), self._path(target)
        payload, digest = _bounded_json_bytes(staged)
        if staged == target or digest != staged_digest:
            raise ValueError("Staged skill-memory identity mismatch")
        if target.is_file() and _bounded_json_bytes(target)[1] == digest:
            return {"ok": True, "staged_digest": digest}
        atomic_write_bytes(target, payload)
        _installed, installed_digest = _bounded_json_bytes(target)
        if installed_digest != digest:
            raise ValueError("Installed skill-memory identity mismatch")
        return {"ok": True, "staged_digest": digest}


def _bounded_state_file_bytes(
    path: Path,
    contract: StateFileContract,
) -> tuple[bytes, str]:
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_size > contract.max_bytes
    ):
        raise ValueError("Declared state file must be one bounded regular file")
    payload = path.read_bytes()
    if contract.format == "json":
        try:
            json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Declared JSON state file must contain valid UTF-8 JSON") from exc
    return payload, "sha256:" + hashlib.sha256(payload).hexdigest()


class _StateFileTransition:
    """Checksum-pinned transfer for an exact manifest-owned state file."""

    def __init__(self, private_root: Path):
        self.root = private_root.resolve()

    def _path(self, path: Path) -> Path:
        return ApplicationRecoveryStorage(self.root).path(path)

    @recovery_access
    def snapshot(
        self,
        source: Path,
        destination: Path,
        *,
        contract: StateFileContract,
        operation_key: str,
    ) -> dict[str, Any]:
        source, destination = self._path(source), self._path(destination)
        if source == destination or not operation_key or len(operation_key) > 256:
            raise ValueError("State-file snapshot requires distinct paths and a bounded operation key")
        identity = {
            "kind": "declared_state_file_snapshot",
            "operation_key": operation_key,
            "source": str(source.relative_to(self.root)),
            "contract": {
                "path": contract.path,
                "format": contract.format,
                "max_bytes": contract.max_bytes,
            },
        }
        receipt_path = destination.with_suffix(destination.suffix + ".receipt.json")
        with mutation_lock(receipt_path.with_suffix(".lock")):
            if receipt_path.is_file():
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                _payload, digest = _bounded_state_file_bytes(destination, contract)
                if receipt.get("identity") != identity or receipt.get("digest") != digest:
                    raise ValueError("Retained state-file staging evidence changed")
                return receipt
            if destination.exists():
                raise ValueError("Unrecognized state-file staging data requires explicit recovery")
            payload, digest = _bounded_state_file_bytes(source, contract)
            receipt = {
                "ok": True,
                "identity": identity,
                "digest": digest,
                "bytes": len(payload),
            }
            with reserve_recovery(ApplicationRecoveryStorage(self.root), destination, len(payload) + 65536):
                atomic_write_bytes(destination, payload)
                atomic_write_json(receipt_path, receipt)
            return receipt

    @recovery_access
    def install(
        self,
        staged: Path,
        target: Path,
        *,
        contract: StateFileContract,
        staged_digest: str,
    ) -> dict[str, Any]:
        staged, target = self._path(staged), self._path(target)
        payload, digest = _bounded_state_file_bytes(staged, contract)
        if staged == target or digest != staged_digest:
            raise ValueError("Staged state-file identity mismatch")
        if target.is_file() and _bounded_state_file_bytes(target, contract)[1] == digest:
            return {"ok": True, "staged_digest": digest}
        atomic_write_bytes(target, payload)
        _installed, installed_digest = _bounded_state_file_bytes(target, contract)
        if installed_digest != digest:
            raise ValueError("Installed state-file identity mismatch")
        return {"ok": True, "staged_digest": digest}


def automation_data_contract() -> dict[str, Any]:
    """Small generic authoring capsule; contains no installation values or paths."""
    return {
        "manifest_field": "skill.yaml:data_lifecycle",
        "schema_ref": "abi:skill.schema.json#/properties/data_lifecycle",
        "capability_declaration": {
            "schema_ref": "abi:skill.schema.json#/properties/capabilities",
            "shape": "skill.yaml capabilities is a flat unique string array, not an object with required/optional fields. Merge required SDK tokens without removing existing declarations.",
            "example": {"capabilities": ["storage.relational", "configuration.read", "configuration.write"]},
        },
        "declaration": {"schema": "adaos.skill.data_lifecycle.v1", "execution": "native_tools", "databases": [], "state_files": [], "coordination_files": [], "operational_evidence_files": [], "reconstructible_directories": []},
        "background_owner_cutover": {
            "lifecycle": {"drain": "drain", "rehydrate": "rehydrate"},
            "declaration": "For a local background data owner, declare the native_tools data lifecycle with its databases list and reference both declared tools from skill.yaml lifecycle.",
            "drain": "Stop accepting work that writes owner data and reach a persisted safe point before acknowledging the cutover.",
            "rehydrate": "Open the selected owner's persisted data and reconcile eligible work after activation.",
            "acceptance": "Prove the declared hooks on both sides of a real data cutover. Qualify interrupted execution and Core restart separately.",
        },
        "database_fields": {"path": "relative SQLite filename under this skill's SDK data root",
            "migrations": "full ordered list of {version: positive integer, name: string, statements: SQL string[]}"},
        "state_file_fields": {
            "path": "exact relative regular-file path under this skill's SDK data root",
            "format": "json or opaque; json is parsed before every snapshot/install",
            "max_bytes": "positive immutable size ceiling, at most 67108864 bytes",
        },
        "coordination_files": "Exact owner-relative *.lock mutex files; admitted by inventory but never copied as Application state.",
        "operational_evidence_files": "Exact owner-relative *.log/*.jsonl files below a logs directory; admitted as operational evidence but never copied as Application state.",
        "reconstructible_directories": "Explicit owner-relative derived-data roots; admitted by inventory but intentionally omitted from Stable/Beta transfer because authoritative inputs can rebuild them.",
        "initialization_contract": {
            "call": "adaos.sdk.data.lifecycle.ensure_database(path) before opening the declared SQLite file; requires storage.relational.",
            "async": "Async handlers use a_ensure_database(path).",
            "behavior": "Reads the active skill.yaml chain and uses the same Core checksum ledger as Beta migration. Initializes an empty store or verifies an already migrated one. Existing installed data with pending migrations is rejected; DEV synthetic stores can migrate in place.",
            "boundary": "Do not implement another ledger or duplicate migrations in handlers. A mismatched ledger is a blocker, never a reason to clear history or ignore an exception.",
            "testing": "A mocked SDK can test caller ordering and consumer behavior, but does not verify Core migrations/checksums. Label such coverage as a test double. Independent acceptance executes the actual declared SQL chain with Core on synthetic fixtures, then qualifies installed migration separately.",
        },
        "configuration_contract": {
            "manifest": "configuration.schema is a JSON Schema for the non-secret values object; configuration.defaults must satisfy it.",
            "read": "adaos.sdk.data.configuration.read() -> {revision, values, runtime_scope}; runtime_scope is Core-derived development|installed, never caller input; requires configuration.read.",
            "write": "adaos.sdk.data.configuration.write(values, expected_revision=revision) replaces the complete values object; requires configuration.write. Keep the revision from the displayed snapshot; do not reread it to bypass a conflict.",
            "async": "Async handlers use a_read() / a_write(values, expected_revision=revision).",
            "boundary": "Settings are not application database rows. Do not hard-code production values in manifests or copy credential references into forms/model input. SDK write preserves separate secret bindings.",
        },
        "blob_contract": {
            "capability": "storage.blob",
            "layout": "Core-owned local content-addressed objects under files/<binding>/objects/<prefix>/<sha256>.<ext>.",
            "behavior": "The local lifecycle verifies object paths and bytes, snapshots Stable into Beta, and adopts Beta objects with the same fenced data cutover. Remote blob providers require a provider-native adapter.",
        },
        "rules": [
            "Declare each owned SQLite store and exact mutable state file; use empty lists only when the skill has no corresponding mutable state.",
            "Preserve applied migration versions/checksums. Append forward SQL migrations; keep fresh-install initialization compatible with the same schema.",
            "Core owns the adaos_schema_migrations checksum ledger during cutover. SQL statements may not modify it, change transaction boundaries, issue PRAGMA, attach databases or load extensions. A first chain must also handle an existing legacy schema without that ledger; test both empty and legacy databases with synthetic records.",
            "Develop and test with synthetic records only. Never inspect/copy Workspace or Trial records, configuration values or secrets into DEV, fixtures, packages or model input.",
            "Core snapshots accepted Stable and runs the pinned chain for each new Beta; Stable acceptance adopts Beta writes. Do not implement channel copying/resetting in handlers.",
            "Use adaos.sdk.data.configuration for declared non-secret settings; DEV is isolated and lifecycle inherits/adopts real settings. Secrets are separate scoped bindings.",
            "For new secret slots declare configuration.credentials.<name>.purpose and secrets.read/write, then use sdk.data.secrets. Values stay in the node vault; this adapter currently admits only the verified local owner, not delegated/background callers.",
            "Local storage.blob attachments use the verified Core content-addressed adapter. For a local background owner use background_owner_cutover. Shared mutable stores, remote blob providers and credential files require provider-specific adapters.",
            "Use legacy_adoption: core_managed_only only for an explicit pre-lifecycle bridge whose old bucket contains Core skill memory and Core quarantine evidence, and whose target declares the skill_memory adapter. Any other file fails closed."
        ],
    }


def _parse_migration_chain(chain: Any) -> tuple[RelationalMigration, ...]:
    if not isinstance(chain, list) or len(chain) > 200:
        raise ValueError("SQLite migration chain must be a bounded list")
    migrations = []
    for item in chain:
        required = {"version", "name", "statements"}
        optional = {"idempotent", "dialects"}
        if (
            not isinstance(item, dict)
            or not required.issubset(item)
            or set(item) - required - optional
        ):
            raise ValueError(
                "Migration requires version, name and SQL statements with only "
                "optional idempotent/dialects checksum fields"
            )
        if (
            type(item["version"]) is not int
            or not isinstance(item["statements"], list)
            or any(
                not isinstance(sql, str) or len(sql.encode("utf-8")) > 1024 * 1024
                for sql in item["statements"]
            )
        ):
            raise ValueError("Invalid migration version or SQL statements")
        if "idempotent" in item and type(item["idempotent"]) is not bool:
            raise ValueError("Migration idempotent must be a boolean")
        dialects = item.get("dialects", ["sqlite"])
        if (
            not isinstance(dialects, list)
            or not dialects
            or len(dialects) > 2
            or any(not isinstance(value, str) for value in dialects)
        ):
            raise ValueError("Migration dialects must be a non-empty bounded list")
        migrations.append(
            RelationalMigration(
                version=item["version"],
                name=item["name"],
                statements=tuple(item["statements"]),
                idempotent=item.get("idempotent", False),
                dialects=tuple(dialects),
            )
        )
    if len({item.version for item in migrations}) != len(migrations):
        raise ValueError("Migration versions must be unique")
    return tuple(migrations)


def _valid_owner_data_path(path: Any) -> bool:
    return bool(
        isinstance(path, str)
        and path
        and len(path) <= 240
        and "\\" not in path
        and ":" not in path
        and not PurePosixPath(path).is_absolute()
        and not any(part in {".", "..", ""} for part in path.split("/"))
        and path not in {"files/secrets.json", "db/skill_env.json"}
    )


def _compile_database_template(value: Any) -> re.Pattern[str]:
    if not isinstance(value, str) or not value or len(value) > 240:
        raise ValueError("SQLite path template must be a bounded relative owner path")
    token_expression = re.compile(
        "(" + "|".join(re.escape(token) for token in _DATABASE_TEMPLATE_TOKENS) + ")"
    )
    parts = token_expression.split(value)
    tokens = [part for part in parts if part in _DATABASE_TEMPLATE_TOKENS]
    literals = [part for part in parts if part not in _DATABASE_TEMPLATE_TOKENS]
    if not tokens or any("{" in part or "}" in part for part in literals):
        raise ValueError("SQLite path template requires only supported bounded tokens")
    sample = "".join(
        (
            "12345678-1234-4123-8123-123456789abc"
            if part == "{uuid}"
            else "a" * int(part[4:-1])
        )
        if part in _DATABASE_TEMPLATE_TOKENS
        else part
        for part in parts
    )
    if not _valid_owner_data_path(sample):
        raise ValueError("SQLite path template must resolve to a relative owner data path")
    return re.compile(
        "^"
        + "".join(
            _DATABASE_TEMPLATE_TOKENS[part]
            if part in _DATABASE_TEMPLATE_TOKENS
            else re.escape(part)
            for part in parts
        )
        + "$"
    )


def _database_declarations(
    manifest: Mapping[str, Any],
) -> tuple[dict[str, tuple[RelationalMigration, ...]], tuple[DatabaseTemplateContract, ...]]:
    declaration = manifest.get("data_lifecycle")
    if not isinstance(declaration, dict) or declaration.get("schema") != "adaos.skill.data_lifecycle.v1":
        raise ValueError("Owned skill requires a pinned data_lifecycle declaration before data cutover")
    if (
        set(declaration) - {"schema", "execution", "databases", "state_files", "legacy_adoption", "coordination_files", "operational_evidence_files", "reconstructible_directories"}
        or declaration["execution"] != "native_tools"
    ):
        raise ValueError("Data cutover currently requires declared native_tools execution")
    if declaration.get("legacy_adoption") not in {
        None,
        "reconstructible_empty",
        "core_managed_only",
        "declared_json_files",
    }:
        raise ValueError("Unsupported legacy data adoption policy")
    databases = declaration["databases"]
    if not isinstance(databases, list) or len(databases) > 32:
        raise ValueError("Data lifecycle databases must be a bounded list")
    result: dict[str, tuple[RelationalMigration, ...]] = {}
    templates: list[DatabaseTemplateContract] = []
    template_values: set[str] = set()
    for database in databases:
        if not isinstance(database, dict):
            raise ValueError("SQLite store must declare a path or bounded path template")
        keys = set(database)
        if keys == {"path", "migrations"}:
            path = database["path"]
            if not _valid_owner_data_path(path) or path in result:
                raise ValueError("SQLite store requires a unique relative owner data path")
            result[path] = _parse_migration_chain(database["migrations"])
            continue
        if keys == {"path_template", "max_matches", "migrations"}:
            path_template = database["path_template"]
            max_matches = database["max_matches"]
            if (
                path_template in template_values
                or type(max_matches) is not int
                or max_matches < 1
                or max_matches > 1024
            ):
                raise ValueError("SQLite path template requires a unique bounded match limit")
            pattern = _compile_database_template(path_template)
            templates.append(
                DatabaseTemplateContract(
                    path_template=path_template,
                    max_matches=max_matches,
                    migrations=_parse_migration_chain(database["migrations"]),
                    pattern=pattern,
                )
            )
            template_values.add(path_template)
            continue
        raise ValueError(
            "SQLite store must declare path/migrations or path_template/max_matches/migrations"
        )
    for path in result:
        if any(template.pattern.fullmatch(path) for template in templates):
            raise ValueError("SQLite path cannot match both an exact and template declaration")
    return result, tuple(templates)


def declared_databases(manifest: Mapping[str, Any]) -> dict[str, tuple[RelationalMigration, ...]]:
    return _database_declarations(manifest)[0]


def declared_database_templates(
    manifest: Mapping[str, Any],
) -> tuple[DatabaseTemplateContract, ...]:
    return _database_declarations(manifest)[1]


def resolve_declared_databases(
    manifest: Mapping[str, Any], roots: tuple[Path | None, ...]
) -> dict[str, tuple[RelationalMigration, ...]]:
    exact, templates = _database_declarations(manifest)
    candidates: set[str] = set()
    for root in roots:
        if root is None or not root.exists():
            continue
        candidates.update(
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file()
        )
    resolved = dict(exact)
    owners: dict[str, str] = {}
    for template in templates:
        matched = sorted(
            path for path in candidates if template.pattern.fullmatch(path)
        )
        if len(matched) > template.max_matches:
            raise ValueError(
                f"SQLite path template exceeded max_matches: {template.path_template}"
            )
        for path in matched:
            if path in resolved or path in owners:
                raise ValueError("SQLite path matched multiple lifecycle declarations")
            resolved[path] = template.migrations
            owners[path] = template.path_template
    return resolved


def declared_state_files(manifest: Mapping[str, Any]) -> dict[str, StateFileContract]:
    declaration = manifest.get("data_lifecycle")
    if not isinstance(declaration, Mapping):
        raise ValueError("Owned skill requires a pinned data_lifecycle declaration before data cutover")
    values = declaration.get("state_files", [])
    if not isinstance(values, list) or len(values) > 32:
        raise ValueError("Data lifecycle state_files must be a bounded list")
    normalized: dict[str, StateFileContract] = {}
    for value in values:
        if not isinstance(value, Mapping) or set(value) != {"path", "format", "max_bytes"}:
            raise ValueError("State file requires path, format and max_bytes")
        path = value.get("path")
        file_format = value.get("format")
        max_bytes = value.get("max_bytes")
        if (
            not isinstance(path, str)
            or not path
            or len(path) > 240
            or "\\" in path
            or ":" in path
            or PurePosixPath(path).is_absolute()
            or any(part in {".", "..", ""} for part in path.split("/"))
            or path in normalized
            or path in {"files/secrets.json", _SKILL_MEMORY_PATH}
        ):
            raise ValueError("State file requires a unique relative owner data path")
        if file_format not in {"json", "opaque"}:
            raise ValueError("State file format must be json or opaque")
        if (
            type(max_bytes) is not int
            or max_bytes <= 0
            or max_bytes > _STATE_FILE_MAX_BYTES
        ):
            raise ValueError("State file max_bytes must be a positive bounded integer")
        normalized[path] = StateFileContract(path, file_format, max_bytes)
    return normalized


def declared_coordination_files(
    manifest: Mapping[str, Any],
    *,
    databases: Mapping[str, tuple[RelationalMigration, ...]] | None = None,
) -> frozenset[str]:
    declaration = manifest.get("data_lifecycle")
    if not isinstance(declaration, Mapping):
        raise ValueError("Owned skill requires a pinned data_lifecycle declaration before data cutover")
    values = declaration.get("coordination_files", [])
    if not isinstance(values, list) or len(values) > 32:
        raise ValueError("Data lifecycle coordination_files must be a bounded list")
    normalized: set[str] = set()
    for value in values:
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 240
            or not value.endswith(".lock")
            or "\\" in value
            or ":" in value
            or PurePosixPath(value).is_absolute()
            or any(part in {".", "..", ""} for part in value.split("/"))
            or value in normalized
        ):
            raise ValueError("Coordination file requires a unique relative owner *.lock path")
        normalized.add(value)
    # Transitional inference for the two deterministic mutex names used by
    # maintained SQLite runtimes before coordination_files became part of v1.
    # No arbitrary *.lock file is admitted, and newly authored manifests emit
    # the explicit list through automation_data_contract.
    for database in databases if databases is not None else declared_databases(manifest):
        sqlite_path = PurePosixPath(database)
        normalized.add(sqlite_path.with_suffix(".schema.lock").as_posix())
        normalized.add(sqlite_path.with_suffix(".root-mutation.lock").as_posix())
    return frozenset(normalized)


def declared_operational_evidence_files(manifest: Mapping[str, Any]) -> frozenset[str]:
    declaration = manifest.get("data_lifecycle")
    if not isinstance(declaration, Mapping):
        raise ValueError("Owned skill requires a pinned data_lifecycle declaration before data cutover")
    values = declaration.get("operational_evidence_files", [])
    if not isinstance(values, list) or len(values) > 32:
        raise ValueError("Data lifecycle operational_evidence_files must be a bounded list")
    normalized: set[str] = set()
    for value in values:
        parts = value.split("/") if isinstance(value, str) else []
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 240
            or not value.endswith((".log", ".jsonl"))
            or "logs" not in parts[:-1]
            or "\\" in value
            or ":" in value
            or PurePosixPath(value).is_absolute()
            or any(part in {".", "..", ""} for part in parts)
            or value in normalized
        ):
            raise ValueError(
                "Operational evidence requires a unique relative *.log/*.jsonl path below logs"
            )
        normalized.add(value)
    return frozenset(normalized)


def declared_reconstructible_directories(manifest: Mapping[str, Any]) -> frozenset[str]:
    """Return explicit derived-data roots that carry no cutover authority."""

    declaration = manifest.get("data_lifecycle")
    if not isinstance(declaration, Mapping):
        raise ValueError("Owned skill requires a pinned data_lifecycle declaration before data cutover")
    values = declaration.get("reconstructible_directories", [])
    if not isinstance(values, list) or len(values) > 16:
        raise ValueError("Data lifecycle reconstructible_directories must be a bounded list")
    normalized: set[str] = set()
    for value in values:
        parts = value.split("/") if isinstance(value, str) else []
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 240
            or "\\" in value
            or ":" in value
            or PurePosixPath(value).is_absolute()
            or any(part in {".", "..", ""} for part in parts)
            or value in normalized
        ):
            raise ValueError(
                "Reconstructible directory requires a unique relative owner path"
            )
        normalized.add(value)
    for parent in normalized:
        if any(child.startswith(parent + "/") for child in normalized if child != parent):
            raise ValueError("Reconstructible directories cannot overlap")
    return frozenset(normalized)


def _declared_tool_names(manifest: Mapping[str, Any]) -> set[str]:
    tools = manifest.get("tools")
    if isinstance(tools, Mapping):
        return {
            str(name).strip()
            for name, value in tools.items()
            if str(name).strip() and isinstance(value, Mapping)
        }
    if isinstance(tools, list):
        return {
            str(value.get("name") or "").strip()
            for value in tools
            if isinstance(value, Mapping) and str(value.get("name") or "").strip()
        }
    return set()


def require_native_tools(manifest: Mapping[str, Any]) -> None:
    runtime = manifest.get("runtime") or {}
    lifecycle = manifest.get("lifecycle")
    lifecycle = lifecycle if isinstance(lifecycle, Mapping) else {}
    subscriptions = (manifest.get("events") or {}).get("subscribe")
    # Demand-control events only register a lazy request handler. They do not
    # constitute autonomous background execution and therefore have nothing
    # to drain during an Application data cutover.
    ui_control_topics = {
        "webio.stream.snapshot.requested",
        "webio.stream.subscription.changed",
        "webio.yjs.snapshot.requested",
        "webio.yjs.subscription.changed",
    }
    background_subscriptions = [
        str(topic).strip()
        for topic in subscriptions or []
        if str(topic).strip() and str(topic).strip() not in ui_control_topics
    ] if isinstance(subscriptions, (list, tuple, set, frozenset)) else subscriptions
    background = bool(
        manifest.get("service")
        or manifest.get("services")
        or lifecycle
        or manifest.get("workflow")
        or manifest.get("conversational")
        or background_subscriptions
        or any(
            runtime.get(key)
            for key in (
                "services",
                "service",
                "lifecycle",
                "after_activate",
                "rehydrate",
            )
        )
    )
    if not background:
        return

    drain_tool = str(lifecycle.get("drain") or manifest.get("drain") or "").strip()
    rehydrate_tool = str(lifecycle.get("rehydrate") or "").strip()
    declaration = manifest.get("data_lifecycle")
    declared_databases_value = (
        declaration.get("databases") if isinstance(declaration, Mapping) else None
    )
    native_lifecycle = bool(
        isinstance(declaration, Mapping)
        and declaration.get("schema") == "adaos.skill.data_lifecycle.v1"
        and declaration.get("execution") == "native_tools"
        and isinstance(declared_databases_value, list)
        and drain_tool
        and drain_tool in _declared_tool_names(manifest)
        and rehydrate_tool
        and rehydrate_tool in _declared_tool_names(manifest)
    )
    if not native_lifecycle:
        raise ValueError(
            "Background data cutover requires a verified owner drain. "
            "Set data_lifecycle.execution=native_tools with a databases list. "
            "Declare the drain and rehydrate tools and reference them in lifecycle."
        )

    # Validate the complete store declaration before a lifecycle receipt can
    # authorize any data movement. Runtime inventory later proves that no
    # additional owner files were omitted.
    declared_databases(manifest)
    declared_coordination_files(manifest)


def _allows_legacy_adoption(
    stable_root: Path | None, target_manifest: Mapping[str, Any]
) -> bool:
    """Allow explicit bounded forward adapters from pre-lifecycle packages.

    The target must declare native lifecycle tools and no owned databases.
    Empty/reconstructible projections, Core memory, or exact bounded JSON
    declarations can be adopted; unknown files still require another adapter.
    """

    declaration = target_manifest.get("data_lifecycle")
    if not isinstance(declaration, Mapping):
        return False
    policy = declaration.get("legacy_adoption")
    if policy not in {"reconstructible_empty", "core_managed_only", "declared_json_files"}:
        return False
    if declaration.get("databases") != []:
        return False
    try:
        require_native_tools(target_manifest)
    except ValueError:
        return False
    if policy == "declared_json_files":
        # An explicit forward adapter can retain legacy JSON without inventing
        # SQLite ownership or silently discarding files. Every source file must
        # match a bounded target contract; Core memory has its separate adapter.
        state_files = declared_state_files(target_manifest)
        if not state_files or any(item.format != "json" for item in state_files.values()):
            raise ValueError("Legacy JSON adoption requires exact bounded JSON state files")
        inventory(stable_root, {}, state_files=state_files,
                  skill_memory=_uses_skill_memory(target_manifest))
        return True
    if stable_root is None or not stable_root.exists():
        return True
    files = {
        path.relative_to(stable_root).as_posix()
        for path in stable_root.rglob("*")
        if path.is_file()
    }
    if policy == "reconstructible_empty":
        return not files
    return _uses_skill_memory(target_manifest) and files.issubset(
        {_SKILL_MEMORY_PATH, "logs/quarantine.jsonl"}
    )


def inventory(
    root: Path | None,
    declared: Mapping[str, Any],
    *,
    state_files: Mapping[str, StateFileContract] | None = None,
    blobs: BlobDataTransition | None = None,
    skill_memory: bool = False,
    coordination_files: frozenset[str] = frozenset(),
    operational_evidence_files: frozenset[str] = frozenset(),
    reconstructible_directories: frozenset[str] = frozenset(),
) -> None:
    if root is None or not root.exists():
        return
    if root.absolute() != root.resolve():
        raise RuntimeDataInventoryError("LinkedRuntimeData", "Linked runtime data requires an explicit storage adapter")
    # Written by Core, outside the skill's state authority. These exact files
    # remain in the operational metadata plane and are neither copied nor
    # interpreted as Application data during cutover. The adoption receipt is
    # a compatibility allowance for runtimes created before Core moved it out
    # of the version data root.
    permitted = (
        set(declared)
        | set(state_files or {})
        | set(coordination_files)
        | set(operational_evidence_files)
        | {
            "logs/quarantine.jsonl",
            "internal/legacy-state-adoption.json",
        }
    )
    if skill_memory:
        permitted.add(_SKILL_MEMORY_PATH)
    for name in declared:
        permitted.update(name + suffix for suffix in ("-wal", "-shm", "-journal"))
    for path in root.rglob("*"):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)() or not path.resolve().is_relative_to(root):
            raise RuntimeDataInventoryError("LinkedRuntimeData", "Linked runtime data requires an explicit storage adapter")
        relative = path.relative_to(root).as_posix()
        reconstructible = any(
            relative.startswith(directory + "/")
            for directory in reconstructible_directories
        )
        if path.is_file() and relative not in permitted and not reconstructible and not (blobs is not None and relative.startswith("files/")):
            from adaos.services.skill.artifacts import LEGACY_UPLOAD_DATA_PREFIX

            reason = "LegacyUploadPath" if relative.startswith(LEGACY_UPLOAD_DATA_PREFIX) else "UndeclaredRuntimeData"
            raise RuntimeDataInventoryError(
                reason,
                "Undeclared runtime data requires a data/configuration/credential "
                f"adapter: {relative}",
            )
        if path.is_file() and relative == _SKILL_MEMORY_PATH:
            _bounded_json_bytes(path)
        if path.is_file() and relative in (state_files or {}):
            _bounded_state_file_bytes(path, (state_files or {})[relative])
    if blobs is not None:
        blobs.inventory(root / "files")


class LocalApplicationDataLifecycle:
    """Internal coordinator: caller admits publisher, release and component paths.

    Do not expose this constructor as a path-taking SDK or MCP function. Its
    callbacks must activate/verify the exact immutable release without selecting
    a channel; selection and admission are committed by this journal instead.
    """

    def __init__(self, *, state_root: Path, private_root: Path, application_id: str,
                 candidate_id: str, release_digest: str, stable_digest: str | None,
                 components: tuple[OwnedDataComponent, ...], beta_source_ref: tuple[str, str] | None = None):
        self.state = state_root.resolve()
        self.private = private_root.resolve()
        self.application_id = application_id
        self.candidate_id = candidate_id
        self.release_digest = release_digest
        self.stable_digest = stable_digest
        self.components = components
        self.beta_source_ref = beta_source_ref
        if any(item.beta_source_root is not None for item in components) and not beta_source_ref:
            raise ValueError("Beta source data requires a pinned source channel")
        self.channel = ApplicationRuntimeChannel(self.state, application_id)
        from .private_storage import load_candidate_storage
        self.storage = load_candidate_storage(self.private, candidate_id,
            application_id=application_id, release_digest=release_digest)
        self.data = (SQLiteDataTransition(self.private, policy=self.storage.policy,
                                         admit_write=self.storage.admit_write)
                     if self.storage else SQLiteDataTransition(self.private))
        self.state_files = _StateFileTransition(self.private)
        self.skill_memory = _SkillMemoryTransition(self.private)
        self.blobs = BlobDataTransition(self.private)
        key = hashlib.sha256(json.dumps([application_id, candidate_id, release_digest]).encode()).hexdigest()
        self.recovery = self.storage.recovery if self.storage else ApplicationRecoveryStorage(self.private).logical_root / key
        self.contracts = {}
        self.state_file_contracts = {}
        self.coordination_contracts = {}
        self.operational_evidence_contracts = {}
        self.reconstructible_contracts = {}
        self.blob_contracts = {}
        self.stable_blob_contracts = {}
        self.skill_memory_contracts = {}
        owned_roots = []
        for component in components:
            if not component.component_ref.startswith("skill:") or component.component_ref in self.contracts:
                raise ValueError("Data lifecycle requires unique owned skill identities")
            for root in (component.stable_root, component.beta_root, component.target_root, component.beta_source_root):
                if root is not None and (root.absolute() != root.resolve() or not root.resolve().is_relative_to(self.private)):
                    raise ValueError("Data component escaped the local private root")
                if root is not None:
                    if any(root.is_relative_to(other) or other.is_relative_to(root) for other in owned_roots):
                        raise ValueError("Data component roots overlap another owner")
            if (component.beta_root == component.stable_root or component.beta_root == component.target_root
                    or component.beta_root.is_relative_to(component.target_root)
                    or component.target_root.is_relative_to(component.beta_root)):
                raise ValueError("Beta requires an isolated data root")
            owned_roots.extend(root for root in (component.stable_root, component.beta_root, component.target_root, component.beta_source_root) if root is not None)
            require_native_tools(component.target_manifest)
            if not _allows_legacy_adoption(
                component.stable_root, component.target_manifest
            ):
                require_native_tools(component.stable_manifest)
            if component.stable_manifest.get("configuration") and not component.target_manifest.get("configuration"):
                raise ValueError("Removing configuration requires an explicit migration contract")
            databases = resolve_declared_databases(
                component.target_manifest,
                (
                    component.stable_root,
                    component.beta_source_root,
                    component.beta_root,
                    component.target_root,
                ),
            )
            for parent in databases:
                if any(child.startswith(parent + "/") for child in databases):
                    raise ValueError("SQLite store paths overlap")
            self.contracts[component.component_ref] = databases
            state_files = declared_state_files(component.target_manifest)
            if set(state_files) & set(databases):
                raise ValueError("State files cannot also be declared SQLite stores")
            for parent in state_files:
                if any(
                    child.startswith(parent + "/") or parent.startswith(child + "/")
                    for child in (*state_files, *databases)
                    if child != parent
                ):
                    raise ValueError("Declared state paths cannot overlap")
            stable_state_files = (
                declared_state_files(component.stable_manifest)
                if isinstance(component.stable_manifest.get("data_lifecycle"), Mapping)
                else {}
            )
            if set(stable_state_files) - set(state_files):
                raise ValueError("Removing a declared state file requires an explicit migration contract")
            self.state_file_contracts[component.component_ref] = state_files
            coordination_files = declared_coordination_files(
                component.target_manifest, databases=databases
            )
            if set(coordination_files) & (set(databases) | set(state_files)):
                raise ValueError("Coordination files cannot also be declared Application state")
            self.coordination_contracts[component.component_ref] = coordination_files
            operational_evidence = declared_operational_evidence_files(component.target_manifest)
            if set(operational_evidence) & (
                set(databases) | set(state_files) | set(coordination_files)
            ):
                raise ValueError("Operational evidence cannot also be declared Application state")
            self.operational_evidence_contracts[component.component_ref] = operational_evidence
            reconstructible = declared_reconstructible_directories(component.target_manifest)
            if any(
                database == directory or database.startswith(directory + "/")
                for directory in reconstructible
                for database in (*databases, *state_files)
            ):
                raise ValueError("Reconstructible directories cannot contain declared Application state")
            self.reconstructible_contracts[component.component_ref] = reconstructible
            stable_blobs = "storage.blob" in set(component.stable_manifest.get("capabilities") or [])
            target_blobs = "storage.blob" in set(component.target_manifest.get("capabilities") or [])
            if stable_blobs and not target_blobs:
                raise ValueError("Removing storage.blob requires an explicit blob migration contract")
            self.stable_blob_contracts[component.component_ref] = stable_blobs
            self.blob_contracts[component.component_ref] = target_blobs
            stable_memory = _uses_skill_memory(component.stable_manifest)
            target_memory = _uses_skill_memory(component.target_manifest)
            if stable_memory and not target_memory:
                raise ValueError("Removing Core skill memory requires an explicit state migration contract")
            self.skill_memory_contracts[component.component_ref] = target_memory

        from .publication_attempts import StableAdoptionAttempts
        self._stable_attempt = StableAdoptionAttempts(self).current()

    def _databases(
        self, component: OwnedDataComponent
    ) -> dict[str, tuple[RelationalMigration, ...]]:
        databases = resolve_declared_databases(
            component.target_manifest,
            (
                component.stable_root,
                component.beta_source_root,
                component.beta_root,
                component.target_root,
            ),
        )
        self.contracts[component.component_ref] = databases
        self.coordination_contracts[component.component_ref] = declared_coordination_files(
            component.target_manifest, databases=databases
        )
        return databases

    @property
    def stable_operation_id(self):
        return (self._stable_attempt or {}).get("operation_id") or f"application-stable:{self.application_id}:{self.candidate_id}"

    @property
    def stable_recovery(self):
        area = (self._stable_attempt or {}).get("area")
        return self.recovery / "stable-attempts" / area if area else self.recovery

    @recovery_access
    def select_stable_attempt(self):
        from .publication_attempts import StableAdoptionAttempts
        self._stable_attempt = StableAdoptionAttempts(self).select()

    def _root(self, component, name):
        key = hashlib.sha256(component.component_ref.encode()).hexdigest()
        area = self.stable_recovery if name in {
            "accepted", "accepted_blobs", "accepted_skill_memory", "accepted_state_files",
            "stable_install", "stable_blob_install", "stable_skill_memory_install", "stable_state_file_install",
            "stable_before_accept", "stable_installed", "probe",
        } else self.recovery
        return area / key / name

    def _contract(self):
        payload = {"release": self.release_digest, "stable": self.stable_digest,
            "components": [{"ref": item.component_ref, "stable_root": str(item.stable_root),
                "beta_root": str(item.beta_root), "target_root": str(item.target_root),
                "old": item.stable_manifest, "new": item.target_manifest,
                **({"beta_source_root": str(item.beta_source_root)} if item.beta_source_root else {})}
                for item in self.components]}
        if self.beta_source_ref:
            payload["beta_source_ref"] = self.beta_source_ref
        return _digest(payload)

    def _install_new(self, component, mode, name, staged, digest, target):
        marker = self._root(component, mode + "_install") / (name + ".json")
        intent = {"digest": digest, "target": str(target)}
        if marker.exists():
            if json.loads(marker.read_text(encoding="utf-8")) != intent:
                raise RuntimeChannelConflict("Retained data installation intent changed")
        else:
            if target.exists():
                raise RuntimeChannelConflict("Target data already exists without recovery provenance; refusing to overwrite")
            atomic_write_json(marker, intent)
        self.data.install(staged, target, staged_digest=digest)

    def _install_state_file_new(
        self,
        component,
        mode,
        name,
        staged,
        digest,
        target,
        contract,
    ):
        marker = self._root(component, mode + "_state_file_install") / (name + ".json")
        intent = {"digest": digest, "target": str(target)}
        if marker.exists():
            if json.loads(marker.read_text(encoding="utf-8")) != intent:
                raise RuntimeChannelConflict("Retained state-file installation intent changed")
        else:
            if target.exists():
                raise RuntimeChannelConflict(
                    "Target state file already exists without recovery provenance; refusing to overwrite"
                )
            atomic_write_json(marker, intent)
        self.state_files.install(
            staged,
            target,
            contract=contract,
            staged_digest=digest,
        )

    def _install_blobs_new(self, component, mode, staged, digest, target):
        marker = self._root(component, mode + "_blob_install") / "files.json"
        intent = {"digest": digest, "target": str(target)}
        if marker.exists():
            if json.loads(marker.read_text(encoding="utf-8")) != intent:
                raise RuntimeChannelConflict("Retained blob installation intent changed")
        else:
            if target.exists() and self.blobs.inventory(target)["objects"]:
                raise RuntimeChannelConflict("Target blob data already exists without recovery provenance; refusing to overwrite")
            atomic_write_json(marker, intent)
        self.blobs.install(staged, target, staged_digest=digest)

    def _install_skill_memory_new(self, component, mode, staged, digest, target):
        marker = self._root(component, mode + "_skill_memory_install") / "skill_env.json"
        intent = {"digest": digest, "target": str(target)}
        if marker.exists():
            if json.loads(marker.read_text(encoding="utf-8")) != intent:
                raise RuntimeChannelConflict("Retained skill-memory installation intent changed")
        else:
            if target.exists():
                raise RuntimeChannelConflict(
                    "Target skill memory already exists without recovery provenance; refusing to overwrite"
                )
            atomic_write_json(marker, intent)
        self.skill_memory.install(staged, target, staged_digest=digest)

    def _recovery_growth(self, mode: str) -> int:
        def size(path):
            try:
                return path.stat().st_size
            except FileNotFoundError:
                return 0

        estimate = 256 * 1024
        for component in self.components:
            roots = (component.stable_root, component.beta_source_root if mode == "beta" else component.beta_root)
            databases = self._databases(component)
            if mode == "beta":
                estimate += sum(_MAX_MIGRATION_GROWTH_BYTES for migrations in databases.values() if migrations)
            for root in filter(None, roots):
                for name in databases:
                    database = root / name
                    estimate += 2 * (size(database) + size(database.with_name(database.name + "-wal"))) + 65536
                for name in self.state_file_contracts[component.component_ref]:
                    estimate += size(root / name) + 65536
                if self.skill_memory_contracts[component.component_ref]:
                    estimate += size(root / _SKILL_MEMORY_PATH) + 65536
                if self.blob_contracts[component.component_ref]:
                    estimate += tree_bytes(root / "files") + 65536
        return estimate

    def _run(self, mode: str, webspace_id: str | None, steps, *, allow_beta_data_reset=False, before_cutover=None):
        path = (self.stable_recovery if mode == "stable" else self.recovery) / f"{mode}.intent.json"
        operation_id = self.stable_operation_id if mode == "stable" else f"application-{mode}:{self.application_id}:{self.candidate_id}"
        from .publication_attempts import current_publication_channel_review
        reviewed = current_publication_channel_review(self.application_id, self.candidate_id) if mode == "stable" else None
        prior = ApplicationRuntimeTransition(self.channel).get(operation_id)
        storage = ApplicationRecoveryStorage(self.private)
        if self.recovery.parent == storage.logical_root and storage.rotation_stage(self.recovery.name) == "purged":
            target = (prior or {}).get("intent", {}).get("target", {})
            if (not prior or not prior.get("completed") or prior["intent"]["contract_digest"] != self._contract()
                    or target.get("webspace_id") != webspace_id):
                raise RuntimeChannelConflict("The recovery payload of this Candidate was retired")
            return self._cutover_result(operation_id, True, webspace_id)
        reservation = (nullcontext() if prior and prior.get("completed") else
                       reserve_recovery(storage, self.recovery, self._recovery_growth(mode)))
        with reservation, mutation_lock(path.with_suffix(".lock")):
            contract = self._contract()
            if path.exists():
                saved = json.loads(path.read_text(encoding="utf-8"))
                if saved["contract"] != contract or saved["webspace_id"] != webspace_id:
                    raise RuntimeChannelConflict("Retained migration intent differs from requested candidate")
            else:
                from .store import ApplicationStore
                cut = ApplicationStore(self.state).read_application_runtime_channel(self.application_id)
                if reviewed is not None and not cut.matches_review(reviewed.placements, reviewed.review_payload()):
                    raise RuntimeChannelConflict("Reviewed Application channel changed before data cutover")
                expected, edition = cut.placements, cut.selected_edition
                current = cut.placement(webspace_id) if webspace_id else None
                if (current is None and expected
                        or edition is None and (mode != "beta" or self.stable_digest)
                        or mode == "beta" and not webspace_id):
                    raise RuntimeChannelConflict("Data cutover requires an explicitly selected Application installation")
                if mode == "beta" and edition and edition.runtime_root_ref == "workspace" and edition.release_digest != self.stable_digest:
                    raise RuntimeChannelConflict("Selected Stable release differs from the migration base")
                if mode == "beta" and edition and edition.runtime_root_ref.startswith("trial:"):
                    if self.beta_source_ref:
                        if (edition.runtime_root_ref, edition.release_digest) != self.beta_source_ref:
                            raise RuntimeChannelConflict("Selected Beta differs from the retained upgrade source")
                    elif not allow_beta_data_reset:
                        raise RuntimeChannelConflict("Replacing Beta working data requires explicit data-loss acknowledgement and recovery protection")
                if mode == "beta" and self.beta_source_ref and (not edition or (edition.runtime_root_ref, edition.release_digest) != self.beta_source_ref):
                    raise RuntimeChannelConflict("Selected Beta differs from the retained upgrade source")
                if mode == "stable" and (edition.runtime_root_ref != f"trial:{self.candidate_id}" or edition.release_digest != self.release_digest):
                    raise RuntimeChannelConflict("Accept only the exact selected Beta")
                source, root = ("local_trial", f"trial:{self.candidate_id}") if mode == "beta" else ("stable_installation", "workspace")
                target = (SelectedRuntimeEdition(self.application_id, source, self.release_digest, root,
                                                cut.edition_revision + 1)
                          if mode == "stable" and not expected else
                          current.advance(expected_revision=current.revision, source=source,
                                          release_digest=self.release_digest, runtime_root_ref=root)
                          if current else RuntimeSelection(webspace_id=webspace_id, application_id=self.application_id,
                              source=source, release_digest=self.release_digest, runtime_root_ref=root, revision=1))
                saved = {"contract": contract, "webspace_id": webspace_id,
                         "expected": [value.to_dict() for value in expected], "target": target.to_dict(),
                         "expected_channel": cut.review_payload()}
                atomic_write_json(path, saved)
            expected = tuple(RuntimeSelection.from_mapping(value) for value in saved["expected"])
            expected_channel = saved.get("expected_channel")
            if reviewed is not None:
                if (not same_runtime_selections(expected, reviewed.placements)
                        or expected_channel is not None and expected_channel != reviewed.review_payload()):
                    raise RuntimeChannelConflict("Retained migration intent differs from the reviewed channel")
                if expected_channel is None:
                    # Do not change a pre-header retained journal's effect
                    # keys. A saved but not-started intent can use the exact
                    # newly reviewed cut without modifying its old file.
                    retained = ApplicationRuntimeTransition(self.channel).get(operation_id)
                    if retained is None or "expected_channel" in retained["intent"]:
                        expected_channel = reviewed.review_payload()
                    elif not reviewed.placements:
                        raise RuntimeChannelConflict("Legacy migration intent cannot name an unplaced selected edition")
            from adaos.services.node_maintenance.recovery import register_point
            register_point(self.recovery, application_id=self.application_id, candidate_id=self.candidate_id,
                release_digest=self.release_digest, operation_id=operation_id, status="pending")
            review = None
            if mode == "stable" and self._stable_attempt:
                if prior is not None:
                    review = prior["intent"].get("publication_review")
                else:
                    review = {key: self._stable_attempt[key] for key in
                        ("review_id", "previous_operation_id", "recovery_digest") if key in self._stable_attempt}
            if before_cutover is not None and not (prior and prior.get("completed")):
                before_cutover()
            result = ApplicationRuntimeTransition(self.channel).run(operation_id, contract_digest=contract,
                expected=expected, expected_channel=expected_channel,
                target=decode_runtime_target(saved["target"]), steps=steps, publication_review=review)
            register_point(self.recovery, application_id=self.application_id, candidate_id=self.candidate_id,
                release_digest=self.release_digest, operation_id=operation_id,
                status="completed" if result["completed"] else "pending")
            if result["completed"] and (not prior or not prior.get("completed")):
                storage.note_transition(self.recovery)
            return self._cutover_result(operation_id, result["completed"], webspace_id)

    def _cutover_result(self, operation_id, completed, webspace_id):
        observed = self.channel.read_snapshot()
        placement = observed.placement(webspace_id) if webspace_id else None
        return {"ok": True, "operation_id": operation_id, "completed": completed,
                "runtime_selection": placement.to_dict() if placement else None,
                "selected_edition": observed.selected_edition.to_dict() if observed.selected_edition else None,
                "runtime_channel_cut": observed.review_payload()}

    @recovery_access
    def prepare_beta(self, *, webspace_id: str, activate: Callable[[str], Mapping[str, Any]], allow_beta_data_reset=False,
                     prepare_runtime_state: Callable[[str], Mapping[str, Any]] | None = None,
                     prepare_core_state: Callable[[str], Mapping[str, Any]] | None = None):
        def transfer(key):
            if prepare_core_state is not None and prepare_core_state(key).get("ok") is not True:
                raise RuntimeChannelConflict("Core-owned state adoption is not verified")
            for component in self.components:
                databases = self._databases(component)
                state_files = self.state_file_contracts[component.component_ref]
                coordination_files = self.coordination_contracts[component.component_ref]
                operational_evidence = self.operational_evidence_contracts[component.component_ref]
                reconstructible = self.reconstructible_contracts[component.component_ref]
                blob_adapter = self.blobs if self.blob_contracts[component.component_ref] else None
                memory_adapter = self.skill_memory_contracts[component.component_ref]
                inventory(component.stable_root, databases, state_files=state_files, blobs=blob_adapter, skill_memory=memory_adapter, coordination_files=coordination_files, operational_evidence_files=operational_evidence, reconstructible_directories=reconstructible)
                if component.beta_source_root:
                    inventory(component.beta_source_root, databases, state_files=state_files, blobs=blob_adapter, skill_memory=memory_adapter, coordination_files=coordination_files, operational_evidence_files=operational_evidence, reconstructible_directories=reconstructible)
                inventory(component.beta_root, databases, state_files=state_files, blobs=blob_adapter, skill_memory=memory_adapter, coordination_files=coordination_files, operational_evidence_files=operational_evidence, reconstructible_directories=reconstructible)
                for name, migrations in databases.items():
                    source = component.stable_root / name if component.stable_root else None
                    base = self._root(component, "stable") / name
                    if source is None or not source.exists():
                        source = self._root(component, "empty") / name
                        source.parent.mkdir(parents=True, exist_ok=True)
                        with closing(sqlite3.connect(source)) as connection:
                            connection.execute("PRAGMA user_version=0")
                            connection.commit()
                    snapshot = self.data.snapshot(source, base, operation_key=key + ":base:" + name)
                    if component.beta_source_root and (component.beta_source_root / name).exists():
                        base = self._root(component, "beta_source") / name
                        snapshot = self.data.snapshot(component.beta_source_root / name, base,
                            operation_key=key + ":beta-source:" + name)
                    staged, migrated = self.data.stage_migration(
                        base, self._root(component, "migrated") / name,
                        snapshot_digest=snapshot["digest"], migrations=migrations, operation_key=key + ":migrate:" + name,
                    )
                    self._install_new(component, "beta", name, staged, migrated["digest"], component.beta_root / name)
                for name, contract in state_files.items():
                    source = component.stable_root / name if component.stable_root else None
                    if component.beta_source_root:
                        if source is not None and source.is_file():
                            self.state_files.snapshot(source, self._root(component, "stable_state_files") / name,
                                contract=contract, operation_key=key + ":base-state-file:" + name)
                        source = component.beta_source_root / name
                    if source is None or not source.is_file():
                        continue
                    staged = self._root(component, "beta_source_state_files" if component.beta_source_root else "stable_state_files") / name
                    snapshot = self.state_files.snapshot(
                        source,
                        staged,
                        contract=contract,
                        operation_key=key + (":beta-source-state-file:" if component.beta_source_root else ":base-state-file:") + name,
                    )
                    self._install_state_file_new(
                        component,
                        "beta",
                        name,
                        staged,
                        snapshot["digest"],
                        component.beta_root / name,
                        contract,
                    )
                if blob_adapter is not None:
                    source = component.stable_root / "files" if component.stable_root else None
                    staged = self._root(component, "stable_blobs") / "files"
                    snapshot = self.blobs.snapshot(source, staged, operation_key=key + ":base:files")
                    if component.beta_source_root:
                        staged = self._root(component, "beta_source_blobs") / "files"
                        snapshot = self.blobs.snapshot(component.beta_source_root / "files", staged,
                            operation_key=key + ":beta-source:files")
                    self._install_blobs_new(component, "beta", staged, snapshot["digest"], component.beta_root / "files")
                if memory_adapter:
                    source = component.stable_root / _SKILL_MEMORY_PATH if component.stable_root else None
                    if component.beta_source_root:
                        if source is not None and source.is_file():
                            self.skill_memory.snapshot(source, self._root(component, "stable_skill_memory") / "skill_env.json",
                                operation_key=key + ":base:skill_memory")
                        source = component.beta_source_root / _SKILL_MEMORY_PATH
                    if source is not None and source.is_file():
                        staged = self._root(component, "beta_source_skill_memory" if component.beta_source_root else "stable_skill_memory") / "skill_env.json"
                        snapshot = self.skill_memory.snapshot(
                            source, staged, operation_key=key + (":beta-source:skill_memory" if component.beta_source_root else ":base:skill_memory")
                        )
                        self._install_skill_memory_new(
                            component,
                            "beta",
                            staged,
                            snapshot["digest"],
                            component.beta_root / _SKILL_MEMORY_PATH,
                        )
            return {"ok": True, "mode": "beta_snapshot_forward" if self.beta_source_ref else "stable_snapshot_forward", "contract_digest": self._contract()}

        def configure(_key):
            for component in self.components:
                target = component.target_manifest.get("configuration")
                if not target:
                    continue
                store = ApplicationConfigurationStore(self.state, self.application_id, component.component_ref)
                record = store.read()
                if self.beta_source_ref:
                    before = self._root(component, "beta_source_configuration.json")
                    if not before.exists():
                        atomic_write_json(before, record)
                bound = (record.get("stable") or {}).get("credentials") or {}
                previous_slots = (component.stable_manifest.get("configuration") or {}).get("credentials") or {}
                target_slots = target.get("credentials") or {}
                if any(not previous_slots.get(name) or previous_slots.get(name) != target_slots.get(name) for name in bound):
                    raise ConfigurationConflict("Credential slot/purpose changed; explicit owner rebinding is required")
                if record["stable"] is None and self.stable_digest:
                    original = component.stable_manifest.get("configuration") or {
                        "schema": {"type": "object", "additionalProperties": False}, "defaults": {}}
                    record = store.set_stable(release_digest=self.stable_digest, schema=original["schema"],
                        values=original["defaults"], credentials={}, expected_revision=record["revision"])
                store.prepare_beta(candidate_id=self.candidate_id, release_digest=self.release_digest,
                    source_release_digest=self.stable_digest, schema=target["schema"], defaults=target["defaults"],
                    expected_revision=record["revision"])
            return {"ok": True}

        steps = [TransitionStep("snapshot_migrate_data", transfer)]
        if prepare_runtime_state is not None:
            steps.append(TransitionStep("preserve_runtime_state", prepare_runtime_state))
        steps += [TransitionStep("inherit_configuration", configure), TransitionStep("activate_verify", activate)]
        return self._run("beta", webspace_id, steps,
            allow_beta_data_reset=allow_beta_data_reset)

    def _restore_configuration_after_beta(self, component):
        store = ApplicationConfigurationStore(self.state, self.application_id, component.component_ref)
        state = store.read()
        beta = state.get("beta")
        if self.beta_source_ref:
            before = self._root(component, "beta_source_configuration.json")
            if not before.exists():
                if beta and beta.get("candidate_id") == self.candidate_id:
                    raise RuntimeChannelConflict("Beta source configuration recovery evidence is missing")
                return
            previous = json.loads(before.read_text(encoding="utf-8"))
            previous_beta = previous.get("beta")
            if previous_beta and (previous_beta.get("candidate_id"), previous_beta.get("release_digest")) != (
                    self.beta_source_ref[0].split(":", 1)[1], self.beta_source_ref[1]):
                raise RuntimeChannelConflict("Retained configuration belongs to another Beta source")
            with mutation_lock(store.path.with_suffix(".lock")):
                state = store.read()
                if state.get("stable") != previous.get("stable"):
                    raise RuntimeChannelConflict("Stable configuration changed during Beta upgrade")
                if state.get("beta") == previous_beta:
                    return
                if (state.get("beta") or {}).get("candidate_id") != self.candidate_id:
                    raise RuntimeChannelConflict("Another Candidate owns the active configuration")
                store._save({**state, "beta": previous_beta})
            return
        if beta and beta["active"]:
            if beta["candidate_id"] != self.candidate_id:
                raise RuntimeChannelConflict("Another Candidate owns the active configuration")
            store.deactivate_beta(candidate_id=self.candidate_id, expected_revision=state["revision"])

    @recovery_access
    def verify_stable_database_baselines(self) -> None:
        """Require the retained SQLite base for every currently existing Stable store."""
        from .publication_readiness import PublicationPreconditionFailed

        for component in self.components:
            if component.stable_root is None:
                continue
            for name in self._databases(component):
                if not (component.stable_root / name).exists():
                    continue
                baseline = self._root(component, "stable") / name
                receipt = baseline.with_suffix(baseline.suffix + ".receipt.json")
                evidence = {"component_ref": component.component_ref, "database": name}
                if not baseline.is_file() or not receipt.is_file():
                    raise PublicationPreconditionFailed("StableDatabaseSnapshotMissing", evidence=evidence)
                try:
                    proof = json.loads(receipt.read_text(encoding="utf-8"))
                except ValueError as exc:
                    raise PublicationPreconditionFailed("StableDatabaseSnapshotUnverified", evidence=evidence) from exc
                if (not isinstance(proof, dict) or proof.get("ok", True) is not True
                        or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(proof.get("digest") or ""))
                        or "bytes" in proof and proof["bytes"] != baseline.stat().st_size):
                    raise PublicationPreconditionFailed("StableDatabaseSnapshotUnverified", evidence=evidence)

    def _verify_stable_inventory(self, component: OwnedDataComponent) -> None:
        from .publication_readiness import PublicationPreconditionFailed

        ref = component.component_ref
        databases = self._databases(component)
        state_files = self.state_file_contracts[ref]
        roots = (("beta", component.beta_root), ("previous_stable", component.stable_root),
                 ("target_stable", component.target_root))
        checked = set()
        for side, root in roots:
            if root is None or root in checked:
                continue
            checked.add(root)
            try:
                inventory(root, databases, state_files=state_files,
                    blobs=self.blobs if self.blob_contracts[ref] else None,
                    skill_memory=self.skill_memory_contracts[ref], coordination_files=self.coordination_contracts[ref],
                    operational_evidence_files=self.operational_evidence_contracts[ref],
                    reconstructible_directories=self.reconstructible_contracts[ref])
            except ValueError as exc:
                raise PublicationPreconditionFailed("StableAdoptionInputsRejected", evidence={
                    "component_ref": ref, "runtime_side": side,
                    "reason_code": exc.reason if isinstance(exc, RuntimeDataInventoryError) else "UnverifiedDataStore",
                }) from exc
        if component.stable_root is not None:
            for name in state_files:
                if (component.stable_root / name).is_file() and not (component.beta_root / name).is_file():
                    raise RuntimeChannelConflict("Beta removed a declared state file without an explicit migration contract")

    @recovery_access
    def verify_stable_adoption_preflight(self) -> None:
        """Reject inadmissible inputs while the selected Beta can still execute."""
        self.verify_stable_database_baselines()
        for component in self.components:
            self._verify_stable_inventory(component)

    def _install_staged_stable_item(self, component, kind, name, digest) -> None:
        target = component.target_root / name
        folder = {"database": "accepted", "state": "accepted_state_files",
                  "memory": "accepted_skill_memory", "blobs": "accepted_blobs"}[kind]
        staged = self._root(component, folder) / ("skill_env.json" if kind == "memory" else name)
        in_place = component.target_root == component.stable_root
        if kind == "database":
            if in_place:
                self.data.install(staged, target, staged_digest=digest)
            else:
                self._install_new(component, "stable", name, staged, digest, target)
        elif kind == "state":
            contract = self.state_file_contracts[component.component_ref][name]
            if in_place:
                self.state_files.install(staged, target, contract=contract, staged_digest=digest)
            else:
                self._install_state_file_new(component, "stable", name, staged, digest, target, contract)
        elif kind == "memory":
            if in_place:
                self.skill_memory.install(staged, target, staged_digest=digest)
            else:
                self._install_skill_memory_new(component, "stable", staged, digest, target)
        elif in_place:
            self.blobs.install(staged, target, staged_digest=digest)
        else:
            self._install_blobs_new(component, "stable", staged, digest, target)

    @recovery_access
    def accept_beta(self, *, webspace_id: str | None, publish: Callable[[str], Mapping[str, Any]],
                    prepare_core_state: Callable[[str], Mapping[str, Any]] | None = None,
                    drain: Callable[[], Any] | None = None):
        runner = ApplicationRuntimeTransition(self.channel)
        prior = runner.get(self.stable_operation_id)
        if prior is None:
            self.verify_stable_adoption_preflight()

        def prepare_owner_state(key):
            if prepare_core_state is not None and prepare_core_state(key).get('ok') is not True:
                raise RuntimeChannelConflict('Core-owned state retirement is not verified')

        def transfer(key, entries=None):
            self.verify_stable_adoption_preflight()
            if entries is None:
                prepare_owner_state(key)

            def install(component, kind, name, digest):
                if entries is None:
                    self._install_staged_stable_item(component, kind, name, digest)
                else:
                    entries.append({"component_ref": component.component_ref, "kind": kind, "name": name, "digest": digest})

            for component in self.components:
                databases = self._databases(component)
                state_files = self.state_file_contracts[component.component_ref]
                blob_adapter = self.blobs if self.blob_contracts[component.component_ref] else None
                memory_adapter = self.skill_memory_contracts[component.component_ref]
                for name in databases:
                    base = self._root(component, "stable") / name
                    if component.stable_root and (component.stable_root / name).exists():
                        receipt = json.loads(base.with_suffix(base.suffix + ".receipt.json").read_text(encoding="utf-8"))
                        try:
                            self.data.verify_snapshot_unchanged(component.stable_root / name, base,
                                self._root(component, "stable_before_accept") / name,
                                baseline_digest=receipt["digest"], operation_key=key + ":before:" + name)
                        except ValueError as exc:
                            if str(exc).startswith("Stable data changed while Beta was selected"):
                                raise StableDataDiverged(component.component_ref, name) from exc
                            raise
                    accepted = self._root(component, "accepted") / name
                    snapshot = self.data.snapshot(component.beta_root / name, accepted, operation_key=key + ":accepted:" + name)
                    install(component, "database", name, snapshot["digest"])
                for name, contract in state_files.items():
                    source = component.beta_root / name
                    stable_source = (
                        component.stable_root / name
                        if component.stable_root is not None
                        else None
                    )
                    base = self._root(component, "stable_state_files") / name
                    base_receipt = base.with_suffix(base.suffix + ".receipt.json")
                    if stable_source is not None and stable_source.is_file():
                        if not base_receipt.is_file():
                            raise RuntimeChannelConflict("Stable state-file snapshot evidence is missing")
                        _payload, current_digest = _bounded_state_file_bytes(
                            stable_source,
                            contract,
                        )
                        expected_digest = json.loads(
                            base_receipt.read_text(encoding="utf-8")
                        )["digest"]
                        if current_digest != expected_digest:
                            raise RuntimeChannelConflict(
                                "Stable state file changed while Beta was selected; explicit reconciliation required"
                            )
                    if source.is_file():
                        accepted = self._root(component, "accepted_state_files") / name
                        snapshot = self.state_files.snapshot(
                            source,
                            accepted,
                            contract=contract,
                            operation_key=key + ":accepted-state-file:" + name,
                        )
                        install(component, "state", name, snapshot["digest"])
                    elif stable_source is not None and stable_source.is_file():
                        raise RuntimeChannelConflict(
                            "Beta removed a declared state file without an explicit migration contract"
                        )
                if blob_adapter is not None:
                    base = self._root(component, "stable_blobs") / "files"
                    base_receipt_path = base.parent / f"{base.name}.receipt.json"
                    if component.stable_root:
                        current = self.blobs.inventory(component.stable_root / "files")
                        if base_receipt_path.is_file():
                            base_digest = json.loads(base_receipt_path.read_text(encoding="utf-8"))["digest"]
                        elif not self.stable_blob_contracts[component.component_ref] and current["objects"] == 0:
                            # A Candidate prepared by Core before local blob cutover
                            # existed can add its first blob capability. Its old
                            # Stable manifest and an empty live inventory jointly
                            # prove the only admissible base state.
                            base_digest = self.blobs.inventory(None)["digest"]
                        else:
                            raise RuntimeChannelConflict("Stable blob snapshot evidence is missing")
                        if current["digest"] != base_digest:
                            raise RuntimeChannelConflict("Stable blob data changed while Beta was selected; explicit reconciliation required")
                    accepted = self._root(component, "accepted_blobs") / "files"
                    snapshot = self.blobs.snapshot(component.beta_root / "files", accepted,
                                                   operation_key=key + ":accepted:files")
                    install(component, "blobs", "files", snapshot["digest"])
                if memory_adapter:
                    source = component.beta_root / _SKILL_MEMORY_PATH
                    stable_source = (
                        component.stable_root / _SKILL_MEMORY_PATH
                        if component.stable_root is not None
                        else None
                    )
                    base = self._root(component, "stable_skill_memory") / "skill_env.json"
                    base_receipt = base.with_suffix(base.suffix + ".receipt.json")
                    if stable_source is not None and stable_source.is_file():
                        if not base_receipt.is_file():
                            raise RuntimeChannelConflict("Stable skill-memory snapshot evidence is missing")
                        _value, current_digest = _bounded_json_bytes(stable_source)
                        expected_digest = json.loads(base_receipt.read_text(encoding="utf-8"))["digest"]
                        if current_digest != expected_digest:
                            raise RuntimeChannelConflict(
                                "Stable skill memory changed while Beta was selected; explicit reconciliation required"
                            )
                    if source.is_file():
                        accepted = self._root(component, "accepted_skill_memory") / "skill_env.json"
                        snapshot = self.skill_memory.snapshot(
                            source, accepted, operation_key=key + ":accepted:skill_memory"
                        )
                        install(component, "memory", _SKILL_MEMORY_PATH, snapshot["digest"])
                    elif stable_source is not None and stable_source.is_file():
                        raise RuntimeChannelConflict(
                            "Beta removed Core skill memory without an explicit state migration contract"
                        )
            return {"ok": True, "keep_data": True}

        prepared_path = self.stable_recovery / "prepared-data.json"

        def stage(key):
            entries = []
            transfer(key, entries)
            prepared = {"operation_id": self.stable_operation_id, "entries": entries}
            digest = canonical_payload_digest(prepared)
            atomic_write_json(prepared_path, prepared)
            return {"ok": True, "prepared_data_digest": digest}

        def adopt(key):
            prepared = json.loads(prepared_path.read_text(encoding="utf-8"))
            receipts = runner.get(self.stable_operation_id)["receipts"]
            if (prepared.get("operation_id") != self.stable_operation_id
                    or canonical_payload_digest(prepared) != receipts[STABLE_DATA_PREPARATION_STEP]["prepared_data_digest"]):
                raise RuntimeChannelConflict("Staged Stable data differs from the verified journal receipt")
            prepare_owner_state(key)
            components = {component.component_ref: component for component in self.components}
            for entry in prepared["entries"]:
                component = components[entry["component_ref"]]
                kind, name, digest = entry["kind"], entry["name"], entry["digest"]
                receipt = self._root(component, "stable_installed") / kind / (name + ".json")
                if receipt.is_file():
                    if json.loads(receipt.read_text(encoding="utf-8")) != entry:
                        raise RuntimeChannelConflict("Installed Stable data receipt changed")
                    if (component.target_root / name).exists():
                        continue
                self._install_staged_stable_item(component, kind, name, digest)
                atomic_write_json(receipt, entry)
            return {"ok": True, "keep_data": True, **({"core_state_prepared": True} if prepare_core_state else {})}

        def configure(_key):
            for component in self.components:
                if component.target_manifest.get("configuration"):
                    store = ApplicationConfigurationStore(self.state, self.application_id, component.component_ref)
                    store.adopt_beta(candidate_id=self.candidate_id, expected_revision=store.read()["revision"])
            return {"ok": True}

        steps = [TransitionStep("adopt_configuration", configure), TransitionStep("publish_verify", publish)]
        # A retained cutover keeps its original step keys across an upgrade.
        if prior is not None and STABLE_DATA_PREPARATION_STEP not in prior["intent"]["steps"]:
            steps.insert(0, TransitionStep("protect_and_adopt_data", transfer))
        else:
            steps[:0] = [TransitionStep(STABLE_DATA_PREPARATION_STEP, stage), TransitionStep("protect_and_adopt_data", adopt)]
        return self._run("stable", webspace_id, steps, before_cutover=drain)

    @recovery_access
    def verify_or_restore_missing_stable_data(self):
        """Recover missing adopted files after a rolled-back runtime activation.

        Only the exact unfinished Stable journal may restore its retained
        accepted snapshots. Existing files are never overwritten; an unexpected
        ledger or changed evidence leaves the Application fenced.
        """
        operation = self.stable_operation_id
        record = ApplicationRuntimeTransition(self.channel).get(operation)
        if (not record or record.get('completed') or record.get('aborted')
                or record['intent']['contract_digest'] != self._contract()
                or record.get('running_step') != 'publish_verify'
                or 'protect_and_adopt_data' not in record.get('receipts', {})):
            raise RuntimeChannelConflict('Stable data verification requires the exact fenced adoption journal')
        from .sqlite_data_transition import verify_sqlite_schema
        restored = []
        for component in self.components:
            for name, migrations in self._databases(component).items():
                target = component.target_root / name
                if not target.exists():
                    accepted = self._root(component, 'accepted') / name
                    receipt = json.loads(accepted.with_suffix(accepted.suffix + '.receipt.json').read_text(encoding='utf-8'))
                    marker = self._root(component, 'stable_install') / (name + '.json')
                    expected = {'digest': receipt['digest'], 'target': str(target)}
                    if not marker.is_file() or json.loads(marker.read_text(encoding='utf-8')) != expected:
                        raise RuntimeChannelConflict('Missing Stable database has no exact prior installation proof')
                    self._install_new(component, 'stable', name, accepted, receipt['digest'], target)
                    restored.append(component.component_ref + ':' + name)
                verify_sqlite_schema(target, migrations)
            for name, contract in self.state_file_contracts[component.component_ref].items():
                target = component.target_root / name
                accepted = self._root(component, 'accepted_state_files') / name
                if not target.exists() and accepted.exists():
                    receipt = json.loads(accepted.with_suffix(accepted.suffix + '.receipt.json').read_text(encoding='utf-8'))
                    marker = self._root(component, 'stable_state_file_install') / (name + '.json')
                    expected = {'digest': receipt['digest'], 'target': str(target)}
                    if not marker.is_file() or json.loads(marker.read_text(encoding='utf-8')) != expected:
                        raise RuntimeChannelConflict('Missing Stable state file has no exact prior installation proof')
                    self._install_state_file_new(component, 'stable', name, accepted, receipt['digest'], target, contract)
                    restored.append(component.component_ref + ':' + name)
        return {'ok': True, 'restored_missing_files': restored}

    @recovery_access
    def abort_beta_preparation(self, *, verify_source: Callable[[str], Mapping[str, Any]], source_guard: Callable = nullcontext):
        """Cancel a failed prepare, never an accepted/published data cutover.

        Failed Beta data and snapshots remain private for diagnosis. The source
        was never overwritten by prepare; callers must verify the pinned Stable
        code/installation before making it executable again.
        """
        runner = ApplicationRuntimeTransition(self.channel)
        operation = f"application-beta:{self.application_id}:{self.candidate_id}"
        record = runner.get(operation)
        source_ref = self.beta_source_ref or ("workspace", self.stable_digest)
        source = reviewed_source_channel(self.application_id, record["intent"]).selected_edition if record else None
        if (not record or record["intent"]["target"]["runtime_root_ref"] != f"trial:{self.candidate_id}"
                or (source is not None and (source.runtime_root_ref, source.release_digest) != source_ref)
                or (source is None and source_ref[1] is not None)):
            raise RuntimeChannelConflict("Only a failed preparation from the pinned source can be cancelled")
        if runner.get(self.stable_operation_id):
            raise RuntimeChannelConflict("Stable data adoption has started; recover that exact publication instead")

        def configure(_key):
            for component in self.components:
                self._restore_configuration_after_beta(component)
            return {"ok": True, "overrides_retained": True}

        result = runner.abort(operation, contract_digest=self._contract(), steps=[
            TransitionStep("deactivate_configuration", configure), TransitionStep("verify_source", verify_source)],
            source_guard=source_guard)
        ApplicationRecoveryStorage(self.private).note_transition(self.recovery)
        return result

    @recovery_access
    def abort_stable_adoption_before_effects(
        self,
        *,
        verify_source: Callable[[str], Mapping[str, Any]],
        source_guard: Callable = nullcontext,
    ) -> dict[str, Any]:
        """Retire a Stable cutover that failed in its read-only preflight.

        This is intentionally narrower than publication rollback. The first
        step may have failed before effects, or the data/configuration steps
        may have been empty because the release owns no stateful components.
        The caller must also verify the unchanged source code and installation.
        """

        runner = ApplicationRuntimeTransition(self.channel)
        operation = self.stable_operation_id

        @contextmanager
        def verify_before_recovery():
            # The runner takes its writer lease before entering this guard.
            # The cutover cannot advance between the proof and cancellation.
            with source_guard():
                record = runner.get(operation) or {}
                if record.get("aborted"):
                    yield
                    return
                receipts = dict(record.get("receipts") or {})
                prepares_data = STABLE_DATA_PREPARATION_STEP in (record.get("intent") or {}).get("steps", ())
                preparation = stable_preparation_only(record)
                legacy_preflight = not prepares_data and not receipts and record.get("running_step") == "protect_and_adopt_data"
                receipts.pop(STABLE_DATA_PREPARATION_STEP, None)
                empty_state_preflight = (not self.components and record.get("running_step") == "publish_verify"
                    and receipts == {"protect_and_adopt_data": {"ok": True, "keep_data": True},
                                     "adopt_configuration": {"ok": True}})
                if not record or record.get("completed") or not (preparation or legacy_preflight or empty_state_preflight):
                    raise RuntimeChannelConflict("Only a Stable adoption proven to have no state effects can be aborted")
                forbidden_names = {"stable_install", "stable_blob_install", "stable_skill_memory_install",
                                   "stable_state_file_install", "stable_installed"}
                if not preparation:
                    forbidden_names.update({"accepted", "accepted_blobs", "accepted_skill_memory", "accepted_state_files"})
                for component in self.components:
                    component_root = self._root(component, "probe").parent
                    if any((component_root / name).exists() for name in forbidden_names):
                        raise RuntimeChannelConflict("Stable adoption has retained effect evidence; recover the exact publication")
                if (self.stable_recovery / "publication-result.json").exists():
                    raise RuntimeChannelConflict("Stable publication result exists; recover the exact publication")
                yield

        def prove_no_effects(_key: str) -> dict[str, Any]:
            return {
                "ok": True,
                "status": "preflight_failed_before_effects",
                "checked_components": len(self.components),
            }

        return runner.abort(
            operation,
            contract_digest=self._contract(),
            steps=[
                TransitionStep("prove_no_stable_effects", prove_no_effects),
                TransitionStep("verify_source", verify_source),
            ],
            source_guard=verify_before_recovery,
        )

    @recovery_access
    def reject_beta(self, *, webspace_id: str | None,
                    verify_source: Callable[[str], Mapping[str, Any]],
                    source_guard: Callable = nullcontext,
                    verify_idle: Callable[[str], Mapping[str, Any]] | None = None,
                    restore_source: bool = True,
                    expected_current=None, expected_current_channel=None, restored_source=None):
        """Deselect a reviewed Beta while retaining its isolated data evidence."""
        runner = ApplicationRuntimeTransition(self.channel)
        operation = f"application-beta:{self.application_id}:{self.candidate_id}"
        record = runner.get(operation)
        if (not record or not record["completed"]
                or expected_current is None and record["intent"]["target"].get("webspace_id") != webspace_id
                or record["intent"]["target"]["runtime_root_ref"] != f"trial:{self.candidate_id}"):
            raise RuntimeChannelConflict("Reject only the exact completed Beta selection")
        stable = runner.get(self.stable_operation_id)
        if stable is not None and not stable.get("aborted"):
            raise RuntimeChannelConflict("Stable adoption has started; recover that exact publication instead")

        def configure(_key):
            for component in self.components:
                if restore_source and restored_source is None:
                    self._restore_configuration_after_beta(component)
                else:
                    store = ApplicationConfigurationStore(self.state, self.application_id, component.component_ref)
                    state = store.read()
                    beta = state.get("beta") or {}
                    if beta.get("active"):
                        if beta.get("candidate_id") != self.candidate_id:
                            raise RuntimeChannelConflict("Another Candidate owns active configuration")
                        store.deactivate_beta(candidate_id=self.candidate_id, expected_revision=state["revision"])
            return {"ok": True, "overrides_retained": True}

        steps = [TransitionStep("verify_idle_jobs", verify_idle)] if verify_idle else []
        result = runner.reject_completed(operation, contract_digest=self._contract(), steps=steps + [
            TransitionStep("deactivate_configuration", configure),
            TransitionStep("verify_source", verify_source),
        ], source_guard=source_guard, restore_source=restore_source, expected_current=expected_current,
            expected_current_channel=expected_current_channel, restored_source=restored_source)
        ApplicationRecoveryStorage(self.private).note_transition(self.recovery)
        return result
