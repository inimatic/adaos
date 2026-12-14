"""Read-only signed release observations in the Application registry."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, TYPE_CHECKING

from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest
from adaos.ports.resource_registry import MAX_REGISTRY_RESOURCE_REF_LENGTH
from adaos.services.artifact_pipeline.storage import mutation_lock

from .trusted_metadata import TrustedMetadataClient, TrustedMetadataError, VerifiedApplicationTargets

if TYPE_CHECKING:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection


_APPLICATION_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")
_PUBLISHER_REF = re.compile(r"subnet:[a-z0-9][a-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_VERSION = re.compile(r"[0-9][A-Za-z0-9.+-]{0,127}")
_RELEASE_FAMILY = "application_release"
FEDERATED_RELEASE_RESOURCE_KIND = "federated-application-release"
FEDERATED_RELEASE_COLLECTION = "applications:federated_releases"
FEDERATED_RELEASE_STATUSES = ("active", "yanked", "revoked", "emergency_disabled", "publisher_key_revoked")
_RELEASE_SUMMARY_FIELDS = frozenset({
    "application_id", "release_digest", "publisher_ref", "version", "declared_channels", "status",
})


def _fact_id(authority: str, application_id: str, release_digest: str) -> str:
    return canonical_payload_digest({
        "authority_ref": authority, "application_id": application_id, "release_digest": release_digest,
    })


def _field(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class FederatedReleaseAddress:
    metadata_root_key_id: str
    application_id: str
    release_digest: str

    def __post_init__(self) -> None:
        if (not _field(_DIGEST, self.metadata_root_key_id) or not _field(_DIGEST, self.release_digest)
                or not _field(_APPLICATION_ID, self.application_id)):
            raise ValueError("invalid federated Application release address")

    @property
    def resource_ref(self) -> str:
        return f"{FEDERATED_RELEASE_RESOURCE_KIND}:{self.metadata_root_key_id}:{self.application_id}:{self.release_digest}"

    @classmethod
    def from_resource_ref(cls, value: str) -> FederatedReleaseAddress:
        if not isinstance(value, str) or len(value) > MAX_REGISTRY_RESOURCE_REF_LENGTH:
            raise ValueError("invalid federated Application release address")
        parts = value.split(":")
        if len(parts) != 6 or parts[0] != FEDERATED_RELEASE_RESOURCE_KIND:
            raise ValueError("invalid federated Application release address")
        return cls(":".join(parts[1:3]), parts[3], ":".join(parts[4:]))


def _public_releases(snapshot: VerifiedApplicationTargets) -> list[dict[str, Any]]:
    records = []
    seen = set()
    for target in snapshot.targets:
        application_id = target.get("application_id")
        release_digest = target.get("release_digest")
        if not _field(_APPLICATION_ID, application_id) or not _field(_DIGEST, release_digest):
            raise TrustedMetadataError("signed Application release address is invalid")
        key = (application_id, release_digest)
        if key in seen:
            raise TrustedMetadataError("signed Application release address is ambiguous")
        seen.add(key)
        if target.get("visibility") != "public":
            continue
        publisher = target.get("publisher_ref")
        publisher_key = target.get("publisher_key_id")
        version = target.get("version")
        channels = target.get("channels")
        status = target.get("status")
        if (not _field(_PUBLISHER_REF, publisher) or not _field(_DIGEST, publisher_key)
                or not _field(_VERSION, version) or not isinstance(channels, list) or len(channels) > 16
                or not all(_field(_APPLICATION_ID, name) for name in channels)
                or status not in ("active", "yanked", "revoked")):
            raise TrustedMetadataError("signed public Application release is malformed")
        if application_id in snapshot.disabled_applications:
            status = "emergency_disabled"
        elif publisher_key in snapshot.revoked_publisher_keys:
            status = "publisher_key_revoked"
        records.append({
            "application_id": application_id, "release_digest": release_digest,
            "publisher_ref": publisher, "version": version,
            "declared_channels": sorted(set(channels)), "status": status,
        })
    return records


class ApplicationFederationProjection:
    def __init__(self, registry: ApplicationRegistryProjection) -> None:
        self.registry = registry

    def metadata_client(self, pinned_root_key_id: str) -> TrustedMetadataClient:
        if not _field(_DIGEST, pinned_root_key_id):
            raise TrustedMetadataError("Application federation requires a pinned metadata root")
        path = self.registry.root / "trusted-metadata" / (pinned_root_key_id.removeprefix("sha256:") + ".json")
        return TrustedMetadataClient(path, pinned_root_key_id=pinned_root_key_id)

    def import_catalog(
        self, pinned_root_key_id: str, bundle: Mapping[str, Any], *, now: datetime | None = None,
    ) -> int:
        """Project a complete target snapshot through this Core's pinned trust state."""
        client = self.metadata_client(pinned_root_key_id)
        authority = "metadata-root:" + pinned_root_key_id
        snapshot = client.verify_catalog(bundle, now=now)
        releases = _public_releases(snapshot)
        metadata_key = "federation.release_catalog:" + authority
        rows = [(
            _fact_id(authority, record["application_id"], record["release_digest"]),
            _RELEASE_FAMILY, record["publisher_ref"], authority, record["application_id"], record["release_digest"],
            snapshot.observed_at.isoformat(), snapshot.expires_at.isoformat(), "verified", snapshot.bundle_digest,
            canonical_payload_digest(record), canonical_json_bytes(record).decode("utf-8"),
        ) for record in releases]
        with mutation_lock(client.lock_path, timeout_s=30.0):
            if client.accepted_bundle_digest() != snapshot.bundle_digest:
                raise TrustedMetadataError("signed Application catalog changed during projection")
            with self.registry.navigation._read() as con:
                if con and self.registry._get_meta(con, metadata_key) == snapshot.bundle_digest:
                    return len(rows)
            with self.registry.navigation._write() as con:
                con.executemany("""
                    INSERT INTO federated_application_fact(
                        fact_id,fact_family,origin_ref,authority_ref,application_id,release_digest,
                        observed_at,expires_at,trust_status,replay_key,payload_digest,payload_json
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(fact_id) DO UPDATE SET
                        origin_ref=excluded.origin_ref,observed_at=excluded.observed_at,expires_at=excluded.expires_at,
                        trust_status=excluded.trust_status,replay_key=excluded.replay_key,
                        payload_digest=excluded.payload_digest,payload_json=excluded.payload_json
                    """, rows)
                con.execute("""
                    DELETE FROM federated_application_fact WHERE authority_ref=? AND fact_family=? AND replay_key<>?
                    """, (authority, _RELEASE_FAMILY, snapshot.bundle_digest))
                self.registry._set_meta(con, metadata_key, snapshot.bundle_digest)
        return len(rows)

    def observe_release(
        self, pinned_root_key_id: str, application_id: str, release_digest: str, *, now: datetime | None = None,
    ) -> dict[str, Any]:
        client = self.metadata_client(pinned_root_key_id)
        authority = "metadata-root:" + pinned_root_key_id
        digest = client.accepted_bundle_digest()
        if digest is None:
            return {"state": "not_observed"}
        with self.registry.navigation._read() as con:
            row = con.execute("""
                SELECT origin_ref,observed_at,expires_at,payload_digest,payload_json
                FROM federated_application_fact
                WHERE fact_id=? AND authority_ref=? AND fact_family=? AND replay_key=? AND trust_status='verified'
                """, (_fact_id(authority, application_id, release_digest), authority,
                      _RELEASE_FAMILY, digest)).fetchone() if con else None
        if client.accepted_bundle_digest() != digest:
            return {"state": "changing"}
        if row is None:
            return {"state": "not_observed"}
        if (now or datetime.now(timezone.utc)).astimezone(timezone.utc) >= datetime.fromisoformat(row["expires_at"]):
            return {"state": "stale"}
        record = json.loads(row["payload_json"])
        if (not isinstance(record, dict) or set(record) != _RELEASE_SUMMARY_FIELDS
                or canonical_payload_digest(record) != row["payload_digest"]
                or record["application_id"] != application_id or record["release_digest"] != release_digest
                or record["publisher_ref"] != row["origin_ref"]):
            raise TrustedMetadataError("federated Application release projection is invalid")
        return {
            "state": "current", "origin_ref": row["origin_ref"], "authority_ref": authority,
            "observed_at": row["observed_at"], "expires_at": row["expires_at"],
            "bundle_digest": digest, "release": record,
        }
