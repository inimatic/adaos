"""Content-addressed local cache for portable CBS records."""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, TypeVar

from packaging.version import Version

from adaos.domain.capability_binding_state import (
    BINDING_DEFINITION_SCHEMA,
    BINDING_DELIVERY_SCHEMA,
    CAPABILITY_CONTRACT_SCHEMA,
    BindingDefinition,
    BindingDelivery,
    CanonicalRecord,
    CapabilityContract,
    version_satisfies,
)
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock


class PortableContractConflict(ValueError):
    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {"schema": "adaos.portable_contract.identity_conflict.v1",
                "message": str(self), **self.details}


RecordT = TypeVar("RecordT", bound=CanonicalRecord)


def portable_record_identity(record: CanonicalRecord) -> tuple[str, str]:
    """Return the stable identity and immutable revision of a portable record.

    The same identity rule is used by the node-local cache and the shared
    semantic registry.  Keeping it public prevents the two indexes from
    silently accepting different meanings for the same record.
    """

    value = record.to_dict()
    # Delivery is package-specific metadata for an otherwise stable binding
    # definition.  It contains ``binding_definition_ref`` too, so it must be
    # classified before the generic portable-record fields below.  Otherwise
    # every delivery is incorrectly indexed as ``<binding>@1`` and relocating
    # the same implementation to another package looks like a semantic
    # BindingDefinition mutation.
    if value.get("schema") == "adaos.binding.delivery.v1":
        package = value["package"]
        return (
            f"{value['binding_definition_ref']}@{value['binding_definition_digest']}",
            str(package["digest"]),
        )
    # Prefer the record's own stable identity over references to records it
    # depends on.  BindingDefinition, for example, contains capability_ref but
    # must never collide with the CapabilityContract it realizes.
    for field in (
        "binding_definition_ref",
        "claim_ref",
        "profile_ref",
        "requirement_ref",
        "state_contract_ref",
        "capability_ref",
    ):
        if field in value:
            suffix = str(value.get("version") or value.get("claim_kind") or "1")
            return str(value[field]), suffix
    raise PortableContractConflict(f"unsupported portable record: {value.get('schema')}")


def _key(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class PortableContractCatalog:
    root: Path

    @property
    def records_root(self) -> Path:
        return Path(self.root) / "records"

    @property
    def index_path(self) -> Path:
        return Path(self.root) / "index.json"

    @property
    def writer_lock_path(self) -> Path:
        return Path(self.root) / ".catalog.lock"

    def put(self, record: CanonicalRecord) -> Path:
        return self.put_many((record,))[record.digest]

    def validate_many(self, records: Iterable[CanonicalRecord]) -> None:
        """Check a proposed batch against the last committed index without importing it."""
        self._index_batch(records, commit=False)

    def put_many(
        self, records: Iterable[CanonicalRecord]
    ) -> dict[str, Path]:
        """Verify and index a portable record set with one index commit.

        Registry synchronization commonly imports the complete immutable
        semantic index. Rewriting the growing local index once per record
        turns an otherwise idempotent import into quadratic write
        amplification. Validate the whole batch before writing any new record,
        then commit the index exactly once. Orphan record files remain harmless
        if the final atomic index replacement itself fails.
        """

        return self._index_batch(records, commit=True)

    def _index_batch(
        self, records: Iterable[CanonicalRecord], *, commit: bool
    ) -> dict[str, Path]:
        batch = tuple(records)
        if not batch:
            return {}
        paths: dict[str, Path] = {}
        # Index replacement is atomic and record files are immutable. Writers
        # always recheck under the lock even after a successful read-only check.
        with mutation_lock(self.writer_lock_path) if commit else nullcontext():
            index = self._read_index()
            pending: dict[Path, dict[str, Any]] = {}
            for record in batch:
                payload = record.to_dict()
                identity, revision = portable_record_identity(record)
                digest = record.digest
                token = digest.removeprefix("sha256:")
                path = self.records_root / token[:2] / f"{token}.json"
                identity_key = f"{identity}@{revision}"
                previous = index["identities"].get(identity_key)
                if previous is not None and previous != digest:
                    previous_token = previous.removeprefix("sha256:")
                    previous_path = self.records_root / previous_token[:2] / f"{previous_token}.json"
                    existing = pending.get(previous_path) or self.load_mapping(previous)
                    raise PortableContractConflict(
                        "portable identity already has different content: "
                        f"{identity_key}",
                        details={
                            "identity": identity, "revision": revision,
                            "existing_digest": previous, "incoming_digest": digest,
                            "different_fields": sorted(key for key in set(existing) | set(payload)
                                if key != "contract_digest" and existing.get(key) != payload.get(key)),
                            "existing_operations": [item.get("operation_id") for item in existing.get("operations", [])],
                            "incoming_operations": [item.get("operation_id") for item in payload.get("operations", [])],
                            "recovery": {
                                "action": "publish_distinct_contract_identity",
                                "alternatives": ["reuse_exact_installed_contract", "publish_new_contract_version"],
                                "preserves_installed_contract": True,
                                "requires_source_change": True,
                            },
                        },
                    )
                if path.is_file():
                    existing = json.loads(path.read_text(encoding="utf-8"))
                    if existing != payload:
                        raise PortableContractConflict(
                            f"digest collision for {digest}"
                        )
                else:
                    previous_payload = pending.get(path)
                    if previous_payload is not None and previous_payload != payload:
                        raise PortableContractConflict(
                            f"digest collision for {digest}"
                        )
                    pending[path] = payload
                index["identities"][identity_key] = digest
                index["records"][digest] = {
                    "schema": payload["schema"],
                    "identity": identity,
                    "revision": revision,
                    "path": path.relative_to(Path(self.root)).as_posix(),
                }
                paths[digest] = path
            if commit:
                for path, payload in pending.items():
                    atomic_write_json(path, payload)
                atomic_write_json(self.index_path, index)
        return paths

    def load(self, digest: str, model: type[RecordT]) -> RecordT:
        index = self._read_index()
        entry = index["records"].get(str(digest))
        if not isinstance(entry, Mapping):
            raise KeyError(digest)
        relative = Path(str(entry.get("path") or ""))
        path = (Path(self.root) / relative).resolve()
        root = Path(self.root).resolve()
        if root != path and root not in path.parents:
            raise PortableContractConflict("portable catalog index escapes its root")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, Mapping):
            raise PortableContractConflict("portable catalog record must be an object")
        result = model.from_mapping(value)
        if result.digest != digest:
            raise PortableContractConflict("portable catalog record digest mismatch")
        return result

    def load_committed_reference(self, digest: str, model: type[RecordT]) -> RecordT:
        """Hydrate the exact immutable body named by a committed owner record.

        Unlike discovery, this does not establish catalog membership or
        permission from a digest. The caller must already have an exact
        reference from an independently verified admission/activation.
        No unrelated portable inventory is read on that path.
        """
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise PortableContractConflict("invalid portable content address")
        token = digest.removeprefix("sha256:")
        root = self.records_root.resolve()
        path = (root / token[:2] / f"{token}.json").resolve()
        if root not in path.parents:
            raise PortableContractConflict("portable content address escapes its root")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, Mapping):
            raise PortableContractConflict("portable catalog record must be an object")
        result = model.from_mapping(value)
        if result.digest != digest:
            raise PortableContractConflict("portable catalog record digest mismatch")
        return result

    def load_mapping(self, digest: str) -> dict[str, Any]:
        """Load one verified canonical payload without guessing its model."""

        index = self._read_index()
        entry = index["records"].get(str(digest))
        if not isinstance(entry, Mapping):
            raise KeyError(digest)
        relative = Path(str(entry.get("path") or ""))
        path = (Path(self.root) / relative).resolve()
        root = Path(self.root).resolve()
        if root != path and root not in path.parents:
            raise PortableContractConflict("portable catalog index escapes its root")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, Mapping):
            raise PortableContractConflict("portable catalog record must be an object")
        return dict(value)

    def matching_capabilities(
        self, capability_ref: str, contract_range: str
    ) -> tuple[CapabilityContract, ...]:
        """Return verified installed contracts satisfying one semantic requirement.

        The portable catalog is the authority for an identity already installed on
        this node.  Authoring callers need the canonical content, not merely the
        identity, otherwise a generated provider can accidentally redefine the
        same version with different schemas and fail only during admission.
        """

        matches: list[CapabilityContract] = []
        index = self._read_index()
        for digest, raw_entry in index["records"].items():
            if not isinstance(raw_entry, Mapping):
                continue
            if raw_entry.get("schema") != CAPABILITY_CONTRACT_SCHEMA:
                continue
            if str(raw_entry.get("identity") or "") != str(capability_ref):
                continue
            version = str(raw_entry.get("revision") or "")
            if not version_satisfies(version, contract_range):
                continue
            matches.append(self.load(str(digest), CapabilityContract))
        return tuple(
            sorted(matches, key=lambda item: Version(item.version), reverse=True)
        )

    def matching_bindings(
        self, capability_ref: str, capability_version: str
    ) -> tuple[BindingDefinition, ...]:
        """Return portable binding semantics for one exact contract identity."""

        matches: list[BindingDefinition] = []
        index = self._read_index()
        for digest, raw_entry in index["records"].items():
            if (
                not isinstance(raw_entry, Mapping)
                or raw_entry.get("schema") != BINDING_DEFINITION_SCHEMA
            ):
                continue
            binding = self.load(str(digest), BindingDefinition)
            value = binding.to_dict()
            if (
                binding.capability_ref == str(capability_ref)
                and value.get("capability_version") == str(capability_version)
            ):
                matches.append(binding)
        return tuple(
            sorted(
                matches,
                key=lambda item: (
                    Version(str(item.to_dict()["version"])),
                    item.binding_definition_ref,
                ),
                reverse=True,
            )
        )

    def deliveries_for_binding(
        self, binding_definition_digest: str
    ) -> tuple[BindingDelivery, ...]:
        """Return package-specific deliveries for an installed binding digest."""

        matches: list[BindingDelivery] = []
        index = self._read_index()
        for digest, raw_entry in index["records"].items():
            if (
                not isinstance(raw_entry, Mapping)
                or raw_entry.get("schema") != BINDING_DELIVERY_SCHEMA
            ):
                continue
            delivery = self.load(str(digest), BindingDelivery)
            if delivery.binding_definition_digest == str(binding_definition_digest):
                matches.append(delivery)
        return tuple(
            sorted(
                matches,
                key=lambda item: (
                    str(item.to_dict()["package"].get("version") or ""),
                    item.package_digest,
                ),
                reverse=True,
            )
        )

    def _read_index(self) -> dict[str, Any]:
        if not self.index_path.is_file():
            return {
                "schema": "adaos.portable_contract_catalog.v1",
                "identities": {},
                "records": {},
            }
        value = json.loads(self.index_path.read_text(encoding="utf-8"))
        if not isinstance(value, Mapping):
            raise PortableContractConflict("portable catalog index must be an object")
        if value.get("schema") != "adaos.portable_contract_catalog.v1":
            raise PortableContractConflict("unsupported portable catalog schema")
        identities = value.get("identities")
        records = value.get("records")
        if not isinstance(identities, Mapping) or not isinstance(records, Mapping):
            raise PortableContractConflict("portable catalog index is malformed")
        return {
            "schema": "adaos.portable_contract_catalog.v1",
            "identities": dict(identities),
            "records": dict(records),
        }
