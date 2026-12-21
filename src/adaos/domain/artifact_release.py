from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from typing import Any, Iterable, Literal, Mapping


ArtifactKind = Literal["skill", "scenario"]
SubscriptionPolicy = Literal["notify", "pinned"]

PROJECT_REF_SCHEMA = "adaos.artifact.project_ref.v1"
SOURCE_REF_SCHEMA = "adaos.artifact.source_ref.v1"
PACKAGE_REF_SCHEMA = "adaos.artifact.package_ref.v1"
PROJECT_RELEASE_SCHEMA = "adaos.artifact.project_release.v1"
PROJECT_COMPOSITION_LOCK_SCHEMA = "adaos.artifact.project_composition_lock.v1"
WORKSPACE_LOCK_SCHEMA = "adaos.workspace.lock.v1"
WORKSPACE_LOCK_V2_SCHEMA = "adaos.workspace.lock.v2"
SUBSCRIPTION_SCHEMA = "adaos.artifact.subscription.v1"

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
_VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_REVISION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{6,255}$")
_COMPONENT_REF_RE = re.compile(r"^(skill|scenario):[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_PROJECT_REF_RE = re.compile(r"^project:[a-z0-9][a-z0-9_.-]{0,127}$")
_ICON_RE = re.compile(
    r"^(?:[a-z0-9]+(?:-[a-z0-9]+)*|resource:[A-Za-z0-9][A-Za-z0-9_.-]{0,127})$"
)


class ArtifactReleaseContractError(ValueError):
    pass


class CanonicalJsonSizeExceeded(ValueError):
    pass


def canonical_json_bytes(value: Mapping[str, Any] | list[Any]) -> bytes:
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sha256_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def canonical_payload_digest(value: Mapping[str, Any] | list[Any]) -> str:
    return sha256_digest(canonical_json_bytes(value))


def bounded_canonical_payload_digest(value: Mapping[str, Any], *, maximum_bytes: int) -> tuple[str, int]:
    """Hash canonical JSON within a byte budget without buffering its full encoding."""
    encoder = json.JSONEncoder(allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256()
    size = 0
    for chunk in encoder.iterencode(value):
        encoded = chunk.encode("utf-8")
        size += len(encoded)
        if size > maximum_bytes:
            raise CanonicalJsonSizeExceeded("canonical JSON exceeds its byte limit")
        digest.update(encoded)
    return "sha256:" + digest.hexdigest(), size


def _text(value: Any, *, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ArtifactReleaseContractError(f"{field} must not be empty")
    return text


def _artifact_id(value: Any, *, field: str) -> str:
    text = _text(value, field=field)
    if not _ID_RE.fullmatch(text):
        raise ArtifactReleaseContractError(f"{field} is not a canonical artifact id: {text!r}")
    return text


def _version(value: Any, *, field: str = "version") -> str:
    text = _text(value, field=field)
    if not _VERSION_RE.fullmatch(text):
        raise ArtifactReleaseContractError(f"{field} is not a semantic version: {text!r}")
    return text


def _digest(value: Any, *, field: str) -> str:
    text = _text(value, field=field).lower()
    if not _DIGEST_RE.fullmatch(text):
        raise ArtifactReleaseContractError(f"{field} must be sha256:<64 lowercase hex characters>")
    return text


def _revision(value: Any) -> str:
    text = _text(value, field="revision")
    if not _REVISION_RE.fullmatch(text):
        raise ArtifactReleaseContractError("revision must be an immutable forge revision identifier")
    return text


def _relative_scope(value: Any) -> str:
    raw = _text(value, field="path_scope").replace("\\", "/")
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if not parts or raw.startswith("/") or ":" in parts[0] or any(part == ".." for part in parts):
        raise ArtifactReleaseContractError(f"path_scope must be a safe relative path: {raw!r}")
    return "/".join(parts) + ("/" if raw.endswith("/") else "")


def _materialization_path(value: Any, *, kind: ArtifactKind) -> str:
    raw = _relative_scope(value).rstrip("/")
    parts = raw.split("/")
    expected_root = "skills" if kind == "skill" else "scenarios"
    if len(parts) != 2 or parts[0] != expected_root:
        raise ArtifactReleaseContractError(
            f"materialization_path for {kind} must be {expected_root}/<directory>"
        )
    _artifact_id(parts[1], field="materialization_path directory")
    return raw


def _unique_texts(values: Iterable[Any], *, field: str) -> tuple[str, ...]:
    merged: list[str] = []
    for raw in values:
        value = _text(raw, field=field)
        if value not in merged:
            merged.append(value)
    return tuple(merged)


def _project_catalog(value: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ArtifactReleaseContractError("catalog must be an object")
    allowed = {
        "visibility",
        "title",
        "title_i18n",
        "description",
        "description_i18n",
        "icon",
        "categories",
        "tags",
        "service_entitlements",
    }
    unknown = sorted(str(key) for key in set(value) - allowed)
    if unknown:
        raise ArtifactReleaseContractError(
            f"catalog contains unsupported fields: {', '.join(unknown)}"
        )
    catalog = dict(value)
    icon = str(catalog.get("icon") or "").strip()
    if icon and not _ICON_RE.fullmatch(icon):
        raise ArtifactReleaseContractError("catalog.icon is not a valid icon name or resource reference")
    for field_name in ("categories", "tags"):
        values = catalog.get(field_name, [])
        if not isinstance(values, list):
            raise ArtifactReleaseContractError(f"catalog.{field_name} must be an array")
    entitlements = catalog.get("service_entitlements", [])
    if not isinstance(entitlements, list) or len(entitlements) > 16:
        raise ArtifactReleaseContractError(
            "catalog.service_entitlements must be a bounded array"
        )
    normalized_entitlements = []
    for raw in entitlements:
        if not isinstance(raw, Mapping):
            raise ArtifactReleaseContractError(
                "catalog.service_entitlements entries must be objects"
            )
        allowed_entitlement = {
            "service_id",
            "feature",
            "scenario_id",
            "skill_id",
            "environment",
        }
        if set(raw) - allowed_entitlement:
            raise ArtifactReleaseContractError(
                "catalog.service_entitlements contains unsupported fields"
            )
        required = {"service_id", "feature", "scenario_id", "skill_id"}
        if not required.issubset(raw):
            raise ArtifactReleaseContractError(
                "catalog.service_entitlements entry is incomplete"
            )
        item = {key: str(value or "").strip() for key, value in raw.items()}
        if item["service_id"] != "site_studio":
            raise ArtifactReleaseContractError(
                "catalog.service_entitlements service is unsupported"
            )
        if item["feature"] not in {"authoring", "publication", "custom_domains"}:
            raise ArtifactReleaseContractError(
                "catalog.service_entitlements feature is unsupported"
            )
        if not item["scenario_id"] or not item["skill_id"]:
            raise ArtifactReleaseContractError(
                "catalog.service_entitlements binding is invalid"
            )
        item["environment"] = item.get("environment") or "prod"
        if item["environment"] not in {"dev", "prod"}:
            raise ArtifactReleaseContractError(
                "catalog.service_entitlements environment is unsupported"
            )
        normalized_entitlements.append(item)
    if normalized_entitlements:
        catalog["service_entitlements"] = normalized_entitlements
    return catalog


def _require_mapping_contract(
    value: Mapping[str, Any],
    *,
    schema: str | None,
    allowed: Iterable[str],
    required: Iterable[str],
    field: str,
) -> None:
    allowed_keys = set(allowed)
    required_keys = set(required)
    if schema is not None:
        actual_schema = value.get("schema")
        if actual_schema != schema:
            raise ArtifactReleaseContractError(
                f"unsupported {field} schema: {actual_schema!r}; expected {schema!r}"
            )
    unknown = sorted(str(key) for key in set(value) - allowed_keys)
    if unknown:
        raise ArtifactReleaseContractError(
            f"{field} contains unsupported fields: {', '.join(unknown)}"
        )
    missing = sorted(required_keys - set(value))
    if missing:
        raise ArtifactReleaseContractError(
            f"{field} is missing required fields: {', '.join(missing)}"
        )


@dataclass(frozen=True, slots=True)
class ProjectRef:
    project_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "project_id", _artifact_id(self.project_id, field="project_id"))

    def to_dict(self) -> dict[str, Any]:
        return {"schema": PROJECT_REF_SCHEMA, "project_id": self.project_id}

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ProjectRef":
        _require_mapping_contract(
            value,
            schema=PROJECT_REF_SCHEMA,
            allowed={"schema", "project_id"},
            required={"schema", "project_id"},
            field="ProjectRef",
        )
        return cls(project_id=value.get("project_id"))


@dataclass(frozen=True, slots=True)
class ArtifactSourceRef:
    forge: str
    repository: str
    revision: str
    path_scope: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "forge", _text(self.forge, field="forge").lower())
        object.__setattr__(self, "repository", _text(self.repository, field="repository"))
        object.__setattr__(self, "revision", _revision(self.revision))
        normalized: list[str] = []
        for item in self.path_scope:
            path = _relative_scope(item)
            if path not in normalized:
                normalized.append(path)
        object.__setattr__(self, "path_scope", tuple(normalized))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SOURCE_REF_SCHEMA,
            "forge": self.forge,
            "repository": self.repository,
            "revision": self.revision,
            "path_scope": list(self.path_scope),
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ArtifactSourceRef":
        _require_mapping_contract(
            value,
            schema=SOURCE_REF_SCHEMA,
            allowed={"schema", "forge", "repository", "revision", "path_scope"},
            required={"schema", "forge", "repository", "revision", "path_scope"},
            field="SourceRef",
        )
        return cls(
            forge=value.get("forge"),
            repository=value.get("repository"),
            revision=value.get("revision"),
            path_scope=tuple(value.get("path_scope") or ()),
        )


@dataclass(frozen=True, slots=True)
class ArtifactContractLock:
    lock_id: str
    digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "lock_id", _text(self.lock_id, field="lock_id"))
        object.__setattr__(self, "digest", _digest(self.digest, field="lock.digest"))

    def to_dict(self) -> dict[str, str]:
        return {"lock_id": self.lock_id, "digest": self.digest}

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ArtifactContractLock":
        _require_mapping_contract(
            value,
            schema=None,
            allowed={"lock_id", "digest"},
            required={"lock_id", "digest"},
            field="ArtifactContractLock",
        )
        return cls(lock_id=value.get("lock_id"), digest=value.get("digest"))


@dataclass(frozen=True, slots=True)
class WorkflowAdapterLock:
    adapter_id: str
    kind: str
    contract_digest: str
    owner_scope: str
    owner_package: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "adapter_id", _text(self.adapter_id, field="adapter_id"))
        if self.kind not in {"guard", "activity", "compensation"}:
            raise ArtifactReleaseContractError("workflow adapter kind is invalid")
        object.__setattr__(
            self,
            "contract_digest",
            _digest(self.contract_digest, field="workflow_adapter.contract_digest"),
        )
        if self.owner_scope not in {"platform", "package", "dependency"}:
            raise ArtifactReleaseContractError("workflow adapter owner scope is invalid")
        if self.owner_scope == "platform":
            if self.owner_package is not None:
                raise ArtifactReleaseContractError(
                    "platform workflow adapter must not name an owner package"
                )
        else:
            object.__setattr__(
                self,
                "owner_package",
                _text(self.owner_package, field="workflow_adapter.owner_package"),
            )

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.adapter_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "kind": self.kind,
            "contract_digest": self.contract_digest,
            "owner": {"scope": self.owner_scope, "package": self.owner_package},
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "WorkflowAdapterLock":
        _require_mapping_contract(
            value,
            schema=None,
            allowed={"adapter_id", "kind", "contract_digest", "owner"},
            required={"adapter_id", "kind", "contract_digest", "owner"},
            field="WorkflowAdapterLock",
        )
        owner = value.get("owner")
        if not isinstance(owner, Mapping):
            raise ArtifactReleaseContractError("workflow adapter owner must be an object")
        _require_mapping_contract(
            owner,
            schema=None,
            allowed={"scope", "package"},
            required={"scope", "package"},
            field="WorkflowAdapterLock.owner",
        )
        return cls(
            adapter_id=value.get("adapter_id"),
            kind=value.get("kind"),
            contract_digest=value.get("contract_digest"),
            owner_scope=owner.get("scope"),
            owner_package=owner.get("package"),
        )


def _unique_locks(
    values: Iterable[ArtifactContractLock],
    *,
    field: str,
) -> tuple[ArtifactContractLock, ...]:
    locks = tuple(values)
    identities = [item.lock_id for item in locks]
    if len(identities) != len(set(identities)):
        raise ArtifactReleaseContractError(f"{field} lock identities must be unique")
    return tuple(sorted(locks, key=lambda item: item.lock_id))


@dataclass(frozen=True, slots=True)
class ArtifactPackageRef:
    kind: ArtifactKind
    artifact_id: str
    version: str
    digest: str
    manifest_digest: str
    source_ref: ArtifactSourceRef
    builder_id: str | None = None
    build_policy_digest: str | None = None
    materialization_path: str | None = None
    schema_locks: tuple[ArtifactContractLock, ...] = ()
    conversational_lock: ArtifactContractLock | None = None
    workflow_lock: ArtifactContractLock | None = None
    workflow_validation_lock: ArtifactContractLock | None = None
    workflow_adapter_locks: tuple[WorkflowAdapterLock, ...] = ()
    workflow_binding_digest: str | None = None
    workflow_role_policy_digest: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in {"skill", "scenario"}:
            raise ArtifactReleaseContractError("kind must be skill or scenario")
        object.__setattr__(self, "artifact_id", _artifact_id(self.artifact_id, field="artifact_id"))
        object.__setattr__(self, "version", _version(self.version))
        object.__setattr__(self, "digest", _digest(self.digest, field="digest"))
        object.__setattr__(self, "manifest_digest", _digest(self.manifest_digest, field="manifest_digest"))
        if not isinstance(self.source_ref, ArtifactSourceRef):
            raise ArtifactReleaseContractError("source_ref must be ArtifactSourceRef")
        attestation = (self.builder_id, self.build_policy_digest, self.materialization_path)
        if any(value is not None for value in attestation) and not all(
            value is not None for value in attestation
        ):
            raise ArtifactReleaseContractError(
                "builder_id, build_policy_digest, and materialization_path must be supplied together"
            )
        if self.builder_id is not None:
            object.__setattr__(self, "builder_id", _text(self.builder_id, field="builder_id"))
            object.__setattr__(
                self,
                "build_policy_digest",
                _digest(self.build_policy_digest, field="build_policy_digest"),
            )
            object.__setattr__(
                self,
                "materialization_path",
                _materialization_path(self.materialization_path, kind=self.kind),
            )
        if self.schema_locks and self.builder_id is None:
            raise ArtifactReleaseContractError("schema_locks require builder attestation")
        if any(not isinstance(item, ArtifactContractLock) for item in self.schema_locks):
            raise ArtifactReleaseContractError("schema_locks must contain ArtifactContractLock values")
        object.__setattr__(
            self,
            "schema_locks",
            _unique_locks(self.schema_locks, field="package schema"),
        )
        if self.conversational_lock is not None:
            if self.builder_id is None:
                raise ArtifactReleaseContractError(
                    "conversational_lock requires builder attestation"
                )
            if not isinstance(self.conversational_lock, ArtifactContractLock):
                raise ArtifactReleaseContractError(
                    "conversational_lock must be an ArtifactContractLock"
                )
            if not self.conversational_lock.lock_id.startswith("conversational:"):
                raise ArtifactReleaseContractError(
                    "conversational_lock id must start with conversational:"
                )
        if self.workflow_lock is not None:
            if self.builder_id is None:
                raise ArtifactReleaseContractError("workflow_lock requires builder attestation")
            if not isinstance(self.workflow_lock, ArtifactContractLock):
                raise ArtifactReleaseContractError("workflow_lock must be an ArtifactContractLock")
            if not self.workflow_lock.lock_id.startswith("workflow:"):
                raise ArtifactReleaseContractError("workflow_lock id must start with workflow:")
        binding_present = (
            self.workflow_validation_lock is not None
            or bool(self.workflow_adapter_locks)
            or self.workflow_binding_digest is not None
            or self.workflow_role_policy_digest is not None
        )
        if binding_present and self.workflow_lock is None:
            raise ArtifactReleaseContractError("workflow binding requires workflow_lock")
        if binding_present and (
            self.workflow_validation_lock is None
            or self.workflow_binding_digest is None
            or self.workflow_role_policy_digest is None
        ):
            raise ArtifactReleaseContractError(
                "workflow validation, binding, and role-policy locks must be supplied together"
            )
        if self.workflow_validation_lock is not None:
            if not self.workflow_validation_lock.lock_id.startswith("workflow-validation:"):
                raise ArtifactReleaseContractError(
                    "workflow_validation_lock id must start with workflow-validation:"
                )
            object.__setattr__(
                self,
                "workflow_binding_digest",
                _digest(self.workflow_binding_digest, field="workflow_binding_digest"),
            )
            object.__setattr__(
                self,
                "workflow_role_policy_digest",
                _digest(
                    self.workflow_role_policy_digest,
                    field="workflow_role_policy_digest",
                ),
            )
        if any(not isinstance(item, WorkflowAdapterLock) for item in self.workflow_adapter_locks):
            raise ArtifactReleaseContractError(
                "workflow_adapter_locks must contain WorkflowAdapterLock values"
            )
        adapter_keys = [item.key for item in self.workflow_adapter_locks]
        if len(adapter_keys) != len(set(adapter_keys)):
            raise ArtifactReleaseContractError("workflow adapter lock identities must be unique")
        object.__setattr__(
            self,
            "workflow_adapter_locks",
            tuple(sorted(self.workflow_adapter_locks, key=lambda item: item.key)),
        )

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.artifact_id}"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": PACKAGE_REF_SCHEMA,
            "kind": self.kind,
            "artifact_id": self.artifact_id,
            "version": self.version,
            "digest": self.digest,
            "manifest_digest": self.manifest_digest,
            "source_ref": self.source_ref.to_dict(),
        }
        if self.builder_id is not None:
            payload.update(
                {
                    "builder_id": self.builder_id,
                    "build_policy_digest": self.build_policy_digest,
                    "materialization_path": self.materialization_path,
                    "schema_locks": [item.to_dict() for item in self.schema_locks],
                }
            )
        if self.workflow_lock is not None:
            payload["workflow_lock"] = self.workflow_lock.to_dict()
        if self.conversational_lock is not None:
            payload["conversational_lock"] = self.conversational_lock.to_dict()
        if self.workflow_validation_lock is not None:
            payload["workflow_validation_lock"] = self.workflow_validation_lock.to_dict()
            payload["workflow_adapter_locks"] = [
                item.to_dict() for item in self.workflow_adapter_locks
            ]
            payload["workflow_binding_digest"] = self.workflow_binding_digest
            payload["workflow_role_policy_digest"] = self.workflow_role_policy_digest
        return payload

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ArtifactPackageRef":
        _require_mapping_contract(
            value,
            schema=PACKAGE_REF_SCHEMA,
            allowed={
                "schema",
                "kind",
                "artifact_id",
                "version",
                "digest",
                "manifest_digest",
                "source_ref",
                "builder_id",
                "build_policy_digest",
                "materialization_path",
                "schema_locks",
                "conversational_lock",
                "workflow_lock",
                "workflow_validation_lock",
                "workflow_adapter_locks",
                "workflow_binding_digest",
                "workflow_role_policy_digest",
            },
            required={
                "schema",
                "kind",
                "artifact_id",
                "version",
                "digest",
                "manifest_digest",
                "source_ref",
            },
            field="PackageRef",
        )
        source = value.get("source_ref")
        if not isinstance(source, Mapping):
            raise ArtifactReleaseContractError("source_ref must be an object")
        attestation_fields = {
            "builder_id",
            "build_policy_digest",
            "materialization_path",
            "schema_locks",
        }
        present = attestation_fields.intersection(value)
        if present and present != attestation_fields:
            raise ArtifactReleaseContractError(
                "PackageRef builder attestation fields must be supplied together"
            )
        raw_schema_locks = value.get("schema_locks") or []
        raw_conversational_lock = value.get("conversational_lock")
        raw_workflow_lock = value.get("workflow_lock")
        raw_workflow_validation_lock = value.get("workflow_validation_lock")
        raw_workflow_adapter_locks = value.get("workflow_adapter_locks") or []
        if not isinstance(raw_schema_locks, list) or any(
            not isinstance(item, Mapping) for item in raw_schema_locks
        ):
            raise ArtifactReleaseContractError("schema_locks must be a list of objects")
        if raw_workflow_lock is not None and not isinstance(raw_workflow_lock, Mapping):
            raise ArtifactReleaseContractError("workflow_lock must be an object")
        if raw_conversational_lock is not None and not isinstance(
            raw_conversational_lock, Mapping
        ):
            raise ArtifactReleaseContractError("conversational_lock must be an object")
        if raw_workflow_validation_lock is not None and not isinstance(
            raw_workflow_validation_lock, Mapping
        ):
            raise ArtifactReleaseContractError("workflow_validation_lock must be an object")
        if not isinstance(raw_workflow_adapter_locks, list) or any(
            not isinstance(item, Mapping) for item in raw_workflow_adapter_locks
        ):
            raise ArtifactReleaseContractError("workflow_adapter_locks must be a list of objects")
        return cls(
            kind=value.get("kind"),
            artifact_id=value.get("artifact_id"),
            version=value.get("version"),
            digest=value.get("digest"),
            manifest_digest=value.get("manifest_digest"),
            source_ref=ArtifactSourceRef.from_mapping(source),
            builder_id=value.get("builder_id"),
            build_policy_digest=value.get("build_policy_digest"),
            materialization_path=value.get("materialization_path"),
            schema_locks=tuple(
                ArtifactContractLock.from_mapping(item) for item in raw_schema_locks
            ),
            conversational_lock=(
                ArtifactContractLock.from_mapping(raw_conversational_lock)
                if isinstance(raw_conversational_lock, Mapping)
                else None
            ),
            workflow_lock=(
                ArtifactContractLock.from_mapping(raw_workflow_lock)
                if isinstance(raw_workflow_lock, Mapping)
                else None
            ),
            workflow_validation_lock=(
                ArtifactContractLock.from_mapping(raw_workflow_validation_lock)
                if isinstance(raw_workflow_validation_lock, Mapping)
                else None
            ),
            workflow_adapter_locks=tuple(
                WorkflowAdapterLock.from_mapping(item)
                for item in raw_workflow_adapter_locks
            ),
            workflow_binding_digest=value.get("workflow_binding_digest"),
            workflow_role_policy_digest=value.get("workflow_role_policy_digest"),
        )


@dataclass(frozen=True, slots=True)
class ResolvedDependency:
    kind: ArtifactKind
    artifact_id: str
    version: str
    package_digest: str
    version_spec: str = ""
    optional: bool = False

    def __post_init__(self) -> None:
        if self.kind not in {"skill", "scenario"}:
            raise ArtifactReleaseContractError("dependency kind must be skill or scenario")
        object.__setattr__(self, "artifact_id", _artifact_id(self.artifact_id, field="dependency.artifact_id"))
        object.__setattr__(self, "version", _version(self.version, field="dependency.version"))
        object.__setattr__(self, "package_digest", _digest(self.package_digest, field="dependency.package_digest"))
        object.__setattr__(self, "version_spec", str(self.version_spec or "").strip())

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.artifact_id}"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "artifact_id": self.artifact_id,
            "version": self.version,
            "package_digest": self.package_digest,
            "optional": bool(self.optional),
        }
        if self.version_spec:
            payload["version_spec"] = self.version_spec
        return payload

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ResolvedDependency":
        _require_mapping_contract(
            value,
            schema=None,
            allowed={
                "kind",
                "artifact_id",
                "version",
                "package_digest",
                "version_spec",
                "optional",
            },
            required={"kind", "artifact_id", "version", "package_digest", "optional"},
            field="ResolvedDependency",
        )
        return cls(
            kind=value.get("kind"),
            artifact_id=value.get("artifact_id"),
            version=value.get("version"),
            package_digest=value.get("package_digest"),
            version_spec=value.get("version_spec") or "",
            optional=value.get("optional") is True,
        )


@dataclass(frozen=True, slots=True)
class ProjectMemberLock:
    ref: str
    package_digest: str
    role: str
    exposure: str
    lifecycle: str
    relations: tuple[str, ...]

    def __post_init__(self) -> None:
        ref = _text(self.ref, field="project member ref")
        if not _COMPONENT_REF_RE.fullmatch(ref):
            raise ArtifactReleaseContractError("project member ref must address a skill or scenario")
        if self.role not in {"primary", "implementation", "supporting"}:
            raise ArtifactReleaseContractError("unsupported project member role")
        if self.exposure not in {"application", "project_only", "advanced"}:
            raise ArtifactReleaseContractError("unsupported project member exposure")
        if self.lifecycle not in {"bound", "shared"}:
            raise ArtifactReleaseContractError("unsupported project member lifecycle")
        relations = _unique_texts(self.relations, field="project member relation")
        if not relations or not set(relations).issubset(
            {"realizes", "presents", "evaluates", "uses"}
        ):
            raise ArtifactReleaseContractError("unsupported project member relation")
        object.__setattr__(self, "ref", ref)
        object.__setattr__(
            self,
            "package_digest",
            _digest(self.package_digest, field="project member package_digest"),
        )
        object.__setattr__(self, "relations", tuple(sorted(relations)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "package_digest": self.package_digest,
            "role": self.role,
            "exposure": self.exposure,
            "lifecycle": self.lifecycle,
            "relations": list(self.relations),
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ProjectMemberLock":
        _require_mapping_contract(
            value,
            schema=None,
            allowed={"ref", "package_digest", "role", "exposure", "lifecycle", "relations"},
            required={"ref", "package_digest", "role", "exposure", "lifecycle", "relations"},
            field="ProjectMemberLock",
        )
        relations = value.get("relations")
        if not isinstance(relations, list):
            raise ArtifactReleaseContractError("ProjectMemberLock relations must be a list")
        return cls(
            ref=value.get("ref"),
            package_digest=value.get("package_digest"),
            role=value.get("role"),
            exposure=value.get("exposure"),
            lifecycle=value.get("lifecycle"),
            relations=tuple(relations),
        )


@dataclass(frozen=True, slots=True)
class ProjectDependencyLock:
    project_ref: str
    version_spec: str
    release_digest: str

    def __post_init__(self) -> None:
        ref = _text(self.project_ref, field="project dependency ref")
        if not _PROJECT_REF_RE.fullmatch(ref):
            raise ArtifactReleaseContractError("project dependency ref must be project:<id>")
        object.__setattr__(self, "project_ref", ref)
        object.__setattr__(self, "version_spec", str(self.version_spec or "").strip())
        object.__setattr__(
            self,
            "release_digest",
            _digest(self.release_digest, field="project dependency release_digest"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_ref": self.project_ref,
            "version_spec": self.version_spec,
            "release_digest": self.release_digest,
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ProjectDependencyLock":
        _require_mapping_contract(
            value,
            schema=None,
            allowed={"project_ref", "version_spec", "release_digest"},
            required={"project_ref", "version_spec", "release_digest"},
            field="ProjectDependencyLock",
        )
        return cls(
            project_ref=value.get("project_ref"),
            version_spec=value.get("version_spec") or "",
            release_digest=value.get("release_digest"),
        )


@dataclass(frozen=True, slots=True)
class ProjectCompositionLock:
    project_definition_digest: str
    profiles: tuple[str, ...]
    members: tuple[ProjectMemberLock, ...]
    project_dependencies: tuple[ProjectDependencyLock, ...]
    entrypoints: tuple[Mapping[str, Any], ...]
    compatibility: Mapping[str, Any]
    lifecycle: Mapping[str, Any]
    permission_profile: Mapping[str, Any] | None = None
    application_roles: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "project_definition_digest",
            _digest(self.project_definition_digest, field="project_definition_digest"),
        )
        if not self.members:
            raise ArtifactReleaseContractError("ProjectCompositionLock requires members")
        member_refs = [item.ref for item in self.members]
        if len(member_refs) != len(set(member_refs)):
            raise ArtifactReleaseContractError("ProjectCompositionLock member refs must be unique")
        if len([item for item in self.members if item.role == "primary"]) != 1:
            raise ArtifactReleaseContractError("ProjectCompositionLock requires exactly one primary member")
        dependency_refs = [item.project_ref for item in self.project_dependencies]
        if len(dependency_refs) != len(set(dependency_refs)):
            raise ArtifactReleaseContractError(
                "ProjectCompositionLock project dependency refs must be unique"
            )
        if any(not isinstance(item, Mapping) for item in self.entrypoints):
            raise ArtifactReleaseContractError("ProjectCompositionLock entrypoints must be objects")
        if not isinstance(self.compatibility, Mapping) or not isinstance(self.lifecycle, Mapping):
            raise ArtifactReleaseContractError(
                "ProjectCompositionLock compatibility and lifecycle must be objects"
            )
        object.__setattr__(self, "profiles", tuple(sorted(_unique_texts(self.profiles, field="profile"))))
        object.__setattr__(self, "members", tuple(sorted(self.members, key=lambda item: item.ref)))
        object.__setattr__(
            self,
            "project_dependencies",
            tuple(sorted(self.project_dependencies, key=lambda item: item.project_ref)),
        )
        object.__setattr__(
            self,
            "entrypoints",
            tuple(sorted((dict(item) for item in self.entrypoints), key=lambda item: str(item.get("id") or ""))),
        )
        object.__setattr__(self, "compatibility", dict(self.compatibility))
        object.__setattr__(self, "lifecycle", dict(self.lifecycle))
        if self.permission_profile is not None and not isinstance(
            self.permission_profile, Mapping
        ):
            raise ArtifactReleaseContractError(
                "ProjectCompositionLock permission_profile must be an object"
            )
        if any(not isinstance(item, Mapping) for item in self.application_roles):
            raise ArtifactReleaseContractError(
                "ProjectCompositionLock application_roles must be objects"
            )
        object.__setattr__(
            self,
            "permission_profile",
            dict(self.permission_profile) if self.permission_profile is not None else None,
        )
        object.__setattr__(
            self,
            "application_roles",
            tuple(
                sorted(
                    (dict(item) for item in self.application_roles),
                    key=lambda item: str(item.get("id") or ""),
                )
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": PROJECT_COMPOSITION_LOCK_SCHEMA,
            "project_definition_digest": self.project_definition_digest,
            "profiles": list(self.profiles),
            "members": [item.to_dict() for item in self.members],
            "project_dependencies": [item.to_dict() for item in self.project_dependencies],
            "entrypoints": [dict(item) for item in self.entrypoints],
            "compatibility": dict(self.compatibility),
            "lifecycle": dict(self.lifecycle),
        }
        if self.permission_profile is not None:
            payload["permission_profile"] = dict(self.permission_profile)
            payload["application_roles"] = [
                dict(item) for item in self.application_roles
            ]
        return payload

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ProjectCompositionLock":
        required_fields = {
            "schema",
            "project_definition_digest",
            "profiles",
            "members",
            "project_dependencies",
            "entrypoints",
            "compatibility",
            "lifecycle",
        }
        fields = {
            *required_fields,
            "permission_profile",
            "application_roles",
        }
        _require_mapping_contract(
            value,
            schema=PROJECT_COMPOSITION_LOCK_SCHEMA,
            allowed=fields,
            required=required_fields,
            field="ProjectCompositionLock",
        )
        profiles = value.get("profiles")
        members = value.get("members")
        dependencies = value.get("project_dependencies")
        entrypoints = value.get("entrypoints")
        compatibility = value.get("compatibility")
        lifecycle = value.get("lifecycle")
        if not isinstance(profiles, list):
            raise ArtifactReleaseContractError("ProjectCompositionLock profiles must be a list")
        if not isinstance(members, list) or any(not isinstance(item, Mapping) for item in members):
            raise ArtifactReleaseContractError("ProjectCompositionLock members must be objects")
        if not isinstance(dependencies, list) or any(not isinstance(item, Mapping) for item in dependencies):
            raise ArtifactReleaseContractError(
                "ProjectCompositionLock project_dependencies must be objects"
            )
        if not isinstance(entrypoints, list) or any(not isinstance(item, Mapping) for item in entrypoints):
            raise ArtifactReleaseContractError("ProjectCompositionLock entrypoints must be objects")
        if not isinstance(compatibility, Mapping) or not isinstance(lifecycle, Mapping):
            raise ArtifactReleaseContractError(
                "ProjectCompositionLock compatibility and lifecycle must be objects"
            )
        return cls(
            project_definition_digest=value.get("project_definition_digest"),
            profiles=tuple(profiles),
            members=tuple(ProjectMemberLock.from_mapping(item) for item in members),
            project_dependencies=tuple(
                ProjectDependencyLock.from_mapping(item) for item in dependencies
            ),
            entrypoints=tuple(entrypoints),
            compatibility=dict(compatibility),
            lifecycle=dict(lifecycle),
            permission_profile=(
                dict(value["permission_profile"])
                if isinstance(value.get("permission_profile"), Mapping)
                else None
            ),
            application_roles=tuple(value.get("application_roles") or ()),
        )


@dataclass(frozen=True, slots=True)
class ProjectRelease:
    project_id: str
    version: str
    source_ref: ArtifactSourceRef
    components: tuple[ArtifactPackageRef, ...]
    resolved_dependencies: tuple[ResolvedDependency, ...] = ()
    permissions: tuple[str, ...] = ()
    migrations: tuple[Mapping[str, Any], ...] = ()
    validation_evidence: tuple[Mapping[str, Any], ...] = ()
    schema_locks: tuple[ArtifactContractLock, ...] = ()
    migration_locks: tuple[ArtifactContractLock, ...] = ()
    validation_evidence_refs: tuple[str, ...] = ()
    contract_locks_present: bool = True
    composition_lock: ProjectCompositionLock | None = None
    catalog: Mapping[str, Any] | None = None
    release_digest: str | None = None
    source_branch: str = "main"

    def __post_init__(self) -> None:
        from adaos.domain.release_source import validate_source_branch
        object.__setattr__(self, "source_branch", validate_source_branch(self.source_branch))
        object.__setattr__(self, "project_id", _artifact_id(self.project_id, field="project_id"))
        object.__setattr__(self, "version", _version(self.version))
        if not isinstance(self.source_ref, ArtifactSourceRef):
            raise ArtifactReleaseContractError("source_ref must be ArtifactSourceRef")
        if not self.components:
            raise ArtifactReleaseContractError("ProjectRelease requires at least one component")
        component_keys = [item.key for item in self.components]
        if len(component_keys) != len(set(component_keys)):
            raise ArtifactReleaseContractError("ProjectRelease component identities must be unique")
        dependency_keys = [item.key for item in self.resolved_dependencies]
        if len(dependency_keys) != len(set(dependency_keys)):
            raise ArtifactReleaseContractError("resolved dependency identities must be unique")
        object.__setattr__(self, "permissions", _unique_texts(self.permissions, field="permissions"))
        if any(not isinstance(item, Mapping) for item in self.migrations):
            raise ArtifactReleaseContractError("migrations must contain only objects")
        if any(not isinstance(item, Mapping) for item in self.validation_evidence):
            raise ArtifactReleaseContractError("validation_evidence must contain only objects")
        if any(not isinstance(item, ArtifactContractLock) for item in self.schema_locks):
            raise ArtifactReleaseContractError("schema_locks must contain ArtifactContractLock values")
        if any(not isinstance(item, ArtifactContractLock) for item in self.migration_locks):
            raise ArtifactReleaseContractError("migration_locks must contain ArtifactContractLock values")
        supplied_schema_locks = _unique_locks(self.schema_locks, field="schema")
        component_schema_locks = _unique_locks(
            (
                lock
                for component in self.components
                for lock in component.schema_locks
            ),
            field="component schema",
        )
        if supplied_schema_locks:
            supplied_by_id = {item.lock_id: item for item in supplied_schema_locks}
            for required_lock in component_schema_locks:
                if supplied_by_id.get(required_lock.lock_id) != required_lock:
                    raise ArtifactReleaseContractError(
                        "schema_locks do not include exact component schema content"
                    )
        object.__setattr__(
            self,
            "schema_locks",
            supplied_schema_locks or component_schema_locks,
        )
        if self.contract_locks_present:
            derived_migration_locks = tuple(
                ArtifactContractLock(
                    lock_id=str(item.get("id") or f"migration:{index}"),
                    digest=canonical_payload_digest(dict(item)),
                )
                for index, item in enumerate(self.migrations)
            )
            supplied_migration_locks = _unique_locks(self.migration_locks, field="migration")
            if supplied_migration_locks and supplied_migration_locks != _unique_locks(
                derived_migration_locks,
                field="migration",
            ):
                raise ArtifactReleaseContractError(
                    "migration_locks do not match canonical migration content"
                )
            object.__setattr__(
                self,
                "migration_locks",
                supplied_migration_locks or _unique_locks(derived_migration_locks, field="migration"),
            )
            derived_evidence_refs = tuple(
                sorted({canonical_payload_digest(dict(item)) for item in self.validation_evidence})
            )
            supplied_evidence_refs = tuple(
                sorted({_digest(item, field="validation_evidence_ref") for item in self.validation_evidence_refs})
            )
            if supplied_evidence_refs and supplied_evidence_refs != derived_evidence_refs:
                raise ArtifactReleaseContractError(
                    "validation_evidence_refs do not match canonical validation evidence"
                )
            object.__setattr__(
                self,
                "validation_evidence_refs",
                supplied_evidence_refs or derived_evidence_refs,
            )
        elif self.schema_locks or self.migration_locks or self.validation_evidence_refs:
            raise ArtifactReleaseContractError(
                "legacy ProjectRelease cannot carry partial contract locks"
            )
        if self.release_digest is not None:
            object.__setattr__(self, "release_digest", _digest(self.release_digest, field="release_digest"))
        object.__setattr__(self, "catalog", _project_catalog(self.catalog))
        if self.composition_lock is not None:
            if not isinstance(self.composition_lock, ProjectCompositionLock):
                raise ArtifactReleaseContractError(
                    "composition_lock must be ProjectCompositionLock"
                )
            component_digests = {item.key: item.digest for item in self.components}
            locked_digests = {
                item.ref: item.package_digest for item in self.composition_lock.members
            }
            if locked_digests != component_digests:
                raise ArtifactReleaseContractError(
                    "composition_lock members do not match exact ProjectRelease components"
                )

    def unsigned_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": PROJECT_RELEASE_SCHEMA,
            "project_id": self.project_id,
            "version": self.version,
            "source_ref": self.source_ref.to_dict(),
            "components": [item.to_dict() for item in sorted(self.components, key=lambda item: item.key)],
            "resolved_dependencies": [
                item.to_dict() for item in sorted(self.resolved_dependencies, key=lambda item: item.key)
            ],
            "permissions": sorted(self.permissions),
            "migrations": [dict(item) for item in self.migrations],
            "validation_evidence": [dict(item) for item in self.validation_evidence],
        }
        # Legacy main releases retain their exact content digest.
        if self.source_branch != "main":
            payload["source_branch"] = self.source_branch
        if self.contract_locks_present:
            payload.update(
                {
                    "schema_locks": [item.to_dict() for item in self.schema_locks],
                    "migration_locks": [item.to_dict() for item in self.migration_locks],
                    "validation_evidence_refs": list(self.validation_evidence_refs),
                }
            )
        if self.composition_lock is not None:
            payload["composition_lock"] = self.composition_lock.to_dict()
        if self.catalog is not None:
            payload["catalog"] = dict(self.catalog)
        return payload

    def computed_digest(self) -> str:
        return canonical_payload_digest(self.unsigned_dict())

    def seal(self) -> "ProjectRelease":
        digest = self.computed_digest()
        if self.release_digest and self.release_digest != digest:
            raise ArtifactReleaseContractError("release_digest does not match ProjectRelease content")
        return replace(self, release_digest=digest)

    def to_dict(self) -> dict[str, Any]:
        payload = self.unsigned_dict()
        payload["release_digest"] = self.release_digest or self.computed_digest()
        return payload

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ProjectRelease":
        _require_mapping_contract(
            value,
            schema=PROJECT_RELEASE_SCHEMA,
            allowed={
                "schema",
                "project_id",
                "version",
                "source_ref",
                "components",
                "resolved_dependencies",
                "permissions",
                "migrations",
                "validation_evidence",
                "schema_locks",
                "migration_locks",
                "validation_evidence_refs",
                "composition_lock",
                "catalog",
                "release_digest",
                "source_branch",
            },
            required={
                "schema",
                "project_id",
                "version",
                "source_ref",
                "components",
                "resolved_dependencies",
                "permissions",
                "migrations",
                "validation_evidence",
                "release_digest",
            },
            field="ProjectRelease",
        )
        source = value.get("source_ref")
        if not isinstance(source, Mapping):
            raise ArtifactReleaseContractError("source_ref must be an object")
        components = value.get("components")
        if not isinstance(components, list):
            raise ArtifactReleaseContractError("components must be a list")
        dependencies = value.get("resolved_dependencies") or []
        permissions = value.get("permissions")
        migrations = value.get("migrations")
        validation_evidence = value.get("validation_evidence")
        lock_fields = {"schema_locks", "migration_locks", "validation_evidence_refs"}
        present_lock_fields = lock_fields.intersection(value)
        if present_lock_fields and present_lock_fields != lock_fields:
            raise ArtifactReleaseContractError(
                "ProjectRelease contract lock fields must be supplied together"
            )
        raw_schema_locks = value.get("schema_locks") or []
        raw_migration_locks = value.get("migration_locks") or []
        raw_evidence_refs = value.get("validation_evidence_refs") or []
        raw_composition_lock = value.get("composition_lock")
        if "composition_lock" in value and not isinstance(raw_composition_lock, Mapping):
            raise ArtifactReleaseContractError("composition_lock must be an object")
        if "catalog" in value and not isinstance(value.get("catalog"), Mapping):
            raise ArtifactReleaseContractError("catalog must be an object")
        if not isinstance(dependencies, list):
            raise ArtifactReleaseContractError("resolved_dependencies must be a list")
        if not isinstance(permissions, list):
            raise ArtifactReleaseContractError("permissions must be a list")
        if not isinstance(migrations, list):
            raise ArtifactReleaseContractError("migrations must be a list")
        if not isinstance(validation_evidence, list):
            raise ArtifactReleaseContractError("validation_evidence must be a list")
        if not isinstance(raw_schema_locks, list) or any(
            not isinstance(item, Mapping) for item in raw_schema_locks
        ):
            raise ArtifactReleaseContractError("schema_locks must be a list of objects")
        if not isinstance(raw_migration_locks, list) or any(
            not isinstance(item, Mapping) for item in raw_migration_locks
        ):
            raise ArtifactReleaseContractError("migration_locks must be a list of objects")
        if not isinstance(raw_evidence_refs, list):
            raise ArtifactReleaseContractError("validation_evidence_refs must be a list")
        if any(not isinstance(item, Mapping) for item in components):
            raise ArtifactReleaseContractError("components must contain only objects")
        if any(not isinstance(item, Mapping) for item in dependencies):
            raise ArtifactReleaseContractError("resolved_dependencies must contain only objects")
        if any(not isinstance(item, Mapping) for item in migrations):
            raise ArtifactReleaseContractError("migrations must contain only objects")
        if any(not isinstance(item, Mapping) for item in validation_evidence):
            raise ArtifactReleaseContractError("validation_evidence must contain only objects")
        release = cls(
            project_id=value.get("project_id"),
            source_branch=value.get("source_branch", "main"),
            version=value.get("version"),
            source_ref=ArtifactSourceRef.from_mapping(source),
            components=tuple(
                ArtifactPackageRef.from_mapping(item)
                for item in components
                if isinstance(item, Mapping)
            ),
            resolved_dependencies=tuple(
                ResolvedDependency.from_mapping(item)
                for item in dependencies
                if isinstance(item, Mapping)
            ),
            permissions=tuple(permissions),
            migrations=tuple(migrations),
            validation_evidence=tuple(validation_evidence),
            schema_locks=tuple(
                ArtifactContractLock.from_mapping(item) for item in raw_schema_locks
            ),
            migration_locks=tuple(
                ArtifactContractLock.from_mapping(item) for item in raw_migration_locks
            ),
            validation_evidence_refs=tuple(raw_evidence_refs),
            contract_locks_present=present_lock_fields == lock_fields,
            composition_lock=(
                ProjectCompositionLock.from_mapping(raw_composition_lock)
                if isinstance(raw_composition_lock, Mapping)
                else None
            ),
            catalog=(
                dict(value["catalog"])
                if isinstance(value.get("catalog"), Mapping)
                else None
            ),
            release_digest=value.get("release_digest"),
        )
        return release.seal()


@dataclass(frozen=True, slots=True)
class WorkspaceSlot:
    slot_id: str
    project_id: str
    release: str
    release_digest: str
    audience: str | None = None
    data_mode: str | None = None
    data_ref: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "slot_id", _artifact_id(self.slot_id, field="slot_id"))
        object.__setattr__(self, "project_id", _artifact_id(self.project_id, field="project_id"))
        object.__setattr__(self, "release", _text(self.release, field="release"))
        object.__setattr__(self, "release_digest", _digest(self.release_digest, field="release_digest"))
        if self.audience is not None:
            object.__setattr__(self, "audience", _text(self.audience, field="audience"))
        if self.data_mode is not None:
            mode = _text(self.data_mode, field="data_mode")
            if mode not in {"empty", "mock", "snapshot", "read_only", "real"}:
                raise ArtifactReleaseContractError("unsupported Workspace slot data_mode")
            object.__setattr__(self, "data_mode", mode)
        if self.data_ref is not None:
            object.__setattr__(self, "data_ref", _text(self.data_ref, field="data_ref"))
        if self.data_mode in {"mock", "snapshot", "read_only", "real"} and not self.data_ref:
            raise ArtifactReleaseContractError(
                f"Workspace slot data_mode {self.data_mode} requires data_ref"
            )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "project_id": self.project_id,
            "release": self.release,
            "release_digest": self.release_digest,
        }
        if self.audience:
            payload["audience"] = self.audience
        if self.data_mode:
            payload["data_mode"] = self.data_mode
        if self.data_ref:
            payload["data_ref"] = self.data_ref
        return payload

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any], *, slot_id: str) -> "WorkspaceSlot":
        _require_mapping_contract(
            value,
            schema=None,
            allowed={
                "project_id",
                "release",
                "release_digest",
                "audience",
                "data_mode",
                "data_ref",
            },
            required={"project_id", "release", "release_digest"},
            field="WorkspaceSlot",
        )
        return cls(
            slot_id=slot_id,
            project_id=value.get("project_id"),
            release=value.get("release"),
            release_digest=value.get("release_digest"),
            audience=value.get("audience"),
            data_mode=value.get("data_mode"),
            data_ref=value.get("data_ref"),
        )


@dataclass(frozen=True, slots=True)
class DependencyBinding:
    consumer: str
    dependency: str
    package_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "consumer", _text(self.consumer, field="consumer"))
        object.__setattr__(self, "dependency", _text(self.dependency, field="dependency"))
        object.__setattr__(self, "package_digest", _digest(self.package_digest, field="package_digest"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "consumer": self.consumer,
            "dependency": self.dependency,
            "package_digest": self.package_digest,
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "DependencyBinding":
        _require_mapping_contract(
            value,
            schema=None,
            allowed={"consumer", "dependency", "package_digest"},
            required={"consumer", "dependency", "package_digest"},
            field="DependencyBinding",
        )
        return cls(
            consumer=value.get("consumer"),
            dependency=value.get("dependency"),
            package_digest=value.get("package_digest"),
        )


@dataclass(frozen=True, slots=True)
class WorkspaceLock:
    lock_revision: int
    updated_at: str
    slots: tuple[WorkspaceSlot, ...] = ()
    components: tuple[ArtifactPackageRef, ...] = ()
    bindings: tuple[DependencyBinding, ...] = ()
    previous_lock_revision: int | None = None
    cbs: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.lock_revision, int) or self.lock_revision < 1:
            raise ArtifactReleaseContractError("lock_revision must be a positive integer")
        object.__setattr__(self, "updated_at", _text(self.updated_at, field="updated_at"))
        if self.previous_lock_revision is not None:
            if self.previous_lock_revision < 1 or self.previous_lock_revision >= self.lock_revision:
                raise ArtifactReleaseContractError("previous_lock_revision must be positive and lower than lock_revision")
        slot_ids = [item.slot_id for item in self.slots]
        if len(slot_ids) != len(set(slot_ids)):
            raise ArtifactReleaseContractError("WorkspaceLock slot ids must be unique")
        component_keys = [item.key for item in self.components]
        if len(component_keys) != len(set(component_keys)):
            raise ArtifactReleaseContractError("WorkspaceLock supports one active package per artifact identity")
        materialization_targets = [
            item.materialization_path
            or (f"skills/{item.artifact_id}" if item.kind == "skill" else f"scenarios/{item.artifact_id}")
            for item in self.components
        ]
        if len(materialization_targets) != len(set(materialization_targets)):
            raise ArtifactReleaseContractError(
                "WorkspaceLock supports one active package per materialization target"
            )
        packages_by_key = {item.key: item for item in self.components}
        for binding in self.bindings:
            dependency = packages_by_key.get(binding.dependency)
            if dependency is None or dependency.digest != binding.package_digest:
                raise ArtifactReleaseContractError(
                    f"binding for {binding.consumer} references inactive package "
                    f"{binding.dependency}@{binding.package_digest}"
                )
        if self.cbs is not None:
            if not isinstance(self.cbs, Mapping):
                raise ArtifactReleaseContractError("WorkspaceLock cbs extension must be an object")
            cbs = dict(self.cbs)
            allowed = {
                "application_resolution_ref",
                "application_resolution_digest",
                "resolution_plan_ref",
                "resolution_plan_digest",
                "writer_protocol",
                "binding_instances",
                "state_spaces",
                "state_attachments",
                "evidence_set_digest",
            }
            required = allowed
            unknown = sorted(set(cbs) - allowed)
            missing = sorted(required - set(cbs))
            if unknown or missing:
                raise ArtifactReleaseContractError(
                    "WorkspaceLock cbs extension fields differ from v2 contract: "
                    f"unknown={unknown}, missing={missing}"
                )
            for field in (
                "application_resolution_digest",
                "resolution_plan_digest",
                "evidence_set_digest",
            ):
                cbs[field] = _digest(cbs.get(field), field=f"cbs.{field}")
            _text(cbs.get("application_resolution_ref"), field="cbs.application_resolution_ref")
            _text(cbs.get("resolution_plan_ref"), field="cbs.resolution_plan_ref")
            if cbs.get("writer_protocol") != "cbs-single-writer-v1":
                raise ArtifactReleaseContractError(
                    "WorkspaceLock cbs.writer_protocol must be cbs-single-writer-v1"
                )
            for field in ("binding_instances", "state_spaces", "state_attachments"):
                if not isinstance(cbs.get(field), list) or any(
                    not isinstance(item, Mapping) for item in cbs[field]
                ):
                    raise ArtifactReleaseContractError(f"cbs.{field} must be an array of objects")
                cbs[field] = [dict(item) for item in cbs[field]]
            object.__setattr__(self, "cbs", cbs)

    def project_slot_for_release(self, release_digest: str) -> WorkspaceSlot | None:
        """Find the unique native Project slot for an immutable release."""
        return self.project_slots_by_release({release_digest}).get(release_digest)

    def project_slots_by_release(self, releases: set[str] | None = None) -> dict[str, WorkspaceSlot | None]:
        """Address native Project slots by release. Ambiguous releases have no slot witness."""
        matches: dict[str, WorkspaceSlot | None] = {}
        for slot in self.slots:
            digest = slot.release_digest
            if slot.slot_id == slot.project_id and (releases is None or digest in releases):
                matches[digest] = None if digest in matches else slot
        return matches

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": WORKSPACE_LOCK_V2_SCHEMA if self.cbs is not None else WORKSPACE_LOCK_SCHEMA,
            "lock_revision": self.lock_revision,
            "updated_at": self.updated_at,
            "slots": {
                item.slot_id: item.to_dict()
                for item in sorted(self.slots, key=lambda value: value.slot_id)
            },
            "components": [item.to_dict() for item in sorted(self.components, key=lambda value: value.key)],
            "bindings": [
                item.to_dict()
                for item in sorted(self.bindings, key=lambda value: (value.consumer, value.dependency))
            ],
        }
        if self.previous_lock_revision is not None:
            payload["previous_lock_revision"] = self.previous_lock_revision
        if self.cbs is not None:
            payload["cbs"] = dict(self.cbs)
        payload["lock_digest"] = canonical_payload_digest(payload)
        return payload

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "WorkspaceLock":
        schema = value.get("schema")
        if schema not in {WORKSPACE_LOCK_SCHEMA, WORKSPACE_LOCK_V2_SCHEMA}:
            raise ArtifactReleaseContractError(f"unsupported WorkspaceLock schema: {schema!r}")
        v2 = schema == WORKSPACE_LOCK_V2_SCHEMA
        _require_mapping_contract(
            value,
            schema=schema,
            allowed={
                "schema",
                "lock_revision",
                "previous_lock_revision",
                "updated_at",
                "slots",
                "components",
                "bindings",
                "lock_digest",
                *(("cbs",) if v2 else ()),
            },
            required={
                "schema",
                "lock_revision",
                "updated_at",
                "slots",
                "components",
                "bindings",
                "lock_digest",
                *(("cbs",) if v2 else ()),
            },
            field="WorkspaceLock",
        )
        raw_slots = value.get("slots") or {}
        if not isinstance(raw_slots, Mapping):
            raise ArtifactReleaseContractError("WorkspaceLock slots must be an object")
        raw_components = value.get("components") or []
        raw_bindings = value.get("bindings") or []
        if not isinstance(raw_components, list) or not isinstance(raw_bindings, list):
            raise ArtifactReleaseContractError("WorkspaceLock components and bindings must be lists")
        if any(not isinstance(item, Mapping) for item in raw_slots.values()):
            raise ArtifactReleaseContractError("WorkspaceLock slots must contain only objects")
        if any(not isinstance(item, Mapping) for item in raw_components):
            raise ArtifactReleaseContractError("WorkspaceLock components must contain only objects")
        if any(not isinstance(item, Mapping) for item in raw_bindings):
            raise ArtifactReleaseContractError("WorkspaceLock bindings must contain only objects")
        lock = cls(
            lock_revision=value.get("lock_revision"),
            previous_lock_revision=value.get("previous_lock_revision"),
            updated_at=value.get("updated_at"),
            slots=tuple(
                WorkspaceSlot.from_mapping(item, slot_id=str(slot_id))
                for slot_id, item in raw_slots.items()
                if isinstance(item, Mapping)
            ),
            components=tuple(
                ArtifactPackageRef.from_mapping(item)
                for item in raw_components
                if isinstance(item, Mapping)
            ),
            bindings=tuple(
                DependencyBinding.from_mapping(item)
                for item in raw_bindings
                if isinstance(item, Mapping)
            ),
            cbs=dict(value["cbs"]) if v2 and isinstance(value.get("cbs"), Mapping) else None,
        )
        expected = value.get("lock_digest")
        if expected is not None and _digest(expected, field="lock_digest") != lock.to_dict()["lock_digest"]:
            raise ArtifactReleaseContractError("lock_digest does not match WorkspaceLock content")
        return lock


@dataclass(frozen=True, slots=True)
class StableSubscription:
    project_id: str
    channel: str = "stable"
    policy: SubscriptionPolicy = "notify"
    installed_release: str | None = None
    installed_digest: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "project_id", _artifact_id(self.project_id, field="project_id"))
        object.__setattr__(self, "channel", _artifact_id(self.channel, field="channel"))
        if self.policy not in {"notify", "pinned"}:
            raise ArtifactReleaseContractError("subscription policy must be notify or pinned")
        if self.installed_release is not None:
            object.__setattr__(self, "installed_release", _text(self.installed_release, field="installed_release"))
        if self.installed_digest is not None:
            object.__setattr__(self, "installed_digest", _digest(self.installed_digest, field="installed_digest"))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": SUBSCRIPTION_SCHEMA,
            "project_id": self.project_id,
            "channel": self.channel,
            "policy": self.policy,
        }
        if self.installed_release:
            payload["installed_release"] = self.installed_release
        if self.installed_digest:
            payload["installed_digest"] = self.installed_digest
        return payload

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "StableSubscription":
        _require_mapping_contract(
            value,
            schema=SUBSCRIPTION_SCHEMA,
            allowed={
                "schema",
                "project_id",
                "channel",
                "policy",
                "installed_release",
                "installed_digest",
            },
            required={"schema", "project_id", "channel", "policy"},
            field="StableSubscription",
        )
        return cls(
            project_id=value.get("project_id"),
            channel=value.get("channel") or "stable",
            policy=value.get("policy") or "notify",
            installed_release=value.get("installed_release"),
            installed_digest=value.get("installed_digest"),
        )


__all__ = [
    "ArtifactContractLock",
    "ArtifactKind",
    "ArtifactPackageRef",
    "ArtifactReleaseContractError",
    "ArtifactSourceRef",
    "DependencyBinding",
    "PACKAGE_REF_SCHEMA",
    "PROJECT_REF_SCHEMA",
    "PROJECT_COMPOSITION_LOCK_SCHEMA",
    "PROJECT_RELEASE_SCHEMA",
    "ProjectRef",
    "ProjectCompositionLock",
    "ProjectDependencyLock",
    "ProjectMemberLock",
    "ProjectRelease",
    "ResolvedDependency",
    "SOURCE_REF_SCHEMA",
    "SUBSCRIPTION_SCHEMA",
    "StableSubscription",
    "SubscriptionPolicy",
    "WORKSPACE_LOCK_SCHEMA",
    "WORKSPACE_LOCK_V2_SCHEMA",
    "WorkspaceLock",
    "WorkspaceSlot",
    "WorkflowAdapterLock",
    "canonical_json_bytes",
    "canonical_payload_digest",
    "sha256_digest",
]
