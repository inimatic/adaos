"""Application-facing registry and inspection service for Builder CBS compilations."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from adaos.domain.artifact_release import WorkspaceLock, canonical_payload_digest
from adaos.domain.capability_binding_state import (
    ApplicationRequirement,
    CapabilityContract,
    EvidenceAssessment,
    EvidenceClaim,
)
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.artifact_pipeline.workspace_observation import WorkspaceLockObservation
from adaos.services.builder.cbs import compile_prototype_cbs, validate_cbs_compilation
from adaos.services.capability_binding_state import (
    SemanticResolver,
    explain_evidence_assessment,
)
from adaos.services.capability_binding_state.evidence_reviews import EvidenceReviewStore
from adaos.services.applications.cbs_admission import (
    NativeApplicationCBSAdmissionService,
)


class ApplicationCBSConflict(ValueError):
    """An optimistic update or application identity check failed."""


def _key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _retained_evidence_summary(
    state_dir: Path, admission: Mapping[str, Any], observed_at: datetime,
    *, on_next_expiry: Callable[[datetime], None] | None = None,
) -> dict[str, Any]:
    """Observe retained and locally reviewed assessments for the selected claim pairs."""
    from .lifecycle import timestamp

    unavailable = {"status": "not_available"}
    observed: dict[tuple[str, str], tuple[datetime, str]] = {}
    try:
        claims = {item["claim_digest"]: item for item in admission["evidence"]}
        assessments = {item["assessment_digest"]: item for item in admission["evidence_assessments"]}
        for resolution in admission["resolutions"]:
            for link in resolution["evidence"]:
                claim_digest = link["claim_digest"]
                assessment_digest = link["assessment_digest"]
                claim, assessment = claims[claim_digest], assessments[assessment_digest]
                status = assessment["status"]
                if (link["claim_ref"] != claim["claim_ref"] or assessment["claim_ref"] != claim["claim_ref"]
                        or assessment["claim_digest"] != claim_digest or link["status"] != status
                        or status not in {"admissible", "stale"}):
                    return unavailable
                issued_at = timestamp(claim["issued_at"])
                maximum_age = claim["freshness"]["max_age_seconds"]
                if (issued_at is None or not isinstance(maximum_age, int)
                        or isinstance(maximum_age, bool) or maximum_age < 0):
                    return unavailable
                deadline = issued_at + timedelta(seconds=maximum_age)
                observed[claim_digest, assessment_digest] = (deadline, status)
        reviews = EvidenceReviewStore(state_dir).observe_current(claim_digest for claim_digest, _ in observed)
    except (KeyError, OSError, OverflowError, TypeError, ValueError):
        return unavailable
    if not observed:
        return {"status": "none_selected", "count": 0, "stale_count": 0}
    states = []
    future_expiries = []
    for (claim_digest, _), (deadline, status) in observed.items():
        review = reviews.get(claim_digest)
        current = review["assessment"]["status"] if review is not None else status
        if current == "admissible":
            if observed_at > deadline:
                current = "stale"
            else:
                future_expiries.append(deadline)
        states.append(current)
    if on_next_expiry is not None:
        next_expiry = min(future_expiries, default=None)
        if next_expiry is not None and next_expiry < datetime.max.replace(tzinfo=timezone.utc):
            on_next_expiry(next_expiry + timedelta(microseconds=1))
    result = {
        "status": next((state for state in ("revoked", "incompatible", "superseded", "stale") if state in states), "assessed"),
        "count": len(observed),
        "stale_count": states.count("stale"),
        "declared_valid_until": min(deadline for deadline, _ in observed.values()).isoformat(),
    }
    if reviews:
        timestamps = [timestamp(record["assessment"]["evaluated_at"]) for record in reviews.values()]
        if any(value is None for value in timestamps):
            return unavailable
        result["review"] = {"count": len(reviews), "latest_reviewed_at": max(timestamps).isoformat()}
    return result


def _current_binding_provider_observations(state_dir: Path, admission: Mapping[str, Any]) -> dict[str, Any] | None:
    from adaos.services.capability_binding_state.evidence import ExternalChangeMonitorStore
    from .lifecycle import timestamp

    references = {item["ref"] for resolution in admission["resolutions"] for item in resolution["binding_instances"]}
    if not references:
        return None
    try:
        records = ExternalChangeMonitorStore.for_node(state_dir).observe_current(references)
        if not records:
            return None
        observed = [timestamp(record.to_dict()["observed_at"]) for record in records.values()]
        latest = max(value for value in observed if value is not None)
    except (OSError, ValueError, TypeError):
        return {"status": "not_available", "count": None, "latest_observed_at": None}
    return {"status": "observed", "count": len(records), "latest_observed_at": latest.isoformat()}


@dataclass(frozen=True, slots=True)
class CBSLifecycleSources:
    application_ref: str
    compilation: Mapping[str, Any] | None
    admission: Mapping[str, Any] | None
    workspace_admission: bool
    unavailable_reason: str | None


@dataclass(slots=True)
class ApplicationCBSService:
    """Store semantic requirement sources and expose viability projections.

    A source may be a full local Builder compilation or the compact, immutable
    requirement set carried by a public registry release.  This service owns no
    binding or state authority: recording either source does not resolve
    packages or activate a plan.
    """

    state_dir: Path

    @property
    def root(self) -> Path:
        return Path(self.state_dir) / "applications" / "cbs-compilations"

    @property
    def writer_lock_path(self) -> Path:
        return self.root / ".writer.lock"

    @property
    def semantic_sources_root(self) -> Path:
        return self.root / "semantic-sources"

    @property
    def semantic_source_lock_path(self) -> Path:
        return self.semantic_sources_root / ".writer.lock"

    def _imported_release_pointer_path(self, application_ref: str, release_digest: str) -> Path:
        return self.semantic_sources_root / "releases" / _key(application_ref) / f"{_key(release_digest)}.json"

    def import_semantic_requirement_set(
        self,
        *,
        application_id: str,
        semantic_release: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Persist the compact requirement source from a public release.

        The public projection intentionally does not carry Builder acceptance,
        simulation, or authoring telemetry.  Only package-neutral requirements
        and their publisher digests cross the registry boundary; resolution,
        evidence, BindingInstances, and activation remain local.
        """

        application_token = str(application_id or "").strip()
        value = dict(semantic_release)
        if not application_token:
            raise ApplicationCBSConflict("Application id is required")
        if value.get("schema") != "adaos.semantic_registry.application_release.v1":
            raise ApplicationCBSConflict("unsupported semantic Application release")
        expected_projection = str(value.get("projection_digest") or "")
        unsigned = dict(value)
        unsigned.pop("projection_digest", None)
        if expected_projection != canonical_payload_digest(unsigned):
            raise ApplicationCBSConflict(
                "semantic Application projection digest mismatch"
            )

        application_ref = str(value.get("application_ref") or "").strip()
        project_id = str(value.get("project_id") or "").strip()
        release_digest = str(value.get("project_release_digest") or "").strip()
        compilation_digest = str(value.get("compilation_digest") or "").strip()
        semantic_revision_digest = str(
            value.get("semantic_revision_digest") or ""
        ).strip()
        if not application_ref or not project_id:
            raise ApplicationCBSConflict("semantic Application identity is incomplete")
        for label, digest in (
            ("project release", release_digest),
            ("compilation", compilation_digest),
            ("semantic revision", semantic_revision_digest),
        ):
            if not digest.startswith("sha256:") or len(digest) != 71:
                raise ApplicationCBSConflict(f"semantic {label} digest is invalid")

        raw_requirements = value.get("requirements")
        if not isinstance(raw_requirements, list) or not raw_requirements:
            raise ApplicationCBSConflict(
                "semantic Application release has no requirements"
            )
        requirements = [
            ApplicationRequirement.from_mapping(item).to_dict()
            for item in raw_requirements
            if isinstance(item, Mapping)
        ]
        if len(requirements) != len(raw_requirements):
            raise ApplicationCBSConflict(
                "semantic requirements contain a malformed item"
            )
        targets = [dict(item.get("environment_target") or {}) for item in requirements]
        if any(target != targets[0] for target in targets[1:]):
            raise ApplicationCBSConflict(
                "semantic requirements must share one environment target"
            )

        record: dict[str, Any] = {
            "schema": "adaos.application.semantic_requirement_set.v1",
            "application_id": application_token,
            "application_ref": application_ref,
            **(
                {"presentation_ref": str(value["presentation_ref"])}
                if str(value.get("presentation_ref") or "").strip()
                else {}
            ),
            "project_id": project_id,
            "project_release_digest": release_digest,
            "compilation_digest": compilation_digest,
            "semantic_revision_digest": semantic_revision_digest,
            "environment_target": targets[0],
            "requirements": requirements,
            "source_projection_digest": expected_projection,
        }
        record["requirement_set_digest"] = canonical_payload_digest(record)
        digest = str(record["requirement_set_digest"])
        record_path = (
            self.semantic_sources_root
            / "records"
            / f"{digest.removeprefix('sha256:')}.json"
        )
        canonical_pointer = (
            self.semantic_sources_root / "canonical" / f"{_key(application_ref)}.json"
        )
        alias_ref = f"application:{application_token}"
        alias_pointer = (
            self.semantic_sources_root / "aliases" / f"{_key(alias_ref)}.json"
        )
        release_pointer = self._imported_release_pointer_path(alias_ref, release_digest)
        pointer = {
            "schema": "adaos.application.semantic_requirement_pointer.v1",
            "application_ref": application_ref,
            "application_alias": alias_ref,
            "project_release_digest": release_digest,
            "compilation_digest": compilation_digest,
            "requirement_set_digest": digest,
        }
        with mutation_lock(self.semantic_source_lock_path):
            if record_path.is_file():
                existing = json.loads(record_path.read_text(encoding="utf-8"))
                if existing != record:
                    raise ApplicationCBSConflict(
                        "semantic requirement-set digest collision"
                    )
            else:
                atomic_write_json(record_path, record)
            try:
                previous_release_pointer = self._read_semantic_pointer(release_pointer)
            except ValueError:
                # The verified import can repair this derived reference.
                previous_release_pointer = None
            if previous_release_pointer != pointer:
                # Publish the addressed reference only after its immutable record.
                atomic_write_json(release_pointer, pointer)
            atomic_write_json(canonical_pointer, pointer)
            atomic_write_json(alias_pointer, pointer)
        return record

    def resolve_application_ref(self, application_ref: str) -> str:
        """Resolve a local Application aggregate alias to its semantic identity."""

        requested = str(application_ref or "").strip()
        pointer = self._read_semantic_alias(requested)
        return (
            str(pointer.get("application_ref") or requested) if pointer else requested
        )

    def _read_semantic_alias(self, application_ref: str) -> dict[str, Any] | None:
        pointer = self._read_semantic_pointer(self.semantic_sources_root / "aliases" / f"{_key(application_ref)}.json")
        if pointer is not None and pointer.get("application_alias") != application_ref:
            raise ApplicationCBSConflict("semantic requirement alias identity mismatch")
        return pointer

    def inspect_requirement_source(
        self,
        application_ref: str,
        *,
        project_release_digest: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the exact full compilation or compact imported requirement set."""

        requested = str(application_ref or "").strip()
        expected_release = str(project_release_digest or "").strip()
        canonical_ref, imported = self._requirement_source_address(requested, expected_release)
        admission = self._inspect_admission(canonical_ref, expected_release) if expected_release else None
        return self._inspect_requirement_source(requested, canonical_ref, expected_release, admission, imported)

    def _requirement_source_address(self, application_ref: str, release_digest: str) -> tuple[str, dict[str, Any] | None]:
        requested = str(application_ref or "").strip()
        current = self._read_semantic_alias(requested)
        canonical = str(current.get("application_ref") or requested) if current else requested
        if current is not None and current.get("project_release_digest") == release_digest:
            # An admitted current release can supply its retained requirements.
            # Defer opening the imported source unless that admission is absent.
            return canonical, None
        source = self._imported_release_requirement_source(requested, release_digest)
        return (source["application_ref"], source) if source is not None else (canonical, None)

    def _imported_release_requirement_source(self, application_ref: str, release_digest: str) -> dict[str, Any] | None:
        requested = str(application_ref or "").strip()
        if not release_digest or not requested.startswith("application:"):
            return None
        pointer = self._read_semantic_pointer(self._imported_release_pointer_path(requested, release_digest))
        if pointer is None:
            return None
        if pointer.get("application_alias") != requested or pointer.get("project_release_digest") != release_digest:
            raise ApplicationCBSConflict("semantic requirement pointer does not match the addressed release")
        return self._read_pointed_requirements(
            pointer, application_ref=str(pointer.get("application_ref") or ""), project_release_digest=release_digest,
        )

    def _inspect_requirement_source(
        self, requested: str, canonical_ref: str, expected_release: str, admission: Mapping[str, Any] | None,
        imported: dict[str, Any] | None, *, release_only: bool = False, import_alias: str | None = None,
    ) -> dict[str, Any] | None:
        requested = requested.strip()
        if import_alias is None and requested.startswith("application:"):
            import_alias = requested
        if expected_release and admission is not None:
            exact = self.inspect_digest(canonical_ref, str(admission.get("compilation_digest") or ""))
            if exact is not None:
                return exact
        if imported is not None and (
            import_alias is None or f"application:{imported['application_id']}" == import_alias
        ):
            return imported

        pointer = self._read_semantic_alias(requested)
        if pointer is None and requested == canonical_ref:
            pointer = self._read_semantic_pointer(self.semantic_sources_root / "canonical" / f"{_key(canonical_ref)}.json")
        if pointer is not None and import_alias is not None and pointer.get("application_alias") != import_alias:
            pointer = None
        if pointer is not None and (
            not expected_release
            or pointer.get("project_release_digest") == expected_release
        ):
            return self._read_pointed_requirements(
                pointer, application_ref=canonical_ref, project_release_digest=expected_release or None,
            )
        # A published import keeps an alias or canonical pointer even when its
        # historical release predates the exact address. Without that witness,
        # installed detail has no legacy imported history to resolve.
        if expected_release and (pointer is not None or not release_only):
            application_id = import_alias.removeprefix("application:") if import_alias is not None else None
            matches: list[dict[str, Any]] = []
            records = self.semantic_sources_root / "records"
            for path in sorted(records.glob("*.json")) if records.is_dir() else ():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise ApplicationCBSConflict(
                        "semantic requirement source is unreadable"
                    ) from exc
                if not isinstance(raw, Mapping) or raw.get("project_release_digest") != expected_release:
                    continue
                source_ref = raw.get("application_ref")
                if not isinstance(source_ref, str) or not source_ref:
                    continue
                if application_id is None and source_ref != canonical_ref:
                    continue
                if application_id is not None and raw.get("application_id") != application_id:
                    continue
                matches.append(
                    self._read_semantic_source(
                        path,
                        application_ref=source_ref,
                        project_release_digest=expected_release,
                        application_id=application_id,
                    )
                )
            if len(matches) > 1:
                raise ApplicationCBSConflict(
                    "release has ambiguous semantic requirement sources"
                )
            if matches:
                return matches[0]
        if release_only:
            return None
        return self.inspect(canonical_ref)

    def resolve_release_application_ref(
        self, application_id: str, *, project_release_digest: str
    ) -> str:
        """Resolve an aggregate only through its exact imported release identity.

        Older public releases retain their immutable scenario/project semantic
        identity.  Their local Application alias must not erase that identity,
        or authorize a different aggregate or release during activation.
        """

        application_ref = f"application:{application_id}"
        source = self._imported_release_requirement_source(application_ref, project_release_digest)
        if source is None:
            source = self.inspect_requirement_source(
                application_ref, project_release_digest=project_release_digest,
            )
        if (
            source is not None
            and source.get("schema") == "adaos.application.semantic_requirement_set.v1"
            and source.get("application_id") == application_id
            and source.get("project_release_digest") == project_release_digest
        ):
            return str(source["application_ref"])
        return application_ref

    def compile_and_register(
        self,
        *,
        application_ref: str,
        acceptance: Mapping[str, Any],
        environment_profile_ref: str = "profile:local/default",
        allowed_modes: Sequence[str] = ("simulation", "production"),
        expected_previous_digest: str | None = None,
    ) -> dict[str, Any]:
        compilation = compile_prototype_cbs(
            acceptance,
            environment_profile_ref=environment_profile_ref,
            allowed_modes=allowed_modes,
        )
        if str(compilation["application_ref"]) != str(application_ref):
            raise ApplicationCBSConflict(
                "route application_ref does not match the accepted Builder prototype"
            )
        return self.register(
            compilation,
            expected_previous_digest=expected_previous_digest,
        )

    def register(
        self,
        compilation: Mapping[str, Any],
        *,
        expected_previous_digest: str | None = None,
        make_current: bool = True,
    ) -> dict[str, Any]:
        value = validate_cbs_compilation(compilation)
        application_ref = str(value["application_ref"])
        digest = str(value["compilation_digest"])
        directory = self.root / _key(application_ref)
        record_path = directory / "records" / f"{digest.removeprefix('sha256:')}.json"
        latest_path = directory / "latest.json"
        with mutation_lock(self.writer_lock_path):
            current = self._read_pointer(latest_path)
            current_digest = (
                str(current.get("compilation_digest") or "") if current else None
            )
            if current_digest == digest:
                return value
            if make_current and expected_previous_digest != current_digest:
                expected = expected_previous_digest or "<none>"
                actual = current_digest or "<none>"
                raise ApplicationCBSConflict(
                    f"stale CBS compilation update: expected {expected}, current {actual}"
                )
            if record_path.is_file():
                existing = json.loads(record_path.read_text(encoding="utf-8"))
                if existing != value:
                    raise ApplicationCBSConflict(
                        f"CBS compilation digest collision: {digest}"
                    )
            else:
                atomic_write_json(record_path, value)
            if not make_current:
                return value
            atomic_write_json(
                latest_path,
                {
                    "schema": "adaos.application.cbs_pointer.v1",
                    "application_ref": application_ref,
                    "compilation_digest": digest,
                    "semantic_revision_digest": value["semantic_revision_digest"],
                },
            )
        return value

    def inspect(self, application_ref: str) -> dict[str, Any] | None:
        directory = self.root / _key(str(application_ref))
        pointer = self._read_pointer(directory / "latest.json")
        if not pointer:
            return None
        if str(pointer.get("application_ref") or "") != str(application_ref):
            raise ApplicationCBSConflict("CBS pointer application identity mismatch")
        digest = str(pointer.get("compilation_digest") or "")
        path = directory / "records" / f"{digest.removeprefix('sha256:')}.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        compilation = validate_cbs_compilation(value)
        if str(compilation["application_ref"]) != str(application_ref):
            raise ApplicationCBSConflict(
                "CBS compilation application identity mismatch"
            )
        return compilation

    def inspect_digest(
        self, application_ref: str, compilation_digest: str
    ) -> dict[str, Any] | None:
        """Return one exact immutable compilation instead of the latest pointer."""

        digest = str(compilation_digest or "").strip().lower()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ApplicationCBSConflict("CBS compilation digest is invalid")
        path = (
            self.root
            / _key(str(application_ref))
            / "records"
            / f"{digest.removeprefix('sha256:')}.json"
        )
        if not path.is_file():
            return None
        value = validate_cbs_compilation(json.loads(path.read_text(encoding="utf-8")))
        if str(value["application_ref"]) != str(application_ref):
            raise ApplicationCBSConflict(
                "CBS compilation application identity mismatch"
            )
        if str(value["compilation_digest"]) != digest:
            raise ApplicationCBSConflict("CBS compilation digest mismatch")
        return value

    def history(self, application_ref: str) -> list[dict[str, Any]]:
        records = self.root / _key(str(application_ref)) / "records"
        if not records.is_dir():
            return []
        result = []
        for path in sorted(records.glob("*.json")):
            value = validate_cbs_compilation(
                json.loads(path.read_text(encoding="utf-8"))
            )
            if str(value["application_ref"]) != str(application_ref):
                raise ApplicationCBSConflict(
                    "CBS history application identity mismatch"
                )
            result.append(value)
        return sorted(
            result,
            key=lambda item: (
                str(item["semantic_revision_digest"]),
                str(item["compilation_digest"]),
            ),
        )

    def inspect_admission(
        self,
        application_ref: str,
        *,
        project_release_digest: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the latest exact release admission, when one exists."""

        return self._inspect_admission(
            self.resolve_application_ref(application_ref), str(project_release_digest or "").strip(),
        )

    def _inspect_admission(self, canonical_ref: str, expected_release: str) -> dict[str, Any] | None:
        service = NativeApplicationCBSAdmissionService(self.state_dir)
        if expected_release:
            admission = service.find_by_project_release(
                expected_release,
                application_ref=canonical_ref,
            )
            if (
                admission is not None
                and admission.get("application_ref") == canonical_ref
            ):
                return admission
            return None
        return service.inspect(canonical_ref)

    def _inspect_lifecycle_admission(
        self, canonical_ref: str, expected_release: str, lock: WorkspaceLock | WorkspaceLockObservation | None,
        *, workspace_dir: Path | None = None,
    ) -> tuple[dict[str, Any] | None, bool, str | None]:
        if lock is not None:
            from .cbs_activation import CurrentCBSBindingUnavailable, NativeApplicationCBSActivationService

            try:
                admission, _, _ = NativeApplicationCBSActivationService.observe_workspace_admission(
                    NativeApplicationCBSAdmissionService(self.state_dir), lock,
                    application_ref=canonical_ref, project_release_digest=expected_release,
                    workspace_dir=workspace_dir,
                )
                return admission, True, None
            except CurrentCBSBindingUnavailable as exc:
                if exc.reason not in {
                    "workspace_cbs_not_active", "application_slot_changed",
                    "native_resolution_set_required", "application_resolution_absent",
                }:
                    return None, False, exc.reason
            except (OSError, ValueError, KeyError, TypeError):
                return None, False, "workspace_admission_unavailable"
        try:
            return self._inspect_admission(canonical_ref, expected_release), False, None
        except (OSError, ValueError, KeyError, TypeError):
            return None, False, "native_admission_unavailable"

    def _lifecycle_requirement_source(
        self, requested: str, canonical_ref: str, expected_release: str, admission: Mapping[str, Any] | None,
        imported: dict[str, Any] | None, *, release_only: bool, import_alias: str | None,
    ) -> Mapping[str, Any] | None:
        # Current native admissions retain the validated requirements and both
        # compilation identities. Detail needs this exact closure even when
        # the latest imported semantic source belongs to a later release.
        if expected_release and admission is not None and isinstance(admission.get("requirements"), list):
            return admission
        return self._inspect_requirement_source(requested, canonical_ref, expected_release, admission, imported,
                                                release_only=release_only, import_alias=import_alias)

    def observe_lifecycle_sources(
        self, application_ref: str, *, runtime_selection: Mapping[str, Any],
        workspace_lock: WorkspaceLock | WorkspaceLockObservation | Mapping[str, Any] | None = None,
        workspace_dir: Path | None = None,
        compatibility_application_ref: str | None = None,
        release_only: bool = False,
    ) -> CBSLifecycleSources:
        """Resolve one lifecycle observation from its exact native and imported owners."""
        application_ref = application_ref.strip()
        expected_release = str(runtime_selection.get("release_digest") or "").strip()
        if release_only and not expected_release:
            return CBSLifecycleSources(application_ref, None, None, False, None)
        import_alias = application_ref if release_only and application_ref.startswith("application:") else None
        active_lock = workspace_lock if (isinstance(workspace_lock, (WorkspaceLock, WorkspaceLockObservation))
                                        and runtime_selection.get("source") == "stable_installation"
                                        and expected_release) else None
        canonical_ref, imported = self._requirement_source_address(application_ref, expected_release)
        runtime_root = str(runtime_selection.get("runtime_root_ref") or "")
        trial = bool(expected_release and runtime_root.startswith("trial:"))
        if trial:
            # Another Candidate can have an admission for these same release bytes.
            admission, workspace_admission, unavailable = None, False, None
            try:
                scoped = NativeApplicationCBSAdmissionService(self.state_dir).inspect_trial(runtime_root)
            except (OSError, ValueError, KeyError, TypeError):
                unavailable = "native_admission_unavailable"
            else:
                if scoped is not None:
                    allowed_refs = {application_ref, compatibility_application_ref}
                    if imported is not None:
                        allowed_refs.add(canonical_ref)
                    if scoped["project_release_digest"] == expected_release and scoped["application_ref"] in allowed_refs:
                        admission = scoped
                    else:
                        unavailable = "trial_cbs_scope_changed"
        elif expected_release:
            admission, workspace_admission, unavailable = self._inspect_lifecycle_admission(
                canonical_ref, expected_release, active_lock, workspace_dir=workspace_dir,
            )
        else:
            admission, workspace_admission, unavailable = None, False, None
        compilation = self._lifecycle_requirement_source(application_ref, canonical_ref, expected_release, admission,
                                                         imported, release_only=release_only, import_alias=import_alias)
        if (compilation is None and not workspace_admission and not unavailable
                and compatibility_application_ref and compatibility_application_ref != application_ref):
            application_ref = compatibility_application_ref
            fallback_ref, imported = self._requirement_source_address(application_ref, expected_release)
            if expected_release and fallback_ref != canonical_ref and not trial:
                admission, workspace_admission, unavailable = self._inspect_lifecycle_admission(
                    fallback_ref, expected_release, active_lock, workspace_dir=workspace_dir,
                )
            canonical_ref = fallback_ref
            compilation = self._lifecycle_requirement_source(application_ref, canonical_ref, expected_release, admission,
                                                             imported, release_only=release_only, import_alias=import_alias)
        if not expected_release:
            admission, _, unavailable = self._inspect_lifecycle_admission(canonical_ref, "", None)
        return CBSLifecycleSources(application_ref, compilation, admission, workspace_admission, unavailable)

    def semantic_viability(
        self,
        application_ref: str,
        *,
        capability_contracts: Iterable[Mapping[str, Any] | CapabilityContract],
        evidence_claims: Iterable[Mapping[str, Any] | EvidenceClaim] = (),
        evidence_assessments: Iterable[Mapping[str, Any] | EvidenceAssessment] = (),
    ) -> dict[str, Any]:
        compilation = self.inspect_requirement_source(application_ref)
        if compilation is None:
            raise KeyError(application_ref)
        contracts = tuple(
            item
            if isinstance(item, CapabilityContract)
            else CapabilityContract.from_mapping(item)
            for item in capability_contracts
        )
        resolver = SemanticResolver()
        requirements = [
            ApplicationRequirement.from_mapping(item)
            for item in compilation["requirements"]
        ]
        claims = tuple(
            item
            if isinstance(item, EvidenceClaim)
            else EvidenceClaim.from_mapping(item)
            for item in evidence_claims
        )
        current_assessments = tuple(
            item
            if isinstance(item, EvidenceAssessment)
            else EvidenceAssessment.from_mapping(item)
            for item in evidence_assessments
        )
        assessment_by_claim = {
            str(item.to_dict()["claim_digest"]): item
            for item in sorted(
                current_assessments,
                key=lambda item: (
                    str(item.to_dict()["evaluated_at"]),
                    item.digest,
                ),
            )
        }
        assessments = []
        evidence_obligations: list[dict[str, Any]] = []
        for requirement in requirements:
            assessment = resolver.semantic_viability(requirement, contracts)
            required_claim_kinds = list(
                requirement.to_dict()["evidence_threshold"]["required_claim_kinds"]
            )
            matching_claims = [
                claim
                for claim in claims
                if any(
                    str(subject["ref"]) == requirement.capability_ref
                    for subject in claim.to_dict()["subjects"]
                )
            ]
            obligations = []
            for kind in required_claim_kinds:
                candidates = [
                    claim
                    for claim in matching_claims
                    if claim.to_dict()["claim_kind"] == kind
                    and claim.digest in assessment_by_claim
                ]
                if not candidates:
                    obligations.append({"claim_kind": kind, "status": "unassessed"})
                    continue
                claim = sorted(
                    candidates,
                    key=lambda item: (
                        str(assessment_by_claim[item.digest].to_dict()["evaluated_at"]),
                        item.digest,
                    ),
                )[-1]
                explanation = explain_evidence_assessment(
                    claim,
                    assessment_by_claim[claim.digest],
                    purpose="production",
                )
                obligations.append(
                    {
                        "claim_kind": kind,
                        "status": explanation["status"],
                        "claim_ref": explanation["claim_ref"],
                        "claim_digest": claim.digest,
                        "explanation": explanation,
                    }
                )
            assessment["evidence_obligations"] = obligations
            assessments.append(assessment)
            evidence_obligations.extend(
                {
                    "requirement_ref": requirement.requirement_ref,
                    **obligation,
                }
                for obligation in obligations
            )
        unresolved = [
            requirement.requirement_ref
            for requirement, assessment in zip(requirements, assessments, strict=True)
            if not bool(assessment["viable"])
        ]
        return {
            "schema": "adaos.application.cbs_viability.v1",
            "application_ref": application_ref,
            "compilation_digest": compilation["compilation_digest"],
            "semantic_revision_digest": compilation["semantic_revision_digest"],
            "target": "semantic",
            "viable": not unresolved,
            "requirements": assessments,
            "unresolved_requirement_refs": unresolved,
            "capability_gaps": [
                {
                    "requirement_ref": requirement.requirement_ref,
                    "capability_ref": requirement.capability_ref,
                    "contract_range": requirement.to_dict()["contract_range"],
                    "code": "unmet_requirement",
                }
                for requirement in requirements
                if requirement.requirement_ref in unresolved
            ],
            "evidence_obligations": evidence_obligations,
            "activation_performed": False,
        }

    def lifecycle_projection(
        self,
        application_ref: str,
        *,
        runtime_selection: Mapping[str, Any] | None = None,
        runtime_admission: Mapping[str, Any] | None = None,
        local_development: Mapping[str, Any] | None = None,
        workspace_lock: WorkspaceLock | WorkspaceLockObservation | Mapping[str, Any] | None = None,
        workspace_dir: Path | None = None,
        compatibility_application_ref: str | None = None,
        release_only: bool = False,
        observed_at: datetime | None = None,
        on_next_evidence_expiry: Callable[[datetime], None] | None = None,
    ) -> dict[str, Any]:
        """Build the compact read-only CBS lifecycle shown by Applications.

        Missing resolution and plan records remain explicit. An Application
        Trial is an operational observation, not implicit CBS admission, and
        this projection never becomes a second activation authority.
        """

        selection = dict(runtime_selection or {})
        expected_release = str(selection.get("release_digest") or "").strip()
        source = str(selection.get("source") or "")
        sources = self.observe_lifecycle_sources(application_ref, runtime_selection=selection,
                                                 workspace_lock=workspace_lock,
                                                 workspace_dir=workspace_dir,
                                                 compatibility_application_ref=compatibility_application_ref,
                                                 release_only=release_only)
        application_ref = sources.application_ref
        compilation = sources.compilation
        admission = sources.admission
        workspace_admission = sources.workspace_admission
        admission_unavailable = sources.unavailable_reason
        development = dict(local_development or {})
        trial = (
            dict(development.get("trial"))
            if isinstance(development.get("trial"), Mapping)
            else {}
        )
        matching_admission = False
        if compilation is None:
            requirement = {
                "status": "not_compiled",
                "summary": "No CBS semantic compilation is registered.",
                "count": 0,
            }
            resolution_status = "not_started"
            semantic_revision_digest = None
            compilation_digest = None
        else:
            requirements = list(compilation.get("requirements") or [])
            requirement = {
                "status": "compiled",
                "summary": f"{len(requirements)} semantic requirements compiled",
                "count": len(requirements),
            }
            matching_admission = bool(
                admission
                and admission.get("compilation_digest")
                == compilation.get("compilation_digest")
                and (
                    not selection.get("release_digest")
                    or admission.get("project_release_digest")
                    == selection.get("release_digest")
                )
            )
            resolution_status = (
                str(admission.get("status") or "unresolved")
                if matching_admission and admission is not None
                else "unresolved"
            )
            semantic_revision_digest = compilation.get("semantic_revision_digest")
            compilation_digest = compilation.get("compilation_digest")

        if admission_unavailable:
            resolution_status = "not_available"
        resolution_admitted = resolution_status in {"accepted", "admitted", "resolved"}
        admitted_resolutions = (
            list(admission.get("resolutions") or [])
            if resolution_admitted and admission is not None
            else []
        )
        evidence = (
            _retained_evidence_summary(self.state_dir, admission, observed_at or datetime.now(timezone.utc),
                                       on_next_expiry=on_next_evidence_expiry)
            if resolution_admitted and admission is not None
            else {"status": "not_available"}
        )
        resolution = {
            "status": "admitted" if resolution_admitted else resolution_status,
            "summary": (
                f"{len(admitted_resolutions)} exact production resolutions admitted"
                if resolution_admitted
                else "Production resolution is not admitted"
            ),
            "admission_digest": (
                admission.get("admission_digest")
                if resolution_admitted and admission is not None
                else None
            ),
            "project_release_digest": (
                admission.get("project_release_digest")
                if resolution_admitted and admission is not None
                else None
            ),
            "requirements_resolved": (
                admission.get("requirements_resolved")
                if matching_admission and admission is not None
                else 0
            ),
            "requirements_total": (
                admission.get("requirements_total")
                if matching_admission and admission is not None
                else requirement["count"]
            ),
            "evidence": evidence,
        }
        if evidence["status"] in {"stale", "revoked", "incompatible", "superseded"}:
            resolution["summary"] += ". Current release evidence needs revalidation."
        if workspace_admission and matching_admission:
            resolution["basis"] = "workspace_lock"
        if admission_unavailable:
            resolution["reason"] = admission_unavailable
            resolution["summary"] = (
                "The native CBS admission could not be verified" if admission_unavailable == "native_admission_unavailable"
                else "The active Workspace admission could not be verified"
            )
        admitted_plans = (
            list(admission.get("plans") or [])
            if resolution_admitted and admission is not None
            else []
        )
        plan = {
            "status": (
                "not_created"
                if not resolution_admitted
                else "ready"
                if len(admitted_plans) == len(admitted_resolutions)
                else "incomplete"
            ),
            "summary": (
                "ResolutionPlan awaits an admitted production resolution"
                if not resolution_admitted
                else f"{len(admitted_plans)} exact candidate plans are ready"
            ),
            "plan_digests": [item.get("plan_digest") for item in admitted_plans],
        }

        if source == "local_trial":
            activation_status = "trial_active"
            activation_summary = "An isolated beta Trial is selected"
        elif source == "stable_installation":
            activation_status = "active"
            activation_summary = "The Workspace runtime is selected"
        elif trial.get("evidence_present"):
            activation_status = "trial_observed"
            activation_summary = (
                "Trial evidence exists; no current selection was observed"
            )
        else:
            activation_status = "inactive"
            activation_summary = "No Trial or Workspace runtime selection is active"
        activation = {
            "status": activation_status,
            "summary": activation_summary,
            "source": source or None,
            "release_digest": selection.get("release_digest"),
            "revision": selection.get("revision"),
        }
        if runtime_admission is not None and expected_release:
            observed_digest = runtime_admission.get("release_digest")
            observed_source = runtime_admission.get("source")
            if runtime_admission.get("selected") is False or (
                observed_digest and (observed_digest != expected_release or observed_source != source)
            ):
                activation.update(status="stale", reason="RuntimeSelectionChanged",
                                  summary="The selected release changed while reading Application detail")
            else:
                admission_status = runtime_admission.get("admission")
                activation.update(admission=admission_status, reason=runtime_admission.get("reason"))
                if not observed_digest or admission_status not in {"admitted", "expiring", "expired", "recovery_required"}:
                    activation.update(status="not_available", summary="Current runtime admission could not be verified")
                elif admission_status != "admitted":
                    status, summary = {
                        "expiring": ("trial_expiring", "The selected Beta Trial is expiring"),
                        "expired": ("expired", "The selected Beta Trial has expired"),
                        "recovery_required": ("blocked", "The runtime transition awaits recovery"),
                    }[admission_status]
                    activation.update(status=status, summary=summary)

        if workspace_admission and resolution_admitted and admission is not None:
            from .cbs_activation import NativeApplicationCBSActivationService

            freshness = NativeApplicationCBSActivationService.observe_workspace_dependency_revisions(
                self.state_dir, admission,
            )
            activation["dependency_freshness"] = freshness
            provider_observations = _current_binding_provider_observations(self.state_dir, admission)
            if provider_observations is not None:
                activation["provider_observations"] = provider_observations
            if activation["status"] == "active":
                if "not_available" in freshness.values():
                    activation.update(status="not_available", reason="LocalDependencyRevisionUnavailable",
                                      summary="Current local dependency revisions could not be verified")
                elif "stale" in freshness.values():
                    activation.update(status="stale", reason="LocalDependencyRevisionChanged",
                                      summary="The committed resolution refers to a superseded local dependency revision")

        project_id = application_ref.partition(":")[2]
        native_lock = isinstance(workspace_lock, (WorkspaceLock, WorkspaceLockObservation))
        if isinstance(workspace_lock, WorkspaceLockObservation):
            project_slot = workspace_lock.native_slots_by_release.get(expected_release)
            slot = project_slot or workspace_lock.slots_by_id.get(project_id)
            slot_release = slot.release_digest if slot else ""
            lock_digest = workspace_lock.lock_digest
            lock_revision = workspace_lock.revision
            updated_at = workspace_lock.updated_at
        else:
            lock_value = workspace_lock.to_dict() if isinstance(workspace_lock, WorkspaceLock) else dict(workspace_lock or {})
            raw_slots = lock_value.get("slots")
            slots = raw_slots if isinstance(raw_slots, Mapping) else {}
            project_slot = workspace_lock.project_slot_for_release(expected_release) if isinstance(workspace_lock, WorkspaceLock) else None
            raw_slot = slots.get(project_slot.project_id if project_slot else project_id)
            slot_release = str(raw_slot.get("release_digest") or "").strip() if isinstance(raw_slot, Mapping) else ""
            lock_digest = lock_value.get("lock_digest")
            lock_revision = lock_value.get("lock_revision")
            updated_at = lock_value.get("updated_at")
        exact_lock = bool(
            source == "stable_installation"
            and expected_release
            and slot_release == expected_release
            and (not native_lock or project_slot is not None)
        )
        if exact_lock:
            lock = {
                "status": "committed",
                "summary": "The exact stable release is committed in WorkspaceLock",
                "release_digest": slot_release,
                "lock_digest": lock_digest,
                "lock_revision": lock_revision,
                "updated_at": updated_at,
            }
        elif source == "stable_installation" and slot_release and slot_release != expected_release:
            lock = {
                "status": "drifted",
                "summary": (
                    "Stable RuntimeSelection and WorkspaceLock identify different releases"
                ),
                "release_digest": slot_release,
                "selected_release_digest": expected_release or None,
                "lock_digest": lock_digest,
                "lock_revision": lock_revision,
            }
        else:
            lock = {
                # RuntimeSelection alone is not proof that the lower-level CBS
                # WorkspaceLock transaction committed. Only an exact slot from
                # the validated lock above may change this derived status.
                "status": "not_observed",
                "summary": (
                    "Stable runtime selection is active; a CBS WorkspaceLock commit "
                    "was not observed by this read model"
                    if source == "stable_installation"
                    else "No CBS WorkspaceLock commit was observed by this read model"
                ),
            }
        return {
            "schema": "adaos.application.cbs_lifecycle_projection.v1",
            "application_ref": application_ref,
            "authoritative": False,
            "authority": "derived_read_only",
            "authority_note": (
                "Derived view only; ApplicationResolution, ResolutionPlan, activation journal, "
                "and WorkspaceLock remain authoritative in their owning stores."
            ),
            "semantic_revision_digest": semantic_revision_digest,
            "compilation_digest": compilation_digest,
            "admission_digest": (
                admission.get("admission_digest")
                if matching_admission and admission is not None
                else None
            ),
            "requirement": requirement,
            "resolution": resolution,
            "plan": plan,
            "activation": activation,
            "lock": lock,
            "stages": [
                {"id": "requirement", **requirement},
                {"id": "resolution", **resolution},
                {"id": "plan", **plan},
                {"id": "activation", **activation},
                {"id": "lock", **lock},
            ],
        }

    @staticmethod
    def _read_pointer(path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(value, Mapping)
            or value.get("schema") != "adaos.application.cbs_pointer.v1"
        ):
            raise ApplicationCBSConflict("invalid Application CBS pointer")
        return dict(value)

    @staticmethod
    def _read_semantic_pointer(path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(value, Mapping)
            or value.get("schema")
            != "adaos.application.semantic_requirement_pointer.v1"
        ):
            raise ApplicationCBSConflict("invalid semantic requirement pointer")
        return dict(value)

    def _read_pointed_requirements(
        self, pointer: Mapping[str, Any], *, application_ref: str, project_release_digest: str | None,
    ) -> dict[str, Any]:
        digest = str(pointer.get("requirement_set_digest") or "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ApplicationCBSConflict("semantic requirement pointer contains an invalid digest")
        record = self._read_semantic_source(
            self.semantic_sources_root / "records" / f"{digest.removeprefix('sha256:')}.json",
            application_ref=application_ref,
            project_release_digest=project_release_digest or str(pointer.get("project_release_digest") or ""),
        )
        if (record["requirement_set_digest"] != digest
                or "application:" + str(record.get("application_id") or "") != pointer.get("application_alias")
                or record.get("compilation_digest") != pointer.get("compilation_digest")):
            raise ApplicationCBSConflict("semantic requirement source does not match its pointer")
        return record

    @staticmethod
    def _read_semantic_source(
        path: Path,
        *,
        application_ref: str,
        project_release_digest: str | None,
        application_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ApplicationCBSConflict(
                "semantic requirement source is unavailable"
            ) from exc
        if (
            not isinstance(value, Mapping)
            or value.get("schema") != "adaos.application.semantic_requirement_set.v1"
            or value.get("application_ref") != application_ref
            or (application_id is not None and value.get("application_id") != application_id)
        ):
            raise ApplicationCBSConflict(
                "semantic requirement source identity mismatch"
            )
        if (
            project_release_digest
            and value.get("project_release_digest") != project_release_digest
        ):
            raise ApplicationCBSConflict("semantic requirement release mismatch")
        record = dict(value)
        expected = str(record.pop("requirement_set_digest", ""))
        if expected != f"sha256:{path.stem}" or expected != canonical_payload_digest(record):
            raise ApplicationCBSConflict("semantic requirement-set digest mismatch")
        record["requirement_set_digest"] = expected
        requirements = record.get("requirements")
        if not isinstance(requirements, list) or not requirements:
            raise ApplicationCBSConflict("semantic requirement source is empty")
        record["requirements"] = [
            ApplicationRequirement.from_mapping(item).to_dict()
            for item in requirements
            if isinstance(item, Mapping)
        ]
        if len(record["requirements"]) != len(requirements):
            raise ApplicationCBSConflict("semantic requirement source is malformed")
        return record


__all__ = ["ApplicationCBSConflict", "ApplicationCBSService"]
