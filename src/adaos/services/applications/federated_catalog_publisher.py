"""Export signed observations of the publisher's public releases."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from adaos.domain.application import Application, allows_public_application_release
from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.artifact_pipeline.channels import ChannelPointer
from adaos.services.artifact_pipeline.packages import verify_artifact_package
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.root.client import RootHttpError

from .distribution import ApplicationDistributionError, ApplicationDistributionService
from .distribution_journal import DistributionOperationJournal
from .federated_components import public_component_summary
from .federated_permission_profile import public_permission_profile_summary, public_role_impact_summary
from .trusted_metadata import TrustedMetadataAuthority, TrustedMetadataError
from .trusted_metadata_delta import build_catalog_delta


def publisher_metadata_directory(store, publisher_ref: str) -> Path:
    authority_key = canonical_payload_digest({"publisher_ref": publisher_ref}).removeprefix("sha256:")
    return store.root / "federated-publisher" / authority_key


def _published_channels(
    distribution: ApplicationDistributionService, journal: DistributionOperationJournal,
    application: Application, public_stable: Mapping[str, Any] | None,
) -> tuple[ChannelPointer, ...]:
    if public_stable is None:
        return ()
    project_id = application.legacy_project_id
    release = distribution.applications.store.get_release(application.application_id, public_stable["release_digest"])
    operation = journal.get(release.accepted_candidate_id)
    receipt = (operation.get("publications") or {}).get("stable") or {}
    stable = ChannelPointer.from_mapping(receipt.get("pointer") or {})
    if (receipt.get("status") != "completed" or stable.channel != "stable"
            or stable.project_id != project_id or stable.release_digest != release.release_digest
            or stable.source_revision != public_stable["source_commit"]):
        raise ApplicationDistributionError("stable publisher receipt differs from the public catalog")
    try:
        beta = distribution.remote.get_channel(project_id, "prerelease")
    except FileNotFoundError:
        return (stable,)
    except RootHttpError as exc:
        if exc.status_code == 404 and exc.error_code in {"channel_not_found", "errors.channel_not_found"}:
            return (stable,)
        raise
    if beta.project_id != project_id or beta.channel != "prerelease":
        raise ApplicationDistributionError("Root returned a different public channel")
    return (stable,) if beta.release_digest == stable.release_digest else (stable, beta)


def _release_target(
    distribution: ApplicationDistributionService, journal: DistributionOperationJournal,
    application: Application, release_digest: str, pointers: list[ChannelPointer],
) -> tuple[dict[str, Any], str, str]:
    release = distribution.applications.store.get_release(application.application_id, release_digest)
    candidate_id = release.accepted_candidate_id
    operation = journal.get(candidate_id)
    if (release.publisher_ref != application.publisher_ref or operation.get("application_id") != application.application_id
            or operation.get("release_digest") != release_digest or (operation.get("upload") or {}).get("status") != "completed"):
        raise ApplicationDistributionError("public release has no matching completed publisher operation")
    publications = operation.get("publications") or {}
    for pointer in pointers:
        receipt = publications.get(pointer.channel) or {}
        published = receipt.get("pointer") or {}
        if receipt.get("status") != "completed" or any(
            published.get(key) != value for key, value in pointer.to_dict().items() if key != "updated_at"
        ):
            raise ApplicationDistributionError("completed publisher receipt differs from the current Root channel")
    plan = distribution.remote.get_release(application.legacy_project_id, release_digest)
    if plan.release != release.project_release:
        raise ApplicationDistributionError("Root release differs from the immutable publisher release")
    if any((pointer.source_revision, pointer.source_branch) != (plan.release.source_ref.revision, plan.release.source_branch)
           for pointer in pointers):
        raise ApplicationDistributionError("public channel source differs from the immutable release")
    _, binding = distribution._provenance(plan)
    attestation_digest = binding.attestation_set_digest
    if not attestation_digest or attestation_digest != operation.get("attestation_set_digest"):
        raise ApplicationDistributionError("verified release attestation differs from publication")
    sizes = {}
    for package in plan.release.components:
        try:
            body, verified = distribution.packages.read_verified(package.digest)
        except FileNotFoundError:
            body = distribution.remote.fetch_package(package)
            verified = verify_artifact_package(body, expected_digest=package.digest, limits=distribution.packages.limits)
        if verified.ref != package:
            raise ApplicationDistributionError("verified public package differs from the release")
        sizes[package.digest] = len(body)
    target = TrustedMetadataAuthority.release_target(
        application, release, channels=(pointer.channel for pointer in pointers), package_sizes=sizes,
        attestation_set_digest=attestation_digest,
    )
    target["provenance_refs"] = [attestation_digest]
    target["channel_pointers"] = [pointer.to_dict() for pointer in sorted(pointers, key=lambda value: value.channel)]
    permission_summary = public_permission_profile_summary(release)
    if permission_summary is not None:
        target["permission_profile_summary"] = permission_summary
        role_impact = public_role_impact_summary(release, permission_summary)
        if role_impact is not None:
            target["role_impact_summary"] = role_impact
    component_summary = public_component_summary(release)
    if component_summary is not None:
        target["component_summary"] = component_summary
    return target, candidate_id, canonical_payload_digest(operation)


def export_federated_catalog(
    distribution: ApplicationDistributionService, *, publisher_ref: str, bundle_path: Path,
    read_stable: Callable[[Application], Mapping[str, Any] | None],
    now: datetime | None = None, delta_from_generation: int | None = None,
) -> dict[str, Any]:
    """Sign the local publisher's public catalog and export a complete bundle or delta."""
    store = distribution.applications.store
    journal = DistributionOperationJournal(store.state_dir)
    projection = ApplicationRegistryProjection(store.state_dir).navigation
    authority_path = publisher_metadata_directory(store, publisher_ref)
    destination = bundle_path.expanduser().resolve()
    if destination.is_relative_to(authority_path.resolve()):
        raise TrustedMetadataError("export destination is inside the metadata authority")

    with mutation_lock(authority_path / ".export.lock", timeout_s=30.0):
        started = now or datetime.now(timezone.utc)
        members = projection.public_publisher_catalog(publisher_ref)
        targets = []
        channels = {}
        receipts = {}
        for application_id, revision in members:
            application = store.get_application(application_id)
            if (application.revision != revision or application.publisher_ref != publisher_ref or
                    application.kind != "application" or application.lifecycle != "active" or application.visibility != "public"):
                raise ApplicationDistributionError("publisher catalog changed during export")
            if not allows_public_application_release(application_id, application.legacy_project_id):
                continue
            pointers = _published_channels(distribution, journal, application, read_stable(application))
            channels[application_id] = (application, pointers)
            by_release: dict[str, list[ChannelPointer]] = {}
            for pointer in pointers:
                by_release.setdefault(pointer.release_digest, []).append(pointer)
            for release_digest, bound in by_release.items():
                target, candidate_id, receipt = _release_target(distribution, journal, application, release_digest, bound)
                targets.append(target)
                receipts[candidate_id] = receipt

        if any(_published_channels(distribution, journal, application, read_stable(application)) != pointers
               for application, pointers in channels.values()):
            raise ApplicationDistributionError("Root public channels changed during export")
        with mutation_lock(store.lock_path, timeout_s=30.0):
            if (projection.public_publisher_catalog(publisher_ref) != members or
                    any(canonical_payload_digest(journal.get(candidate_id)) != receipt for candidate_id, receipt in receipts.items())):
                raise ApplicationDistributionError("publisher catalog changed during export")
            authority = TrustedMetadataAuthority(authority_path, publisher_ref=publisher_ref)
            previous = authority.published_generation(delta_from_generation) if delta_from_generation is not None else None
            bundle = authority.publish(targets, now=started)
        contents = bundle
        receipt = {"status": "exported", "publisher_ref": publisher_ref,
                   "metadata_root_key_id": authority.signers["root"].key_id,
                   "bundle_digest": canonical_payload_digest(bundle), "generation": bundle["generation"],
                   "public_release_count": len(targets)}
        if previous is not None:
            delta = build_catalog_delta(previous, bundle)
            if len(canonical_json_bytes(delta)) < len(canonical_json_bytes(bundle)):
                contents = delta
                receipt.update(exchange_format="delta", exchange_base_bundle_digest=delta["base_bundle_digest"])
            else:
                receipt["exchange_format"] = "full"
        atomic_write_json(destination, contents)
        return receipt
