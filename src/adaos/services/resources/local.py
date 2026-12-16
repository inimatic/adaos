"""Durable skill-owned CRUD resources declared through Resource Workbench."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence, TYPE_CHECKING

from jsonschema import Draft202012Validator, ValidationError

from adaos.services.artifact_pipeline.storage import atomic_json_file_identity, atomic_write_json, mutation_lock, read_atomic_json
from adaos.services.id_gen import new_id
from adaos.services.runtime_paths import current_state_dir
from adaos.services.resources.command_policy import enforce_command_policy, normalize_mutation_payload, validate_command_policy
from adaos.services.resources.operation_receipts import (
    OperationIntent, operation_receipt, recover_operation_authority, retain_operation_receipt,
)
from adaos.services.resources.schema import resource_validation_detail, validate_resource_declaration
from adaos.domain.resource_declaration import LocalResourceDeclaration, LocalResourceDeclarationBinding

if TYPE_CHECKING:
    from adaos.services.artifact_pipeline.packages import VerifiedArtifactPackage


LOCAL_RESOURCE_SCHEMA = "adaos.resource.local_crud.v1"
LOCAL_RESOURCE_STATE_SCHEMA = "adaos.resource.local_crud_state.v1"


class LocalResourceConflict(ValueError):
    pass


def _clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _text(value: Any) -> str:
    return str(value or "").strip()


def _read_path(value: Mapping[str, Any], path: str) -> Any:
    current: Any = value
    for token in _text(path).split("."):
        if not token:
            continue
        if not isinstance(current, Mapping):
            return None
        current = current.get(token)
    return current


def _record_id(value: Mapping[str, Any]) -> str:
    identifier = _text(value.get("id"))
    if not identifier:
        raise ValueError("local resource record requires id")
    return identifier


def declaration_paths(manifest: Mapping[str, Any]) -> list[str]:
    runtime = manifest.get("resource_runtime")
    if not isinstance(runtime, Mapping):
        return []
    if "declarations" not in runtime:
        return []
    values = runtime.get("declarations")
    if not isinstance(values, list):
        raise ValueError("resource_runtime.declarations must be an array")
    paths: list[str] = []
    for value in values:
        token = _text(value)
        if not token:
            raise ValueError("resource_runtime.declarations entries must be non-empty paths")
        relative = PurePosixPath(token.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts or relative.suffix.lower() != ".json":
            raise ValueError(f"unsafe resource declaration path: {token}")
        normalized = relative.as_posix()
        if normalized in paths:
            raise ValueError(f"duplicate resource declaration path: {normalized}")
        paths.append(normalized)
    return paths


def validate_local_resource_bundle(
    bundle: Mapping[str, Any],
    *,
    expected_owner_ref: str | None = None,
) -> dict[str, Any]:
    value = copy.deepcopy(dict(bundle))
    validate_resource_declaration("resource.local_crud.v1.schema.json", value, label="local CRUD resource")
    definition = dict(value["resource_definition"])
    validate_resource_declaration("resource.definition.v1.schema.json", definition, label="resource definition")
    owner_ref = _text(value.get("owner_ref"))
    if expected_owner_ref and owner_ref != _text(expected_owner_ref):
        raise ValueError(
            f"local resource owner_ref must be {_text(expected_owner_ref)!r}, got {owner_ref!r}"
        )
    owner_name = owner_ref.removeprefix("skill:")
    resource_type = _text(definition.get("resource_type"))
    namespace = f"skill.{owner_name}."
    if not resource_type.startswith(namespace) or resource_type == namespace:
        raise ValueError(f"local resource_type must start with {namespace!r}")
    authority = (
        dict(definition.get("authority"))
        if isinstance(definition.get("authority"), Mapping)
        else {}
    )
    if _text(authority.get("provider")) != "local_crud":
        raise ValueError("local resource authority.provider must be 'local_crud'")
    if _text(authority.get("binding")) != owner_name:
        raise ValueError("local resource authority.binding must equal the owner skill name")
    record_schema = definition.get("record_schema")
    if not isinstance(record_schema, Mapping):
        raise ValueError("local resource definition requires inline record_schema")
    properties = record_schema.get("properties")
    required = record_schema.get("required")
    if not isinstance(properties, Mapping) or "id" not in properties:
        raise ValueError("local resource record_schema must define id")
    if not isinstance(required, list) or "id" not in required:
        raise ValueError("local resource record_schema must require id")
    operation_kinds = {
        _text(item.get("kind"))
        for item in definition.get("operations") or []
        if isinstance(item, Mapping)
    }
    unsupported = sorted(operation_kinds - {"list", "show", "create", "update", "delete"})
    if unsupported:
        raise ValueError(f"unsupported local resource operation kinds: {', '.join(unsupported)}")
    validator = Draft202012Validator(dict(record_schema))
    seen: set[str] = set()
    for index, raw in enumerate(value.get("seed") or []):
        record = dict(raw)
        try:
            validator.validate(record)
        except ValidationError as exc:
            raise ValueError(f"invalid local resource seed[{index}]{resource_validation_detail(exc)}") from None
        identifier = _record_id(record)
        if identifier in seen:
            raise ValueError(f"duplicate local resource seed id: {identifier}")
        seen.add(identifier)
    metadata = (
        dict(definition.get("metadata"))
        if isinstance(definition.get("metadata"), Mapping)
        else {}
    )
    definition["metadata"] = {
        **metadata,
        "owner_ref": owner_ref,
        "runtime": "local_crud",
    }
    if metadata.get('command_policy') is not None or metadata.get('prototype_policy') is not None:
        validate_command_policy(metadata.get('command_policy') or metadata.get('prototype_policy') or {}, record_schema)
    value["resource_definition"] = definition
    value.setdefault("seed_policy", "if_missing")
    return value


@dataclass(frozen=True, slots=True)
class LocalResourceReadObservation:
    """One actual local owner cut, not a second resource model."""
    resource_type: str
    registry_path: Path
    file_identity: tuple[int, int, int, int, int]
    state: Mapping[str, Any]

    @property
    def definition(self) -> Mapping[str, Any]:
        return self.state["definition"]


@dataclass(slots=True)
class LocalCrudResourceService:
    """Persist typed resource data independently from skill package revisions."""

    state_dir: Path | None = None

    @property
    def root(self) -> Path:
        path = Path(self.state_dir or current_state_dir()) / "resources" / "local"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def registry_path(self) -> Path:
        return self.root / "registry.json"

    @property
    def lock_path(self) -> Path:
        return self.root / ".local-resources.lock"

    def load_manifest(
        self,
        skill_name: str,
        manifest: Mapping[str, Any],
        *,
        artifact_root: Path,
        verified_package: VerifiedArtifactPackage | None = None,
    ) -> dict[str, Any]:
        owner_ref = f"skill:{_text(skill_name)}"
        root = Path(artifact_root).resolve()
        paths = declaration_paths(manifest)
        expected_files: dict[str, Mapping[str, Any]] | None = None

        def read_source(relative: str) -> bytes:
            path = (root / Path(relative)).resolve()
            try:
                path.relative_to(root)
            except ValueError as exc:
                raise ValueError(f"resource declaration escapes skill root: {relative}") from exc
            if not path.is_file():
                raise ValueError(f"resource declaration not found: {relative}")
            raw = path.read_bytes()
            if expected_files is not None:
                expected = expected_files.get(relative)
                if (expected is None or expected.get("size") != len(raw)
                        or expected.get("digest") != "sha256:" + hashlib.sha256(raw).hexdigest()):
                    raise ValueError(f"verified resource declaration source changed: {relative}")
            return raw

        if verified_package is not None:
            from adaos.services.yaml_documents import load_safe_yaml

            if verified_package.ref.key != owner_ref:
                raise ValueError("verified resource package owner mismatch")
            expected_files = {item["path"]: item for item in verified_package.package_manifest["files"]}
            source_manifest = load_safe_yaml(read_source("skill.yaml").decode("utf-8")) or {}
            if (not isinstance(source_manifest, Mapping)
                    or _text(source_manifest.get("name")) != _text(skill_name)
                    or paths != declaration_paths(source_manifest)):
                raise ValueError("resolved resource declarations differ from verified package")
        prepared = []
        witnesses = []
        for relative in paths:
            try:
                value = json.loads(read_source(relative).decode("utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"invalid resource declaration {relative}: {exc}") from exc
            if not isinstance(value, Mapping):
                raise ValueError(f"resource declaration must be an object: {relative}")
            value = validate_local_resource_bundle(value, expected_owner_ref=owner_ref)
            prepared.append(value)
            if verified_package is not None:
                witnesses.append(LocalResourceDeclaration(
                    value["resource_definition"]["resource_type"], relative,
                    _digest(value), _digest(value["resource_definition"]),
                ))
        binding = (LocalResourceDeclarationBinding(
            owner_ref, verified_package.ref.digest, verified_package.ref.manifest_digest,
            tuple(sorted(witnesses, key=lambda item: item.resource_type)),
        ) if verified_package is not None else None)
        results = self._materialize_prepared(prepared, include_state=False)
        loaded = [item["resource_type"] for item in results]
        return {
            "loaded_resource_total": len(loaded), "resource_types": loaded,
            **({"resource_declaration_binding": binding.to_dict()} if binding is not None else {}),
        }

    def materialize(
        self,
        bundle: Mapping[str, Any],
        *,
        expected_owner_ref: str | None = None,
    ) -> dict[str, Any]:
        return self.materialize_many((bundle,), expected_owner_ref=expected_owner_ref)[0]

    def materialize_many(
        self, bundles: Sequence[Mapping[str, Any]], *, expected_owner_ref: str | None = None,
    ) -> list[dict[str, Any]]:
        """One native declaration batch, with validation before any write."""
        return self._materialize_prepared([
            validate_local_resource_bundle(bundle, expected_owner_ref=expected_owner_ref)
            for bundle in bundles
        ])

    def _materialize_prepared(self, values: Sequence[Mapping[str, Any]], *,
                              include_state: bool = True) -> list[dict[str, Any]]:
        if not values:
            return []
        declarations = [
            (_text(value["resource_definition"].get("resource_type")), _text(value.get("owner_ref")),
             dict(value["resource_definition"]), _digest(value), _digest(value["resource_definition"]), value)
            for value in values
        ]
        if len({item[0] for item in declarations}) != len(declarations):
            raise ValueError("duplicate local resource declaration type")

        def duplicate(previous, owner_ref, definition, declaration_digest, definition_digest):
            return (
                isinstance(previous, Mapping)
                and _text(previous.get("owner_ref")) == owner_ref
                and _text(previous.get("declaration_digest")) == declaration_digest
                and previous.get("definition") == definition
                and previous.get("definition_digest") == definition_digest
            )

        def result(state, is_duplicate):
            # Lifecycle mounting never needs to clone the whole business
            # collection merely to return its declared resource type.
            return {"ok": True, "duplicate": is_duplicate,
                    **({"state": _clone(state)} if include_state else {"resource_type": state["resource_type"]})}

        # Runtime mounting is a read-mostly operation. The previous path took
        # the global resource mutation lock and rewrote registry.json even when
        # the exact declaration was already materialized. Several declared
        # skills could therefore add one full lock timeout each to a cold UI
        # materialization. An exact persisted declaration needs no mutation;
        # changed declarations still re-read under the lock below.
        observed = self._read_registry()["resources"]
        if all(duplicate(observed.get(resource_type), owner_ref, definition, digest, definition_digest)
               for resource_type, owner_ref, definition, digest, definition_digest, _ in declarations):
            return [result(observed[resource_type], True) for resource_type, *_ in declarations]
        with mutation_lock(self.lock_path, timeout_s=30.0):
            registry = self._read_registry()
            results = []
            changed = False
            for resource_type, owner_ref, definition, declaration_digest, definition_digest, value in declarations:
                previous = registry["resources"].get(resource_type)
                if duplicate(previous, owner_ref, definition, declaration_digest, definition_digest):
                    results.append(result(previous, True))
                    continue
                if isinstance(previous, Mapping):
                    if _text(previous.get("owner_ref")) != owner_ref:
                        raise ValueError(f"local resource_type is owned by another skill: {resource_type}")
                    validator = Draft202012Validator(dict(definition["record_schema"]))
                    for record in previous.get("records") or []:
                        if isinstance(record, Mapping):
                            try:
                                validator.validate(dict(record))
                            except ValidationError as exc:
                                raise ValueError(
                                    f"local resource schema change requires migration for {resource_type}"
                                    f"{resource_validation_detail(exc)}"
                                ) from None
                    state = {
                        **previous,
                        "definition": definition,
                        "definition_digest": definition_digest,
                        "declaration_digest": declaration_digest,
                    }
                else:
                    state = {
                        "schema": LOCAL_RESOURCE_STATE_SCHEMA,
                        "resource_type": resource_type,
                        "owner_ref": owner_ref,
                        "definition": definition,
                        "definition_digest": definition_digest,
                        "declaration_digest": declaration_digest,
                        "seed_digest": _digest(value.get("seed") or []),
                        "records": _clone(value.get("seed") or []),
                        "generation": 1,
                    }
                registry["resources"][resource_type] = state
                changed = True
                results.append(result(state, False))
            if changed:
                # Every declared collection was validated against its current
                # records before this single existing native owner effect.
                self._write_registry(registry)
        return results

    def definitions(self) -> list[dict[str, Any]]:
        return [
            _clone(item["definition"])
            for item in self._read_registry()["resources"].values()
            if isinstance(item, Mapping) and isinstance(item.get("definition"), Mapping)
        ]

    def definition(self, resource_type: str) -> dict[str, Any] | None:
        observed = self.observe_query(resource_type)
        return _clone(observed.definition) if observed else None

    def observe_query(self, resource_type: str) -> LocalResourceReadObservation | None:
        """Read the declaration and records from the same atomic owner document."""
        path = self.registry_path.absolute()
        for _ in range(2):
            try:
                before = atomic_json_file_identity(path)
            except FileNotFoundError:
                return None
            registry = self._read_registry()
            try:
                current = atomic_json_file_identity(path)
            except FileNotFoundError:
                continue
            if current != before:
                continue
            state = registry["resources"].get(_text(resource_type))
            if not isinstance(state, Mapping) or not isinstance(state.get("definition"), Mapping):
                return None
            return LocalResourceReadObservation(_text(resource_type), path, before, state)
        raise LocalResourceConflict("resource_owner_changed_during_observation")

    def require_query_current(self, observed: LocalResourceReadObservation) -> None:
        path = self.registry_path.absolute()
        if observed.registry_path != path:
            raise LocalResourceConflict("resource_owner_changed_during_observation")
        try:
            current = atomic_json_file_identity(path)
        except FileNotFoundError as exc:
            raise LocalResourceConflict("resource_owner_changed_during_observation") from exc
        if observed.file_identity == current:
            return
        # Collections share one atomic document. A commit to another
        # collection keeps this declaration, records and receipts valid.
        try:
            latest = self.observe_query(observed.resource_type)
        except ValueError as exc:
            raise LocalResourceConflict("resource_owner_changed_during_observation") from exc
        if latest is not None and _digest(latest.state) == _digest(observed.state):
            return
        raise LocalResourceConflict("resource_owner_changed_during_observation")

    def snapshot(self, resource_type: str) -> dict[str, Any] | None:
        """Return one isolated legacy state snapshot for compatibility projection."""

        return self._state(resource_type)

    def query(
        self,
        resource_type: str,
        *,
        filters: Mapping[str, Any],
        search: str,
        sort: Sequence[Any] | None,
        limit: int | None,
        search_fields: Sequence[str] | None = None,
        observation: LocalResourceReadObservation | None = None,
    ) -> list[dict[str, Any]]:
        from .search_scope import select_matching_records

        observed = observation or self.observe_query(resource_type)
        if observed is None or observed.resource_type != _text(resource_type):
            raise ValueError(f"unknown local resource_type: {resource_type}")
        if observed.registry_path != self.registry_path.absolute():
            raise LocalResourceConflict("resource_owner_changed_during_observation")
        state = observed.state
        if search_fields is not None:
            properties = state["definition"]["record_schema"]["properties"]
            if (not isinstance(search_fields, (list, tuple)) or not search_fields
                    or len(set(search_fields)) != len(search_fields)
                    or any(not isinstance(field, str) or field not in properties for field in search_fields)):
                raise ValueError("Scoped search requires unique declared record fields")
        maximum = limit if not sort and limit is not None and limit >= 0 else None
        result = select_matching_records(
            state.get("records") or [], filters=((key, expected) for key, expected in filters.items() if key != "search"),
            filter_matches=self._filter_matches, search=_text(search).lower(), search_fields=search_fields,
            maximum=maximum,
        )
        for spec in reversed(list(sort or [])):
            if isinstance(spec, Mapping):
                field = _text(spec.get("field") or spec.get("key"))
                descending = _text(spec.get("direction") or spec.get("order")).lower() in {
                    "desc",
                    "descending",
                }
            else:
                field = _text(spec).lstrip("-")
                descending = _text(spec).startswith("-")
            if field:
                result.sort(
                    key=lambda item: (str(_read_path(item, field) or "").lower(), _record_id(item)),
                    reverse=descending,
                )
        result = _clone(result[:limit] if limit is not None else result)
        self.require_query_current(observed)
        return result

    def operate(
        self,
        resource_type: str,
        operation_id: str,
        *,
        record_id: str,
        payload: Mapping[str, Any],
        expected_revision: Any = None,
        command_id: str | None = None,
        guard_draft: Mapping[str, Any] | None = None,
        intent: OperationIntent | None = None,
        current_check: Callable[[Mapping[str, Any], Mapping[str, Any]], None] | None = None,
        legacy_intent: OperationIntent | None = None,
        expected_declaration_digest: str | None = None,
    ) -> dict[str, Any]:
        with mutation_lock(self.lock_path, timeout_s=30.0):
            registry = self._read_registry()
            state = registry["resources"].get(resource_type)
            if not isinstance(state, Mapping):
                raise ValueError(f"unknown local resource_type: {resource_type}")
            if (expected_declaration_digest is not None
                    and state.get("declaration_digest") != expected_declaration_digest):
                raise LocalResourceConflict("resource_owner_declaration_changed")
            state = copy.deepcopy(dict(state))
            definition = dict(state["definition"])
            operation = next(
                (
                    dict(item)
                    for item in definition.get("operations") or []
                    if isinstance(item, Mapping) and _text(item.get("id")) == _text(operation_id)
                ),
                None,
            )
            if operation is None:
                raise ValueError(f"unsupported local resource operation: {resource_type}.{operation_id}")
            if current_check is not None:
                if state.get("owner_ref") != (definition.get("metadata") or {}).get("owner_ref"):
                    raise LocalResourceConflict("resource_owner_scope_mismatch")
                current_check(definition, operation)
            operation_kind = _text(operation.get("kind") or operation_id)
            if operation_kind in {"create", "update", "delete"}:
                retained = self._qualified_operation_receipt(state, intent, legacy_intent)
                if retained is not None:
                    return {**retained, "_replayed": True}
            values = normalize_mutation_payload(operation_kind, payload)
            records = [dict(item) for item in state.get("records") or [] if isinstance(item, Mapping)]
            identifier = _text(record_id or payload.get("id"))
            index = next(
                (position for position, item in enumerate(records) if _record_id(item) == identifier),
                None,
            )
            current = records[index] if index is not None else None
            policy = (definition.get('metadata') or {}).get('command_policy') or (definition.get('metadata') or {}).get('prototype_policy') or {}
            try:
                enforce_command_policy(policy, operation_kind=operation_kind, command_id=command_id, values=values, current=current,
                    guard_draft=guard_draft, record_schema=definition['record_schema'])
            except ValueError as exc:
                raise LocalResourceConflict(str(exc)) from exc
            if expected_revision is not None and operation_kind in {"update", "delete"}:
                if current is None:
                    raise KeyError(identifier)
                actual_revision = current.get("revision", state.get("generation"))
                if _text(expected_revision) != _text(actual_revision):
                    raise LocalResourceConflict(
                        f"local resource revision conflict: expected {expected_revision}, current {actual_revision}"
                    )
            validator = Draft202012Validator(dict(definition["record_schema"]))
            deleted = False
            result_record: dict[str, Any] | None = None
            result_records: list[dict[str, Any]] | None = None
            if operation_kind == "list":
                result_records = records
            elif operation_kind == "show":
                if not identifier:
                    raise ValueError("local resource show requires record_id")
                if current is None:
                    raise KeyError(identifier)
                result_record = current
            elif operation_kind == "create":
                record = dict(values)
                record.setdefault("id", f"rec.{new_id()}")
                self._default_revision(definition["record_schema"], record)
                if any(_record_id(item) == _record_id(record) for item in records):
                    raise LocalResourceConflict(f"local resource record already exists: {_record_id(record)}")
                self._validate_record(validator, record)
                records.append(record)
                result_record = record
            elif operation_kind == "update":
                if not identifier:
                    raise ValueError("local resource update requires record_id")
                if current is None or index is None:
                    raise KeyError(identifier)
                patch = dict(values)
                patch.pop("id", None)
                updated = {**current, **patch, "id": identifier}
                if "revision" in current:
                    updated["revision"] = int(current.get("revision") or 0) + 1
                self._validate_record(validator, updated)
                records[index] = updated
                result_record = updated
            elif operation_kind == "delete":
                if not identifier:
                    raise ValueError("local resource delete requires record_id")
                if current is None or index is None:
                    raise KeyError(identifier)
                result_record = records.pop(index)
                deleted = True
            else:
                raise ValueError(f"unsupported local resource operation kind: {operation_kind}")
            mutating = operation_kind in {"create", "update", "delete"}
            generation = int(state.get("generation") or 0) + int(mutating)
            result = {
                "record": _clone(result_record) if result_record is not None else None,
                "records": _clone(result_records) if result_records is not None else None,
                "record_id": _record_id(result_record) if result_record is not None else identifier,
                "deleted": deleted,
                "generation": generation,
                "owner_ref": state["owner_ref"],
            }
            if mutating:
                state["records"] = records
                candidate_registry = copy.deepcopy(registry)
                candidate_registry['resources'][resource_type] = state
                self._validate_relationships(candidate_registry)
                state["generation"] = generation
                retain_operation_receipt(state, intent, result)
                registry["resources"][resource_type] = state
                self._write_registry(registry)
        return result

    @staticmethod
    def _qualified_operation_receipt(state: Mapping[str, Any], intent: OperationIntent | None,
                                     legacy_intent: OperationIntent | None) -> dict[str, Any] | None:
        retained = operation_receipt(state, intent)
        if (retained is None and intent is not None and legacy_intent is not None
                and legacy_intent.identity != intent.identity
                and legacy_intent.identity in (state.get("operation_receipts") or {})):
            # Historical SDK receipts did not distinguish caller or subject.
            # They cannot certify this qualified intent or disclose its result,
            # but must fence a second effect and an uncertain outcome claim.
            raise LocalResourceConflict("resource_legacy_receipt_requires_resolution")
        return retained

    def observe_operation(self, resource_type: str, intent: OperationIntent, *,
                          observation: LocalResourceReadObservation | None = None,
                          legacy_intent: OperationIntent | None = None) -> dict[str, Any] | None:
        if observation is None:
            state = self._require_state(resource_type)
        else:
            if (observation.resource_type != _text(resource_type)
                    or observation.registry_path != self.registry_path.absolute()):
                raise LocalResourceConflict("resource_owner_changed_during_observation")
            state = observation.state
        return self._qualified_operation_receipt(state, intent, legacy_intent)

    def recover_operation(self, resource_type: str, recovery_key: str, operation_id: str) -> dict[str, Any] | None:
        return recover_operation_authority(self._require_state(resource_type), recovery_key, operation_id)

    @staticmethod
    def _validate_relationships(registry: Mapping[str, Any]) -> None:
        """Validate the complete affected state before committing any write."""
        resources = registry['resources']
        for state in resources.values():
            metadata = state['definition'].get('metadata') or {}
            policy = metadata.get('command_policy') or metadata.get('prototype_policy') or {}
            for relation in policy.get('relationships', []):
                target = resources.get(relation['target_resource_type'])
                if target is None:
                    raise LocalResourceConflict('relationship target provider is unavailable')
                if relation['target_field_ref'] not in target['definition']['record_schema']['properties']:
                    raise LocalResourceConflict('relationship target property is unavailable')
                def key(value):
                    if isinstance(value, bool): return ('boolean', value)
                    if isinstance(value, (int, float)): return ('number', value)
                    if isinstance(value, str): return ('string', value)
                    raise LocalResourceConflict('relationship identity must be a typed scalar')
                target_values = [row.get(relation['target_field_ref']) for row in target['records']]
                target_keys = [key(value) for value in target_values if value not in (None, '')]
                if len(set(target_keys)) != len(target_keys):
                    raise LocalResourceConflict('relationship target identity is not unique')
                source_keys = [key(row[relation['field_ref']]) for row in state['records'] if row.get(relation['field_ref']) not in (None, '')]
                if not set(source_keys) <= set(target_keys):
                    raise LocalResourceConflict('relationship would reference a missing record')
                if relation.get('unique_source') and len(set(source_keys)) != len(source_keys):
                    raise LocalResourceConflict('one-to-one relationship source identity is not unique')

    def _state(self, resource_type: str) -> dict[str, Any] | None:
        state = self._read_registry()["resources"].get(_text(resource_type))
        return _clone(state) if isinstance(state, Mapping) else None

    def _require_state(self, resource_type: str) -> dict[str, Any]:
        state = self._state(resource_type)
        if state is None:
            raise ValueError(f"unknown local resource_type: {resource_type}")
        return state

    def _read_registry(self) -> dict[str, Any]:
        try:
            value = read_atomic_json(self.registry_path)
        except FileNotFoundError:
            return {"schema": "adaos.resource.local_crud_registry.v1", "resources": {}}
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid local resource registry: {exc}") from exc
        resources = value.get("resources") if isinstance(value, Mapping) else None
        if not isinstance(resources, Mapping):
            raise ValueError("invalid local resource registry")
        return {
            "schema": "adaos.resource.local_crud_registry.v1",
            "resources": dict(resources),
        }

    def _write_registry(self, registry: Mapping[str, Any]) -> None:
        atomic_write_json(self.registry_path, dict(registry))

    @staticmethod
    def _validate_record(validator: Draft202012Validator, record: Mapping[str, Any]) -> None:
        try:
            validator.validate(dict(record))
        except ValidationError as exc:
            raise ValueError(f"invalid local resource record{resource_validation_detail(exc)}") from None

    @staticmethod
    def _filter_matches(record: Mapping[str, Any], key: str, expected: Any) -> bool:
        values = expected if isinstance(expected, (list, tuple, set)) else [expected]
        wanted = {_text(value) for value in values if _text(value)}
        return not wanted or _text(_read_path(record, key)) in wanted

    @staticmethod
    def _default_revision(record_schema: Mapping[str, Any], record: dict[str, Any]) -> None:
        properties = record_schema.get("properties")
        if isinstance(properties, Mapping) and "revision" in properties:
            record.setdefault("revision", 1)


__all__ = [
    "LOCAL_RESOURCE_SCHEMA",
    "LOCAL_RESOURCE_STATE_SCHEMA",
    "LocalCrudResourceService",
    "LocalResourceConflict",
    "declaration_paths",
    "validate_local_resource_bundle",
]
