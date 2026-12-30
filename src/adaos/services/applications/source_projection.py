from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Mapping

from adaos.domain.application import allows_public_application_release, utc_now
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock

from .service import ApplicationService, ApplicationServiceError


class StableSourceProjectionError(ApplicationServiceError):
    pass


def has_installable_distribution(receipt: Mapping[str, Any], *, application_id: str,
                                 project_id: str, release_digest: str) -> bool:
    """Source/catalog publication is complete only with its sealed install bundle."""
    semantic = receipt.get("semantic_publication")
    catalog = receipt.get("application_catalog_publication")
    distribution = receipt.get("default_distribution")
    if (not isinstance(semantic, Mapping) or semantic.get("status") != "prepared"
            or not isinstance(catalog, Mapping) or catalog.get("status") != "prepared"
            or catalog.get("application_id") != application_id or catalog.get("release_digest") != release_digest
            or not isinstance(distribution, Mapping)
            or distribution.get("schema") != "adaos.semantic_registry.default_distribution.v1"
            or distribution.get("project_id") != project_id
            or distribution.get("project_release_digest") != release_digest):
        return False
    bundle_digest = str(distribution.get("bundle_digest") or "")
    if (not bundle_digest.startswith("sha256:") or len(bundle_digest) != 71
            or any(c not in "0123456789abcdef" for c in bundle_digest[7:])):
        return False
    unsigned = {key: value for key, value in distribution.items() if key not in {"descriptor_digest", "reused"}}
    return distribution.get("descriptor_digest") == canonical_payload_digest(unsigned)


class GitStableSourcePublisher:
    """Adapt exact candidate publication without exposing Git controls to SDK callers."""

    def __init__(
        self,
        publish_candidate: Callable[..., Mapping[str, Any]],
        *,
        repository: str,
        remote: str,
        branch: str,
    ) -> None:
        self.publish_candidate = publish_candidate
        self.repository = str(repository or "").strip()
        self.remote = str(remote or "").strip()
        self.branch = str(branch or "").strip()
        if not self.repository or not self.remote or not self.branch:
            raise StableSourceProjectionError(
                "stable source repository, remote, and branch are required"
            )

    def __call__(
        self,
        *,
        application: Mapping[str, Any],
        release: Mapping[str, Any],
        release_notes: str,
        channel: str = "stable",
    ) -> dict[str, Any]:
        candidate_id = str(release.get("accepted_candidate_id") or "").strip()
        release_digest = str(release.get("release_digest") or "").strip()
        source = release.get("project_release") or {}
        source_ref = source.get("source_ref") if isinstance(source, Mapping) else {}
        source_revision = (
            str(source_ref.get("revision") or "").strip()
            if isinstance(source_ref, Mapping)
            else ""
        )
        if not candidate_id or not release_digest or not source_revision:
            raise StableSourceProjectionError("stable release source identity is incomplete")
        result = dict(
            self.publish_candidate(
                candidate_id,
                remote=self.remote,
                branch=self.branch,
                message=str(release_notes or "").strip() or None,
                **({"channel": channel} if channel != "stable" else {}),
            )
        )
        publication = result.get("publication")
        if (
            not isinstance(publication, Mapping)
            or result.get("candidate_id") != candidate_id
            or result.get("release_digest") != release_digest
            or publication.get("branch") != self.branch
        ):
            raise StableSourceProjectionError(
                "Git source publication returned mismatched candidate evidence"
            )
        commit = str(publication.get("commit") or "").strip()
        if not commit:
            raise StableSourceProjectionError("Git source publication did not return a commit")
        projected = {
            "repository": self.repository,
            "commit": commit,
            "source_revision": source_revision,
        }
        if isinstance(result.get("semantic_publication"), Mapping):
            projected["semantic_publication"] = dict(result["semantic_publication"])
        if isinstance(result.get("application_catalog_publication"), Mapping):
            projected["application_catalog_publication"] = dict(
                result["application_catalog_publication"]
            )
        if isinstance(result.get("default_distribution"), Mapping):
            projected["default_distribution"] = dict(result["default_distribution"])
        return projected


class StableSourceProjectionService:
    """Project an exact public stable source revision through a bounded port."""

    def __init__(
        self,
        applications: ApplicationService,
        *,
        publisher: Callable[..., Mapping[str, Any]],
    ) -> None:
        self.applications = applications
        self.publisher = publisher

    @property
    def root(self) -> Path:
        path = self.applications.store.root / "stable_source_projections"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def lock_path(self) -> Path:
        return self.root / ".mutation.lock"

    def _path(self, application_id: str, release_digest: str, *, channel: str = "stable") -> Path:
        identity = hashlib.sha256(f"{application_id}:{release_digest}".encode("utf-8")).hexdigest()
        return self.root / f"{identity}{'.prerelease' if channel == 'prerelease' else ''}.json"

    def publish(
        self,
        application_id: str,
        release_digest: str,
        *,
        publisher_ref: str,
        release_notes: str,
        require_application_catalog: bool = False,
        channel: str = "stable",
    ) -> dict[str, Any]:
        return self._publish(application_id, release_digest, publisher_ref=publisher_ref,
            release_notes=release_notes, require_application_catalog=require_application_catalog,
            channel=channel, require_current_channel=True)

    def prepare_prerelease(self, application_id: str, release_digest: str, *,
                           publisher_ref: str, release_notes: str = "") -> dict[str, Any]:
        """Seal installable assets before the distribution owner moves its Beta pointer."""
        return self._publish(application_id, release_digest, publisher_ref=publisher_ref,
            release_notes=release_notes, require_application_catalog=True,
            channel="prerelease", require_current_channel=False)

    def _publish(self, application_id: str, release_digest: str, *, publisher_ref: str,
                 release_notes: str, require_application_catalog: bool, channel: str,
                 require_current_channel: bool) -> dict[str, Any]:
        if channel not in {"stable", "prerelease"}:
            raise StableSourceProjectionError("unsupported registry publication channel")
        application = self.applications.store.get_application(application_id)
        if application.publisher_ref != publisher_ref:
            raise StableSourceProjectionError("only the Application publisher may project stable source")
        if not allows_public_application_release(application_id, application.legacy_project_id):
            raise StableSourceProjectionError("This Application is private-only")
        if application.visibility != "public":
            raise StableSourceProjectionError("stable source projection is limited to public Applications")
        channels = self.applications.store.get_channels(application_id).get("channels") or {}
        if require_current_channel and channels.get(channel) != release_digest:
            raise StableSourceProjectionError(f"source projection requires the exact current {channel} release")
        release = self.applications.store.get_release(application_id, release_digest)
        path = self._path(application_id, release_digest, channel=channel)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if path.is_file():
                payload = json.loads(path.read_text(encoding="utf-8"))
                if payload.get("release_digest") != release_digest:
                    raise StableSourceProjectionError(
                        "stable source projection identity mismatch"
                    )
                if not require_application_catalog or has_installable_distribution(payload,
                        application_id=application_id, project_id=release.project_release.project_id,
                        release_digest=release_digest):
                    return payload
            result = dict(
                self.publisher(
                    application=application.to_dict(),
                    release=release.to_dict(),
                    release_notes=str(release_notes or "").strip()[:20_000],
                    **({"channel": channel} if channel != "stable" else {}),
                )
            )
            repository = str(result.get("repository") or "").strip()
            commit = str(result.get("commit") or "").strip()
            projected_revision = str(result.get("source_revision") or "").strip()
            expected_revision = release.project_release.source_ref.revision
            if not repository or not commit or projected_revision != expected_revision:
                raise StableSourceProjectionError(
                    "source publisher returned incomplete or mismatched evidence"
                )
            receipt = {
                "schema": "adaos.application.stable_source_projection.v1",
                "application_id": application_id,
                "release_digest": release_digest,
                "source_revision": expected_revision,
                "repository": repository,
                "commit": commit,
                "publisher_ref": publisher_ref,
                "published_at": utc_now(),
                "channel": channel,
            }
            semantic_publication = result.get("semantic_publication")
            application_catalog_publication = result.get(
                "application_catalog_publication"
            )
            if require_application_catalog and (
                not isinstance(semantic_publication, Mapping)
                or semantic_publication.get("status") != "prepared"
                or not isinstance(application_catalog_publication, Mapping)
                or application_catalog_publication.get("status") != "prepared"
                or application_catalog_publication.get("application_id")
                != application_id
                or application_catalog_publication.get("release_digest")
                != release_digest
            ):
                raise StableSourceProjectionError(
                    "registry publication did not return the exact portable semantic "
                    "and public Application catalog evidence"
                )
            if isinstance(semantic_publication, Mapping):
                receipt["semantic_publication"] = dict(semantic_publication)
            if isinstance(application_catalog_publication, Mapping):
                receipt["application_catalog_publication"] = dict(
                    application_catalog_publication
                )
            if isinstance(result.get("default_distribution"), Mapping):
                receipt["default_distribution"] = dict(result["default_distribution"])
            if require_application_catalog and not has_installable_distribution(receipt,
                    application_id=application_id, project_id=release.project_release.project_id,
                    release_digest=release_digest):
                raise StableSourceProjectionError(
                    "registry publication did not return the exact sealed install distribution"
                )
            atomic_write_json(path, receipt)
        return receipt

    def inspect(
        self, application_id: str, release_digest: str
    ) -> dict[str, Any] | None:
        """Read one immutable source-registry receipt without publishing."""

        path = self._path(str(application_id), str(release_digest))
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise StableSourceProjectionError(
                "stable source projection receipt is unreadable"
            ) from exc
        if (
            not isinstance(payload, Mapping)
            or payload.get("application_id") != application_id
            or payload.get("release_digest") != release_digest
        ):
            raise StableSourceProjectionError(
                "stable source projection receipt identity mismatch"
            )
        return dict(payload)


__all__ = [
    "GitStableSourcePublisher",
    "StableSourceProjectionError",
    "StableSourceProjectionService",
]
