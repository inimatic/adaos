"""Application-level native CBS composition and WorkspaceLock activation.

The semantic resolver currently emits one ``ApplicationResolution`` per
requirement.  A production Application must nevertheless change workspace
authority once, with every admitted requirement present.  This module builds
an immutable application/workspace composition over those child resolutions
and commits the resulting exact set through the existing artifact activation
transaction.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from adaos.domain.artifact_release import ArtifactPackageRef, WorkspaceLock, canonical_payload_digest, sha256_digest
from adaos.domain.capability_binding_state import (
    ApplicationResolution,
    ApplicationRequirement,
    BindingDefinition,
    BindingDelivery,
    BindingInstance,
    CapabilityContract,
    StateSpace,
    version_satisfies,
)
from adaos.services.artifact_pipeline.activation import (
    ActivationError,
    ActivationReplayBlocked,
    ActivationResult,
    WorkspaceActivationManager,
)
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.artifact_pipeline.releases import ReleasePlan
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.artifact_pipeline.workspace_observation import (
    WorkspaceLockObservation, WorkspaceLockObservationError, observe_workspace_lock, workspace_lock_observation_for_model,
)
from adaos.services.capability_binding_state import ResolutionPlanner
from adaos.services.capability_binding_state.evidence_reviews import EvidenceReviewStore
from adaos.services.capability_binding_state.local_state import LocalIdentityStore
from adaos.services.skill.tool_contract import PreparedSkillToolPolicy

from .cbs_contract_addresses import CBS_CONTRACT_KINDS, resolution_contract_addresses

if TYPE_CHECKING:
    from .cbs_admission import NativeApplicationCBSAdmissionService, VerifiedApplicationCBSAdmission


CBS_RESOLUTION_SET_SCHEMA = "adaos.application.cbs_resolution_set.v1"
CBS_PLAN_SET_SCHEMA = "adaos.application.cbs_plan_set.v1"
_log = logging.getLogger("adaos.applications.cbs_activation")


def _activation_root(state_dir: Path) -> Path:
    return Path(state_dir) / "applications" / "cbs-activation-sets"


def _identity_store(state_dir: Path) -> LocalIdentityStore:
    return LocalIdentityStore.for_node(state_dir)


class NativeApplicationCBSActivationError(ValueError):
    """An admitted Application cannot be committed as one workspace authority."""


class CurrentCBSBindingUnavailable(NativeApplicationCBSActivationError):
    """A current logical binding cannot be observed from the active owner cut."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class ActiveApplicationBindingObservation:
    """Private current CBS witness; neither a route grant nor an execution lease."""

    application_ref: str
    project_release_digest: str
    workspace_lock_digest: str | None
    workspace_lock_revision: int | None
    resolution_set_digest: str | None
    admission_digest: str
    resolution: ApplicationResolution
    capability: CapabilityContract
    operation_id: str
    definition: BindingDefinition
    delivery: BindingDelivery
    instance: BindingInstance
    package: ArtifactPackageRef
    requirement: ApplicationRequirement | None = None
    operation_tool: str | None = None
    operation_policy: PreparedSkillToolPolicy | None = None

    @property
    def operation_entry_point(self) -> str | None:
        if self.operation_tool is None:
            return None
        return f"{self.package.artifact_id}.{self.operation_tool}"

    @property
    def operation_contract(self) -> dict[str, Any]:
        return next(item for item in self.capability.to_dict()["operations"]
                    if item["operation_id"] == self.operation_id)

    @property
    def binding_digest(self) -> str:
        # Unrelated WorkspaceLock members do not change this exact logical
        # binding. The full lock is still checked during every observation.
        return canonical_payload_digest({
            "schema": "adaos.application.active_binding_observation.v1",
            "application_ref": self.application_ref,
            "project_release_digest": self.project_release_digest,
            "admission_digest": self.admission_digest,
            "resolution_digest": self.resolution.digest,
            "capability_digest": self.capability.digest,
            "operation_id": self.operation_id,
            "definition_digest": self.definition.digest,
            "delivery_digest": self.delivery.digest,
            "instance_ref": self.instance.stable_ref,
            "instance_revision_digest": self.instance.digest,
            "package_digest": self.package.digest,
        })


def _digest_token(value: str) -> str:
    digest = str(value or "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise NativeApplicationCBSActivationError("CBS digest identity is invalid")
    return digest.removeprefix("sha256:")


def read_committed_cbs_resolution_set(state_dir: Path, ref: str, digest: str) -> tuple[dict[str, Any], bytes]:
    path = _activation_root(state_dir) / "resolutions" / f"{_digest_token(digest)}.json"
    try:
        source_bytes = path.read_bytes()
    except FileNotFoundError as exc:
        raise NativeApplicationCBSActivationError("active CBS resolution set is unavailable") from exc
    value = json.loads(source_bytes)
    if not isinstance(value, dict):
        raise NativeApplicationCBSActivationError("active CBS resolution set is malformed")
    record = dict(value)
    expected = str(record.pop("resolution_set_digest", ""))
    if (expected != digest or canonical_payload_digest(record) != digest
            or record.get("schema") != CBS_RESOLUTION_SET_SCHEMA or record.get("resolution_set_ref") != ref):
        raise NativeApplicationCBSActivationError("active CBS resolution set failed integrity validation")
    members = record.get("members")
    if not isinstance(members, list) or any(not isinstance(member, Mapping) for member in members):
        raise NativeApplicationCBSActivationError("active CBS resolution set members are malformed")
    return value, source_bytes


def _deduplicate(
    values: Iterable[Mapping[str, Any]],
    *,
    identity: Callable[[Mapping[str, Any]], str],
    label: str,
) -> list[dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for raw in values:
        item = dict(raw)
        key = str(identity(item) or "").strip()
        if not key:
            raise NativeApplicationCBSActivationError(
                f"{label} has no stable identity"
            )
        previous = records.get(key)
        if previous is not None and previous != item:
            raise NativeApplicationCBSActivationError(
                f"{label} identity has conflicting revisions: {key}"
            )
        records[key] = item
    return [records[key] for key in sorted(records)]


def resolution_assessment_refs(
    admission: Mapping[str, Any], evidence: Iterable[Mapping[str, Any]],
) -> dict[str, str]:
    linked = {item["assessment_digest"] for item in evidence}
    return {item["assessment_digest"]: item["assessment_ref"] for item in admission.get("evidence_assessments", ())
            if item["assessment_digest"] in linked}


def resolution_contract_dependencies(resolutions: Iterable[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Immutable contract addresses selected by the native requirement resolutions."""
    selected: dict[str, set[str]] = {kind: set() for kind in CBS_CONTRACT_KINDS}
    try:
        for resolution in resolutions:
            for contract in resolution_contract_addresses(resolution):
                digest = contract["digest"]
                _digest_token(digest)
                selected[contract["kind"]].add(digest)
    except ValueError as exc:
        raise NativeApplicationCBSActivationError(str(exc)) from exc
    return {kind: sorted(digests) for kind, digests in selected.items()}


@dataclass(frozen=True, slots=True)
class NativeApplicationCBSActivationResult:
    activation: ActivationResult
    resolution_set_ref: str
    resolution_set_digest: str
    plan_set_ref: str
    plan_set_digest: str

    def to_dict(self) -> dict[str, Any]:
        lock = self.activation.workspace_lock.to_dict()
        return {
            "schema": "adaos.application.cbs_workspace_activation.v1",
            "status": self.activation.status,
            "operation_id": self.activation.operation_id,
            "release_digest": self.activation.release_digest,
            "workspace_lock_revision": self.activation.workspace_lock.lock_revision,
            "workspace_lock_digest": lock["lock_digest"],
            "workspace_lock": lock,
            "resolution_set_ref": self.resolution_set_ref,
            "resolution_set_digest": self.resolution_set_digest,
            "plan_set_ref": self.plan_set_ref,
            "plan_set_digest": self.plan_set_digest,
            "idempotent_replay": self.activation.idempotent_replay,
        }


@dataclass(slots=True)
class NativeApplicationCBSActivationService:
    state_dir: Path
    workspace_root: Path
    package_store: ContentAddressedPackageStore
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    activation_manager: WorkspaceActivationManager | None = None
    fetch_package: Callable[[ArtifactPackageRef], bytes] | None = None

    def __post_init__(self) -> None:
        self.state_dir = Path(self.state_dir).expanduser().resolve()
        self.workspace_root = Path(self.workspace_root).expanduser().resolve()
        if self.activation_manager is None:
            self.activation_manager = WorkspaceActivationManager(
                workspace_root=self.workspace_root,
                package_store=self.package_store,
                state_root=self.state_dir,
            )

    @property
    def root(self) -> Path:
        return _activation_root(self.state_dir)

    @property
    def writer_lock_path(self) -> Path:
        return self.root / ".writer.lock"

    @property
    def identity_store(self) -> LocalIdentityStore:
        return _identity_store(self.state_dir)

    def _record_path(self, digest: str) -> Path:
        return self.root / "resolutions" / f"{_digest_token(digest)}.json"

    def _plan_path(self, digest: str) -> Path:
        return self.root / "plans" / f"{_digest_token(digest)}.json"

    def _put_resolution_set(self, record: Mapping[str, Any]) -> str:
        digest = str(record.get("resolution_set_digest") or "")
        path = self._record_path(digest)
        with mutation_lock(self.writer_lock_path):
            if path.is_file():
                source_bytes = path.read_bytes()
                existing = json.loads(source_bytes)
                if existing != dict(record):
                    raise NativeApplicationCBSActivationError(
                        "CBS resolution-set digest collision"
                    )
                return sha256_digest(source_bytes)
            source_digest = atomic_write_json(path, record, content_digest=True)
            if source_digest is None:
                raise NativeApplicationCBSActivationError("CBS resolution-set source digest unavailable")
            return source_digest

    def _put_plan_set(self, record: Mapping[str, Any]) -> None:
        digest = str(record.get("plan_set_digest") or "")
        path = self._plan_path(digest)
        with mutation_lock(self.writer_lock_path):
            if path.is_file():
                existing = json.loads(path.read_text(encoding="utf-8"))
                if existing != dict(record):
                    raise NativeApplicationCBSActivationError(
                        "CBS plan-set digest collision"
                    )
            else:
                atomic_write_json(path, record)

    @staticmethod
    def _load_current_members(state_dir: Path, lock: WorkspaceLock | None) -> list[dict[str, Any]]:
        if lock is None or not isinstance(lock.cbs, Mapping):
            return []
        cbs = dict(lock.cbs)
        ref = str(cbs.get("application_resolution_ref") or "")
        digest = str(cbs.get("application_resolution_digest") or "")
        if ref.startswith("application-resolution:workspace-set/"):
            record, _ = read_committed_cbs_resolution_set(state_dir, ref, digest)
            return record["members"]

        # Preserve an older single-resolution CBS authority as an opaque member
        # until its owning lifecycle republishes it as an application set.
        return [
            {
                "application_ref": f"legacy-cbs:{digest}",
                "project_release_digest": None,
                "admission_digest": None,
                "resolutions": [
                    {
                        "resolution_ref": ref,
                        "resolution_digest": digest,
                    }
                ],
                "binding_instances": [
                    dict(item) for item in cbs.get("binding_instances") or ()
                ],
                "state_attachments": [
                    dict(item) for item in cbs.get("state_attachments") or ()
                ],
                "evidence": [
                    {
                        "legacy_evidence_set_digest": str(
                            cbs.get("evidence_set_digest") or ""
                        )
                    }
                ],
            }
        ]

    def _application_member(
        self,
        *,
        admission: Mapping[str, Any],
        resolutions: tuple[ApplicationResolution, ...],
    ) -> dict[str, Any]:
        payloads = [resolution.to_dict() for resolution in resolutions]
        binding_instances = _deduplicate(
            (
                item
                for payload in payloads
                for item in payload["binding_instances"]
            ),
            identity=lambda item: str(item.get("ref") or ""),
            label="BindingInstance",
        )
        state_attachments = _deduplicate(
            (
                item
                for payload in payloads
                for item in payload["state_attachments"]
            ),
            identity=lambda item: str(item.get("state_space_ref") or ""),
            label="StateSpace attachment",
        )
        evidence = _deduplicate(
            (
                item
                for payload in payloads
                for item in payload["evidence"]
            ),
            identity=lambda item: str(
                item.get("claim_digest") or item.get("assessment_digest") or ""
            ),
            label="Evidence assessment",
        )
        return {
            "application_ref": str(admission["application_ref"]),
            "project_release_digest": str(admission["project_release_digest"]),
            "admission_digest": str(admission["admission_digest"]),
            "resolutions": [
                {
                    "resolution_ref": resolution.resolution_ref,
                    "resolution_digest": resolution.digest,
                }
                for resolution in sorted(
                    resolutions, key=lambda item: item.resolution_ref
                )
            ],
            "binding_instances": binding_instances,
            "state_attachments": state_attachments,
            "evidence": evidence,
            "assessment_refs": resolution_assessment_refs(admission, evidence),
            "contract_dependencies": resolution_contract_dependencies(payloads),
        }

    def _compose_resolution_set(
        self,
        *,
        current: WorkspaceLock | None,
        admission: Mapping[str, Any],
        resolutions: tuple[ApplicationResolution, ...],
    ) -> tuple[dict[str, Any], str]:
        members = {
            str(item.get("application_ref") or ""): dict(item)
            for item in self._load_current_members(self.state_dir, current)
        }
        application_ref = str(admission["application_ref"])
        members[application_ref] = self._application_member(
            admission=admission,
            resolutions=resolutions,
        )
        if not application_ref:
            raise NativeApplicationCBSActivationError(
                "CBS admission has no Application identity"
            )
        return self._write_resolution_set(str(admission["workspace_ref"]), members.values())

    def _write_resolution_set(
        self, workspace_ref: str, members: Iterable[Mapping[str, Any]],
    ) -> tuple[dict[str, Any], str]:
        record: dict[str, Any] = {
            "schema": CBS_RESOLUTION_SET_SCHEMA,
            "workspace_ref": workspace_ref,
            "members": sorted(members, key=lambda member: str(member["application_ref"])),
        }
        digest = canonical_payload_digest(record)
        token = _digest_token(digest)[:24]
        record["resolution_set_ref"] = f"application-resolution:workspace-set/{token}"
        # The stable ref is descriptive metadata.  It is included in the exact
        # record digest so a reader cannot substitute another composition.
        digest = canonical_payload_digest(record)
        record["resolution_set_digest"] = digest
        return record, self._put_resolution_set(record)

    def _write_plan_set(
        self, resolution_set: Mapping[str, Any], current: WorkspaceLock | None, plans: list[dict[str, Any]],
    ) -> tuple[str, str]:
        base_lock: dict[str, Any] = {"revision": current.lock_revision if current else 0}
        if current is not None:
            base_lock["digest"] = current.to_dict()["lock_digest"]
        record: dict[str, Any] = {
            "schema": CBS_PLAN_SET_SCHEMA,
            "application_resolution_set_ref": resolution_set["resolution_set_ref"],
            "application_resolution_set_digest": resolution_set["resolution_set_digest"],
            "base_lock": base_lock,
            "plans": plans,
        }
        ref = f"resolution-plan:application-set/{_digest_token(canonical_payload_digest(record))[:24]}"
        record["plan_set_ref"] = ref
        digest = canonical_payload_digest(record)
        record["plan_set_digest"] = digest
        self._put_plan_set(record)
        return ref, digest

    def retire_workspace_slot(
        self, *, application_id: str, project_id: str, release_digest: str, removable_packages: Mapping[str, str],
    ) -> dict[str, Any]:
        from .cbs import ApplicationCBSService

        manager = self.activation_manager
        if manager is None:
            raise NativeApplicationCBSActivationError("Workspace activation manager is unavailable")
        application_ref = None

        def retire_cbs(lock: WorkspaceLock) -> Mapping[str, Any]:
            nonlocal application_ref
            cbs = dict(lock.cbs or {})
            ref = cbs["application_resolution_ref"]
            if not ref.startswith("application-resolution:workspace-set/"):
                return cbs
            application_ref = ApplicationCBSService(self.state_dir).resolve_release_application_ref(
                application_id, project_release_digest=release_digest,
            )
            current, _ = read_committed_cbs_resolution_set(self.state_dir, ref, cbs["application_resolution_digest"])
            members = current["members"]
            matching = [member for member in members if member.get("application_ref") == application_ref]
            if not matching:
                return cbs
            if len(matching) != 1 or matching[0].get("project_release_digest") != release_digest:
                raise NativeApplicationCBSActivationError("CBS member changed before Application retirement")
            retained = [member for member in members if member is not matching[0]]
            resolution_set, _ = self._write_resolution_set(current["workspace_ref"], retained)
            plan_ref, plan_digest = self._write_plan_set(resolution_set, lock, [])
            return self._aggregate_lock_payload(resolution_set, plan_set_ref=plan_ref, plan_set_digest=plan_digest)

        previous, current = manager.retire_project_slot(
            project_id, release_digest, removable_packages=removable_packages, retire_cbs=retire_cbs,
        )
        if application_ref is not None and current is not None and current.cbs is not None:
            from .registry_cbs_dependencies import publish_committed_cbs_dependencies

            try:
                with mutation_lock(manager.writer_lock_path):
                    record, source = read_committed_cbs_resolution_set(
                        self.state_dir, current.cbs["application_resolution_ref"],
                        current.cbs["application_resolution_digest"],
                    )
                    publish_committed_cbs_dependencies(
                        self.state_dir, self.workspace_root, previous_lock=previous, lock=current,
                        resolution_set=record, source_bytes_digest=sha256_digest(source),
                        changed_application_ref=application_ref, changed_project_id=project_id, retired=True,
                    )
            except (ActivationError, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                _log.warning("CBS retirement projection deferred application=%s reason=%s",
                             application_ref, getattr(exc, "reason_code", type(exc).__name__))
        return {
            "status": "retired" if previous is not current else "slot_absent",
            "slot_id": project_id,
            "release_digest": release_digest,
            "workspace_lock_revision": current.lock_revision if current is not None else None,
            "workspace_lock_digest": current.to_dict()["lock_digest"] if current is not None else None,
        }

    def current_status(
        self,
        *,
        application_ref: str,
        project_release_digest: str,
        admission_digest: str,
    ) -> dict[str, Any]:
        """Inspect whether one exact admission is already active in WorkspaceLock."""

        manager = self.activation_manager
        if manager is None:  # pragma: no cover - guarded by __post_init__
            return {"current": False, "reason": "activation_manager_unavailable"}
        lock = manager.load_lock()
        if lock is None:
            return {"current": False, "reason": "workspace_lock_absent"}
        if lock.project_slot_for_release(project_release_digest) is None:
            project_id = str(application_ref or "").partition(":")[2]
            previous_slot = next((item for item in lock.slots if item.slot_id == project_id), None)
            if previous_slot is None:
                return {"current": False, "reason": "application_slot_absent"}
            if previous_slot.release_digest == project_release_digest:
                return {"current": False, "reason": "application_slot_unqualified"}
            return {
                "current": False,
                "reason": "application_slot_release_drifted",
                "observed_release_digest": previous_slot.release_digest,
            }
        try:
            members = self._load_current_members(self.state_dir, lock)
        except NativeApplicationCBSActivationError as exc:
            return {
                "current": False,
                "reason": "resolution_set_unavailable",
                "message": str(exc),
            }
        member = next(
            (
                item
                for item in members
                if str(item.get("application_ref") or "") == application_ref
            ),
            None,
        )
        if member is None:
            return {"current": False, "reason": "application_resolution_absent"}
        if (
            str(member.get("project_release_digest") or "")
            != project_release_digest
            or str(member.get("admission_digest") or "") != admission_digest
        ):
            return {"current": False, "reason": "application_resolution_drifted"}
        payload = lock.to_dict()
        return {
            "current": True,
            "reason": "exact_workspace_authority",
            "workspace_lock_revision": lock.lock_revision,
            "workspace_lock_digest": payload["lock_digest"],
            "application_resolution_ref": (
                dict(lock.cbs or {}).get("application_resolution_ref")
            ),
            "application_resolution_digest": (
                dict(lock.cbs or {}).get("application_resolution_digest")
            ),
        }

    @classmethod
    def observe_workspace_admission(
        cls, admission_service: NativeApplicationCBSAdmissionService, lock: WorkspaceLock | WorkspaceLockObservation,
        *, application_ref: str, project_release_digest: str, workspace_dir: Path | None = None,
    ) -> tuple[dict[str, Any], tuple[ApplicationResolution, ...], dict[str, Any]]:
        """Verify the exact admission selected by a validated WorkspaceLock."""
        verified, resolutions, member = cls._observe_verified_workspace_admission(
            admission_service, lock, application_ref=application_ref, project_release_digest=project_release_digest,
            workspace_dir=workspace_dir,
        )
        return verified.record, resolutions, member

    @classmethod
    def _observe_verified_workspace_admission(
        cls, admission_service: NativeApplicationCBSAdmissionService, lock: WorkspaceLock | WorkspaceLockObservation,
        *, application_ref: str,
        project_release_digest: str, workspace_dir: Path | None = None,
    ) -> tuple[VerifiedApplicationCBSAdmission, tuple[ApplicationResolution, ...], dict[str, Any]]:
        if isinstance(lock, WorkspaceLockObservation):
            address = lock.cbs_resolution
            slot = lock.native_slots_by_release.get(project_release_digest)
        else:
            cbs = lock.cbs
            address = (cbs["application_resolution_ref"], cbs["application_resolution_digest"]) if cbs is not None else None
            slot = lock.project_slot_for_release(project_release_digest)
        if address is None:
            raise CurrentCBSBindingUnavailable("workspace_cbs_not_active")
        if slot is None:
            raise CurrentCBSBindingUnavailable("application_slot_changed")
        if not address[0].startswith("application-resolution:workspace-set/"):
            raise CurrentCBSBindingUnavailable("native_resolution_set_required")
        member = None
        if workspace_dir is not None:
            from .registry_cbs_dependencies import observe_committed_cbs_member

            member = observe_committed_cbs_member(admission_service.state_dir, workspace_dir, lock, application_ref)
        if member is None:
            if isinstance(lock, WorkspaceLockObservation):
                record, _ = read_committed_cbs_resolution_set(admission_service.state_dir, *address)
                current_members = record["members"]
            else:
                current_members = cls._load_current_members(admission_service.state_dir, lock)
            members = [item for item in current_members if item.get("application_ref") == application_ref]
            if not members:
                raise CurrentCBSBindingUnavailable("application_resolution_absent")
            if len(members) != 1:
                raise CurrentCBSBindingUnavailable("application_resolution_changed")
            member = members[0]
        if member.get("project_release_digest") != project_release_digest:
            raise CurrentCBSBindingUnavailable("application_resolution_changed")
        verified = admission_service.read_verified(application_ref, member["admission_digest"])
        admission = verified.record
        if (admission["status"] != "admitted" or admission["project_release_digest"] != project_release_digest
                or not str(admission["workspace_ref"]).startswith("workspace:")):
            raise CurrentCBSBindingUnavailable("production_workspace_admission_required")
        resolutions = verified.resolutions or tuple(ApplicationResolution.from_mapping(item) for item in admission["resolutions"])
        identities = {(item.resolution_ref, item.digest) for item in resolutions}
        retained = member["resolutions"]
        if (len(resolutions) != admission["requirements_total"] or len(identities) != len(resolutions)
                or len(retained) != len(identities)
                or {(item["resolution_ref"], item["resolution_digest"]) for item in retained} != identities):
            raise CurrentCBSBindingUnavailable("resolution_member_mismatch")
        return verified, resolutions, member

    @staticmethod
    def observe_workspace_dependency_revisions(
        state_dir: Path, admission: Mapping[str, Any],
    ) -> dict[str, str]:
        """Check the local revisions addressed by a verified Workspace admission."""
        store = _identity_store(state_dir)
        sources = {
            "binding_instances": (BindingInstance, "ref"),
            "state_attachments": (StateSpace, "state_space_ref"),
        }
        expected = {
            family: {(item[ref_key], item["revision_digest"], item["authority_epoch"])
                     for resolution in admission["resolutions"] for item in resolution[family]}
            for family, (_, ref_key) in sources.items()
        }

        def observe() -> dict[str, dict[str, tuple[str, int] | None]]:
            result: dict[str, dict[str, tuple[str, int] | None]] = {}
            for family, (model, _) in sources.items():
                values = result[family] = {}
                for ref in sorted({item[0] for item in expected[family]}):
                    try:
                        current = store.latest(ref, model)
                        values[ref] = (current.digest, current.authority_epoch) if current is not None else None
                    except (OSError, ValueError, KeyError, TypeError):
                        values[ref] = None
            return result

        # A matching double observation spans a common cut of the append-only
        # owners. Read each exact identity at most once in each sweep.
        first, current = observe(), observe()
        statuses: dict[str, str] = {}
        for family, references in expected.items():
            values = current[family]
            if not references:
                statuses[family] = "not_required"
            elif first[family] != values or None in values.values():
                statuses[family] = "not_available"
            elif any(values[ref] != (digest, epoch) for ref, digest, epoch in references):
                statuses[family] = "stale"
            else:
                statuses[family] = "current"
        return {"binding_instances": statuses["binding_instances"], "state_spaces": statuses["state_attachments"]}

    def observe_current_binding(
        self, *, application_ref: str, project_release_digest: str,
        capability_ref: str, operation_id: str, requirement_ref: str | None = None,
        runtime_root_ref: str = "workspace",
    ) -> ActiveApplicationBindingObservation:
        """Observe the capability admission for the already verified runtime."""
        if (not isinstance(application_ref, str) or not application_ref.startswith("application:")
                or not isinstance(capability_ref, str) or not capability_ref.startswith("capability:")
                or not isinstance(operation_id, str) or not operation_id):
            raise CurrentCBSBindingUnavailable("invalid_logical_binding_address")
        from .cbs_admission import NativeApplicationCBSAdmissionService

        try:
            admission_service = NativeApplicationCBSAdmissionService(self.state_dir)
            manager = self.activation_manager
            trial = runtime_root_ref.startswith("trial:")
            if trial:
                from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

                candidate_id = runtime_root_ref.removeprefix("trial:")
                activation_store = TrialActivationStore(self.state_dir / "artifact_pipeline/trial-activations")
                observed = activation_store.load_observed(candidate_id)
                scoped_admission = admission_service.inspect_trial(runtime_root_ref)
                if observed is None or scoped_admission is None:
                    raise CurrentCBSBindingUnavailable("trial_cbs_not_active")
                activation, source = observed
                candidate = activation["candidate_ref"]
                allowed_refs = {application_ref, f"scenario:{(activation.get('target') or {}).get('scenario_id', '')}"}
                if (activation["status"] not in {"active", "completed"} or candidate["candidate_id"] != candidate_id
                        or candidate["release_digest"] != project_release_digest
                        or scoped_admission["project_release_digest"] != project_release_digest
                        or scoped_admission["application_ref"] not in allowed_refs or scoped_admission["status"] != "admitted"):
                    raise CurrentCBSBindingUnavailable("trial_cbs_scope_changed")
                verified = admission_service.read_verified(scoped_admission["application_ref"], scoped_admission["admission_digest"])
                resolutions = verified.resolutions
                packages = {package.key: package for package in map(ArtifactPackageRef.from_mapping, activation["package_refs"])}
                lock_digest = lock_revision = resolution_set_digest = None
            else:
                if runtime_root_ref != "workspace" or manager is None:
                    raise CurrentCBSBindingUnavailable("workspace_cbs_not_active")
                try:
                    lock = observe_workspace_lock(manager.lock_path)
                except WorkspaceLockObservationError:
                    model = manager.load_lock()
                    lock = workspace_lock_observation_for_model(model) if model is not None else None
                if lock is None or lock.cbs_resolution is None:
                    raise CurrentCBSBindingUnavailable("workspace_cbs_not_active")
                try:
                    verified, resolutions, member = self._observe_verified_workspace_admission(
                        admission_service, lock, application_ref=application_ref,
                        project_release_digest=project_release_digest, workspace_dir=self.workspace_root,
                    )
                except CurrentCBSBindingUnavailable as exc:
                    if exc.reason == "application_resolution_absent":
                        raise CurrentCBSBindingUnavailable("application_resolution_changed") from exc
                    raise
                packages = lock.packages
                lock_digest, lock_revision, resolution_set_digest = lock.lock_digest.strip().lower(), lock.revision, lock.cbs_resolution[1]
            admission = verified.record
            # The native resolver orders the realized primary capability
            # before its supporting contracts. A supporting occurrence must
            # not make the primary binding realize a different interface.
            matches = []
            for resolution in resolutions:
                value = resolution.to_dict()
                primary = value["selected_contracts"][0]
                if (value["project_release_digest"] != project_release_digest or primary["kind"] != "capability"):
                    raise CurrentCBSBindingUnavailable("resolution_identity_mismatch")
                if (primary["ref"] == capability_ref
                        and (requirement_ref is None or value["requirement_ref"] == requirement_ref)):
                    matches.append((resolution, value, primary))
            if len(matches) != 1:
                raise CurrentCBSBindingUnavailable("logical_binding_ambiguous" if matches else "logical_binding_absent")
            resolution, value, primary = matches[0]
            requirements = verified.requirements
            if requirements is None:
                # Pre-extension admissions can still use the exact existing
                # immutable compilation, never a latest/current candidate.
                from .cbs import ApplicationCBSService
                compilation = ApplicationCBSService(self.state_dir).inspect_digest(
                    admission["application_ref"], admission["compilation_digest"])
                if compilation is not None:
                    requirements = tuple(ApplicationRequirement.from_mapping(item) for item in compilation["requirements"]
                                         if item.get("requirement_ref") == value["requirement_ref"])
            requirement = None
            if requirements is not None:
                matching = [item for item in requirements if item.requirement_ref == value["requirement_ref"]]
                if (len(matching) != 1 or matching[0].digest != value["requirement_digest"]
                        or matching[0].capability_ref != capability_ref
                        or matching[0].policy_digest != value["policy_digest"]):
                    raise CurrentCBSBindingUnavailable("binding_requirement_policy_mismatch")
                requirement = matching[0]
            if value["state_attachments"] or any(item["kind"] == "state" for item in value["selected_contracts"]):
                raise CurrentCBSBindingUnavailable("state_space_routing_not_qualified")
            if any(item["status"] != "admissible" for item in value["evidence"]):
                raise CurrentCBSBindingUnavailable("committed_resolution_not_admissible")
            # The verified active admission addresses the immutable bodies.
            # General portable catalog membership/discovery stays separate.
            catalog = admission_service.portable_catalog
            capability = catalog.load_committed_reference(primary["digest"], CapabilityContract)
            definition = catalog.load_committed_reference(value["binding_definition"]["digest"], BindingDefinition)
            delivery = catalog.load_committed_reference(value["delivery"]["delivery_digest"], BindingDelivery)
            contract = capability.to_dict()
            definition_value = definition.to_dict()
            delivery_value = delivery.to_dict()
            if (capability.capability_ref != capability_ref or capability.version != primary["version"]
                    or definition.binding_definition_ref != value["binding_definition"]["ref"]
                    or definition.capability_ref != capability_ref
                    or definition_value["capability_version"] != capability.version
                    or "production" not in definition_value["modes"]
                    or delivery.binding_definition_digest != definition.digest
                    or delivery_value["binding_definition_ref"] != definition.binding_definition_ref
                    or delivery_value["logical_entrypoint"] != definition_value["implementation_entrypoint"]
                    or delivery.package_digest != value["delivery"]["package_digest"]
                    or delivery_value["physical_member"] != value["delivery"]["physical_member"]):
                raise CurrentCBSBindingUnavailable("contract_delivery_mismatch")
            if requirement is not None and not version_satisfies(capability.version, requirement.to_dict()["contract_range"]):
                raise CurrentCBSBindingUnavailable("binding_requirement_policy_mismatch")
            if contract["state_ports"] or definition_value["state_support"]:
                raise CurrentCBSBindingUnavailable("state_space_routing_not_qualified")
            if sum(item["operation_id"] == operation_id for item in contract["operations"]) != 1:
                raise CurrentCBSBindingUnavailable("capability_operation_absent")

            package_value = delivery_value["package"]
            if package_value not in value["package_closure"]:
                raise CurrentCBSBindingUnavailable("binding_package_outside_release")
            package = packages.get(f"{package_value['kind']}:{package_value['id']}")
            if package is None or (package.version, package.digest) != (package_value["version"], package_value["digest"]):
                raise CurrentCBSBindingUnavailable("binding_package_not_active")
            # Only the exact admitted, package-verified authored mapping can
            # select an executable tool. Older admissions remain observable;
            # equal operation/tool names do not imply a delivery.
            selected_maps = [
                item for item in verified.operation_deliveries if item.resolution_digest == resolution.digest
            ]
            operation_tool = None
            operation_policy = None
            if selected_maps:
                operation_map = selected_maps[0]
                if (
                    len(selected_maps) != 1
                    or package.kind != "skill"
                    or operation_map.component_ref != package.key
                    or operation_map.package_digest != package.digest
                    or operation_map.delivery_digest != delivery.digest
                    or definition_value["entry_protocol"] != "adaos.skill.tools.v1"
                    or {item["operation_id"] for item in contract["operations"]}
                       != {operation for operation, _ in operation_map.operations}
                ):
                    raise CurrentCBSBindingUnavailable("binding_operation_delivery_mismatch")
                operation_tool = dict(operation_map.operations)[operation_id]
                operation_policy = dict(operation_map.policy_contracts).get(operation_id)
            if len(value["binding_instances"]) != 1:
                raise CurrentCBSBindingUnavailable("logical_binding_instance_ambiguous")
            selected = value["binding_instances"][0]
            if trial:
                instances = tuple(map(BindingInstance.from_mapping, admission["binding_instance_records"]))
                instance = next((item for item in instances if item.stable_ref == selected["ref"]), None)
            else:
                if lock.binding_instance_digests is None:
                    raise CurrentCBSBindingUnavailable("current_binding_authority_unavailable")
                if ([dict(item) for item in member["binding_instances"] if item["ref"] == selected["ref"]] != [selected]
                        or lock.binding_instance_digests.get(selected["ref"]) != canonical_payload_digest(selected)):
                    raise CurrentCBSBindingUnavailable("binding_instance_not_active")
                instance = self.identity_store.latest(selected["ref"], BindingInstance)
            if instance is None or instance.digest != selected["revision_digest"] or instance.authority_epoch != selected["authority_epoch"]:
                raise CurrentCBSBindingUnavailable("binding_instance_changed")
            local = instance.to_dict()
            if (local["mode"] != "production" or local["workspace_ref"] != admission["workspace_ref"]
                    or local["binding_definition_ref"] != definition.binding_definition_ref
                    or local["binding_definition_digest"] != definition.digest
                    or local["delivery_digest"] != delivery.digest
                    or local["environment_profile_ref"] != value["environment_profile_ref"]
                    or local["environment_profile_digest"] != value["environment_profile_digest"]
                    or local["local_binding_ref"] != f"package:{delivery.package_digest}/{delivery_value['logical_entrypoint']}"):
                raise CurrentCBSBindingUnavailable("binding_instance_identity_mismatch")
            if trial:
                current_trial = admission_service.inspect_trial(runtime_root_ref)
                current = current_trial is not None and current_trial["admission_digest"] == admission["admission_digest"]
                if activation["status"] == "completed":
                    from .lifecycle import observe_runtime_admission, trial_launcher_blocker
                    from .runtime_channel import ApplicationRuntimeChannel

                    # Accepting a Candidate completes its Trial record while the
                    # same isolated runtime can remain selected as Beta.
                    channel = ApplicationRuntimeChannel(
                        self.state_dir, application_ref.removeprefix("application:"),
                    ).observe_snapshot()
                    edition = channel.snapshot.selected_edition if channel.snapshot is not None else None
                    if (edition is None or edition.runtime_root_ref != runtime_root_ref
                            or edition.release_digest != project_release_digest
                            or trial_launcher_blocker(observe_runtime_admission(
                                self.state_dir, edition, now=self.now(), transition_pending=channel.transition_pending,
                            ))):
                        raise CurrentCBSBindingUnavailable("trial_cbs_scope_changed")
                if not current or not activation_store.observation_current(candidate_id, source):
                    raise CurrentCBSBindingUnavailable("binding_owner_changed_during_observation")
            else:
                try:
                    current = observe_workspace_lock(manager.lock_path)
                except WorkspaceLockObservationError:
                    current_lock = manager.load_lock()
                    current_digest = current_lock.to_dict()["lock_digest"] if current_lock is not None else None
                else:
                    current_digest = current.lock_digest.strip().lower() if current is not None else None
                current_instance = self.identity_store.latest(instance.stable_ref, BindingInstance)
                if current_digest != lock_digest or current_instance != instance:
                    raise CurrentCBSBindingUnavailable("binding_owner_changed_during_observation")
            if EvidenceReviewStore(self.state_dir).has_nonadmissible_review(
                item["claim_digest"] for item in value["evidence"]
            ):
                raise CurrentCBSBindingUnavailable("committed_resolution_evidence_changed")
            return ActiveApplicationBindingObservation(
                application_ref, project_release_digest, lock_digest, lock_revision,
                resolution_set_digest, admission["admission_digest"],
                resolution, capability, operation_id, definition, delivery, instance, package,
                requirement, operation_tool, operation_policy,
            )
        except CurrentCBSBindingUnavailable:
            raise
        except (OSError, ValueError, KeyError, TypeError, ActivationError) as exc:
            raise CurrentCBSBindingUnavailable("current_binding_authority_unavailable") from exc

    @staticmethod
    def _aggregate_lock_payload(
        resolution_set: Mapping[str, Any],
        *,
        plan_set_ref: str,
        plan_set_digest: str,
    ) -> dict[str, Any]:
        members = [
            dict(item)
            for item in resolution_set.get("members") or ()
            if isinstance(item, Mapping)
        ]
        bindings = _deduplicate(
            (
                item
                for member in members
                for item in member.get("binding_instances") or ()
                if isinstance(item, Mapping)
            ),
            identity=lambda item: str(item.get("ref") or ""),
            label="BindingInstance",
        )
        states = _deduplicate(
            (
                item
                for member in members
                for item in member.get("state_attachments") or ()
                if isinstance(item, Mapping)
            ),
            identity=lambda item: str(item.get("state_space_ref") or ""),
            label="StateSpace attachment",
        )
        evidence = [
            dict(item)
            for member in members
            for item in member.get("evidence") or ()
            if isinstance(item, Mapping)
        ]
        return {
            "application_resolution_ref": str(
                resolution_set["resolution_set_ref"]
            ),
            "application_resolution_digest": str(
                resolution_set["resolution_set_digest"]
            ),
            "resolution_plan_ref": plan_set_ref,
            "resolution_plan_digest": plan_set_digest,
            "writer_protocol": "cbs-single-writer-v1",
            "binding_instances": bindings,
            "state_spaces": states,
            "state_attachments": states,
            "evidence_set_digest": canonical_payload_digest(evidence),
        }

    def reconcile(self, *, admission: Mapping[str, Any], release_plan: ReleasePlan, application_id: str,
                  idempotency_key: str, actor_ref: str) -> NativeApplicationCBSActivationResult:
        """Converge an installed release on the observed shared workspace generation."""
        manager = self.activation_manager
        if manager is None:
            raise NativeApplicationCBSActivationError("Workspace activation manager is unavailable")
        legacy_id = manager.operation_id(f"native-cbs:{idempotency_key}")
        path = self.root / "reconciliations" / f"{legacy_id}.json"
        with mutation_lock(manager.writer_lock_path):
            previous = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            # Include journals created before reconciliation tracked generations.
            previous_id = previous.get("operation_id", legacy_id)
            operation = manager._read_operation(previous_id)
            if operation is not None:
                if operation["release_digest"] != release_plan.release.release_digest:
                    raise ActivationReplayBlocked("Workspace reconciliation belongs to another release")
                if manager.failed_before_proposed_lock(operation):
                    # Preserve the original journal while a dependency still conflicts.
                    # Re-evaluate the exact closure before retiring an unapplied attempt.
                    manager.verify_reconciliation_dependencies(
                        release_plan, slot_id=release_plan.release.project_id, fetch_package=self.fetch_package,
                    )
                    operation = manager.recover_interrupted(previous_id)
                if operation["status"] not in {"completed", "recovered"}:
                    raise ActivationReplayBlocked(f"Recover workspace activation {previous_id} before continuing reconciliation")
            current = manager.load_lock()
            basis = {"workspace_lock_digest": current.to_dict()["lock_digest"] if current else None,
                     "admission_digest": admission.get("admission_digest"), "release_digest": release_plan.release.release_digest}
            if operation and operation["status"] == "recovered":
                basis["after_recovery"] = previous_id
            elif previous.get("after_recovery") and all(previous.get(field) == value for field, value in basis.items()):
                basis["after_recovery"] = previous["after_recovery"]
            status = self.current_status(application_ref=str(admission.get("application_ref") or ""),
                                         project_release_digest=basis["release_digest"], admission_digest=basis["admission_digest"])
            key = idempotency_key + ":" + canonical_payload_digest(basis)
            if not status["current"]:
                record = {**basis, "operation_id": manager.operation_id(f"native-cbs:{key}")}
                if record != previous:
                    atomic_write_json(path, record)
            return self.activate(admission=admission, release_plan=release_plan, application_id=application_id,
                                 idempotency_key=key, actor_ref=actor_ref)

    def activate(
        self,
        *,
        admission: Mapping[str, Any],
        release_plan: ReleasePlan,
        application_id: str,
        idempotency_key: str,
        actor_ref: str,
        reload_runtime: Callable[[WorkspaceLock], Any] | None = None,
        health_check: Callable[[WorkspaceLock], Any] | None = None,
    ) -> NativeApplicationCBSActivationResult:
        if str(admission.get("status") or "") != "admitted":
            raise NativeApplicationCBSActivationError(
                "native CBS admission is not admitted"
            )
        from adaos.services.applications.cbs import ApplicationCBSService

        release_digest = (
            release_plan.release.release_digest
            or release_plan.release.computed_digest()
        )
        application_ref = ApplicationCBSService(
            self.state_dir
        ).resolve_release_application_ref(
            str(application_id or "").strip(),
            project_release_digest=release_digest,
        )
        if str(admission.get("application_ref") or "") != application_ref:
            raise NativeApplicationCBSActivationError(
                "native CBS admission belongs to another Application"
            )
        if str(admission.get("project_release_digest") or "") != release_digest:
            raise NativeApplicationCBSActivationError(
                "native CBS admission belongs to another ProjectRelease"
            )
        resolutions = tuple(
            ApplicationResolution.from_mapping(item)
            for item in admission.get("resolutions") or ()
            if isinstance(item, Mapping)
        )
        total = int(admission.get("requirements_total") or 0)
        if not resolutions or len(resolutions) != total:
            raise NativeApplicationCBSActivationError(
                "native CBS admission does not contain every resolution"
            )
        if any(
            resolution.to_dict()["project_release_digest"] != release_digest
            for resolution in resolutions
        ):
            raise NativeApplicationCBSActivationError(
                "native CBS resolution closure differs from ProjectRelease"
            )
        if any(
            str(item.get("status") or "") != "admissible"
            for resolution in resolutions
            for item in resolution.to_dict()["evidence"]
        ):
            raise NativeApplicationCBSActivationError(
                "native CBS resolution evidence is not admissible"
            )

        instance_records = tuple(
            BindingInstance.from_mapping(item)
            for item in admission.get("binding_instance_records") or ()
            if isinstance(item, Mapping)
        )
        selected_instances = {
            (str(item.get("ref") or ""), str(item.get("revision_digest") or ""))
            for resolution in resolutions
            for item in resolution.to_dict()["binding_instances"]
        }
        if {
            (item.stable_ref, item.digest) for item in instance_records
        } != selected_instances:
            raise NativeApplicationCBSActivationError(
                "native CBS admission lacks exact BindingInstance revisions"
            )
        for instance in instance_records:
            self.identity_store.append(instance)

        manager = self.activation_manager
        if manager is None:  # pragma: no cover - guarded by __post_init__
            raise NativeApplicationCBSActivationError(
                "Workspace activation manager is unavailable"
            )
        current = manager.load_lock()
        status = self.current_status(
            application_ref=application_ref,
            project_release_digest=release_digest,
            admission_digest=str(admission.get("admission_digest") or ""),
        )
        if status["current"] is True and current is not None:
            cbs = dict(current.cbs or {})
            activation = ActivationResult(
                operation_id=manager.operation_id(
                    "native-cbs-current:"
                    f"{str(admission.get('admission_digest') or '')}"
                ),
                status="completed",
                workspace_lock=current,
                release_digest=release_digest,
                idempotent_replay=True,
            )
            return NativeApplicationCBSActivationResult(
                activation=activation,
                resolution_set_ref=str(cbs["application_resolution_ref"]),
                resolution_set_digest=str(cbs["application_resolution_digest"]),
                plan_set_ref=str(cbs["resolution_plan_ref"]),
                plan_set_digest=str(cbs["resolution_plan_digest"]),
            )
        selected_claims = {
            entry["claim_digest"] for resolution in resolutions for entry in resolution.to_dict()["evidence"]
        }
        evidence_reviews = EvidenceReviewStore(self.state_dir)

        def verify_evidence(phase: str) -> None:
            if phase == "switch-lock" and evidence_reviews.has_nonadmissible_review(selected_claims):
                raise NativeApplicationCBSActivationError("Current CBS evidence is not admissible")

        verify_evidence("switch-lock")
        resolution_set, source_bytes_digest = self._compose_resolution_set(
            current=current,
            admission=admission,
            resolutions=resolutions,
        )
        planner = ResolutionPlanner(now=self.now)
        plans = tuple(
            planner.build(resolution, current_lock=current)
            for resolution in resolutions
        )
        plan_set_ref, plan_set_digest = self._write_plan_set(
            resolution_set, current, [plan.to_dict() for plan in sorted(plans, key=lambda item: item.plan_ref)],
        )
        cbs_lock = self._aggregate_lock_payload(
            resolution_set,
            plan_set_ref=plan_set_ref,
            plan_set_digest=plan_set_digest,
        )
        skip_policy = {
            "mode": "skip",
            "approved_by": str(actor_ref or "system:applications"),
            "reason": (
                "ProjectDeployment completed component activation and health "
                "before the final WorkspaceLock authority commit"
            ),
        }
        activation = manager.activate(
            release_plan,
            idempotency_key=f"native-cbs:{idempotency_key}",
            slot_id=release_plan.release.project_id,
            fetch_package=self.fetch_package or (lambda package: self.package_store.read(package.digest)),
            reload_runtime=reload_runtime,
            health_check=health_check,
            reload_policy=skip_policy if reload_runtime is None else None,
            health_policy=skip_policy if health_check is None else None,
            phase_hook=verify_evidence,
            permission_decision={
                "approved": True,
                "approved_by": str(actor_ref or "system:applications"),
                "reason": "permissions were approved by the reviewed Application operation",
            },
            expected_lock_digest=current.to_dict()["lock_digest"] if current is not None else None,
            cbs_lock=cbs_lock,
            application_resolution_digest=str(
                resolution_set["resolution_set_digest"]
            ),
            resolution_plan_digest=plan_set_digest,
        )
        if activation.status == "completed":
            from .registry_cbs_dependencies import publish_committed_cbs_dependencies

            try:
                with mutation_lock(manager.writer_lock_path):
                    publish_committed_cbs_dependencies(
                        self.state_dir, self.workspace_root, previous_lock=current, lock=activation.workspace_lock,
                        resolution_set=resolution_set, source_bytes_digest=source_bytes_digest,
                        changed_application_ref=application_ref, changed_project_id=release_plan.release.project_id,
                    )
            except (ActivationError, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                _log.warning("CBS dependency projection deferred application=%s reason=%s",
                             application_ref, getattr(exc, "reason_code", type(exc).__name__))
        return NativeApplicationCBSActivationResult(
            activation=activation,
            resolution_set_ref=str(resolution_set["resolution_set_ref"]),
            resolution_set_digest=str(resolution_set["resolution_set_digest"]),
            plan_set_ref=plan_set_ref,
            plan_set_digest=plan_set_digest,
        )


__all__ = [
    "ActiveApplicationBindingObservation",
    "CBS_PLAN_SET_SCHEMA",
    "CBS_RESOLUTION_SET_SCHEMA",
    "CurrentCBSBindingUnavailable",
    "NativeApplicationCBSActivationError",
    "NativeApplicationCBSActivationResult",
    "NativeApplicationCBSActivationService",
]
