from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from adaos.domain.application import Application, ApplicationRelease
from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest, sha256_digest
from adaos.services.artifact_pipeline.channels import ChannelError, ChannelPointer
from adaos.services.artifact_pipeline.storage import atomic_write_bytes, atomic_write_json, mutation_lock

from .federated_components import public_component_summary_matches_packages, valid_public_component_summary
from .federated_permission_profile import valid_public_permission_profile_summary, valid_public_role_impact_summary


METADATA_SCHEMA = "adaos.application.trusted_metadata.v1"
PUBLIC_CATALOG_CHANNELS = ("stable", "prerelease")
_ROLES = ("root", "targets", "snapshot", "freshness")
_PUBLISHER_REF = re.compile(r"subnet:[a-z0-9][a-z0-9_.-]{0,127}")
_BUNDLE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class TrustedMetadataError(RuntimeError):
    pass


def _publisher_scope(value: Any) -> str | None:
    if value is not None and (not isinstance(value, str) or not _PUBLISHER_REF.fullmatch(value)):
        raise TrustedMetadataError("metadata publisher scope is invalid")
    return value


def _time(value: str, *, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError as exc:
        raise TrustedMetadataError(f"{field} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise TrustedMetadataError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _confirmed_channel_pointers(
    targets: Iterable[Mapping[str, Any]], publisher_ref: str | None,
) -> Mapping[tuple[str, str], tuple[ChannelPointer, ...]]:
    indexed = {}
    addresses = set()
    for target in targets:
        if "channel_pointers" not in target:
            continue
        raw = target["channel_pointers"]
        application_id = target.get("application_id")
        digest = target.get("release_digest")
        if (publisher_ref is None or target.get("publisher_ref") != publisher_ref or target.get("visibility") != "public"
                or not isinstance(application_id, str) or not application_id
                or not isinstance(digest, str) or not _BUNDLE_DIGEST.fullmatch(digest)
                or not isinstance(raw, list) or not 1 <= len(raw) <= len(PUBLIC_CATALOG_CHANNELS)):
            raise TrustedMetadataError("confirmed channel pointers require a publisher-scoped public release")
        pointers = []
        for value in raw:
            if not isinstance(value, Mapping):
                raise TrustedMetadataError("invalid confirmed channel pointer")
            try:
                pointer = ChannelPointer.from_mapping(value)
            except (ChannelError, TypeError, ValueError) as exc:
                raise TrustedMetadataError("invalid confirmed channel pointer") from exc
            if (pointer.to_dict() != value or pointer.channel not in PUBLIC_CATALOG_CHANNELS
                    or pointer.project_id != target.get("legacy_project_id")
                    or pointer.release != f"{pointer.project_id}@{target.get('version')}"
                    or pointer.release_digest != digest):
                raise TrustedMetadataError("confirmed channel pointer differs from the signed release")
            address = (application_id, pointer.channel)
            if address in addresses:
                raise TrustedMetadataError("signed catalog has multiple pointers for one Application channel")
            addresses.add(address)
            pointers.append(pointer)
        ordered = tuple(sorted(pointers, key=lambda pointer: pointer.channel))
        if target.get("channels") != [pointer.channel for pointer in ordered]:
            raise TrustedMetadataError("confirmed pointers differ from declared channel membership")
        if (application_id, digest) in indexed:
            raise TrustedMetadataError("signed catalog has multiple pointer targets for one Application release")
        indexed[application_id, digest] = ordered
    return MappingProxyType(indexed)


def _validate_public_permission_summaries(targets: Iterable[Mapping[str, Any]], publisher_ref: str | None) -> None:
    for target in targets:
        if "permission_profile_summary" in target and (
            publisher_ref is None or target.get("publisher_ref") != publisher_ref or target.get("visibility") != "public"
            or not valid_public_permission_profile_summary(target["permission_profile_summary"])
        ):
            raise TrustedMetadataError("invalid publisher-scoped public permission profile summary")
        if "role_impact_summary" in target and not valid_public_role_impact_summary(
            target["role_impact_summary"], target.get("permission_profile_summary"),
        ):
            raise TrustedMetadataError("invalid publisher-scoped public role impact summary")


def _validate_public_component_summaries(targets: Iterable[Mapping[str, Any]], publisher_ref: str | None) -> None:
    for target in targets:
        if "component_summary" not in target:
            continue
        summary = target["component_summary"]
        if (publisher_ref is None or target.get("publisher_ref") != publisher_ref or target.get("visibility") != "public"
                or not valid_public_component_summary(summary)
                or not public_component_summary_matches_packages(summary, target.get("packages"))):
            raise TrustedMetadataError("invalid publisher-scoped public component summary")


@dataclass(frozen=True, slots=True)
class MetadataSigner:
    role: str
    private_key: Ed25519PrivateKey

    def __post_init__(self) -> None:
        if self.role not in _ROLES:
            raise TrustedMetadataError(f"unsupported metadata role: {self.role}")

    @classmethod
    def generate(cls, role: str) -> "MetadataSigner":
        return cls(role=role, private_key=Ed25519PrivateKey.generate())

    @classmethod
    def load_or_create(cls, root: Path, role: str) -> "MetadataSigner":
        path = Path(root).expanduser().resolve() / f"{role}.ed25519"
        with mutation_lock(path.with_suffix(".lock"), timeout_s=30.0):
            if path.is_file():
                raw = path.read_bytes()
                if len(raw) != 32:
                    raise TrustedMetadataError(f"{role} metadata private key is corrupt")
                return cls(role, Ed25519PrivateKey.from_private_bytes(raw))
            signer = cls.generate(role)
            raw = signer.private_key.private_bytes(
                serialization.Encoding.Raw,
                serialization.PrivateFormat.Raw,
                serialization.NoEncryption(),
            )
            atomic_write_bytes(path, raw)
            try:
                path.chmod(0o600)
            except OSError:
                pass
            return signer

    @property
    def public_bytes(self) -> bytes:
        return self.private_key.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )

    @property
    def key_id(self) -> str:
        return sha256_digest(self.public_bytes)

    def public_record(self) -> dict[str, Any]:
        return {
            "key_id": self.key_id,
            "algorithm": "ed25519",
            "purpose": f"application_metadata_{self.role}",
            "public_key_b64": base64.b64encode(self.public_bytes).decode("ascii"),
        }

    def signature(self, signed: Mapping[str, Any]) -> dict[str, str]:
        signature = self.private_key.sign(canonical_json_bytes(dict(signed)))
        return {"key_id": self.key_id, "signature_b64": base64.b64encode(signature).decode("ascii")}


def _envelope(role: str, signed: Mapping[str, Any], signers: Iterable[MetadataSigner]) -> dict[str, Any]:
    selected = tuple(signers)
    if not selected or any(signer.role != role for signer in selected):
        raise TrustedMetadataError(f"{role} metadata requires role-scoped signers")
    payload = dict(signed)
    return {
        "schema": METADATA_SCHEMA,
        "role": role,
        "signed": payload,
        "signatures": [signer.signature(payload) for signer in selected],
    }


class TrustedMetadataAuthority:
    """Produces one internally consistent TUF-like Application metadata generation."""

    def __init__(self, root: Path, *, signers: Mapping[str, MetadataSigner] | None = None,
                 publisher_ref: str | None = None) -> None:
        self.publisher_ref = _publisher_scope(publisher_ref)
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.root / ".mutation.lock"
        self.signers = dict(signers or {
            role: MetadataSigner.load_or_create(self.root / "private", role) for role in _ROLES
        })
        if set(self.signers) != set(_ROLES) or any(self.signers[role].role != role for role in _ROLES):
            raise TrustedMetadataError("metadata authority requires one signer for every role")

    def _index(self) -> dict[str, Any]:
        path = self.root / "index.json"
        if not path.is_file():
            return {"schema": "adaos.application.metadata_index.v1", "generation": 0, "versions": {role: 0 for role in _ROLES}}
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema") != "adaos.application.metadata_index.v1":
            raise TrustedMetadataError("metadata index is corrupt")
        return payload

    def rotate_keys(
        self,
        signers: Mapping[str, MetadataSigner],
        *,
        now: datetime | None = None,
        root_days: int = 365,
    ) -> dict[str, Any]:
        replacement = dict(signers)
        if set(replacement) != set(_ROLES) or any(replacement[role].role != role for role in _ROLES):
            raise TrustedMetadataError("metadata key rotation requires one signer for every role")
        observed = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            current = self.current()["root"]
            if (current.get("signed") or {}).get("publisher_ref") != self.publisher_ref:
                raise TrustedMetadataError("metadata authority belongs to another publisher scope")
            current_version = int((current.get("signed") or {}).get("version") or 0)
            root_signed = {
                "version": current_version + 1,
                "expires_at": _iso(observed + timedelta(days=root_days)),
                "consistent_snapshot": True,
                "keys": {replacement[role].key_id: replacement[role].public_record() for role in _ROLES},
                "roles": {role: {"key_ids": [replacement[role].key_id], "threshold": 1} for role in _ROLES},
            }
            if self.publisher_ref is not None:
                root_signed["publisher_ref"] = self.publisher_ref
            root_signers = [self.signers["root"]]
            if replacement["root"].key_id != self.signers["root"].key_id:
                root_signers.append(replacement["root"])
            pending = _envelope("root", root_signed, root_signers)
            atomic_write_json(self.root / "pending-root.json", pending)
            self.signers = replacement
            return pending

    @staticmethod
    def release_target(
        application: Application,
        release: ApplicationRelease,
        *,
        channels: Iterable[str],
        package_sizes: Mapping[str, int],
        attestation_set_digest: str,
        status: str = "active",
        addressed_report_ids: Iterable[str] = (),
    ) -> dict[str, Any]:
        if status not in {"active", "yanked", "revoked"}:
            raise TrustedMetadataError("release target status is invalid")
        packages = []
        for package in sorted(release.project_release.components, key=lambda item: item.key):
            size = int(package_sizes.get(package.digest, -1))
            if size < 0:
                raise TrustedMetadataError(f"package size is missing for {package.digest}")
            packages.append({"component_ref": package.key, "digest": package.digest, "size": size})
        return {
            "application_id": application.application_id,
            "legacy_project_id": application.legacy_project_id,
            "publisher_ref": application.publisher_ref,
            "publisher_key_id": application.publisher["release_key_fingerprint"],
            "release_digest": release.release_digest,
            "version": release.project_release.version,
            "channels": sorted(set(channels)),
            "visibility": application.visibility,
            "packages": packages,
            "attestation_set_digest": attestation_set_digest,
            "provenance_refs": list(release.provenance_refs),
            "addressed_report_ids": sorted(set(addressed_report_ids)),
            "status": status,
        }

    def publish(
        self,
        targets: Iterable[Mapping[str, Any]],
        *,
        now: datetime | None = None,
        revoked_publisher_keys: Iterable[str] = (),
        emergency_disabled_applications: Iterable[str] = (),
        root_days: int = 365,
        targets_days: int = 30,
        freshness_hours: int = 24,
    ) -> dict[str, Any]:
        observed = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            index = self._index()
            previous_versions = index.get("versions") or {}
            pending_root_path = self.root / "pending-root.json"
            pending_root = (
                json.loads(pending_root_path.read_text(encoding="utf-8"))
                if pending_root_path.is_file()
                else None
            )
            versions = {
                "root": (
                    int((pending_root.get("signed") or {}).get("version") or 0)
                    if isinstance(pending_root, Mapping)
                    else max(1, int(previous_versions.get("root") or 0))
                ),
                "targets": int(previous_versions.get("targets") or 0) + 1,
                "snapshot": int(previous_versions.get("snapshot") or 0) + 1,
                "freshness": int(previous_versions.get("freshness") or 0) + 1,
            }
            if isinstance(pending_root, Mapping):
                root_envelope = dict(pending_root)
            elif int(index.get("generation") or 0) > 0:
                root_envelope = self.current()["root"]
            else:
                root_signed = {
                    "version": versions["root"],
                    "expires_at": _iso(observed + timedelta(days=root_days)),
                    "consistent_snapshot": True,
                    "keys": {self.signers[role].key_id: self.signers[role].public_record() for role in _ROLES},
                    "roles": {role: {"key_ids": [self.signers[role].key_id], "threshold": 1} for role in _ROLES},
                }
                if self.publisher_ref is not None:
                    root_signed["publisher_ref"] = self.publisher_ref
                root_envelope = _envelope("root", root_signed, (self.signers["root"],))
            ordered_targets = sorted((dict(item) for item in targets), key=lambda item: (str(item.get("application_id")), str(item.get("release_digest"))))
            signed_root = root_envelope.get("signed") or {}
            if signed_root.get("publisher_ref") != self.publisher_ref:
                raise TrustedMetadataError("metadata authority belongs to another publisher scope")
            if observed >= _time(signed_root.get("expires_at"), field="root.expires_at"):
                raise TrustedMetadataError("metadata root is expired")
            if self.publisher_ref is not None and any(item.get("publisher_ref") != self.publisher_ref for item in ordered_targets):
                raise TrustedMetadataError("metadata target belongs to another publisher scope")
            _confirmed_channel_pointers(ordered_targets, self.publisher_ref)
            _validate_public_permission_summaries(ordered_targets, self.publisher_ref)
            _validate_public_component_summaries(ordered_targets, self.publisher_ref)
            targets_signed = {
                "version": versions["targets"],
                "expires_at": _iso(observed + timedelta(days=targets_days)),
                "targets": ordered_targets,
                "revoked_publisher_keys": sorted(set(revoked_publisher_keys)),
                "emergency_disabled_applications": sorted(set(emergency_disabled_applications)),
            }
            targets_envelope = _envelope("targets", targets_signed, (self.signers["targets"],))
            snapshot_signed = {
                "version": versions["snapshot"],
                "expires_at": _iso(observed + timedelta(hours=freshness_hours * 2)),
                "meta": {
                    "root": {"version": versions["root"], "digest": canonical_payload_digest(root_envelope)},
                    "targets": {"version": versions["targets"], "digest": canonical_payload_digest(targets_envelope)},
                },
            }
            snapshot_envelope = _envelope("snapshot", snapshot_signed, (self.signers["snapshot"],))
            freshness_signed = {
                "version": versions["freshness"],
                "expires_at": _iso(observed + timedelta(hours=freshness_hours)),
                "snapshot": {"version": versions["snapshot"], "digest": canonical_payload_digest(snapshot_envelope)},
            }
            freshness_envelope = _envelope("freshness", freshness_signed, (self.signers["freshness"],))
            bundle = {
                "schema": "adaos.application.metadata_bundle.v1",
                "generation": int(index.get("generation") or 0) + 1,
                "root": root_envelope,
                "targets": targets_envelope,
                "snapshot": snapshot_envelope,
                "freshness": freshness_envelope,
            }
            generation_root = self.root / "generations" / str(bundle["generation"])
            for role in _ROLES:
                atomic_write_json(generation_root / f"{role}.json", bundle[role])
            atomic_write_json(generation_root / "bundle.json", bundle)
            atomic_write_json(
                self.root / "index.json",
                {
                    "schema": "adaos.application.metadata_index.v1",
                    "generation": bundle["generation"],
                    "versions": versions,
                    "bundle_digest": canonical_payload_digest(bundle),
                    "updated_at": _iso(observed),
                },
            )
            if pending_root_path.is_file():
                pending_root_path.unlink()
            return bundle

    def current(self) -> dict[str, Any]:
        index = self._index()
        generation = int(index.get("generation") or 0)
        if generation < 1:
            raise FileNotFoundError("trusted Application metadata is not published")
        payload = json.loads((self.root / "generations" / str(generation) / "bundle.json").read_text(encoding="utf-8"))
        if canonical_payload_digest(payload) != index.get("bundle_digest"):
            raise TrustedMetadataError("current metadata bundle digest mismatch")
        return payload

    def published_generation(self, generation: int) -> dict[str, Any]:
        """Read an already published generation for exact-base exchange."""
        with mutation_lock(self.lock_path, timeout_s=30.0):
            index = self._index()
            current = int(index.get("generation") or 0)
            if type(generation) is not int or not 1 <= generation <= current:
                raise TrustedMetadataError("requested Application metadata generation is not published")
            payload = json.loads((self.root / "generations" / str(generation) / "bundle.json").read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("generation") != generation:
                raise TrustedMetadataError("published Application metadata generation does not match its address")
            if generation == current and canonical_payload_digest(payload) != index.get("bundle_digest"):
                raise TrustedMetadataError("current metadata bundle digest mismatch")
            return payload


@dataclass(frozen=True, slots=True)
class VerifiedApplicationTargets:
    bundle_digest: str
    observed_at: datetime
    expires_at: datetime
    targets: tuple[Mapping[str, Any], ...]
    revoked_publisher_keys: frozenset[str]
    disabled_applications: frozenset[str]
    channel_pointers: Mapping[tuple[str, str], tuple[ChannelPointer, ...]]


@dataclass(frozen=True, slots=True)
class _VerifiedGeneration:
    state: dict[str, Any]
    targets: VerifiedApplicationTargets
    expired_roles: tuple[str, ...]


class TrustedMetadataClient:
    """Verifies metadata generations and persists monotonic trust state."""

    def __init__(self, state_path: Path, *, pinned_root_key_id: str, pinned_publisher_ref: str | None = None) -> None:
        self.state_path = Path(state_path).expanduser().resolve()
        self.pinned_root_key_id = str(pinned_root_key_id or "")
        self.pinned_publisher_ref = _publisher_scope(pinned_publisher_ref)
        self.lock_path = self.state_path.with_suffix(".lock")

    def _state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {
                "schema": "adaos.application.metadata_client_state.v1",
                "versions": {role: 0 for role in _ROLES},
                "trusted_root": None,
            }
        payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema") != "adaos.application.metadata_client_state.v1":
            raise TrustedMetadataError("metadata client state is corrupt")
        if payload.get("pinned_root_key_id", self.pinned_root_key_id) != self.pinned_root_key_id:
            raise TrustedMetadataError("metadata client state belongs to another pinned root")
        return payload

    @staticmethod
    def _role_keys(root_envelope: Mapping[str, Any], role: str) -> tuple[dict[str, Any], int]:
        signed = root_envelope.get("signed")
        if not isinstance(signed, Mapping):
            raise TrustedMetadataError("root metadata signed payload is invalid")
        keys = signed.get("keys")
        roles = signed.get("roles")
        role_record = roles.get(role) if isinstance(roles, Mapping) else None
        if not isinstance(keys, Mapping) or not isinstance(role_record, Mapping):
            raise TrustedMetadataError("root metadata key roles are invalid")
        ids = role_record.get("key_ids")
        threshold = int(role_record.get("threshold") or 0)
        if not isinstance(ids, list) or threshold < 1:
            raise TrustedMetadataError("root metadata role threshold is invalid")
        selected = {key_id: keys[key_id] for key_id in ids if key_id in keys}
        if len(selected) < threshold:
            raise TrustedMetadataError("root metadata role has insufficient keys")
        return selected, threshold

    @staticmethod
    def _verify_envelope(
        envelope: Mapping[str, Any],
        *,
        role: str,
        keys: Mapping[str, Any],
        threshold: int,
    ) -> Mapping[str, Any]:
        if envelope.get("schema") != METADATA_SCHEMA or envelope.get("role") != role:
            raise TrustedMetadataError(f"unsupported {role} metadata envelope")
        signed = envelope.get("signed")
        signatures = envelope.get("signatures")
        if not isinstance(signed, Mapping) or not isinstance(signatures, list):
            raise TrustedMetadataError(f"invalid {role} metadata envelope")
        valid: set[str] = set()
        for signature in signatures:
            if not isinstance(signature, Mapping):
                continue
            key_id = str(signature.get("key_id") or "")
            key = keys.get(key_id)
            if not isinstance(key, Mapping) or key_id in valid:
                continue
            try:
                public = base64.b64decode(str(key.get("public_key_b64") or ""), validate=True)
                signature_bytes = base64.b64decode(str(signature.get("signature_b64") or ""), validate=True)
                if sha256_digest(public) != key_id or key.get("algorithm") != "ed25519":
                    continue
                Ed25519PublicKey.from_public_bytes(public).verify(signature_bytes, canonical_json_bytes(dict(signed)))
            except (ValueError, InvalidSignature):
                continue
            valid.add(key_id)
        if len(valid) < threshold:
            raise TrustedMetadataError(f"{role} metadata signature threshold is not met")
        return signed

    @staticmethod
    def _require_monotonic_roles(
        state: Mapping[str, Any], versions: Mapping[str, int], role_digests: Mapping[str, str], bundle_digest: str,
    ) -> None:
        high_water = state.get("versions") or {}
        accepted = state.get("role_digests")
        if accepted is None:
            trusted_root = state.get("trusted_root")
            accepted = {"root": canonical_payload_digest(dict(trusted_root["signed"]))} if trusted_root else {}
        elif not isinstance(accepted, Mapping) or set(accepted) != set(_ROLES):
            raise TrustedMetadataError("metadata client role digests are corrupt")
        for role, version in versions.items():
            previous = int(high_water.get(role) or 0)
            if version < previous:
                raise TrustedMetadataError(f"{role} metadata rollback detected")
            if version != previous:
                continue
            accepted_digest = accepted.get(role)
            if accepted_digest is None:
                # Legacy clients retained the full bundle digest and the root
                # body. Identical replay can bind the remaining role digests.
                if state.get("last_bundle_digest") != bundle_digest:
                    raise TrustedMetadataError(f"{role} metadata version requires the accepted bundle")
            elif accepted_digest != role_digests[role]:
                raise TrustedMetadataError(f"{role} metadata version {version} has different content")

    def _verify_generation(
        self, bundle: Mapping[str, Any], state: Mapping[str, Any], observed_at: datetime,
    ) -> _VerifiedGeneration:
        if bundle.get("schema") != "adaos.application.metadata_bundle.v1":
            raise TrustedMetadataError("unsupported Application metadata bundle")
        root = bundle.get("root")
        if not isinstance(root, Mapping):
            raise TrustedMetadataError("metadata bundle has no root")
        trusted_root = state.get("trusted_root")
        bootstrap_keys, bootstrap_threshold = self._role_keys(trusted_root or root, "root")
        if trusted_root is None:
            if self.pinned_root_key_id not in bootstrap_keys:
                raise TrustedMetadataError("root metadata does not contain the pinned root key")
            bootstrap_keys = {self.pinned_root_key_id: bootstrap_keys[self.pinned_root_key_id]}
            bootstrap_threshold = 1
        root_signed = self._verify_envelope(root, role="root", keys=bootstrap_keys, threshold=bootstrap_threshold)
        publisher_ref = _publisher_scope(root_signed.get("publisher_ref"))
        if self.pinned_publisher_ref is not None and publisher_ref != self.pinned_publisher_ref:
            raise TrustedMetadataError("root metadata differs from the pinned publisher scope")
        previous_publisher = trusted_root["signed"].get("publisher_ref") if trusted_root else None
        if previous_publisher is not None and publisher_ref != previous_publisher:
            raise TrustedMetadataError("trusted metadata publisher scope changed")
        if type(root_signed.get("version")) is not int:
            raise TrustedMetadataError("root metadata version is invalid")
        if trusted_root is not None and root_signed["version"] > trusted_root["signed"]["version"]:
            new_keys, new_threshold = self._role_keys(root, "root")
            self._verify_envelope(root, role="root", keys=new_keys, threshold=new_threshold)
        signed: dict[str, Mapping[str, Any]] = {"root": root_signed}
        for role in ("targets", "snapshot", "freshness"):
            envelope = bundle.get(role)
            if not isinstance(envelope, Mapping):
                raise TrustedMetadataError(f"metadata bundle has no {role}")
            keys, threshold = self._role_keys(root, role)
            signed[role] = self._verify_envelope(envelope, role=role, keys=keys, threshold=threshold)
        versions = {role: signed[role].get("version") for role in _ROLES}
        if any(type(version) is not int or version < 1 for version in versions.values()):
            raise TrustedMetadataError("metadata role version is invalid")
        role_digests = {role: canonical_payload_digest(dict(value)) for role, value in signed.items()}
        bundle_digest = canonical_payload_digest(dict(bundle))
        self._require_monotonic_roles(state, versions, role_digests, bundle_digest)
        snapshot_meta = signed["snapshot"].get("meta")
        freshness_snapshot = signed["freshness"].get("snapshot")
        if not isinstance(snapshot_meta, Mapping) or not isinstance(freshness_snapshot, Mapping):
            raise TrustedMetadataError("metadata snapshot bindings are invalid")
        for role in ("root", "targets"):
            binding = snapshot_meta.get(role)
            if (
                not isinstance(binding, Mapping)
                or binding.get("version") != versions[role]
                or binding.get("digest") != canonical_payload_digest(bundle[role])
            ):
                raise TrustedMetadataError(f"metadata mix-and-match detected for {role}")
        if (
            freshness_snapshot.get("version") != versions["snapshot"]
            or freshness_snapshot.get("digest") != canonical_payload_digest(bundle["snapshot"])
        ):
            raise TrustedMetadataError("metadata freshness snapshot mismatch")
        expiries = {
            role: _time(str(signed[role].get("expires_at") or ""), field=f"{role}.expires_at")
            for role in _ROLES
        }
        expired = tuple(role for role, expiry in expiries.items() if observed_at >= expiry)
        payload = signed["targets"]
        targets = payload.get("targets")
        revoked = payload.get("revoked_publisher_keys", [])
        disabled = payload.get("emergency_disabled_applications", [])
        if (not isinstance(targets, list) or not all(isinstance(item, Mapping) for item in targets)
                or not isinstance(revoked, list) or not all(isinstance(item, str) for item in revoked)
                or not isinstance(disabled, list) or not all(isinstance(item, str) for item in disabled)):
            raise TrustedMetadataError("targets metadata is invalid")
        if publisher_ref is not None and any(item.get("publisher_ref") != publisher_ref for item in targets):
            raise TrustedMetadataError("metadata target belongs to another publisher scope")
        channel_pointers = _confirmed_channel_pointers(targets, publisher_ref)
        _validate_public_permission_summaries(targets, publisher_ref)
        _validate_public_component_summaries(targets, publisher_ref)
        return _VerifiedGeneration(
            state={
                "schema": "adaos.application.metadata_client_state.v1",
                "pinned_root_key_id": self.pinned_root_key_id,
                "versions": versions,
                "role_digests": role_digests,
                "trusted_root": dict(root),
                "last_bundle_digest": bundle_digest,
                "updated_at": _iso(observed_at),
            },
            targets=VerifiedApplicationTargets(
                bundle_digest, observed_at, min(expiries.values()), tuple(targets), frozenset(revoked), frozenset(disabled),
                channel_pointers,
            ),
            expired_roles=expired,
        )

    def _remember_generation(self, state: Mapping[str, Any], generation: _VerifiedGeneration) -> None:
        # Trust advancement is independent of eligibility of any one release.
        if not generation.expired_roles and (
            state.get("last_bundle_digest") != generation.targets.bundle_digest or "role_digests" not in state
        ):
            atomic_write_json(self.state_path, generation.state)

    def accepted_bundle_digest(self) -> str | None:
        state = self._state()
        if state.get("pinned_root_key_id") != self.pinned_root_key_id:
            return None
        digest = state.get("last_bundle_digest")
        if digest is not None and (not isinstance(digest, str) or not _BUNDLE_DIGEST.fullmatch(digest)):
            raise TrustedMetadataError("metadata client bundle digest is invalid")
        return digest

    def verify_catalog(
        self,
        bundle: Mapping[str, Any],
        *,
        now: datetime | None = None,
        prepare: Callable[[VerifiedApplicationTargets], None] | None = None,
    ) -> VerifiedApplicationTargets:
        """Accept a fresh generation after its consumer prepares the complete snapshot."""
        observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._state()
            generation = self._verify_generation(bundle, state, observed_at)
            if generation.expired_roles:
                raise TrustedMetadataError("Application metadata is stale: " + ", ".join(generation.expired_roles))
            if prepare is not None:
                prepare(generation.targets)
            self._remember_generation(state, generation)
            return generation.targets

    def verify_release(
        self,
        bundle: Mapping[str, Any],
        *,
        application_id: str,
        publisher_ref: str,
        release_digest: str,
        observed_packages: Mapping[str, int],
        now: datetime | None = None,
        allow_stale_installed: bool = False,
    ) -> dict[str, Any]:
        observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._state()
            generation = self._verify_generation(bundle, state, observed_at)
            self._remember_generation(state, generation)
            metadata = generation.targets
            matches = [
                item for item in metadata.targets
                if item.get("application_id") == application_id and item.get("release_digest") == release_digest
            ]
            if len(matches) != 1:
                raise TrustedMetadataError("exact Application release target is unavailable")
            target = dict(matches[0])
            if target.get("publisher_ref") != publisher_ref:
                raise TrustedMetadataError("Application release publisher is unknown")
            if application_id in metadata.disabled_applications:
                raise TrustedMetadataError("Application is emergency disabled")
            if target.get("publisher_key_id") in metadata.revoked_publisher_keys:
                raise TrustedMetadataError("Application publisher release key is revoked")
            if target.get("status") in {"yanked", "revoked"}:
                raise TrustedMetadataError(f"Application release is {target.get('status')}")
            expected_packages = {
                str(item.get("digest")): int(item.get("size") or 0)
                for item in target.get("packages") or []
                if isinstance(item, Mapping)
            }
            if expected_packages != {str(key): int(value) for key, value in observed_packages.items()}:
                raise TrustedMetadataError("Application package size/digest set is inconsistent")
            if generation.expired_roles:
                if not allow_stale_installed:
                    raise TrustedMetadataError("Application metadata is stale: " + ", ".join(generation.expired_roles))
                return {
                    "status": "stale_metadata_installed_only",
                    "application_id": application_id,
                    "release_digest": release_digest,
                    "expired_roles": list(generation.expired_roles),
                    "target": target,
                }
            return {
                "status": "verified",
                "application_id": application_id,
                "release_digest": release_digest,
                "versions": generation.state["versions"],
                "target": target,
            }


__all__ = [
    "METADATA_SCHEMA",
    "MetadataSigner",
    "TrustedMetadataAuthority",
    "TrustedMetadataClient",
    "TrustedMetadataError",
    "VerifiedApplicationTargets",
]
