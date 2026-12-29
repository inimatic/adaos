"""Exact CBS admission for an immutable Application release.

Builder compilation deliberately stops at package-neutral requirements.  This
module owns the next boundary: discover providers in the exact release closure,
materialize candidate-local binding instances, admit evidence, and persist an
immutable set of per-requirement resolutions and plans.  It does not switch
Workspace authority; activation remains a separate explicit operation.
"""

from __future__ import annotations

import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.capability_binding_state import (
    ApplicationRequirement,
    ApplicationResolution,
    BindingDefinition,
    BindingDelivery,
    BindingInstance,
    CapabilityContract,
    EnvironmentProfile,
    EvidenceAssessment,
    EvidenceClaim,
    ExternalDependencyObservation,
    StateContract,
)
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.artifact_pipeline.releases import ReleasePlan
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.capability_binding_state.evidence import EvidenceAssessmentService
from adaos.services.capability_binding_state.evidence_reviews import EvidenceReviewStore
from adaos.services.skill.tool_contract import PreparedSkillToolPolicy
from adaos.services.capability_binding_state import (
    PortableContractCatalog,
    ResolutionFailure,
    ResolutionPlanner,
    SemanticResolver,
)

if TYPE_CHECKING:
    from adaos.services.artifact_pipeline.activation import WorkspaceActivationManager


CBS_ADMISSION_SCHEMA = "adaos.application.cbs_admission.v1"
CBS_ADMISSION_POINTER_SCHEMA = "adaos.application.cbs_admission_pointer.v1"
_log = logging.getLogger(__name__)


class NativeApplicationCBSAdmissionError(ValueError):
    """An exact release cannot be admitted against its semantic compilation."""


@dataclass(frozen=True, slots=True)
class AdmittedSkillOperationDelivery:
    """Private prepared operation map for one selected immutable resolution.

    The selected resolution already identifies its exact primary contract,
    binding and package closure. This adds only the missing authored tool
    mapping and optional exact compiled policy declaration, not a second
    package store, caller decision or invocation permission.
    """

    resolution_ref: str
    resolution_digest: str
    delivery_digest: str
    package_digest: str
    component_ref: str
    operations: tuple[tuple[str, str], ...]
    policy_contracts: tuple[tuple[str, PreparedSkillToolPolicy], ...] = ()

    def __post_init__(self) -> None:
        if (
            not isinstance(self.resolution_ref, str)
            or not self.resolution_ref.startswith("application-resolution:")
            or not isinstance(self.component_ref, str)
            or not self.component_ref.startswith("skill:")
            or any(not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                   for digest in (self.resolution_digest, self.delivery_digest, self.package_digest))
            or not self.operations
            or any(not isinstance(operation, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]*", operation)
                   or not isinstance(tool, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", tool)
                   for operation, tool in self.operations)
            or len({operation for operation, _ in self.operations}) != len(self.operations)
            or len({tool for _, tool in self.operations}) != len(self.operations)
            or self.operations != tuple(sorted(self.operations))
        ):
            raise NativeApplicationCBSAdmissionError("CBS skill operation delivery is malformed")
        if (
            any(not isinstance(operation, str) or not isinstance(policy, PreparedSkillToolPolicy)
                for operation, policy in self.policy_contracts)
            or len({operation for operation, _ in self.policy_contracts}) != len(self.policy_contracts)
            or not {operation for operation, _ in self.policy_contracts} <= {operation for operation, _ in self.operations}
            or self.policy_contracts != tuple(sorted(self.policy_contracts, key=lambda item: item[0]))
        ):
            raise NativeApplicationCBSAdmissionError("CBS skill operation policy contracts are malformed")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "AdmittedSkillOperationDelivery":
        base = {
            "resolution_ref", "resolution_digest", "delivery_digest", "package_digest",
            "component_ref", "operations",
        }
        if not isinstance(value, Mapping) or set(value) not in (base, base | {"policy_contracts"}):
            raise NativeApplicationCBSAdmissionError("CBS skill operation delivery is malformed")
        operations = value["operations"]
        if not isinstance(operations, list) or any(
            not isinstance(item, Mapping) or set(item) != {"operation_id", "tool"}
            for item in operations
        ):
            raise NativeApplicationCBSAdmissionError("CBS skill operation map is malformed")
        prepared = value.get("policy_contracts", [])
        if not isinstance(prepared, list) or any(
            not isinstance(item, Mapping) or set(item) != {"operation_id", "contract_digest", "contract"}
            or not isinstance(item["contract"], Mapping) for item in prepared
        ):
            raise NativeApplicationCBSAdmissionError("CBS skill operation policy contracts are malformed")
        policies = []
        try:
            for item in prepared:
                policy = PreparedSkillToolPolicy.from_mapping(item["contract"])
                if policy.digest != item["contract_digest"]:
                    raise ValueError("prepared policy digest mismatch")
                policies.append((item["operation_id"], policy))
        except (TypeError, ValueError) as exc:
            raise NativeApplicationCBSAdmissionError("CBS skill operation policy contracts are malformed") from exc
        return cls(
            value["resolution_ref"], value["resolution_digest"], value["delivery_digest"],
            value["package_digest"], value["component_ref"],
            tuple((item["operation_id"], item["tool"]) for item in operations),
            tuple(policies),
        )

    def to_dict(self) -> dict[str, Any]:
        value = {
            "resolution_ref": self.resolution_ref,
            "resolution_digest": self.resolution_digest,
            "delivery_digest": self.delivery_digest,
            "package_digest": self.package_digest,
            "component_ref": self.component_ref,
            "operations": [
                {"operation_id": operation, "tool": tool}
                for operation, tool in self.operations
            ],
        }
        if self.policy_contracts:
            value["policy_contracts"] = [
                {"operation_id": operation, "contract_digest": policy.digest, "contract": policy.to_dict()}
                for operation, policy in self.policy_contracts
            ]
        return value

    def verify_resolution(self, resolution: ApplicationResolution) -> None:
        value = resolution.to_dict()
        packages = [
            item for item in value["package_closure"]
            if f"{item['kind']}:{item['id']}" == self.component_ref
            and item["digest"] == self.package_digest
        ]
        if (
            resolution.resolution_ref != self.resolution_ref
            or resolution.digest != self.resolution_digest
            or value["delivery"]["delivery_digest"] != self.delivery_digest
            or value["delivery"]["package_digest"] != self.package_digest
            or len(packages) != 1
            or value["selected_contracts"][0]["kind"] != "capability"
        ):
            raise NativeApplicationCBSAdmissionError("CBS skill operation delivery differs from its resolution")


def _key(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _token(value: str, *, limit: int = 56) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(value or "")).strip("-._")
    return (normalized or _key(value)[:16])[:limit]


def _read_json_member(archive_bytes: bytes, name: str) -> Mapping[str, Any]:
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes), "r") as archive:
            value = json.loads(archive.read(name).decode("utf-8"))
    except (KeyError, UnicodeError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
        raise NativeApplicationCBSAdmissionError(
            f"verified package has no valid {name}"
        ) from exc
    if not isinstance(value, Mapping):
        raise NativeApplicationCBSAdmissionError(f"{name} must contain an object")
    return value


def _ui_provider(package: Any) -> tuple[CapabilityContract, BindingDefinition, BindingDelivery]:
    capability = CapabilityContract.create(
        capability_ref="capability:application.ui.render",
        version="1.0.0",
        title="Render an AdaOS Application WebUI",
        operations=(
            {
                "operation_id": "render",
                "input_schema": {"type": "object"},
                "output_schema": {"type": "object"},
                "errors": ["webui_contract_invalid", "renderer_unavailable"],
            },
        ),
        invariants=("the rendered document is the exact package member",),
        conformance_refs=("schema:adaos.webui.v1",),
    )
    binding = BindingDefinition.create(
        binding_definition_ref="binding-definition:application.ui.render.webui-v1",
        version="1.0.0",
        capability_ref=capability.capability_ref,
        capability_version=capability.version,
        entry_protocol="adaos.webui.v1",
        implementation_entrypoint="application.ui.render.webui-v1",
        state_support=(),
        modes=("production",),
        environment_constraints={
            "profile_classes": ["local"],
            "provider_features": ["webui_v1"],
        },
        authority_requirements=(),
        conformance_obligations=("capability_conformance",),
    )
    delivery = BindingDelivery.create(
        binding_definition_ref=binding.binding_definition_ref,
        binding_definition_digest=binding.digest,
        logical_entrypoint="application.ui.render.webui-v1",
        package={
            "kind": package.kind,
            "id": package.artifact_id,
            "version": package.version,
            "digest": package.digest,
        },
        physical_member="webui.json",
    )
    return capability, binding, delivery


def _declares_logical_presentation(
    webui: Mapping[str, Any], presentation_ref: str
) -> bool:
    """Prove that one verified WebUI owns the logical desktop presentation."""

    application_ids = {
        str(item.get("id") or "").strip()
        for item in webui.get("apps") or ()
        if isinstance(item, Mapping)
    }
    contribution_ids = {
        str(item.get("id") or "").strip()
        for item in webui.get("contributions") or ()
        if isinstance(item, Mapping)
        and str(item.get("extensionPoint") or "").strip() == "desktop.apps"
        and str(item.get("type") or "").strip() == "app"
    }
    return presentation_ref in application_ids and presentation_ref in contribution_ids


@dataclass(frozen=True, slots=True)
class VerifiedApplicationCBSAdmission:
    record: dict[str, Any]
    requirements: tuple[ApplicationRequirement, ...] | None
    resolutions: tuple[ApplicationResolution, ...]
    operation_deliveries: tuple[AdmittedSkillOperationDelivery, ...]


@dataclass(slots=True)
class NativeApplicationCBSAdmissionService:
    state_dir: Path
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    @property
    def root(self) -> Path:
        return Path(self.state_dir) / "applications" / "cbs-admissions"

    @property
    def writer_lock_path(self) -> Path:
        return self.root / ".writer.lock"

    @property
    def portable_catalog(self) -> PortableContractCatalog:
        return PortableContractCatalog(
            Path(self.state_dir) / "capability-binding-state" / "portable"
        )

    def admit_builder_trial(
        self, *, workflow: Mapping[str, Any], object_id: str, project_id: str,
        candidate_id: str, release_digest: str, task_id: str, source: str,
    ) -> dict[str, Any] | None:
        """Bind a Trial to its own Project or accepted Prototype contract."""
        from .cbs import ApplicationCBSService
        from adaos.services.artifact_pipeline.channels import ReleaseRepository

        prototype = workflow.get("prototype") or {}
        acceptance = prototype.get("acceptance") or {}
        expected = acceptance.get("digest")
        change = workflow.get("change") or {}
        route = change.get("route") or (workflow.get("change_set") or {}).get("route")
        compilation = None
        if route == "automation_direct" and not acceptance and not prototype.get("acceptance_required") and release_digest:
            # A refinement may inherit an old presentation revision with no
            # accepted Prototype. Root has already checked the Project closure.
            application_ref = f"application:{project_id}"
            source_admission = self.find_by_project_release(release_digest, application_ref=application_ref)
            if source_admission is not None:
                compilation = ApplicationCBSService(self.state_dir).inspect_digest(
                    application_ref, source_admission["compilation_digest"],
                )
        if compilation is None:
            application_ref = f"scenario:{object_id}"
            compilation = ApplicationCBSService(self.state_dir).inspect(application_ref)
            if compilation is None and not prototype.get("acceptance_required"):
                # Legacy workflows may retain an acceptance predating CBS.
                return None
            if expected or prototype.get("acceptance_required"):
                if not expected or not compilation or compilation.get("source_acceptance_digest") != expected:
                    raise NativeApplicationCBSAdmissionError(
                        "Builder Trial CBS compilation does not match the accepted Prototype; "
                        "recompile the exact accepted revision before Trial"
                    )
        if not release_digest:
            raise NativeApplicationCBSAdmissionError("Builder Trial has no exact release digest for CBS admission")
        artifacts = Path(self.state_dir) / "artifact_pipeline"
        plan = ReleaseRepository(artifacts / "release-cache").get_release(project_id, release_digest)
        admission = self.admit(
            application_ref=application_ref, compilation=compilation, release_plan=plan,
            package_store=ContentAddressedPackageStore(artifacts / "packages"), workspace_ref=f"trial:{candidate_id}",
            evidence_context={"candidate_id": candidate_id, "task_id": task_id, "source": source},
        )
        if admission["status"] != "admitted":
            missing = ", ".join(item["requirement_ref"] for item in admission.get("unresolved") or [])
            raise NativeApplicationCBSAdmissionError(
                "Builder Trial CBS production admission is unresolved: " + (missing or "unknown requirement")
            )
        return admission

    def inspect(self, application_ref: str) -> dict[str, Any] | None:
        pointer = self._admission_pointer(application_ref)
        return self._pointed_admission(application_ref, pointer) if pointer is not None else None

    def _trial_pointer_path(self, workspace_ref: str) -> Path:
        return self.root / "trial-addresses" / f"{_key(workspace_ref)}.json"

    def inspect_trial(self, workspace_ref: str) -> dict[str, Any] | None:
        try:
            pointer = json.loads(self._trial_pointer_path(workspace_ref).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(pointer, dict) or pointer.get("schema") != CBS_ADMISSION_POINTER_SCHEMA:
            raise NativeApplicationCBSAdmissionError("invalid Trial CBS admission pointer")
        record = self._pointed_admission(pointer["application_ref"], pointer)
        if record["workspace_ref"] != workspace_ref:
            raise NativeApplicationCBSAdmissionError("Trial CBS admission belongs to another runtime scope")
        return record

    def _admission_pointer(self, application_ref: str) -> dict[str, Any] | None:
        directory = self.root / _key(application_ref)
        pointer_path = directory / "latest.json"
        try:
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if (
            not isinstance(pointer, dict)
            or pointer.get("schema") != CBS_ADMISSION_POINTER_SCHEMA
            or pointer.get("application_ref") != application_ref
        ):
            raise NativeApplicationCBSAdmissionError("invalid CBS admission pointer")
        return pointer

    def _pointed_admission(self, application_ref: str, pointer: Mapping[str, Any]) -> dict[str, Any]:
        digest = str(pointer.get("admission_digest") or "")
        record = self.get_exact(application_ref, digest)
        if (pointer.get("compilation_digest") != record["compilation_digest"]
                or pointer.get("project_release_digest") != record["project_release_digest"]):
            raise NativeApplicationCBSAdmissionError("CBS admission pointer differs from its record")
        return record

    def get_exact(self, application_ref: str, admission_digest: str) -> dict[str, Any]:
        """Read an owner-retained immutable admission, not the latest release/history.

        The caller must independently establish why this exact digest is
        current (for example the committed WorkspaceLock resolution member).
        Content identity alone is not activation or execution authority.
        """
        return self.read_verified(application_ref, admission_digest).record

    @staticmethod
    def _selected_evidence_links(admission: Mapping[str, Any]) -> dict[str, str]:
        return {
            entry["assessment_digest"]: entry["claim_digest"]
            for resolution in admission["resolutions"] for entry in resolution["evidence"]
        }

    def observe_evidence_reviews(
        self, application_ref: str, admission_digest: str, *, offset: int, limit: int,
    ) -> dict[str, Any]:
        admission = self.get_exact(application_ref, admission_digest)
        links = self._selected_evidence_links(admission)
        sources = {item["assessment_digest"]: item for item in admission["evidence_assessments"]}
        keys = sorted(links)[offset:offset + limit]
        current = EvidenceReviewStore(self.state_dir).observe_current(links[key] for key in keys)
        items = []
        for key in keys:
            claim_digest = links[key]
            review = current.get(claim_digest)
            assessment = review["assessment"] if review is not None else sources[key]
            items.append({
                "claim_digest": claim_digest, "source_assessment_digest": key,
                "status": assessment["status"], "evaluated_at": assessment["evaluated_at"],
                "current_review_digest": review["review_digest"] if review is not None else None,
            })
        return {"items": items, "total": len(links), "offset": offset}

    def review_evidence(
        self,
        application_ref: str,
        admission_digest: str,
        *,
        source_assessment_digest: str,
        action: str,
        reason: str,
        actor_ref: str,
        expected_review_digest: str | None,
        workspace_root: Path,
    ) -> dict[str, Any]:
        from adaos.services.artifact_pipeline.activation import WorkspaceActivationManager

        admission = self.get_exact(application_ref, admission_digest)
        claim_digest = self._selected_evidence_links(admission).get(source_assessment_digest)
        if claim_digest is None:
            raise KeyError("Evidence assessment is absent from the exact Application admission")
        claim = next(EvidenceClaim.from_mapping(item) for item in admission["evidence"]
                     if item["claim_digest"] == claim_digest)
        claim_record = claim.to_dict()
        activation = WorkspaceActivationManager(
            workspace_root=workspace_root,
            package_store=ContentAddressedPackageStore(self.state_dir / "artifact_pipeline" / "packages"),
        )
        observations = (
            self._observe_project_release_evidence(claim_record, admission["project_release_digest"], activation)
            if action == "reassess" else {}
        )
        assessment = EvidenceAssessmentService(now=self.now).assess(
            claim,
            policy={
                "purpose": "production",
                "policy_ref": "evidence-policy:application-release-cbs-admission-v1",
                "trusted_issuers": ("adaos:application-release-admission",),
                "trusted_dependency_domains": ("application-release",),
            },
            environment_profile_digest=admission["environment_profile"]["profile_digest"],
            subject_digests={item["ref"]: item["digest"] for item in claim_record["subjects"]},
            dependency_observations=observations,
            revoked_claim_digests=(claim.digest,) if action == "revoke" else (),
        ).assessment
        with mutation_lock(activation.writer_lock_path):
            return EvidenceReviewStore(self.state_dir).record_review(
                assessment, source_assessment_digest=source_assessment_digest, actor_ref=actor_ref,
                action=action, reason=reason, expected_review_digest=expected_review_digest,
            )

    def _observe_project_release_evidence(
        self, claim: Mapping[str, Any], project_release_digest: str, activation: "WorkspaceActivationManager",
    ) -> dict[str, ExternalDependencyObservation]:
        from adaos.services.artifact_pipeline.channels import ReleaseRepository

        repository = ReleaseRepository(self.state_dir / "artifact_pipeline" / "release-cache")
        observed_at = self.now().astimezone(UTC).isoformat()
        result = {}
        for dependency in claim["dependencies"]:
            reference = dependency["ref"]
            if not reference.startswith("project-release:"):
                continue
            project_id = reference.removeprefix("project-release:")
            try:
                release = repository.get_release(project_id, project_release_digest).release
            except FileNotFoundError:
                release = activation._load_release(project_release_digest)
                if release is None:
                    raise
            if release.project_id != project_id:
                raise NativeApplicationCBSAdmissionError("Evidence dependency addresses another Project")
            result[reference] = ExternalDependencyObservation.create(
                observation_ref=f"external-observation:project-release/{_key(reference)[:24]}",
                dependency_ref=reference, observed_at=observed_at, observed_version=release.version,
                fingerprint=release.release_digest or release.computed_digest(), trust_domain="application-release",
                source={"kind": "registry", "ref": reference},
                provenance={"observer": "adaos:application-release-admission"},
            )
        return result

    def read_verified(self, application_ref: str, admission_digest: str) -> VerifiedApplicationCBSAdmission:
        """Return the exact admission and the models verified from those bytes."""
        digest = str(admission_digest or "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise NativeApplicationCBSAdmissionError("invalid CBS admission digest address")
        directory = self.root / _key(application_ref)
        record_path = directory / "records" / f"{digest.removeprefix('sha256:')}.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        if not isinstance(record, Mapping):
            raise NativeApplicationCBSAdmissionError("CBS admission record is malformed")
        verified = self._verify_record(record, application_ref=application_ref)
        if verified.record["admission_digest"] != digest:
            raise NativeApplicationCBSAdmissionError("CBS admission record address mismatch")
        return verified

    @staticmethod
    def _release_addresses(pointer: Mapping[str, Any]) -> dict[str, str | None] | None:
        if "release_addresses" not in pointer and "release_addresses_digest" not in pointer:
            return None
        addresses = pointer.get("release_addresses")
        latest_release = pointer.get("project_release_digest")
        if (
            not isinstance(addresses, dict) or not isinstance(latest_release, str)
            or canonical_payload_digest(addresses) != pointer.get("release_addresses_digest")
            or latest_release not in addresses or addresses[latest_release] not in (None, pointer.get("admission_digest"))
        ):
            raise NativeApplicationCBSAdmissionError("CBS admission release address index is invalid")
        return addresses

    def _historical_records(self, application_ref: str) -> Iterator[Mapping[str, Any]]:
        owner_directory = _key(application_ref) if application_ref else "*"
        for path in sorted(self.root.glob(f"{owner_directory}/records/*.json")):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise NativeApplicationCBSAdmissionError(f"cannot read CBS admission record: {path}") from exc
            if not isinstance(value, Mapping):
                raise NativeApplicationCBSAdmissionError(f"CBS admission record must be an object: {path}")
            yield value

    @staticmethod
    def _remember_release_address(addresses: dict[str, str | None], release: str, digest: str) -> None:
        addresses[release] = digest if addresses.get(release, digest) == digest else None

    def find_by_project_release(
        self,
        project_release_digest: str,
        *,
        application_ref: str | None = None,
    ) -> dict[str, Any] | None:
        """Find one immutable admission for an exact release and Application.

        A Project release may legitimately carry both the semantic Project
        Application admission and the accepted Prototype/Scenario admission.
        They protect different lifecycle boundaries while sharing the same
        package closure.  Callers that know their Application identity must
        therefore select it explicitly. The owner's committed pointer either
        addresses one historical admission or records ambiguity. Older owner
        records and unqualified callers retain the history scan.
        """

        expected = str(project_release_digest or "").strip().lower()
        expected_application = str(application_ref or "").strip()
        if expected_application:
            pointer = self._admission_pointer(expected_application)
            if pointer is not None:
                if str(pointer.get("project_release_digest") or "").lower() == expected:
                    return self._pointed_admission(expected_application, pointer)
                addresses = self._release_addresses(pointer)
                if addresses is not None:
                    if expected not in addresses:
                        return None
                    admission_digest = addresses[expected]
                    if admission_digest is None:
                        raise NativeApplicationCBSAdmissionError(
                            "ProjectRelease has more than one CBS admission revision without an exact latest pointer"
                        )
                    exact = self.get_exact(expected_application, admission_digest)
                    if exact["project_release_digest"] != expected:
                        raise NativeApplicationCBSAdmissionError("CBS admission release address differs from its record")
                    return exact
        matches: list[dict[str, Any]] = []
        for value in self._historical_records(expected_application):
            if str(value.get("project_release_digest") or "").lower() != expected:
                continue
            record_application = str(value.get("application_ref") or "")
            if expected_application and record_application != expected_application:
                continue
            matches.append(
                self._validate_record(value, application_ref=record_application)
            )
        identities = {
            str(item.get("application_ref") or "") for item in matches
        }
        if len(identities) > 1:
            raise NativeApplicationCBSAdmissionError(
                "ProjectRelease has more than one CBS admission identity"
            )
        if len(matches) > 1:
            identity = next(iter(identities), "")
            current = self.inspect(identity) if identity else None
            if (
                current is not None
                and str(current.get("project_release_digest") or "").lower()
                == expected
            ):
                return current
            # Multiple immutable revisions for one identity are legitimate,
            # but only its validated latest pointer may select among them.
            # Reaching this branch means that pointer targets another release
            # (or is unavailable), so historical selection remains fail-closed.
            raise NativeApplicationCBSAdmissionError(
                "ProjectRelease has more than one CBS admission revision "
                "without an exact latest pointer"
            )
        return matches[0] if matches else None

    def preflight_portable_skill_source(self, skill_root: Path) -> None:
        """Check the compiled source of an authored provider before DEV activation."""
        from adaos.services.artifact_pipeline.cbs_authoring import CBS_PROVIDER_AUTHORING_PATH, CBSProviderCompilation
        from adaos.services.artifact_pipeline.packages import artifact_source_snapshot

        if not (skill_root / CBS_PROVIDER_AUTHORING_PATH).is_file():
            return

        def check(compilation: CBSProviderCompilation) -> None:
            self.portable_catalog.validate_many((
                compilation.capability, compilation.binding, *compilation.state_contracts,
            ))

        artifact_source_snapshot(skill_root, check_cbs_provider=check)

    def preflight_portable_contracts(
        self, release_plan: ReleasePlan, package_store: ContentAddressedPackageStore
    ) -> None:
        """Check every authored provider before Trial consent or a remote write."""
        records = []
        for package in release_plan.packages:
            _, verified = package_store.read_verified(package.digest)
            if verified.ref != package:
                raise NativeApplicationCBSAdmissionError(f"verified package identity changed: {package.key}")
            if verified.cbs_provider_contracts is not None:
                records.extend(verified.cbs_provider_contracts)
                records.extend(verified.cbs_state_contracts)
                records.extend(verified.binding_deliveries)
        self.portable_catalog.validate_many(records)

    def admit(
        self,
        *,
        application_ref: str,
        compilation: Mapping[str, Any],
        release_plan: ReleasePlan,
        package_store: ContentAddressedPackageStore,
        workspace_ref: str,
        evidence_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve every compiled requirement against one exact release closure."""

        if str(compilation.get("application_ref") or "") != application_ref:
            raise NativeApplicationCBSAdmissionError(
                "CBS compilation belongs to another Application"
            )
        release_digest = (
            release_plan.release.release_digest
            or release_plan.release.computed_digest()
        )
        current = self.inspect_trial(workspace_ref) if workspace_ref.startswith("trial:") else self.inspect(application_ref)
        if (
            current is not None
            and current.get("application_ref") == application_ref
            and current.get("compilation_digest") == compilation.get("compilation_digest")
            and current.get("project_release_digest") == release_digest
            and current.get("workspace_ref") == workspace_ref
            and isinstance(current.get("binding_instance_records"), list)
        ):
            # Retain the existing immutable admission. A pre-extension
            # admission is not silently reissued (or activated) by a read or
            # retry. Newly admitted release/requirement revisions prepare maps
            # from the same verified package closure.
            return current

        from adaos.services.application_registry_projection import ApplicationRegistryProjection
        from .registry_navigation import NavigationProjectionUnavailable
        from .release_tool_interfaces import prepare_skill_package_interface

        navigation = ApplicationRegistryProjection(self.state_dir).navigation
        skill_digests = tuple(package.digest for package in release_plan.packages if package.kind == "skill")
        try:
            prepared_packages = navigation.prepared_skill_package_digests(skill_digests)
        except NavigationProjectionUnavailable:
            prepared_packages = frozenset()
        prepared_interfaces = []
        contracts: list[CapabilityContract] = []
        bindings: list[BindingDefinition] = []
        state_contracts: list[StateContract] = []
        deliveries: list[BindingDelivery] = []
        verified_operation_maps: dict[str, tuple[
            str, str, tuple[tuple[str, str], ...], tuple[tuple[str, PreparedSkillToolPolicy], ...]
        ]] = {}
        scenario_packages = []
        logical_ui_packages = []
        presentation_ref = str(compilation.get("presentation_ref") or "").strip()
        for package in release_plan.packages:
            prepare_tool_interface = package.kind == "skill" and package.digest not in prepared_packages
            manifest_options = {"include_skill_tool_manifest": True} if prepare_tool_interface else {}
            archive_bytes, verified = package_store.read_verified(package.digest, **manifest_options)
            if verified.ref != package:
                raise NativeApplicationCBSAdmissionError(
                    f"verified package identity changed: {package.key}"
                )
            if prepare_tool_interface:
                if (interface := prepare_skill_package_interface(verified)) is not None:
                    prepared_interfaces.append(interface)
            if package.kind == "scenario" and "webui.json" in verified.file_names:
                scenario_packages.append(package)
            if presentation_ref and ":" not in presentation_ref and "webui.json" in verified.file_names:
                webui = _read_json_member(archive_bytes, "webui.json")
                if _declares_logical_presentation(webui, presentation_ref):
                    logical_ui_packages.append(package)
            if verified.cbs_provider_contracts is None:
                continue
            capability, binding = verified.cbs_provider_contracts
            contracts.append(capability)
            bindings.append(binding)
            state_contracts.extend(verified.cbs_state_contracts)
            deliveries.extend(verified.binding_deliveries)
            if (
                verified.cbs_operation_bindings
                and package.kind == "skill"
                and binding.to_dict()["entry_protocol"] == "adaos.skill.tools.v1"
            ):
                for delivery in verified.binding_deliveries:
                    verified_operation_maps[delivery.digest] = (
                        package.key, capability.digest, verified.cbs_operation_bindings,
                        verified.cbs_operation_policies,
                    )

        ui_requirements = [
            item
            for item in compilation.get("requirements") or []
            if isinstance(item, Mapping)
            and item.get("capability_ref") == "capability:application.ui.render"
        ]
        if ui_requirements:
            ui_packages = logical_ui_packages if presentation_ref and ":" not in presentation_ref else scenario_packages
            presentation_kind, presentation_separator, presentation_id = (
                presentation_ref.partition(":")
            )
            if presentation_separator and presentation_kind == "scenario":
                ui_packages = [
                    item
                    for item in scenario_packages
                    if item.artifact_id == presentation_id
                ]
            application_kind, separator, application_id = application_ref.partition(":")
            if (
                not presentation_ref
                and separator
                and application_kind == "scenario"
            ):
                matching_packages = [
                    item for item in scenario_packages if item.artifact_id == application_id
                ]
                if matching_packages:
                    ui_packages = matching_packages
            if len(ui_packages) != 1:
                raise NativeApplicationCBSAdmissionError(
                    "application.ui.render requires one exact package whose verified "
                    "webui.json owns the declared presentation"
                )
            capability, binding, delivery = _ui_provider(ui_packages[0])
            contracts.append(capability)
            bindings.append(binding)
            deliveries.append(delivery)

        catalog = self.portable_catalog
        # A conflict must leave the complete imported set unchanged, including
        # otherwise valid records preceding the conflicting provider.
        catalog.put_many((*contracts, *bindings, *state_contracts, *deliveries))

        features = sorted(
            {
                str(feature)
                for binding in bindings
                for feature in binding.to_dict()["environment_constraints"].get(
                    "provider_features", []
                )
            }
        )
        authorities = sorted(
            {
                *[str(item) for item in release_plan.release.permissions],
                *[
                    str(authority)
                    for binding in bindings
                    for authority in binding.to_dict()["authority_requirements"]
                ],
                *[
                    str(authority)
                    for requirement in compilation.get("requirements") or []
                    if isinstance(requirement, Mapping)
                    for authority in dict(requirement.get("policy_constraints") or {}).get(
                        "required_authorities", []
                    )
                ],
            }
        )
        profile_ref = str(
            dict(compilation.get("environment_target") or {}).get("profile_ref")
            or "profile:local/default"
        )
        profile = EnvironmentProfile.create(
            profile_ref=profile_ref,
            profile_class="local",
            modes=("production",),
            provider_features=features,
            guarantees={
                "consistency": [],
                "durability": [],
                "isolation": [],
            },
            authorities=authorities,
        )
        # EnvironmentProfile is an installation-local observation.  The exact
        # snapshot and digest are embedded in this admission below, but the
        # stable ``profile:local/default`` identity must not enter the portable
        # contract catalog: different Applications legitimately observe
        # different provider/authority subsets on the same node.

        delivery_by_definition = {
            item.binding_definition_digest: item for item in deliveries
        }
        instances = []
        for binding in bindings:
            delivery = delivery_by_definition.get(binding.digest)
            if delivery is None:
                continue
            stable = (
                f"binding-instance:candidate/{release_digest.removeprefix('sha256:')[:16]}/"
                f"{_token(binding.binding_definition_ref)}"
            )
            instances.append(
                BindingInstance.create(
                    binding_instance_ref=stable,
                    revision=1,
                    predecessor_digest=None,
                    workspace_ref=workspace_ref,
                    tenant_ref=None,
                    binding_definition_ref=binding.binding_definition_ref,
                    binding_definition_digest=binding.digest,
                    delivery_digest=delivery.digest,
                    environment_profile_ref=profile.profile_ref,
                    environment_profile_digest=profile.digest,
                    mode="production",
                    local_binding_ref=(
                        f"package:{delivery.package_digest}/"
                        f"{delivery.to_dict()['logical_entrypoint']}"
                    ),
                    authority_epoch=1,
                )
            )

        created_at = self.now().astimezone(UTC).replace(microsecond=0).isoformat()
        context = dict(evidence_context or {})
        release_evidence = {
            "validation_evidence": release_plan.release.to_dict().get(
                "validation_evidence", []
            ),
            "validation_evidence_refs": release_plan.release.to_dict().get(
                "validation_evidence_refs", []
            ),
            "context": context,
        }
        release_evidence_digest = canonical_payload_digest(release_evidence)
        claims: list[EvidenceClaim] = []
        assessments: list[EvidenceAssessment] = []
        for capability, binding in zip(contracts, bindings, strict=True):
            claim_token = _key(
                ":".join(
                    (
                        release_digest,
                        str(compilation["compilation_digest"]),
                        capability.digest,
                        binding.digest,
                        release_evidence_digest,
                        created_at,
                    )
                )
            )[:24]
            claim = EvidenceClaim.create(
                claim_ref=f"evidence-claim:application-release/{claim_token}",
                claim_kind="capability_conformance",
                subjects=(
                    {
                        "kind": "capability_contract",
                        "ref": capability.capability_ref,
                        "digest": capability.digest,
                    },
                    {
                        "kind": "binding_definition",
                        "ref": binding.binding_definition_ref,
                        "digest": binding.digest,
                    },
                ),
                environment={
                    "profile_ref": profile.profile_ref,
                    "profile_digest": profile.digest,
                },
                dependencies=(
                    {
                        "ref": f"project-release:{release_plan.release.project_id}",
                        "observed_version": release_plan.release.version,
                        "fingerprint": release_digest,
                    },
                ),
                suite_digest=canonical_payload_digest(
                    {"contract": capability.digest, "binding": binding.digest}
                ),
                evidence_digest=release_evidence_digest,
                provenance={
                    "issuer": "adaos:application-release-admission",
                    "runner": "trusted-release-validation",
                    "run_id": release_digest,
                },
                issued_at=created_at,
                freshness={
                    "max_age_seconds": 2_592_000,
                    "invalidated_by": [
                        "dependency_change",
                        "environment_change",
                        "revocation",
                    ],
                },
                result="verified",
                # The claim contains only immutable release/contract identities
                # and digests of validation material.  Local evidence context
                # (including credentials) is deliberately not embedded, so the
                # conformance result can travel with a resolved distribution.
                redaction={
                    "portable": True,
                    "omitted_fields": ["credentials", "local_evidence_context"],
                },
                portability_scope="portable",
            )
            assessment = EvidenceAssessment.create(
                assessment_ref=f"evidence-assessment:application-release/{claim_token}",
                claim_ref=claim.claim_ref,
                claim_digest=claim.digest,
                evaluated_at=created_at,
                policy_digest=canonical_payload_digest(
                    {
                        "policy": "application-release-cbs-admission-v1",
                        "release_digest": release_digest,
                    }
                ),
                status="admissible",
            )
            claims.append(claim)
            assessments.append(assessment)
            catalog.put(claim)

        resolver = SemanticResolver(now=self.now)
        planner = ResolutionPlanner(now=self.now)
        resolutions = []
        operation_deliveries: list[AdmittedSkillOperationDelivery] = []
        plans = []
        unresolved = []
        requirements = [
            ApplicationRequirement.from_mapping(item)
            for item in compilation.get("requirements") or []
        ]
        for requirement in requirements:
            try:
                resolution = resolver.resolve(
                    requirement,
                    semantic_revision_digest=str(compilation["semantic_revision_digest"]),
                    target_mode="production",
                    capability_contracts=contracts,
                    state_contracts=state_contracts,
                    binding_definitions=bindings,
                    deliveries=deliveries,
                    environment_profile=profile,
                    binding_instances=instances,
                    state_spaces=(),
                    relations=(),
                    evidence_claims=claims,
                    evidence_assessments=assessments,
                    package_resolver=lambda _candidate, exact=release_plan: exact,
                )
            except ResolutionFailure as exc:
                unresolved.append(
                    {
                        "requirement_ref": requirement.requirement_ref,
                        "requirement_digest": requirement.digest,
                        "rejections": [item.to_dict() for item in exc.rejections],
                    }
                )
                continue
            plan = planner.build(resolution, current_lock=None)
            resolved = resolution.to_dict()
            resolutions.append(resolved)
            plans.append(plan.to_dict())
            delivery = resolved["delivery"]
            operation_map = verified_operation_maps.get(delivery["delivery_digest"])
            if operation_map is not None:
                component_ref, capability_digest, operations, policy_contracts = operation_map
                if resolved["selected_contracts"][0]["digest"] != capability_digest:
                    raise NativeApplicationCBSAdmissionError("CBS skill operation contract mismatch")
                operation_delivery = AdmittedSkillOperationDelivery(
                    resolution.resolution_ref, resolution.digest, delivery["delivery_digest"],
                    delivery["package_digest"], component_ref, operations, policy_contracts,
                )
                operation_delivery.verify_resolution(resolution)
                operation_deliveries.append(operation_delivery)

        selected_instance_identities = {
            (str(item.get("ref") or ""), str(item.get("revision_digest") or ""))
            for resolution in resolutions
            for item in resolution.get("binding_instances") or ()
            if isinstance(item, Mapping)
        }
        record: dict[str, Any] = {
            "schema": CBS_ADMISSION_SCHEMA,
            "application_ref": application_ref,
            "compilation_digest": str(compilation["compilation_digest"]),
            "semantic_revision_digest": str(compilation["semantic_revision_digest"]),
            "project_release_digest": release_digest,
            "workspace_ref": workspace_ref,
            "environment_profile": profile.to_dict(),
            "requirements_total": len(requirements),
            "requirements_resolved": len(resolutions),
            "status": "admitted" if len(resolutions) == len(requirements) else "unresolved",
            # Retain the exact immutable requirement/policy inputs in the
            # admitted release closure, including imported semantic sources.
            # This is not a new current policy/grant decision.
            "requirements": [item.to_dict() for item in requirements],
            "resolutions": resolutions,
            "skill_operation_deliveries": [
                item.to_dict()
                for item in sorted(operation_deliveries, key=lambda item: item.resolution_digest)
            ],
            "plans": plans,
            "binding_instance_records": [
                item.to_dict()
                for item in sorted(instances, key=lambda value: value.stable_ref)
                if (item.stable_ref, item.digest) in selected_instance_identities
            ],
            "unresolved": unresolved,
            "evidence": [item.to_dict() for item in claims],
            "evidence_assessments": [item.to_dict() for item in assessments],
            "activation": {
                "status": "not_started",
                "authority_changed": False,
            },
            "created_at": created_at,
        }
        record["admission_digest"] = canonical_payload_digest(record)
        validated = self._validate_record(record, application_ref=application_ref)
        self._put(validated)
        try:
            navigation.put_skill_package_interfaces(prepared_interfaces)
        except (OSError, NavigationProjectionUnavailable) as exc:
            _log.warning("CBS tool interface projection unavailable application=%s error_type=%s",
                         application_ref, type(exc).__name__)
        return validated

    def _put(self, record: Mapping[str, Any]) -> None:
        application_ref = str(record["application_ref"])
        digest = str(record["admission_digest"])
        directory = self.root / _key(application_ref)
        record_path = directory / "records" / f"{digest.removeprefix('sha256:')}.json"
        trial_scope = str(record["workspace_ref"]).startswith("trial:")
        pointer_path = directory / "latest.json"
        with mutation_lock(self.writer_lock_path):
            pointer = {
                "schema": CBS_ADMISSION_POINTER_SCHEMA,
                "application_ref": application_ref,
                "admission_digest": digest,
                "compilation_digest": record["compilation_digest"],
                "project_release_digest": record["project_release_digest"],
            }
            addresses = self._prepare_release_addresses(application_ref)
            if addresses is not None:
                self._remember_release_address(addresses, record["project_release_digest"], digest)
                pointer["release_addresses"] = addresses
                pointer["release_addresses_digest"] = canonical_payload_digest(addresses)
            if record_path.is_file():
                existing = json.loads(record_path.read_text(encoding="utf-8"))
                if existing != dict(record):
                    raise NativeApplicationCBSAdmissionError(
                        "CBS admission digest collision"
                    )
            else:
                atomic_write_json(record_path, record)
            # The immutable record precedes the one owner publication of both
            # the latest selection and its historical lookup addresses.
            atomic_write_json(pointer_path, pointer)
            if trial_scope:
                # Runtime dispatch addresses this Candidate even after another
                # admission advances the Application's inspection pointer.
                atomic_write_json(self._trial_pointer_path(record["workspace_ref"]), {
                    key: value for key, value in pointer.items() if not key.startswith("release_addresses")
                })

    def _prepare_release_addresses(self, application_ref: str) -> dict[str, str | None] | None:
        try:
            previous = self._admission_pointer(application_ref)
            addresses = self._release_addresses(previous) if previous is not None else None
            if addresses is not None:
                return addresses
        except (OSError, ValueError):
            # An authorized native admission can reconstruct a damaged pointer
            # from the immutable sources it owns.
            pass
        addresses = {}
        try:
            for value in self._historical_records(application_ref):
                verified = self._validate_record(value, application_ref=application_ref)
                self._remember_release_address(addresses, verified["project_release_digest"], verified["admission_digest"])
        except (OSError, ValueError, KeyError, TypeError):
            # Retain exact current publication even if legacy history cannot
            # be indexed. Historical readers keep their existing validation.
            return None
        return addresses

    @staticmethod
    def _validate_record(
        value: Mapping[str, Any], *, application_ref: str
    ) -> dict[str, Any]:
        return NativeApplicationCBSAdmissionService._verify_record(value, application_ref=application_ref).record

    @staticmethod
    def _verify_record(value: Mapping[str, Any], *, application_ref: str) -> VerifiedApplicationCBSAdmission:
        record = dict(value)
        if record.get("schema") != CBS_ADMISSION_SCHEMA:
            raise NativeApplicationCBSAdmissionError("unsupported CBS admission schema")
        if record.get("application_ref") != application_ref:
            raise NativeApplicationCBSAdmissionError("CBS admission identity mismatch")
        expected = str(record.get("admission_digest") or "")
        unsigned = dict(record)
        unsigned.pop("admission_digest", None)
        if expected != canonical_payload_digest(unsigned):
            raise NativeApplicationCBSAdmissionError("CBS admission digest mismatch")
        total = int(record.get("requirements_total") or 0)
        resolved = int(record.get("requirements_resolved") or 0)
        if total < 1 or resolved < 0 or resolved > total:
            raise NativeApplicationCBSAdmissionError("invalid CBS requirement counters")
        if (record.get("status") == "admitted") != (resolved == total):
            raise NativeApplicationCBSAdmissionError("CBS admission status is inconsistent")
        raw_requirements = record.get("requirements")
        requirements = None
        if "requirements" in record:
            if (not isinstance(raw_requirements, list) or len(raw_requirements) != total
                    or any(not isinstance(item, Mapping) for item in raw_requirements)):
                raise NativeApplicationCBSAdmissionError("CBS admission requirements are malformed")
            requirements = tuple(ApplicationRequirement.from_mapping(item) for item in raw_requirements)
            by_ref = {item.requirement_ref: item for item in requirements}
            resolutions = record.get("resolutions")
            if (len(by_ref) != total or not isinstance(resolutions, list)
                    or len(resolutions) != resolved
                    or any(not isinstance(item, Mapping) for item in resolutions)):
                raise NativeApplicationCBSAdmissionError("CBS admission requirements differ from resolutions")
            selected_refs = set()
            for resolution in resolutions:
                ref = resolution.get("requirement_ref")
                requirement = by_ref.get(ref) if isinstance(ref, str) else None
                if (requirement is None or ref in selected_refs
                        or resolution.get("requirement_digest") != requirement.digest
                        or resolution.get("policy_digest") != requirement.policy_digest):
                    raise NativeApplicationCBSAdmissionError("CBS admission requirement policy mismatch")
                selected_refs.add(ref)
        raw_instances = record.get("binding_instance_records")
        if raw_instances is not None:
            if not isinstance(raw_instances, list) or any(
                not isinstance(item, Mapping) for item in raw_instances
            ):
                raise NativeApplicationCBSAdmissionError(
                    "CBS admission BindingInstance records are malformed"
                )
            instances = [BindingInstance.from_mapping(item) for item in raw_instances]
            identities = {(item.stable_ref, item.digest) for item in instances}
            selected = {
                (str(item.get("ref") or ""), str(item.get("revision_digest") or ""))
                for resolution in record.get("resolutions") or ()
                if isinstance(resolution, Mapping)
                for item in resolution.get("binding_instances") or ()
                if isinstance(item, Mapping)
            }
            if selected != identities:
                raise NativeApplicationCBSAdmissionError(
                    "CBS admission BindingInstance records differ from resolutions"
                )
        verified_resolutions = ()
        verified_deliveries = []
        if "skill_operation_deliveries" in record:
            raw_deliveries = record["skill_operation_deliveries"]
            if not isinstance(raw_deliveries, list):
                raise NativeApplicationCBSAdmissionError("CBS skill operation deliveries are malformed")
            verified_resolutions = tuple(ApplicationResolution.from_mapping(item) for item in record.get("resolutions") or ())
            by_digest = {resolution.digest: resolution for resolution in verified_resolutions}
            seen: set[str] = set()
            for item in raw_deliveries:
                delivery = AdmittedSkillOperationDelivery.from_mapping(item)
                resolution = by_digest.get(delivery.resolution_digest)
                if resolution is None or delivery.resolution_digest in seen:
                    raise NativeApplicationCBSAdmissionError("CBS skill operation delivery is not uniquely selected")
                delivery.verify_resolution(resolution)
                seen.add(delivery.resolution_digest)
                verified_deliveries.append(delivery)
        return VerifiedApplicationCBSAdmission(record, requirements, verified_resolutions, tuple(verified_deliveries))


__all__ = [
    "CBS_ADMISSION_SCHEMA",
    "NativeApplicationCBSAdmissionError",
    "NativeApplicationCBSAdmissionService",
]
