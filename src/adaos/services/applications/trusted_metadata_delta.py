"""Compact exchange for the existing signed Application metadata generations."""

from __future__ import annotations

from typing import Any, Mapping

from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest

from .trusted_metadata import TrustedMetadataError


CATALOG_DELTA_SCHEMA = "adaos.application.metadata_catalog_delta.v1"
_BUNDLE_SCHEMA = "adaos.application.metadata_bundle.v1"
_BUNDLE_FIELDS = {"schema", "generation", "root", "targets", "snapshot", "freshness"}
_DELTA_FIELDS = {"schema", "base_bundle_digest", "bundle_digest", "bundle_header", "removed", "upserted"}


class CatalogDeltaBaseUnavailable(TrustedMetadataError):
    """The receiver requires the complete signed generation to resume."""


def _signed_targets(bundle: Mapping[str, Any]) -> Mapping[str, Any]:
    if set(bundle) != _BUNDLE_FIELDS or bundle.get("schema") != _BUNDLE_SCHEMA:
        raise TrustedMetadataError("invalid Application catalog bundle header")
    envelope = bundle.get("targets")
    signed = envelope.get("signed") if isinstance(envelope, Mapping) else None
    if not isinstance(signed, Mapping):
        raise TrustedMetadataError("invalid Application catalog targets header")
    return signed


def _index_targets(targets: Any) -> dict[tuple[str, str], Mapping[str, Any]]:
    if not isinstance(targets, list):
        raise TrustedMetadataError("invalid Application catalog target changes")
    records: dict[tuple[str, str], Mapping[str, Any]] = {}
    for target in targets:
        if not isinstance(target, Mapping):
            raise TrustedMetadataError("invalid Application catalog target")
        application_id = target.get("application_id")
        release_digest = target.get("release_digest")
        if not isinstance(application_id, str) or not application_id:
            raise TrustedMetadataError("invalid Application catalog target address")
        if not isinstance(release_digest, str) or not release_digest:
            raise TrustedMetadataError("invalid Application catalog target address")
        key = (application_id, release_digest)
        if key in records:
            raise TrustedMetadataError("ambiguous Application catalog target address")
        records[key] = target
    return records


def build_catalog_delta(previous: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any]:
    """Encode a new complete signed generation against one exact base."""
    previous_targets = _index_targets(_signed_targets(previous).get("targets"))
    signed = _signed_targets(current)
    targets = _index_targets(signed.get("targets"))
    if list(targets) != sorted(targets):
        raise TrustedMetadataError("Application catalog targets are not in publication order")
    targets_header = {key: value for key, value in signed.items() if key != "targets"}
    header = {**current, "targets": {**current["targets"], "signed": targets_header}}
    removed = [
        {"application_id": application_id, "release_digest": release_digest}
        for application_id, release_digest in sorted(previous_targets.keys() - targets.keys())
    ]
    upserted = [
        target for key, target in targets.items()
        if key not in previous_targets or canonical_json_bytes(previous_targets[key]) != canonical_json_bytes(target)
    ]
    return {
        "schema": CATALOG_DELTA_SCHEMA,
        "base_bundle_digest": canonical_payload_digest(previous),
        "bundle_digest": canonical_payload_digest(current),
        "bundle_header": header,
        "removed": removed,
        "upserted": upserted,
    }


def expand_catalog_delta(previous: Mapping[str, Any], delta: Mapping[str, Any]) -> dict[str, Any]:
    """Reconstruct the envelope for ordinary signature and rollback verification."""
    if set(delta) != _DELTA_FIELDS or delta.get("schema") != CATALOG_DELTA_SCHEMA:
        raise TrustedMetadataError("invalid Application catalog delta")
    if canonical_payload_digest(previous) != delta["base_bundle_digest"]:
        raise CatalogDeltaBaseUnavailable("accepted Application catalog delta base is unavailable")
    targets = _index_targets(_signed_targets(previous).get("targets"))
    header = delta["bundle_header"]
    if not isinstance(header, Mapping):
        raise TrustedMetadataError("invalid Application catalog bundle header")
    signed = _signed_targets(header)
    if "targets" in signed:
        raise TrustedMetadataError("Application catalog delta header includes targets")
    removed = _index_targets(delta["removed"])
    upserted = _index_targets(delta["upserted"])
    if removed.keys() - targets.keys() or removed.keys() & upserted.keys():
        raise TrustedMetadataError("Application catalog delta removes a different target set")
    for key in removed:
        del targets[key]
    targets.update(upserted)
    ordered_targets = [targets[key] for key in sorted(targets)]
    envelope = {**header["targets"], "signed": {**signed, "targets": ordered_targets}}
    bundle = {**header, "targets": envelope}
    if canonical_payload_digest(bundle) != delta["bundle_digest"]:
        raise TrustedMetadataError("Application catalog delta does not reconstruct the signed generation")
    return bundle
