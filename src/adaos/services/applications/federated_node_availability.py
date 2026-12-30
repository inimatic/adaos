"""Portable operator observations signed by the producing subnet's metadata authority."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Mapping, TYPE_CHECKING

from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock

from .node_availability import NodeAvailabilityAddress, NodeAvailabilityFact, NodeAvailabilityUnavailable
from .trusted_metadata import TrustedMetadataAuthority, TrustedMetadataClient, TrustedMetadataError, _envelope, _time

if TYPE_CHECKING:
    from .registry_federation import ApplicationFederationProjection


SCHEMA = "adaos.application.signed_node_availability.v1"
FACT_FAMILY = "application_node_availability"


@dataclass(frozen=True, slots=True)
class SignedNodeAvailabilityObservation:
    fact: NodeAvailabilityFact
    root_digest: str


def _authority_ref(pin: str) -> str:
    return "metadata-root:" + pin


def _fact_id(authority: str, application_id: str, node_id: str) -> str:
    return canonical_payload_digest([FACT_FAMILY, authority, application_id, node_id])


def _verify_statement(root: Mapping[str, Any], envelope: Mapping[str, Any], now: datetime) -> NodeAvailabilityFact:
    if not isinstance(envelope, Mapping) or set(envelope) != {"schema", "role", "signed", "signatures"}:
        raise TrustedMetadataError("invalid signed node availability envelope")
    signatures = envelope.get("signatures")
    if not isinstance(signatures, list) or not 1 <= len(signatures) <= 8:
        raise TrustedMetadataError("invalid signed node availability signatures")
    keys, threshold = TrustedMetadataClient._role_keys(root, "targets")
    signed = TrustedMetadataClient._verify_envelope(envelope, role="targets", keys=keys, threshold=threshold)
    if (set(signed) != {"schema", "root_digest", "observation"} or signed["schema"] != SCHEMA
            or signed["root_digest"] != canonical_payload_digest(dict(root))):
        raise TrustedMetadataError("node availability requires its accepted metadata root")
    root_statement = root["signed"]
    if now >= _time(root_statement.get("expires_at"), field="root.expires_at"):
        raise TrustedMetadataError("node availability metadata root is stale")
    try:
        fact = NodeAvailabilityFact.model_validate(signed["observation"])
    except ValueError as exc:
        raise TrustedMetadataError("signed node availability fact is invalid") from exc
    if root_statement.get("publisher_ref") != "subnet:" + fact.subnet_id:
        raise TrustedMetadataError("node availability belongs to another subnet authority")
    return fact


def sign_node_availability(authority: TrustedMetadataAuthority, fact: NodeAvailabilityFact, *,
                           now: datetime | None = None) -> dict[str, Any]:
    """Use the current role-scoped signer and its exact published root."""
    with mutation_lock(authority.lock_path, timeout_s=30.0):
        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        fact.require_current(instant.timestamp())
        root = authority.current()["root"]
        envelope = _envelope("targets", {
            "schema": SCHEMA, "root_digest": canonical_payload_digest(root),
            "observation": fact.model_dump(by_alias=True),
        }, (authority.signers["targets"],))
        _verify_statement(root, envelope, instant)
    return envelope


def export_local_node_availability(ctx, application_id: str, destination: Path) -> dict[str, Any]:
    from .federated_catalog_publisher import publisher_metadata_directory
    from .node_availability import observe_node_application_availability
    from .store import ApplicationStore

    fact = observe_node_application_availability(ctx, application_id)
    publisher_ref = "subnet:" + fact.subnet_id
    root = publisher_metadata_directory(ApplicationStore(Path(ctx.paths.state_dir())), publisher_ref)
    if not (root / "index.json").is_file():
        raise TrustedMetadataError("publish the subnet metadata before exporting node availability")
    path = destination.expanduser().resolve()
    if path.is_relative_to(root.resolve()):
        raise TrustedMetadataError("export destination is inside the metadata authority")
    authority = TrustedMetadataAuthority(root, publisher_ref=publisher_ref)
    envelope = sign_node_availability(authority, fact)
    atomic_write_json(path, envelope)
    return {"status": "exported", "application_id": fact.application_id, "node_id": fact.node_id,
            "metadata_root_key_id": authority.signers["root"].key_id, "statement_digest": canonical_payload_digest(envelope),
            "expires_at": fact.expires_at}


def _accepted_root(client: TrustedMetadataClient) -> Mapping[str, Any]:
    state = client._state()
    root = state.get("trusted_root")
    if not state.get("last_bundle_digest") or not isinstance(root, Mapping):
        raise TrustedMetadataError("node availability root has not been admitted")
    return root


def import_node_availability(federation: ApplicationFederationProjection, pin: str,
                             envelope: Mapping[str, Any], *, now: datetime | None = None) -> NodeAvailabilityFact:
    """Project one confirmed signed fact under the receiver's current subnet trust."""
    client = federation.metadata_client(pin)
    authority = _authority_ref(pin)
    with mutation_lock(client.lock_path, timeout_s=30.0):
        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        fact = _verify_statement(_accepted_root(client), envelope, instant)
        fact.require_current(instant.timestamp())
        key = _fact_id(authority, fact.application_id, fact.node_id)
        digest = canonical_payload_digest(dict(envelope))
        issued = datetime.fromtimestamp(fact.observed_at, tz=timezone.utc).isoformat()
        expiry = datetime.fromtimestamp(fact.expires_at, tz=timezone.utc).isoformat()
        release = fact.selected or fact.installed
        with federation.registry.navigation._write() as con:
            fact.require_current((now or datetime.now(timezone.utc)).timestamp())
            previous = con.execute(
                "SELECT observed_at,payload_digest FROM federated_application_fact WHERE fact_id=? AND fact_family=?",
                (key, FACT_FAMILY),
            ).fetchone()
            if previous is not None and previous[0] >= issued:
                if tuple(previous) == (issued, digest):
                    return fact
                raise TrustedMetadataError("node availability observation rollback or conflict")
            con.execute("""
                INSERT INTO federated_application_fact(fact_id,fact_family,origin_ref,authority_ref,application_id,
                    release_digest,observed_at,expires_at,trust_status,replay_key,payload_digest,payload_json)
                VALUES(?,?,?,?,?,?,?,?,'verified',?,?,?)
                ON CONFLICT(fact_id) DO UPDATE SET release_digest=excluded.release_digest,
                    observed_at=excluded.observed_at,expires_at=excluded.expires_at,replay_key=excluded.replay_key,
                    trust_status=excluded.trust_status,payload_digest=excluded.payload_digest,payload_json=excluded.payload_json
                """, (key, FACT_FAMILY, "subnet:" + fact.subnet_id, authority, fact.application_id,
                      release.release_digest if release is not None else None, issued, expiry,
                      envelope["signed"]["root_digest"], digest, canonical_json_bytes(dict(envelope)).decode("utf-8")))
    return fact


def observe_signed_node_availability(federation: ApplicationFederationProjection, pin: str,
                                     address: NodeAvailabilityAddress, *,
                                     now: datetime | None = None) -> SignedNodeAvailabilityObservation:
    client = federation.metadata_client(pin)
    authority = _authority_ref(pin)
    with mutation_lock(client.lock_path, timeout_s=30.0):
        root = _accepted_root(client)
        with federation.registry.navigation._read() as con:
            row = con.execute("""
                SELECT origin_ref,payload_digest,payload_json FROM federated_application_fact
                WHERE fact_id=? AND fact_family=? AND authority_ref=? AND trust_status='verified'
                """, (_fact_id(authority, address.application_id, address.node_id), FACT_FAMILY, authority)).fetchone() if con else None
        if row is None:
            raise FileNotFoundError("signed node availability was not observed")
        envelope = json.loads(row["payload_json"])
        if canonical_payload_digest(envelope) != row["payload_digest"]:
            raise TrustedMetadataError("signed node availability projection is inconsistent")
        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        fact = _verify_statement(root, envelope, instant)
        if (fact.application_id, fact.node_id, "subnet:" + fact.subnet_id) != (
            address.application_id, address.node_id, row["origin_ref"],
        ):
            raise TrustedMetadataError("signed node availability address is inconsistent")
        try:
            fact.require_current(instant.timestamp())
        except NodeAvailabilityUnavailable as exc:
            raise NodeAvailabilityUnavailable("signed_node_availability_stale") from exc
        return SignedNodeAvailabilityObservation(fact, envelope["signed"]["root_digest"])
