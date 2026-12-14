"""Installed reverse impact from the committed native Workspace resolution set."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Mapping

from adaos.services.artifact_pipeline.trial_activation import load_workspace_lock
from .registry_navigation import InstalledApplicationImpactPage, NavigationProjectionUnavailable


_MEMBER_RELATIONS = {
    "binding_instance": ("binding_instances", "revision_digest"),
    "state_space": ("state_attachments", "revision_digest"),
    "evidence_assessment": ("evidence", "assessment_digest"),
}
_CONTRACT_KINDS = ("capability_contract", "state_contract", "binding_definition")
CBS_IMPACT_KINDS = (*_MEMBER_RELATIONS, *_CONTRACT_KINDS)
_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def _read_committed_contracts(state_dir: Path, member: Mapping[str, Any]) -> dict[str, list[str]]:
    from .cbs_activation import resolution_contract_dependencies
    from .cbs_admission import NativeApplicationCBSAdmissionService

    if "contract_dependencies" in member:
        value = member["contract_dependencies"]
        if (not isinstance(value, dict) or set(value) != set(_CONTRACT_KINDS)
                or any(not isinstance(revisions, list)
                       or any(not isinstance(revision, str) or not _DIGEST.fullmatch(revision) for revision in revisions)
                       for revisions in value.values())):
            raise NavigationProjectionUnavailable("cbs_resolution_contracts_invalid")
        return value
    # Older Workspace sets provide the exact admission and its child identities.
    try:
        exact = NativeApplicationCBSAdmissionService(state_dir).get_exact(member["application_ref"], member["admission_digest"])
    except FileNotFoundError as exc:
        raise NavigationProjectionUnavailable("cbs_committed_admission_unavailable") from exc
    resolutions = exact["resolutions"]
    if (exact["project_release_digest"] != member["project_release_digest"]
            or {(row["resolution_ref"], row["resolution_digest"]) for row in resolutions}
            != {(row["resolution_ref"], row["resolution_digest"]) for row in member["resolutions"]}):
        raise NavigationProjectionUnavailable("cbs_committed_admission_mismatch")
    return resolution_contract_dependencies(resolutions)


def observe_installed_cbs_impact(
    state_dir: Path, workspace_dir: Path, kind: str, digest: str, *, offset: int, limit: int,
) -> tuple[str | None, InstalledApplicationImpactPage | None]:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from .cbs_activation import NativeApplicationCBSActivationService

    path = workspace_dir / ".adaos" / "workspace.lock.json"
    lock = load_workspace_lock(path)
    if lock is None:
        if path.exists():
            raise NavigationProjectionUnavailable("cbs_workspace_lock_unavailable")
        slots = {}
    else:
        slots = {slot.slot_id: slot for slot in lock.slots}
    matches: dict[str, tuple[str, str]] = {}
    for member in NativeApplicationCBSActivationService._load_current_members(state_dir, lock):
        application_ref = member.get("application_ref")
        if not isinstance(application_ref, str) or not application_ref.startswith("application:"):
            continue
        application_id = application_ref.removeprefix("application:")
        slot = slots.get(application_id)
        release_digest, admission_digest = member["project_release_digest"], member["admission_digest"]
        if slot is None or slot.project_id != application_id or slot.release_digest != release_digest:
            continue
        if kind in _CONTRACT_KINDS:
            revisions = _read_committed_contracts(state_dir, member)[kind]
        else:
            relation, address = _MEMBER_RELATIONS[kind]
            revisions = tuple(item[address] for item in member[relation])
        if digest not in revisions:
            continue
        if (not _ID.fullmatch(application_id) or not _DIGEST.fullmatch(release_digest)
                or not _DIGEST.fullmatch(admission_digest) or application_id in matches):
            raise NavigationProjectionUnavailable("cbs_resolution_member_invalid")
        matches[application_id] = release_digest, admission_digest

    page = ApplicationRegistryProjection(state_dir).navigation.installed_cbs_dependency_impact(
        matches, offset=offset, limit=limit,
    )
    if load_workspace_lock(path) != lock or (lock is None and path.exists()):
        raise NavigationProjectionUnavailable("cbs_workspace_lock_changed_during_read")
    return lock.to_dict()["lock_digest"] if lock is not None else None, page
