from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from adaos.domain.application import ApplicationRelease, allows_public_application_release, utc_now
from adaos.services.artifact_pipeline.attestation_sets import ReleaseAttestationSet
from adaos.services.artifact_pipeline.candidates import (
    GENESIS_RELEASE_DIGEST,
    CandidateRecord,
    CandidateStore,
    assert_promotable,
)
from adaos.services.artifact_pipeline.channels import ChannelPointer, ReleaseRepository
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.artifact_pipeline.releases import ReleasePlan
from adaos.services.artifact_pipeline.storage import mutation_lock

from .service import ApplicationService, ApplicationServiceError
from .distribution_journal import DistributionOperationJournal


class ApplicationDistributionError(ApplicationServiceError):
    pass


class DistributionOutcomeUnknown(ApplicationDistributionError):
    pass


class DistributionRemote(Protocol):
    def put_release(self, plan: ReleasePlan, archives: Mapping[str, bytes]) -> None: ...

    def get_release(self, project_id: str, release_digest: str) -> ReleasePlan: ...

    def get_channel(self, project_id: str, channel: str = "stable") -> ChannelPointer: ...

    def fetch_package(self, package: Any) -> bytes: ...

    def set_channel(
        self,
        plan: ReleasePlan,
        channel: str = "stable",
        *,
        expected_release_digest: str | None,
    ) -> ChannelPointer: ...

    def clear_channel(
        self,
        project_id: str,
        channel: str,
        *,
        expected_release_digest: str,
    ) -> ChannelPointer: ...


class ProvenanceAdmission(Protocol):
    release_sets: Any

    def verify_release_plan(self, plan: ReleasePlan) -> Mapping[str, Any]: ...


def _missing(exc: Exception) -> bool:
    return (
        isinstance(exc, FileNotFoundError)
        or getattr(exc, "status_code", None) == 404
        or str(getattr(exc, "error_code", "") or "")
        in {"release_not_found", "channel_not_found", "package_not_found"}
    )


def read_candidate_release_projection(
    applications: ApplicationService,
    application_id: str,
    candidate_id: str,
    *,
    publisher_ref: str,
    candidates: CandidateStore | None = None,
    releases: ReleaseRepository | None = None,
) -> ApplicationRelease:
    """Read the exact local Candidate for access verification."""
    application = applications.store.get_application(application_id)
    if application.publisher_ref != publisher_ref:
        raise ApplicationDistributionError("only the Application publisher may verify a candidate")
    state = applications.store.state_dir / "artifact_pipeline"
    if candidates is None:
        candidates = CandidateStore(state / "candidates")
    if releases is None:
        releases = ReleaseRepository(state / "release-cache")
    candidate = candidates.load(candidate_id)
    if candidate.project_id != application.legacy_project_id:
        raise ApplicationDistributionError("candidate belongs to another Application")
    plan = releases.get_release(candidate.project_id, candidate.release_digest)
    if candidate.release_digest != str(plan.release.release_digest):
        raise ApplicationDistributionError("candidate and immutable ProjectRelease digests differ")
    if not candidate.validation_evidence:
        raise ApplicationDistributionError("candidate has no deterministic validation evidence")
    return ApplicationRelease(
        application_id=application_id,
        publisher_ref=publisher_ref,
        project_release=plan.release,
        accepted_candidate_id=candidate.candidate_id,
        acceptance_evidence=candidate.validation_evidence,
        provenance_refs=(candidate.digest, candidate.release_digest),
        lifecycle="candidate",
    )


@dataclass(slots=True)
class ApplicationDistributionService:
    applications: ApplicationService
    candidates: CandidateStore
    releases: ReleaseRepository
    packages: ContentAddressedPackageStore
    remote: DistributionRemote
    admission: ProvenanceAdmission
    addressed_report_validator: Callable[
        [str, str, tuple[str, ...]], Mapping[str, Any]
    ] | None = None
    release_announcer: Callable[[str, str], list[dict[str, Any]]] | None = None
    clock: Callable[[], str] = utc_now
    prepare_candidate_distribution: Callable[[str], None] | None = None
    verify_candidate_tests: Callable[[CandidateRecord], Mapping[str, Any]] | None = None
    prepare_prerelease_catalog: Callable[..., Mapping[str, Any]] | None = None

    def _require_candidate_tests(self, candidate: CandidateRecord) -> dict[str, Any]:
        if self.verify_candidate_tests is None:
            raise ApplicationDistributionError("Application publication requires a test acceptance verifier")
        receipt = dict(self.verify_candidate_tests(candidate))
        unsigned = {key: value for key, value in receipt.items() if key != "receipt_digest"}
        from adaos.domain.artifact_release import canonical_payload_digest
        if (receipt.get("schema") != "adaos.application.test_acceptance.v1"
                or receipt.get("status") != "passed"
                or receipt.get("published_release_digest") != candidate.release_digest
                or receipt.get("receipt_digest") != canonical_payload_digest(unsigned)
                or any(receipt.get(key) != getattr(candidate, key)
                       for key in ("candidate_id", "project_id", "package_digest", "release_digest"))):
            raise ApplicationDistributionError("Application test acceptance differs from the exact Candidate")
        return receipt

    @property
    def root(self) -> Path:
        path = self.applications.store.root / "distribution"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _load_operation(self, candidate_id: str) -> dict[str, Any] | None:
        try:
            return DistributionOperationJournal(self.applications.store.state_dir).get(candidate_id)
        except FileNotFoundError:
            return None
        except ValueError as exc:
            raise ApplicationDistributionError(str(exc)) from exc

    def _save_operation(self, operation: Mapping[str, Any]) -> None:
        DistributionOperationJournal(self.applications.store.state_dir).save(operation)

    def _candidate_plan(
        self,
        application_id: str,
        candidate_id: str,
        publisher_ref: str,
        *,
        allow_completed_stable: bool = False,
    ) -> tuple[CandidateRecord, ReleasePlan]:
        application = self.applications.store.get_application(application_id)
        if application.publisher_ref != publisher_ref:
            raise ApplicationDistributionError("only the Application publisher may publish releases")
        candidate = self.candidates.load(candidate_id)
        if candidate.project_id != application.legacy_project_id:
            raise ApplicationDistributionError("candidate belongs to another Application")
        plan = self.releases.get_release(candidate.project_id, candidate.release_digest)
        channels = self.applications.store.get_channels(application_id).get("channels") or {}
        stable = (
            self.applications.store.get_release(application_id, str(channels["stable"])).project_release
            if channels.get("stable")
            else None
        )
        observed = (
            self._channel_or_none(candidate.project_id, "stable")
            if stable is None or stable.release_digest != candidate.release_digest
            else None
        )
        if observed is not None and observed.release_digest == candidate.release_digest:
            # Compatibility/Workspace publication may move the shared Project
            # channel before the Application aggregate catches up. Validate the
            # accepted Candidate against its recorded Project base, then let
            # _move_channel adopt the observed exact release into the lagging
            # local Application channel. This also supports skipping a
            # Project-only source release without inventing an ApplicationRelease.
            if candidate.base_release_digest != GENESIS_RELEASE_DIGEST:
                try:
                    stable = self.applications.store.get_release(
                        application_id,
                        candidate.base_release_digest,
                    ).project_release
                except FileNotFoundError:
                    stable = self.releases.get_release(
                        candidate.project_id,
                        candidate.base_release_digest,
                    ).release
            else:
                stable = None
        elif stable is None and observed is not None:
            stable = self.remote.get_release(
                candidate.project_id,
                observed.release_digest,
            ).release
        if stable is not None and stable.release_digest == candidate.release_digest:
            operation = self._load_operation(candidate_id)
            stable_state = (
                (operation.get("publications") or {}).get("stable")
                if isinstance(operation, Mapping)
                else None
            )
            if allow_completed_stable and isinstance(stable_state, Mapping) and stable_state.get("status") == "completed":
                return candidate, plan
        assert_promotable(candidate, plan.release, stable)
        return candidate, plan

    def project_release_is_current(self, candidate_id: str) -> bool:
        """Verify that the exact Candidate is already the shared Project stable."""

        candidate = self.candidates.load(candidate_id)
        plan = self.releases.get_release(candidate.project_id, candidate.release_digest)
        observed = self._channel_or_none(candidate.project_id, "stable")
        if observed is None or observed.release_digest != candidate.release_digest:
            return False
        if self._remote_release(plan) is None:
            return False
        self._provenance(plan)
        return True

    def _provenance(self, plan: ReleasePlan) -> tuple[dict[str, Any], ReleaseAttestationSet]:
        receipt = dict(self.admission.verify_release_plan(plan))
        if receipt.get("status") != "verified":
            raise ApplicationDistributionError("release provenance admission did not verify")
        if self.admission.release_sets is None:
            raise ApplicationDistributionError("an exact release attestation binding is required")
        digest = str(plan.release.release_digest or plan.release.computed_digest())
        try:
            raw = self.admission.release_sets.get_release_attestation_set(
                plan.release.project_id,
                digest,
            )
            binding = (
                raw if isinstance(raw, ReleaseAttestationSet) else ReleaseAttestationSet.from_mapping(raw)
            ).validate_plan(plan)
        except Exception as exc:
            raise ApplicationDistributionError(f"release attestation binding is invalid: {exc}") from exc
        return receipt, binding

    def _new_operation(
        self,
        application_id: str,
        candidate: CandidateRecord,
        binding: ReleaseAttestationSet,
    ) -> dict[str, Any]:
        return {
            "schema": "adaos.application.distribution_operation.v1",
            "application_id": application_id,
            "candidate_id": candidate.candidate_id,
            "release_digest": candidate.release_digest,
            "attestation_set_digest": binding.attestation_set_digest,
            "upload": {"status": "ready"},
            "publications": {},
            "created_at": self.clock(),
            "updated_at": self.clock(),
        }

    def _operation(
        self,
        application_id: str,
        candidate: CandidateRecord,
        binding: ReleaseAttestationSet,
    ) -> dict[str, Any]:
        operation = self._load_operation(candidate.candidate_id)
        if operation is None:
            operation = self._new_operation(application_id, candidate, binding)
            self._save_operation(operation)
        if (
            operation.get("application_id") != application_id
            or operation.get("release_digest") != candidate.release_digest
            or operation.get("attestation_set_digest") != binding.attestation_set_digest
        ):
            raise ApplicationDistributionError("distribution operation identity conflict")
        return operation

    def _remote_release(self, plan: ReleasePlan) -> ReleasePlan | None:
        digest = str(plan.release.release_digest)
        try:
            observed = self.remote.get_release(plan.release.project_id, digest)
        except Exception as exc:
            if _missing(exc):
                return None
            raise
        if observed != plan:
            raise ApplicationDistributionError("remote immutable release differs from accepted Trial")
        return observed

    def _ensure_uploaded(self, operation: dict[str, Any], plan: ReleasePlan) -> None:
        upload = operation["upload"]
        if upload.get("status") == "completed":
            if self._remote_release(plan) is None:
                raise ApplicationDistributionError("completed upload is missing remotely")
            return
        if upload.get("status") in {"dispatching", "unknown"}:
            raise DistributionOutcomeUnknown(
                "release upload outcome is unknown; reconcile before retry"
            )
        observed = self._remote_release(plan)
        if observed is not None:
            upload.update({"status": "completed", "completed_via": "observation", "updated_at": self.clock()})
            self._save_operation(operation)
            return
        archives = {package.digest: self.packages.read(package.digest) for package in plan.packages}
        upload.update({"status": "dispatching", "updated_at": self.clock()})
        self._save_operation(operation)
        try:
            self.remote.put_release(plan, archives)
        except Exception as exc:
            upload.update(
                {
                    "status": "unknown",
                    "last_error": f"{type(exc).__name__}: {exc}"[:1024],
                    "updated_at": self.clock(),
                }
            )
            self._save_operation(operation)
            raise DistributionOutcomeUnknown(
                "release upload outcome is unknown; reconcile before retry"
            ) from exc
        if self._remote_release(plan) is None:
            raise ApplicationDistributionError("remote did not expose acknowledged release")
        upload.update({"status": "completed", "completed_via": "write_acknowledgement", "updated_at": self.clock()})
        self._save_operation(operation)

    def _release_projection(
        self,
        application_id: str,
        publisher_ref: str,
        candidate: CandidateRecord,
        plan: ReleasePlan,
        binding: ReleaseAttestationSet,
        addresses_report_ids: tuple[str, ...],
    ) -> ApplicationRelease:
        try:
            existing = self.applications.store.get_release(application_id, candidate.release_digest)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if (
                existing.publisher_ref != publisher_ref
                or existing.accepted_candidate_id != candidate.candidate_id
                or existing.project_release != plan.release
                or existing.addresses_report_ids != tuple(sorted(set(addresses_report_ids)))
            ):
                raise ApplicationDistributionError("immutable ApplicationRelease differs from accepted Trial")
            return existing
        accepted = [item.to_dict() for item in candidate.trials if item.status == "accepted"]
        provenance_refs = tuple(
            sorted(
                {
                    str(binding.attestation_set_digest),
                    *(str(item.attestation_digest) for item in binding.attestations),
                }
            )
        )
        return ApplicationRelease(
            application_id=application_id,
            publisher_ref=publisher_ref,
            project_release=plan.release,
            accepted_candidate_id=candidate.candidate_id,
            acceptance_evidence=tuple([*candidate.validation_evidence, *accepted]),
            provenance_refs=provenance_refs,
            addresses_report_ids=addresses_report_ids,
            lifecycle="trial",
            published_at=self.clock(),
        )

    def _register_release(self, release: ApplicationRelease) -> ApplicationRelease:
        return self.applications.register_release(release)

    def candidate_release_projection(
        self,
        application_id: str,
        candidate_id: str,
        *,
        publisher_ref: str,
    ) -> ApplicationRelease:
        """Return a non-installable release view for pre-publication verification."""

        return read_candidate_release_projection(
            self.applications, application_id, candidate_id, publisher_ref=publisher_ref,
            candidates=self.candidates, releases=self.releases,
        )

    def _validate_addressed_reports(
        self,
        application_id: str,
        release_digest: str,
        report_ids: tuple[str, ...],
    ) -> dict[str, Any]:
        if not report_ids:
            return {"ok": True, "validated_report_ids": []}
        if self.addressed_report_validator is None or self.release_announcer is None:
            raise ApplicationDistributionError(
                "addressed Development Reports require validation and announcement services"
            )
        try:
            return dict(
                self.addressed_report_validator(application_id, release_digest, report_ids)
            )
        except Exception as exc:
            raise ApplicationDistributionError(
                f"addressed Development Reports failed preflight: {exc}"
            ) from exc

    def _require_application_verification(
        self,
        release: ApplicationRelease,
        *,
        stage: str,
    ) -> dict[str, Any]:
        from .access_management import ApplicationAccessManagementService

        try:
            return ApplicationAccessManagementService(
                self.applications
            ).admit_release_stage(
                release.application_id,
                release_digest=release.release_digest,
                stage=stage,
                candidate_release=release,
            )
        except Exception as exc:
            raise ApplicationDistributionError(str(exc)) from exc

    def _announce_addressed_reports(
        self,
        operation: dict[str, Any],
        *,
        application_id: str,
        release_digest: str,
        stage: str,
        report_ids: tuple[str, ...],
    ) -> dict[str, Any]:
        announcements = operation.setdefault("report_announcements", {})
        current = announcements.get(stage)
        if isinstance(current, Mapping) and current.get("status") == "completed":
            return dict(current)
        if not report_ids:
            receipt = {
                "status": "completed",
                "report_count": 0,
                "completed_at": self.clock(),
            }
            announcements[stage] = receipt
            self._save_operation(operation)
            return receipt
        if self.release_announcer is None:
            raise ApplicationDistributionError(
                "addressed Development Reports require an announcement service"
            )
        announcements[stage] = {
            "status": "dispatching",
            "report_count": len(report_ids),
            "updated_at": self.clock(),
        }
        self._save_operation(operation)
        try:
            results = self.release_announcer(application_id, release_digest)
        except Exception as exc:
            announcements[stage] = {
                "status": "unknown",
                "report_count": len(report_ids),
                "last_error": f"{type(exc).__name__}: {exc}"[:1024],
                "updated_at": self.clock(),
            }
            self._save_operation(operation)
            raise DistributionOutcomeUnknown(
                "Development Report announcement outcome is unknown; retry publication"
            ) from exc
        receipt = {
            "status": "completed",
            "report_count": len(report_ids),
            "results": [dict(item) for item in results],
            "completed_at": self.clock(),
        }
        announcements[stage] = receipt
        self._save_operation(operation)
        return receipt

    def _channel_or_none(self, project_id: str, channel: str) -> ChannelPointer | None:
        try:
            return self.remote.get_channel(project_id, channel)
        except Exception as exc:
            if _missing(exc):
                return None
            raise

    def _move_channel(
        self,
        operation: dict[str, Any],
        *,
        application_id: str,
        publisher_ref: str,
        plan: ReleasePlan,
        channel: str,
        expected_release_digest: str | None,
        local_stabilization: bool = False,
    ) -> dict[str, Any]:
        publications = operation["publications"]
        state = publications.get(channel)
        if isinstance(state, Mapping) and state.get("status") == "completed":
            pointer = self._channel_or_none(plan.release.project_id, channel)
            if pointer is None or pointer.release_digest != plan.release.release_digest:
                raise ApplicationDistributionError("completed channel publication differs remotely")
        else:
            if isinstance(state, Mapping) and state.get("status") in {"dispatching", "unknown"}:
                raise DistributionOutcomeUnknown(
                    f"{channel} channel outcome is unknown; reconcile before retry"
                )
            observed = self._channel_or_none(plan.release.project_id, channel)
            if observed is not None and observed.release_digest == plan.release.release_digest:
                state = {"status": "completed", "completed_via": "observation", "pointer": observed.to_dict()}
            else:
                state = {
                    "status": "dispatching",
                    "expected_release_digest": expected_release_digest,
                    "updated_at": self.clock(),
                }
                publications[channel] = state
                self._save_operation(operation)
                try:
                    pointer = self.remote.set_channel(
                        plan,
                        channel,
                        expected_release_digest=expected_release_digest,
                    )
                except Exception as exc:
                    state.update(
                        {
                            "status": "unknown",
                            "last_error": f"{type(exc).__name__}: {exc}"[:1024],
                            "updated_at": self.clock(),
                        }
                    )
                    self._save_operation(operation)
                    raise DistributionOutcomeUnknown(
                        f"{channel} channel outcome is unknown; reconcile before retry"
                    ) from exc
                if pointer.release_digest != plan.release.release_digest:
                    raise ApplicationDistributionError("remote channel acknowledged another release")
                state = {
                    "status": "completed",
                    "completed_via": "write_acknowledgement",
                    "pointer": pointer.to_dict(),
                    "updated_at": self.clock(),
                }
            publications[channel] = state
            self._save_operation(operation)
        local_channels = self.applications.store.get_channels(application_id).get("channels") or {}
        observed_local = local_channels.get(channel)
        if observed_local != plan.release.release_digest:
            if observed_local != expected_release_digest:
                raise ApplicationDistributionError("local and Root channel generations diverged")
            if local_stabilization:
                # The private cutover advances only Stable. The public catalog
                # governs the release offered to subscribers.
                self.applications.store.set_channel(
                    application_id, channel, str(plan.release.release_digest),
                    expected_release_digest=expected_release_digest,
                )
            else:
                self.applications.move_channel(
                    application_id,
                    channel,
                    str(plan.release.release_digest),
                    publisher_ref=publisher_ref,
                    expected_release_digest=expected_release_digest,
                )
        return dict(state)

    def _clear_prerelease(
        self,
        operation: dict[str, Any],
        *,
        project_id: str,
        release_digest: str,
    ) -> dict[str, Any]:
        retirement = operation.get("prerelease_retirement")
        if isinstance(retirement, Mapping) and retirement.get("status") == "completed":
            if self._channel_or_none(project_id, "prerelease") is not None:
                raise ApplicationDistributionError("retired prerelease channel reappeared")
            return dict(retirement)
        if isinstance(retirement, Mapping) and retirement.get("status") in {"dispatching", "unknown"}:
            raise DistributionOutcomeUnknown(
                "prerelease retirement outcome is unknown; reconcile before retry"
            )
        observed = self._channel_or_none(project_id, "prerelease")
        if observed is None:
            retirement = {"status": "completed", "completed_via": "observation", "updated_at": self.clock()}
        else:
            if observed.release_digest != release_digest:
                raise ApplicationDistributionError("prerelease moved before stable retirement")
            retirement = {"status": "dispatching", "release_digest": release_digest, "updated_at": self.clock()}
            operation["prerelease_retirement"] = retirement
            self._save_operation(operation)
            try:
                cleared = self.remote.clear_channel(
                    project_id,
                    "prerelease",
                    expected_release_digest=release_digest,
                )
            except Exception as exc:
                retirement.update(
                    {
                        "status": "unknown",
                        "last_error": f"{type(exc).__name__}: {exc}"[:1024],
                        "updated_at": self.clock(),
                    }
                )
                self._save_operation(operation)
                raise DistributionOutcomeUnknown(
                    "prerelease retirement outcome is unknown; reconcile before retry"
                ) from exc
            retirement = {
                "status": "completed",
                "completed_via": "write_acknowledgement",
                "pointer": cleared.to_dict(),
                "updated_at": self.clock(),
            }
        operation["prerelease_retirement"] = retirement
        self._save_operation(operation)
        return dict(retirement)

    def publish_trial(
        self,
        application_id: str,
        candidate_id: str,
        *,
        publisher_ref: str,
        mode: str,
        expected_prerelease_digest: str | None = None,
        addresses_report_ids: tuple[str, ...] = (),
        release_notes: str = "",
        for_stabilization: bool = False,
    ) -> dict[str, Any]:
        if mode not in {"link_only", "prerelease"}:
            raise ApplicationDistributionError("Trial publication mode must be link_only or prerelease")
        with mutation_lock(self.applications.store.lock_path, timeout_s=30.0):
            application = self.applications.store.get_application(application_id)
            channels = self.applications.store.get_channels(application_id).get("channels") or {}
            if mode == "link_only" and channels.get("stable") and application.visibility == "public" and not for_stabilization:
                raise ApplicationDistributionError("public post-stable Trial must use prerelease")
            if mode == "prerelease":
                if not allows_public_application_release(application_id, application.legacy_project_id):
                    raise ApplicationDistributionError("This Application is private-only")
                if application.visibility != "public":
                    raise ApplicationDistributionError("private or link Application Trial requires a capability link")
                if not channels.get("stable"):
                    raise ApplicationDistributionError("public prerelease requires the first stable release")
            candidate, plan = self._candidate_plan(application_id, candidate_id, publisher_ref)
            if for_stabilization:
                try:
                    addresses_report_ids = self.applications.store.get_release(
                        application_id, candidate.release_digest,
                    ).addresses_report_ids
                except FileNotFoundError:
                    pass
            bounded_report_ids = tuple(
                sorted({str(item).strip() for item in addresses_report_ids if str(item).strip()})
            )
            if len(bounded_report_ids) > 200:
                raise ApplicationDistributionError(
                    "addresses_report_ids exceeds 200 items"
                )
            address_validation = self._validate_addressed_reports(
                application_id,
                str(plan.release.release_digest),
                bounded_report_ids,
            )
            # Finalize publishes the Project first. Its exact signed Stable
            # must be observed here, not admitted again as a new Beta against
            # itself (which incorrectly reports base_release_moved).
            if self.prepare_candidate_distribution is not None and not self.project_release_is_current(candidate_id):
                self.prepare_candidate_distribution(candidate_id)
            _, binding = self._provenance(plan)
            operation = self._operation(application_id, candidate, binding)
            release = self._release_projection(
                application_id, publisher_ref, candidate, plan, binding,
                bounded_report_ids,
            )
            verification = self._require_application_verification(
                release,
                stage="publication" if mode == "prerelease" else "trial",
            )
            self._ensure_uploaded(operation, plan)
            operation["test_acceptance"] = self._require_candidate_tests(candidate)
            release = self._register_release(release)
            publication: dict[str, Any] = {"mode": mode, "release": release.to_dict()}
            if mode == "prerelease":
                if self.prepare_prerelease_catalog is None:
                    raise ApplicationDistributionError("prerelease requires an installable catalog preparer")
                from .source_projection import has_installable_distribution
                preparation = {"status": "preparing", "release_digest": release.release_digest,
                               "updated_at": self.clock()}
                operation["prerelease_catalog"] = preparation
                self._save_operation(operation)
                try:
                    receipt = dict(self.prepare_prerelease_catalog(application_id, release.release_digest,
                        publisher_ref=publisher_ref, release_notes=release_notes))
                    if not has_installable_distribution(receipt, application_id=application_id,
                            project_id=plan.release.project_id, release_digest=release.release_digest):
                        raise ApplicationDistributionError("prerelease catalog has no exact sealed install distribution")
                except Exception as exc:
                    preparation.update(status="unknown", last_error=f"{type(exc).__name__}: {exc}"[:1024],
                                       updated_at=self.clock())
                    self._save_operation(operation)
                    raise
                preparation.update(status="completed", receipt=receipt, updated_at=self.clock())
                self._save_operation(operation)
                publication["registry_publication"] = receipt
                publication["channel"] = self._move_channel(
                    operation,
                    application_id=application_id,
                    publisher_ref=publisher_ref,
                    plan=plan,
                    channel="prerelease",
                    expected_release_digest=expected_prerelease_digest,
                )
            if not for_stabilization or "trial_publication" not in operation:
                operation["trial_publication"] = {
                    "status": "completed",
                    "mode": mode,
                    "completed_at": self.clock(),
                }
            operation["updated_at"] = self.clock()
            self._save_operation(operation)
            announcement = self._announce_addressed_reports(
                operation,
                application_id=application_id,
                release_digest=candidate.release_digest,
                stage=mode,
                report_ids=bounded_report_ids,
            )
            return {
                **publication,
                "verification": verification,
                "address_validation": address_validation,
                "report_announcement": announcement,
                "operation": operation,
            }

    def promote_stable(
        self,
        application_id: str,
        candidate_id: str,
        *,
        publisher_ref: str,
        expected_stable_digest: str | None,
        local_stabilization: bool = False,
    ) -> dict[str, Any]:
        with mutation_lock(self.applications.store.lock_path, timeout_s=30.0):
            candidate, plan = self._candidate_plan(
                application_id,
                candidate_id,
                publisher_ref,
                allow_completed_stable=True,
            )
            _, binding = self._provenance(plan)
            operation = self._operation(application_id, candidate, binding)
            trial = operation.get("trial_publication")
            channels = self.applications.store.get_channels(application_id).get("channels") or {}
            completed = operation.get("stable_promotion")
            if isinstance(completed, Mapping) and completed.get("status") == "completed":
                stable_state = (operation.get("publications") or {}).get("stable")
                if not isinstance(stable_state, Mapping):
                    raise ApplicationDistributionError("stable promotion receipt has no channel state")
                release = self.applications.store.get_release(
                    application_id, candidate.release_digest
                )
                announcement = self._announce_addressed_reports(
                    operation,
                    application_id=application_id,
                    release_digest=candidate.release_digest,
                    stage="stable",
                    report_ids=release.addresses_report_ids,
                )
                return {
                    "release": release.to_dict(),
                    "channel": dict(stable_state),
                    "report_announcement": announcement,
                    "operation": operation,
                }
            stable_state = (operation.get("publications") or {}).get("stable")
            stable_already_moved = (
                channels.get("stable") == candidate.release_digest
                and isinstance(stable_state, Mapping)
                and stable_state.get("status") == "completed"
            )
            if not local_stabilization:
                if not isinstance(trial, Mapping) or trial.get("status") != "completed":
                    raise ApplicationDistributionError("stable promotion requires a completed Trial publication")
                if not stable_already_moved:
                    if channels.get("stable") is None and trial.get("mode") != "link_only":
                        raise ApplicationDistributionError("first stable must bootstrap from an exact link-only Trial")
                    application = self.applications.store.get_application(application_id)
                    if channels.get("stable") is not None and application.visibility == "public":
                        if trial.get("mode") != "prerelease" or channels.get("prerelease") != candidate.release_digest:
                            raise ApplicationDistributionError("later stable must promote the exact current prerelease")
            retire_prerelease = not local_stabilization and trial.get("mode") == "prerelease"
            self._ensure_uploaded(operation, plan)
            operation["test_acceptance"] = self._require_candidate_tests(candidate)
            try:
                existing_release = self.applications.store.get_release(application_id, candidate.release_digest)
                addresses_report_ids = existing_release.addresses_report_ids
            except FileNotFoundError:
                addresses_report_ids = ()
            address_validation = self._validate_addressed_reports(
                application_id,
                candidate.release_digest,
                addresses_report_ids,
            )
            release = self._release_projection(
                application_id, publisher_ref, candidate, plan, binding,
                addresses_report_ids,
            )
            verification = self._require_application_verification(
                release,
                stage="publication",
            )
            release = self._register_release(release)
            channel = self._move_channel(
                operation,
                application_id=application_id,
                publisher_ref=publisher_ref,
                plan=plan,
                channel="stable",
                expected_release_digest=expected_stable_digest,
                local_stabilization=local_stabilization,
            )
            if retire_prerelease:
                self._clear_prerelease(
                    operation,
                    project_id=plan.release.project_id,
                    release_digest=candidate.release_digest,
                )
            operation["stable_promotion"] = {
                "status": "completed",
                "release_digest": candidate.release_digest,
                "completed_at": self.clock(),
            }
            operation["updated_at"] = self.clock()
            self._save_operation(operation)
            announcement = self._announce_addressed_reports(
                operation,
                application_id=application_id,
                release_digest=candidate.release_digest,
                stage="stable",
                report_ids=addresses_report_ids,
            )
            return {
                "release": release.to_dict(),
                "verification": verification,
                "channel": channel,
                "address_validation": address_validation,
                "report_announcement": announcement,
                "operation": operation,
            }

    def reconcile(self, candidate_id: str) -> dict[str, Any]:
        with mutation_lock(self.applications.store.lock_path, timeout_s=30.0):
            operation = self._load_operation(candidate_id)
            if operation is None:
                raise FileNotFoundError(f"distribution operation not found: {candidate_id}")
            plan = self.releases.get_release(
                self.candidates.load(candidate_id).project_id,
                str(operation["release_digest"]),
            )
            upload = operation.get("upload")
            if isinstance(upload, dict) and upload.get("status") in {"dispatching", "unknown"}:
                observed = self._remote_release(plan)
                if observed is None:
                    upload.update({"status": "ready", "reconciled_as": "not_applied", "updated_at": self.clock()})
                else:
                    for package in plan.packages:
                        archive = self.remote.fetch_package(package)
                        self.packages.put(archive, expected_digest=package.digest)
                    upload.update({"status": "completed", "completed_via": "reconciliation", "updated_at": self.clock()})
            publications = operation.get("publications")
            if isinstance(publications, dict):
                for channel, state in publications.items():
                    if not isinstance(state, dict) or state.get("status") not in {"dispatching", "unknown"}:
                        continue
                    pointer = self._channel_or_none(plan.release.project_id, channel)
                    if pointer is None:
                        state.update({"status": "ready", "reconciled_as": "not_applied", "updated_at": self.clock()})
                    elif pointer.release_digest == plan.release.release_digest:
                        state.update(
                            {
                                "status": "completed",
                                "completed_via": "reconciliation",
                                "pointer": pointer.to_dict(),
                                "updated_at": self.clock(),
                            }
                        )
                    else:
                        raise ApplicationDistributionError("remote channel differs from distribution intent")
            retirement = operation.get("prerelease_retirement")
            if isinstance(retirement, dict) and retirement.get("status") in {"dispatching", "unknown"}:
                pointer = self._channel_or_none(plan.release.project_id, "prerelease")
                if pointer is None:
                    retirement.update(
                        {"status": "completed", "completed_via": "reconciliation", "updated_at": self.clock()}
                    )
                elif pointer.release_digest == plan.release.release_digest:
                    retirement.update({"status": "ready", "reconciled_as": "not_applied", "updated_at": self.clock()})
                else:
                    raise ApplicationDistributionError("prerelease differs from retirement intent")
            operation["reconciled_at"] = self.clock()
            operation["updated_at"] = self.clock()
            self._save_operation(operation)
            return operation


__all__ = [
    "ApplicationDistributionError",
    "ApplicationDistributionService",
    "DistributionOutcomeUnknown",
    "DistributionRemote",
    "ProvenanceAdmission",
]
