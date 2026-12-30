"""Read-only signed release observations in the Application registry."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, TYPE_CHECKING

from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest
from adaos.ports.resource_registry import MAX_REGISTRY_PAGE_ITEMS, MAX_REGISTRY_RESOURCE_REF_LENGTH
from adaos.services.artifact_pipeline.storage import atomic_write_bytes, mutation_lock, read_atomic_json

from .federated_components import valid_public_component_summary
from .federated_permission_profile import valid_public_permission_profile_summary, valid_public_role_impact_summary
from .trusted_metadata import PUBLIC_CATALOG_CHANNELS, TrustedMetadataClient, TrustedMetadataError, VerifiedApplicationTargets
from .trusted_metadata_delta import CATALOG_DELTA_SCHEMA, CatalogDeltaBaseUnavailable, expand_catalog_delta

if TYPE_CHECKING:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection


_APPLICATION_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")
_PUBLISHER_REF = re.compile(r"subnet:[a-z0-9][a-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_VERSION = re.compile(r"[0-9][A-Za-z0-9.+-]{0,127}")
_RELEASE_FAMILY = "application_release"
_ROLE_IMPACT_FAMILY = "application_role_impact"
FEDERATED_RELEASE_RESOURCE_KIND = "federated-application-release"
FEDERATED_RELEASE_COLLECTION = "applications:federated_releases"
FEDERATED_RELEASE_STATUSES = ("active", "yanked", "revoked", "emergency_disabled", "publisher_key_revoked")
_RELEASE_SUMMARY_FIELDS = frozenset({
    "application_id", "release_digest", "publisher_ref", "version", "declared_channels", "status",
})
_OPTIONAL_RELEASE_SUMMARIES = frozenset({"channel_pointers", "permission_profile_summary", "component_summary"})


def _fact_id(authority: str, application_id: str, release_digest: str) -> str:
    return canonical_payload_digest({
        "authority_ref": authority, "application_id": application_id, "release_digest": release_digest,
    })


def _role_impact_fact_id(release_fact_id: str) -> str:
    return canonical_payload_digest({"release_fact_id": release_fact_id, "fact_family": _ROLE_IMPACT_FAMILY})


def _field(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _channel_pointer_summary_is_valid(value: Any) -> bool:
    if not isinstance(value, list) or not 1 <= len(value) <= len(PUBLIC_CATALOG_CHANNELS):
        return False
    channels = set()
    for row in value:
        if (not isinstance(row, dict) or set(row) != {"channel", "pointer_digest", "published_at"}
                or row["channel"] not in PUBLIC_CATALOG_CHANNELS or not _field(_DIGEST, row["pointer_digest"])):
            return False
        try:
            published_at = datetime.fromisoformat(row["published_at"])
        except (TypeError, ValueError):
            return False
        if published_at.tzinfo is None or published_at.isoformat() != row["published_at"]:
            return False
        channels.add(row["channel"])
    return len(channels) == len(value)


def _catalog_key(authority: str) -> str:
    return "federation.release_catalog:" + authority


def _catalog_receipt(value: Any) -> tuple[dict[str, Any], datetime] | None:
    if (not isinstance(value, dict) or set(value) != {"bundle_digest", "observed_at", "expires_at", "public_release_count"}
            or not _field(_DIGEST, value["bundle_digest"]) or type(value["public_release_count"]) is not int
            or value["public_release_count"] < 0):
        return None
    try:
        observed_at = datetime.fromisoformat(value["observed_at"])
        expires_at = datetime.fromisoformat(value["expires_at"])
    except (TypeError, ValueError):
        return None
    if observed_at.tzinfo is None or expires_at.tzinfo is None or observed_at >= expires_at:
        return None
    return value, expires_at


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
        record: dict[str, Any] = {
            "application_id": application_id, "release_digest": release_digest,
            "publisher_ref": publisher, "version": version,
            "declared_channels": sorted(set(channels)), "status": status,
        }
        if pointers := snapshot.channel_pointers.get(key):
            record["channel_pointers"] = [{
                "channel": pointer.channel,
                "pointer_digest": canonical_payload_digest(pointer.to_dict()),
                "published_at": datetime.fromisoformat(pointer.updated_at).isoformat(),
            } for pointer in pointers]
        if "permission_profile_summary" in target:
            record["permission_profile_summary"] = target["permission_profile_summary"]
        if "component_summary" in target:
            record["component_summary"] = target["component_summary"]
        records.append(record)
    return records


class ApplicationFederationProjection:
    def __init__(self, registry: ApplicationRegistryProjection) -> None:
        self.registry = registry

    @property
    def _trust_state_directory(self) -> Path:
        return self.registry.root / "trusted-metadata"

    def metadata_client(self, pinned_root_key_id: str, *, publisher_ref: str | None = None) -> TrustedMetadataClient:
        if not _field(_DIGEST, pinned_root_key_id):
            raise TrustedMetadataError("Application federation requires a pinned metadata root")
        path = self._trust_state_directory / (pinned_root_key_id.removeprefix("sha256:") + ".json")
        return TrustedMetadataClient(path, pinned_root_key_id=pinned_root_key_id, pinned_publisher_ref=publisher_ref)

    def _catalog_input_slots(self, client: TrustedMetadataClient) -> tuple[Path, Path]:
        directory = self.registry.state_dir / "private_recovery" / "application-catalogs" / client.state_path.stem
        return directory / "catalog-0.json", directory / "catalog-1.json"

    @staticmethod
    def _accepted_catalog_input(path: Path, digest: str | None) -> dict[str, Any] | None:
        if digest is None:
            return None
        try:
            bundle = read_atomic_json(path)
        except (FileNotFoundError, UnicodeError, ValueError):
            return None
        return bundle if isinstance(bundle, dict) and canonical_payload_digest(bundle) == digest else None

    def _catalog_input(self, client: TrustedMetadataClient, digest: str) -> dict[str, Any] | None:
        for path in self._catalog_input_slots(client):
            bundle = self._accepted_catalog_input(path, digest)
            if bundle is not None:
                return bundle
        return None

    def _retain_catalog_input(self, client: TrustedMetadataClient, candidate: VerifiedApplicationTargets,
                              bundle: Mapping[str, Any]) -> None:
        first, second = self._catalog_input_slots(client)
        accepted = client.accepted_bundle_digest()
        older = self._accepted_catalog_input(first, accepted)
        if candidate.bundle_digest == accepted:
            if older is not None or self._accepted_catalog_input(second, accepted) is not None:
                return
        # Leave the accepted input intact until the trust head advances. If
        # projection then fails, the accepted digest addresses the other slot.
        atomic_write_bytes(second if older is not None else first, canonical_json_bytes(dict(bundle)))

    def repair_catalog(self, pinned_root_key_id: str, *, now: datetime | None = None,
                       publisher_ref: str | None = None) -> tuple[str, int]:
        """Reproject the current accepted input without changing the trust head."""
        client = self.metadata_client(pinned_root_key_id, publisher_ref=publisher_ref)
        with mutation_lock(client.lock_path, timeout_s=30.0):
            digest = client.accepted_bundle_digest()
            if digest is not None:
                bundle = self._catalog_input(client, digest)
                if bundle is not None:
                    count = self.import_catalog(pinned_root_key_id, bundle, now=now, repair=True, publisher_ref=publisher_ref)
                    return digest, count
        raise TrustedMetadataError("accepted signed Application catalog input is unavailable")

    def import_catalog_exchange(
        self, pinned_root_key_id: str, payload: Mapping[str, Any], *, now: datetime | None = None,
        repair: bool = False, publisher_ref: str | None = None,
    ) -> tuple[str, int]:
        """Accept a complete bundle or reconstruct it from a retained signed base."""
        if payload.get("schema") != CATALOG_DELTA_SCHEMA:
            count = self.import_catalog(pinned_root_key_id, payload, now=now, repair=repair, publisher_ref=publisher_ref)
            return canonical_payload_digest(payload), count

        client = self.metadata_client(pinned_root_key_id, publisher_ref=publisher_ref)
        with mutation_lock(client.lock_path, timeout_s=30.0):
            accepted = client.accepted_bundle_digest()
            base, target = payload.get("base_bundle_digest"), payload.get("bundle_digest")
            if not _field(_DIGEST, base) or not _field(_DIGEST, target) or base == target:
                raise TrustedMetadataError("invalid Application catalog delta identity")
            if accepted not in (base, target):
                raise CatalogDeltaBaseUnavailable("accepted Application catalog delta base is unavailable")
            previous = self._catalog_input(client, base)
            if previous is None:
                raise CatalogDeltaBaseUnavailable("accepted Application catalog delta base is unavailable")
            bundle = expand_catalog_delta(previous, payload)
            count = self.import_catalog(pinned_root_key_id, bundle, now=now, repair=repair, publisher_ref=publisher_ref)
            return target, count

    def import_catalog(
        self, pinned_root_key_id: str, bundle: Mapping[str, Any], *, now: datetime | None = None,
        repair: bool = False, publisher_ref: str | None = None,
    ) -> int:
        """Project a complete target snapshot through this Core's pinned trust state."""
        client = self.metadata_client(pinned_root_key_id, publisher_ref=publisher_ref)
        authority = "metadata-root:" + pinned_root_key_id
        releases: list[dict[str, Any]] = []

        def prepare_catalog(candidate: VerifiedApplicationTargets) -> None:
            releases.extend(_public_releases(candidate))
            self._retain_catalog_input(client, candidate, bundle)

        snapshot = client.verify_catalog(bundle, now=now, prepare=prepare_catalog)
        role_impacts = {
            (target["application_id"], target["release_digest"]): target["role_impact_summary"]
            for target in snapshot.targets if "role_impact_summary" in target
        }
        metadata_key = _catalog_key(authority)
        receipt = {"bundle_digest": snapshot.bundle_digest, "observed_at": snapshot.observed_at.isoformat(),
                   "expires_at": snapshot.expires_at.isoformat(), "public_release_count": len(releases)}
        with mutation_lock(client.lock_path, timeout_s=30.0):
            if client.accepted_bundle_digest() != snapshot.bundle_digest:
                raise TrustedMetadataError("signed Application catalog changed during projection")
            with self.registry.navigation._read() as con:
                previous = _catalog_receipt(self.registry._get_meta(con, metadata_key)) if con else None
                if previous is not None:
                    old, _ = previous
                    if all(old[key] == receipt[key] for key in ("bundle_digest", "expires_at", "public_release_count")):
                        if not repair:
                            prepared = con.execute(
                                """SELECT count(*) FROM federated_application_fact
                                   WHERE authority_ref=? AND fact_family=? AND replay_key=? AND trust_status='verified'""",
                                (authority, _ROLE_IMPACT_FAMILY, snapshot.bundle_digest),
                            ).fetchone()[0] if role_impacts else 0
                            if prepared == len(role_impacts):
                                return len(releases)
                        receipt = old
            rows = []
            for record in releases:
                address = (record["application_id"], record["release_digest"])
                release_id = _fact_id(authority, *address)
                observation = (record["publisher_ref"], authority, *address, receipt["observed_at"],
                               receipt["expires_at"], "verified", snapshot.bundle_digest)
                rows.append((release_id, _RELEASE_FAMILY, *observation,
                             canonical_payload_digest(record), canonical_json_bytes(record).decode("utf-8")))
                impact = role_impacts.get(address)
                if impact is not None:
                    rows.append((_role_impact_fact_id(release_id), _ROLE_IMPACT_FAMILY, *observation,
                                 canonical_payload_digest(impact), canonical_json_bytes(impact).decode("utf-8")))
            with self.registry.navigation._write() as con:
                con.executemany("""
                    INSERT INTO federated_application_fact(
                        fact_id,fact_family,origin_ref,authority_ref,application_id,release_digest,
                        observed_at,expires_at,trust_status,replay_key,payload_digest,payload_json
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(fact_id) DO UPDATE SET
                        fact_family=excluded.fact_family,origin_ref=excluded.origin_ref,authority_ref=excluded.authority_ref,
                        application_id=excluded.application_id,release_digest=excluded.release_digest,
                        observed_at=excluded.observed_at,expires_at=excluded.expires_at,
                        trust_status=excluded.trust_status,replay_key=excluded.replay_key,
                        payload_digest=excluded.payload_digest,payload_json=excluded.payload_json
                    """, rows)
                if repair:
                    con.execute("""DELETE FROM federated_application_fact WHERE authority_ref=? AND fact_family IN (?,?)
                                   AND fact_id NOT IN (SELECT value FROM json_each(?))""",
                                (authority, _RELEASE_FAMILY, _ROLE_IMPACT_FAMILY, json.dumps([row[0] for row in rows])))
                else:
                    con.execute("""DELETE FROM federated_application_fact
                                   WHERE authority_ref=? AND fact_family IN (?,?) AND replay_key<>?""",
                                (authority, _RELEASE_FAMILY, _ROLE_IMPACT_FAMILY, snapshot.bundle_digest))
                self.registry._set_meta(con, metadata_key, receipt)
        return len(releases)

    def catalog_diagnostics(self, pinned_root_key_id: str, *, now: datetime | None = None) -> dict[str, Any]:
        """Observe one receiver trust head and its committed catalog generation."""
        client = self.metadata_client(pinned_root_key_id)
        authority = "metadata-root:" + pinned_root_key_id
        payload = {"schema": "adaos.application.federated_catalog_diagnostics.v1",
                   "authority_ref": authority, "metadata_root_key_id": pinned_root_key_id}
        try:
            accepted = client.accepted_bundle_digest()
            if accepted is None:
                return payload | {"status": "not_observed", "reason_code": "federated_catalog_trust_unobserved"}
            with self.registry.navigation._read() as con:
                stored = self.registry._get_meta(con, _catalog_key(authority)) if con else None
                count = con.execute("""SELECT count(*) FROM federated_application_fact
                                       WHERE authority_ref=? AND fact_family=? AND replay_key=? AND trust_status='verified'""",
                                    (authority, _RELEASE_FAMILY, accepted)).fetchone()[0] if con else 0
            if client.accepted_bundle_digest() != accepted:
                return payload | {"status": "changing", "reason_code": "federated_catalog_changed_during_read"}
        except (OSError, sqlite3.Error, RuntimeError, ValueError):
            return payload | {"status": "unavailable", "reason_code": "federated_catalog_diagnostics_unavailable"}
        receipt = _catalog_receipt(stored)
        projected = (receipt[0]["bundle_digest"] if receipt is not None
                     else stored if _field(_DIGEST, stored) else None)
        payload.update(accepted_bundle_digest=accepted, projected_bundle_digest=projected)
        if accepted != projected:
            return payload | {"status": "pending", "reason_code": "federated_catalog_projection_pending"}
        if receipt is None:
            return payload | {"status": "receipt_incomplete", "reason_code": "federated_catalog_receipt_unprepared"}
        recorded, expires_at = receipt
        expired = (now or datetime.now(timezone.utc)).astimezone(timezone.utc) >= expires_at
        status, reason = "current", None
        if expired:
            status, reason = "stale", "federated_catalog_expired"
        elif count != recorded["public_release_count"]:
            status, reason = "inconsistent", "federated_catalog_projection_inconsistent"
        return payload | {
            "status": status, "reason_code": reason,
            "observed_at": recorded["observed_at"], "expires_at": recorded["expires_at"],
            "public_release_count": recorded["public_release_count"], "projected_public_release_count": count,
        }

    def catalog_diagnostics_page(self, *, limit: int, after: str | None = None,
                                 now: datetime | None = None) -> dict[str, Any]:
        """List the receiver's persisted trust heads in stable root-key order."""
        if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS:
            raise ValueError("invalid Application catalog diagnostics limit")
        if after is not None and not _field(_DIGEST, after):
            raise ValueError("invalid Application catalog diagnostics continuation")
        as_of = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        roots = []
        try:
            for entry in self._trust_state_directory.iterdir():
                pin = "sha256:" + entry.stem
                if (entry.suffix == ".json" and _field(_DIGEST, pin) and pin > (after or "")
                        and not entry.is_symlink() and entry.is_file()):
                    roots.append(pin)
        except FileNotFoundError:
            roots = []
        roots.sort()
        return {
            "schema": "adaos.application.federated_catalog_diagnostics_page.v1",
            "as_of": as_of.isoformat(),
            "catalogs": [self.catalog_diagnostics(pin, now=as_of) for pin in roots[:limit]],
            "next_after_metadata_root_key_id": roots[limit - 1] if len(roots) > limit else None,
        }

    def observe_release(
        self, pinned_root_key_id: str, application_id: str, release_digest: str, *, now: datetime | None = None,
    ) -> dict[str, Any]:
        client = self.metadata_client(pinned_root_key_id)
        authority = "metadata-root:" + pinned_root_key_id
        digest = client.accepted_bundle_digest()
        if digest is None:
            return {"state": "not_observed"}
        receipt = None
        release_id = _fact_id(authority, application_id, release_digest)
        with self.registry.navigation._read() as con:
            row = con.execute("""
                SELECT r.origin_ref,r.observed_at,r.expires_at,r.payload_digest,r.payload_json,
                       roles.payload_digest AS role_digest,roles.payload_json AS role_json
                FROM federated_application_fact r
                LEFT JOIN federated_application_fact roles ON roles.fact_id=? AND roles.fact_family=?
                    AND roles.authority_ref=r.authority_ref AND roles.origin_ref=r.origin_ref
                    AND roles.application_id=r.application_id AND roles.release_digest=r.release_digest
                    AND roles.observed_at=r.observed_at AND roles.expires_at=r.expires_at
                    AND roles.replay_key=r.replay_key AND roles.trust_status='verified'
                WHERE r.fact_id=? AND r.authority_ref=? AND r.fact_family=? AND r.replay_key=? AND r.trust_status='verified'
                """, (_role_impact_fact_id(release_id), _ROLE_IMPACT_FAMILY, release_id, authority,
                      _RELEASE_FAMILY, digest)).fetchone() if con else None
            if row is None and con is not None:
                receipt = _catalog_receipt(self.registry._get_meta(con, _catalog_key(authority)))
        if client.accepted_bundle_digest() != digest:
            return {"state": "changing"}
        observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if row is None:
            if receipt is None or receipt[0]["bundle_digest"] != digest:
                return {"state": "pending"}
            if observed_at >= receipt[1]:
                return {"state": "stale", "reason_code": "federated_catalog_expired"}
            return {"state": "not_observed"}
        if observed_at >= datetime.fromisoformat(row["expires_at"]):
            return {"state": "stale"}
        record = json.loads(row["payload_json"])
        if (not isinstance(record, dict) or set(record) - _OPTIONAL_RELEASE_SUMMARIES != _RELEASE_SUMMARY_FIELDS
                or ("channel_pointers" in record and not _channel_pointer_summary_is_valid(record["channel_pointers"]))
                or ("permission_profile_summary" in record
                    and not valid_public_permission_profile_summary(record["permission_profile_summary"]))
                or ("component_summary" in record and not valid_public_component_summary(record["component_summary"]))
                or canonical_payload_digest(record) != row["payload_digest"]
                or record["application_id"] != application_id or record["release_digest"] != release_digest
                or record["publisher_ref"] != row["origin_ref"]):
            raise TrustedMetadataError("federated Application release projection is invalid")
        if row["role_json"] is not None:
            impact = json.loads(row["role_json"])
            if (not valid_public_role_impact_summary(impact, record.get("permission_profile_summary"))
                    or canonical_payload_digest(impact) != row["role_digest"]):
                raise TrustedMetadataError("federated Application role impact projection is invalid")
            record["role_impact_summary"] = impact
        return {
            "state": "current", "origin_ref": row["origin_ref"], "authority_ref": authority,
            "observed_at": row["observed_at"], "expires_at": row["expires_at"],
            "bundle_digest": digest, "release": record,
        }
