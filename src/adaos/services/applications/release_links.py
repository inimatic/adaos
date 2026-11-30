"""Share an exact publisher release through the authenticated zonal Root."""

from __future__ import annotations

import hashlib
import io
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse
from zipfile import ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from adaos.domain.application import Application, ApplicationRelease
from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest
from adaos.services.artifact_pipeline.channels import RELEASE_PLAN_SCHEMA, ReleaseRepository
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore, verify_artifact_package
from adaos.services.artifact_pipeline.releases import ReleasePlan
from adaos.services.artifact_pipeline.storage import mutation_lock

from .access import TrialAccessService
from .cbs import ApplicationCBSService
from .cbs_admission import NativeApplicationCBSAdmissionService
from .service import ApplicationService


SCHEMA = "adaos.application.private_release_bundle.v1"
LINK_TOKEN = re.compile(r"[0-9a-f]{64}")
SUBNET_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")
MAX_BYTES = 50 * 1024 * 1024
MAX_PACKAGES = 256


class ReleaseLinkError(ValueError):
    pass


def _hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _expiry(value: str) -> str:
    try:
        expiry = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReleaseLinkError("Choose a release-link expiry with a timezone.") from exc
    now = datetime.now(timezone.utc)
    if expiry.tzinfo is None or not now < expiry <= now + timedelta(days=30):
        raise ReleaseLinkError("Choose a release-link expiry within the next 30 days.")
    return expiry.astimezone(timezone.utc).isoformat()


def parse_release_link(value: str) -> tuple[str, str, str]:
    url = urlparse(str(value or "").strip())
    parts = url.path.split("/")
    tokens = parse_qs(url.query, max_num_fields=1).get("token", ())
    if (url.scheme != "adaos" or url.netloc != "applications" or len(parts) != 4
            or parts[:2] != ["", "release"] or not SUBNET_ID.fullmatch(parts[2])
            or not LINK_TOKEN.fullmatch(parts[3]) or len(tokens) != 1
            or not LINK_TOKEN.fullmatch(tokens[0]) or url.fragment or url.params):
        raise ReleaseLinkError("Paste the complete private Application release link.")
    return f"subnet:{parts[2]}", parts[3], tokens[0]


def share_candidate(lifecycle: Mapping[str, Any], digest: str) -> str | None:
    candidate = lifecycle.get("candidate") or {}
    runtime = lifecycle.get("runtime") or {}
    if (runtime.get("source") == "local_trial" and runtime.get("release_digest") == digest
            and runtime.get("admission") in {"admitted", "expiring"}
            and candidate.get("release_digest") == digest and candidate.get("accepted")
            and not candidate.get("publication_blocker") and not lifecycle.get("test_recovery")):
        return str(candidate.get("candidate_id") or "") or None
    return None


class ApplicationReleaseLinks:
    def __init__(self, service: ApplicationService, *, state_dir: Path,
                 release_provider: Any, root: Any, source_branch: str):
        self.service = service
        self.state_dir = state_dir
        artifact_root = state_dir / "artifact_pipeline"
        self.packages = ContentAddressedPackageStore(artifact_root / "packages")
        self.releases = ReleaseRepository(artifact_root / "release-cache", source_branch=source_branch)
        self.release_provider = release_provider
        self.root = root
        self.transport = {"verify": root.verify, "cert": root.cert}
        self.source_branch = source_branch

    def issue(self, application_id: str, *, stage: str, release_digest: str, expected_revision: int,
              publisher_ref: str, recipient_ref: str, expires_at: str, idempotency_key: str,
              lifecycle: Mapping[str, Any], verify_beta: Any) -> dict[str, Any]:
        application = self.service.store.get_application(application_id)
        if (application.publisher_ref != publisher_ref or application.kind != "application"
                or application.lifecycle != "active" or application.protection.get("system_application")):
            raise ReleaseLinkError("Only the publisher can share an active Application release.")
        if (application.revision != expected_revision or lifecycle.get("transition")
                or (lifecycle.get("operation") or {}).get("status") in {"applying", "unknown", "reconciling"}):
            raise ReleaseLinkError("Refresh the Application before sharing this release.")
        if (not recipient_ref.startswith("subnet:") or not SUBNET_ID.fullmatch(recipient_ref.removeprefix("subnet:"))
                or recipient_ref == publisher_ref):
            raise ReleaseLinkError("Select another Hub in the publisher's zone.")
        expiry = _expiry(expires_at)
        release = self.service.store.get_release(application_id, release_digest)
        if stage == "beta":
            if share_candidate(lifecycle, release_digest) != release.accepted_candidate_id:
                raise ReleaseLinkError("Select the accepted Beta and verify its tests before sharing.")
            verify_beta(release.accepted_candidate_id)
        elif stage == "stable":
            channels = self.service.store.get_channels(application_id).get("channels") or {}
            if release_digest != channels.get("stable"):
                raise ReleaseLinkError("Refresh the current Stable release before sharing.")
        else:
            raise ReleaseLinkError("Only Beta and Stable releases can be shared.")
        plan = self.release_provider.get_release(application.legacy_project_id, release_digest)
        if plan.release != release.project_release or plan.release.source_branch != self.source_branch:
            raise ReleaseLinkError("The retained package plan does not match the reviewed release.")
        link_id = _hex(f"application.release-link\n{publisher_ref}\n{idempotency_key}")
        token = TrialAccessService(self.service)._token("private-release:" + link_id).removeprefix("tal_")
        archive = self._export(application, release, plan, stage=stage, link_id=link_id, recipient_ref=recipient_ref)
        result = self.root.client.issue_application_release_link(
            link_id, recipient_ref=recipient_ref, expires_at=expiry, archive=archive,
            archive_digest="sha256:" + hashlib.sha256(archive).hexdigest(),
            token_hash="sha256:" + _hex(token), **self.transport,
        )
        if result.get("ok") is not True or result.get("link_id") != link_id:
            raise ReleaseLinkError("Root did not acknowledge the exact release link. Retry the same request.")
        return {"link_id": link_id, "link": f"adaos://applications/release/{publisher_ref.removeprefix('subnet:')}/{link_id}?token={token}",
                "recipient_ref": recipient_ref, "zone": result.get("zone"), "expires_at": expiry,
                "release_digest": release_digest, "stage": stage, "version": plan.release.version}

    def _export(self, application: Application, release: ApplicationRelease, plan: ReleasePlan, *,
                stage: str, link_id: str, recipient_ref: str) -> bytes:
        portable = replace(application, visibility="link", protection={}, derived_from=None, revision=1,
                           publisher={**application.publisher, "trust_relation": "unverified"})
        entitled = replace(release, acceptance_evidence=({"status": "accepted"},), addresses_report_ids=())
        metadata = {"schema": SCHEMA, "link_id": link_id, "recipient_ref": recipient_ref, "stage": stage,
                    "source_branch": self.source_branch, "application": portable.to_dict(), "release": entitled.to_dict(),
                    "release_plan": {"schema": RELEASE_PLAN_SCHEMA, **plan.explain()},
                    "semantic_release": self._semantic_release(application, release.release_digest)}
        result = io.BytesIO()
        if not 0 < len(plan.packages) <= MAX_PACKAGES:
            raise ReleaseLinkError("Release closure exceeds the private link package limit.")
        with ZipFile(result, "w", compression=ZIP_STORED) as archive:
            archive.writestr(ZipInfo("release.json"), canonical_json_bytes(metadata))
            seen = set()
            for package in plan.packages:
                if package.digest in seen:
                    continue
                seen.add(package.digest)
                content = self.release_provider.fetch_package(package)
                if verify_artifact_package(content, expected_digest=package.digest).ref != package:
                    raise ReleaseLinkError("A package in the release closure changed identity.")
                if result.tell() + len(content) > MAX_BYTES:
                    raise ReleaseLinkError("The release exceeds the private link archive limit.")
                archive.writestr(ZipInfo(self._package_path(package.digest)), content)
        if result.tell() > MAX_BYTES:
            raise ReleaseLinkError("The release exceeds the private link archive limit.")
        return result.getvalue()

    def _semantic_release(self, application: Application, release_digest: str) -> dict[str, Any] | None:
        cbs = ApplicationCBSService(self.state_dir)
        admissions = NativeApplicationCBSAdmissionService(self.state_dir)
        refs = dict.fromkeys((f"application:{application.application_id}", f"application:{application.legacy_project_id}",
                             *(item["presentation_ref"] for item in application.entrypoints)))
        for ref in refs:
            canonical_ref = cbs.resolve_application_ref(ref)
            admission = admissions.find_by_project_release(release_digest, application_ref=canonical_ref)
            if admission is None:
                continue
            compilation = cbs.inspect_digest(canonical_ref, admission["compilation_digest"])
            if compilation is None or compilation.get("semantic_revision_digest") != admission["semantic_revision_digest"]:
                raise ReleaseLinkError("The exact release binding contract must be restored before sharing.")
            if not compilation.get("requirements"):
                return None
            projection = {"schema": "adaos.semantic_registry.application_release.v1", "application_ref": canonical_ref,
                          "project_id": application.legacy_project_id, "project_release_digest": release_digest,
                          "compilation_digest": admission["compilation_digest"],
                          "semantic_revision_digest": admission["semantic_revision_digest"],
                          "requirements": compilation["requirements"]}
            return {**projection, "projection_digest": canonical_payload_digest(projection)}
        return None

    @staticmethod
    def _package_path(digest: str) -> str:
        return f"packages/{digest.removeprefix('sha256:')}.zip"

    def plan_install(self, link: str, *, actor_ref: str, subnet_ref: str,
                     webspace_id: str = "desktop") -> dict[str, Any]:
        publisher_ref, link_id, token = parse_release_link(link)
        redemption_id = _hex(f"application.release-link\n{subnet_ref}\n{link_id}")
        raw = self.root.client.redeem_application_release_link(
            link_id, publisher_ref=publisher_ref, token=token, redemption_id=redemption_id, **self.transport,
        )
        app, release, stage = self._import(raw, publisher_ref=publisher_ref, recipient_ref=subnet_ref, link_id=link_id)
        try:
            current = self.service.store.get_installation(app.application_id)
        except FileNotFoundError:
            current = None
        result = {"application_id": app.application_id, "title": app.display["title"], "publisher_ref": publisher_ref,
                  "release_digest": release.release_digest, "version": release.project_release.version, "stage": stage}
        existing = current if current is not None and current.status == "active" else None
        if existing and existing.installed_release_digest == release.release_digest:
            return {**result, "status": "already_installed"}
        self.service.store.put_release_link_redemption(redemption_id, {
            "link_id": link_id, "application_id": app.application_id,
            "release_digest": release.release_digest, "recipient_subnet_ref": subnet_ref,
        })
        operation = self.service.plan_operation(
            app.application_id, "update" if existing else "install", release_digest=release.release_digest,
            expected_revision=current.revision if current is not None else 0,
            actor_ref=actor_ref, subnet_ref=subnet_ref, capability="applications.plan",
            idempotency_key=f"release-link:{redemption_id}:{current.revision if current is not None else 0}:{_hex(webspace_id)}",
            access_redemption_id=redemption_id, webspace_id=webspace_id,
        )
        return {**result, "status": operation.status, "operation": operation.to_dict()}

    def _import(self, raw: bytes, *, publisher_ref: str, recipient_ref: str,
                link_id: str) -> tuple[Application, ApplicationRelease, str]:
        if len(raw) > MAX_BYTES:
            raise ReleaseLinkError("The release exceeds the private link archive limit.")
        try:
            with ZipFile(io.BytesIO(raw)) as archive:
                metadata = self._read_bundle_manifest(archive)
                if (metadata.get("schema") != SCHEMA or metadata.get("link_id") != link_id
                        or metadata.get("recipient_ref") != recipient_ref or metadata.get("stage") not in {"beta", "stable"}):
                    raise ReleaseLinkError("The downloaded content does not match this invitation.")
                if metadata.get("source_branch") != self.source_branch:
                    raise ReleaseLinkError("Use a Hub on the same release list as the issuer.")
                app = Application.from_mapping(metadata["application"])
                release = ApplicationRelease.from_mapping(metadata["release"])
                plan = ReleasePlan.from_mapping(metadata["release_plan"])
                if (app.publisher_ref != publisher_ref or release.publisher_ref != publisher_ref
                        or app.application_id != release.application_id or app.legacy_project_id != plan.release.project_id
                        or app.visibility != "link" or app.kind != "application" or app.lifecycle != "active"
                        or app.protection.get("system_application")
                        or plan.release != release.project_release or plan.release.source_branch != self.source_branch):
                    raise ReleaseLinkError("The downloaded release does not match its publisher or exact package plan.")
                packages = {self._package_path(package.digest): package for package in plan.packages}
                if not packages or set(archive.namelist()) != {"release.json", *packages}:
                    raise ReleaseLinkError("The downloaded release has an incomplete package closure.")
                for name, package in packages.items():
                    self._verify_bundle_package(archive, name, package)
                semantic = metadata.get("semantic_release")
                if semantic is not None and (not isinstance(semantic, Mapping)
                        or semantic.get("project_id") != app.legacy_project_id
                        or semantic.get("project_release_digest") != release.release_digest
                        or semantic.get("application_ref") not in {
                            f"application:{app.application_id}", f"application:{app.legacy_project_id}",
                            *(item["presentation_ref"] for item in app.entrypoints),
                        }):
                    raise ReleaseLinkError("The release binding contract belongs to another Application or release.")
                stage = str(metadata["stage"])
                self._register(app, release, plan, archive, packages, semantic)
                self.service.store.record_release_link_stage(app.application_id, release.release_digest, stage)
                return app, release, stage
        except (BadZipFile, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ReleaseLinkError("Ask the publisher for a fresh invitation. The release archive is invalid.") from exc

    @staticmethod
    def _read_bundle_manifest(archive: ZipFile) -> dict[str, Any]:
        files = archive.infolist()
        if (len(files) > MAX_PACKAGES + 1 or len({entry.filename for entry in files}) != len(files)
                or any(entry.compress_type != ZIP_STORED for entry in files)
                or sum(entry.file_size for entry in files) > MAX_BYTES):
            raise ReleaseLinkError("The release archive exceeds the expected package bounds.")
        value = json.loads(archive.read("release.json"))
        if not isinstance(value, dict):
            raise ReleaseLinkError("The release archive has no valid manifest.")
        return value

    @staticmethod
    def _verify_bundle_package(archive: ZipFile, name: str, package: Any) -> None:
        if verify_artifact_package(archive.read(name), expected_digest=package.digest).ref != package:
            raise ReleaseLinkError("A package in the downloaded release failed identity verification.")

    def _register(self, app: Application, release: ApplicationRelease, plan: ReleasePlan,
                  archive: ZipFile, packages: Mapping[str, Any], semantic: Mapping[str, Any] | None) -> None:
        store = self.service.store
        with mutation_lock(store.lock_path, timeout_s=30.0):
            try:
                existing = store.get_application(app.application_id)
            except FileNotFoundError:
                existing = None
            if existing and (existing.publisher_ref != app.publisher_ref or existing.legacy_project_id != app.legacy_project_id
                             or existing.kind != "application" or existing.lifecycle != "active"
                             or existing.protection.get("system_application")):
                raise ReleaseLinkError("An Application with this identity already belongs to this Hub.")
            if any(other.application_id != app.application_id and other.legacy_project_id == app.legacy_project_id
                   for other in store.list_applications()):
                raise ReleaseLinkError("An installed or retained Application already uses this Project identity.")
            for name, package in packages.items():
                self.packages.put(archive.read(name), expected_digest=package.digest)
            self.releases.put_release(plan)
            if existing is None:
                self.service.register(app)
            try:
                retained = store.get_release(app.application_id, release.release_digest)
            except FileNotFoundError:
                self.service.register_release(release)
            else:
                if (retained.project_release != release.project_release
                        or retained.permission_profile != release.permission_profile
                        or retained.application_roles != release.application_roles
                        or retained.setup_contract != release.setup_contract):
                    raise ReleaseLinkError("The retained release differs from the private release.")
            if semantic is not None:
                ApplicationCBSService(self.state_dir).import_semantic_requirement_set(
                    application_id=app.application_id, semantic_release=semantic,
                )

    def revoke(self, link_id: str) -> dict[str, Any]:
        if not LINK_TOKEN.fullmatch(link_id):
            raise ReleaseLinkError("Select the exact private release link to revoke.")
        return self.root.client.revoke_application_release_link(link_id, **self.transport)
