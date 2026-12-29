"""Bounded Application CBS detail over the native release and admission owners."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping

from adaos.domain.artifact_release import WorkspaceLock, canonical_payload_digest
from adaos.ports.resource_registry import MAX_REGISTRY_PAGE_ITEMS, MAX_REGISTRY_RESOURCE_REF_LENGTH
from adaos.services.artifact_pipeline.trial_activation import TrialActivationError, load_workspace_lock
from adaos.services.artifact_pipeline.workspace_observation import (
    WorkspaceLockObservation, WorkspaceLockObservationError, observe_workspace_lock,
)

from .cbs import ApplicationCBSService
from .cbs_contract_addresses import CBS_CONTRACT_KINDS, resolution_contract_addresses
from .lifecycle import observe_effective_runtime_admission, timestamp
from .presentation import effective_release_entrypoints
from .registry_navigation import NavigationProjectionUnavailable
from .runtime_channel import RuntimeChannelConflict
from .store import ApplicationStore, ApplicationStoreError


_STAGE_STATES = {
    "requirement": ("compiled", "not_compiled", "not_available"),
    "resolution": ("not_started", "unresolved", "rejected", "admitted", "blocked", "stale", "not_available"),
    "plan": ("ready", "incomplete", "not_created", "not_available"),
    "activation": ("active", "trial_active", "trial_expiring", "trial_observed", "inactive", "expired",
                   "blocked", "stale", "not_available"),
    "lock": ("committed", "drifted", "not_observed", "not_available"),
}
_EVIDENCE_STATES = ("assessed", "stale", "revoked", "incompatible", "superseded", "none_selected", "not_available")
_READ_STATES = ("observed", "changing", "unavailable")
_DIGEST = r"^sha256:[0-9a-f]{64}$"
_CAPABILITY_REF = r"^capability:[A-Za-z0-9][A-Za-z0-9_.-]{0,159}$"
_REQUIREMENT_REF = r"^requirement:[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}$"
_MAX_CONTRACT_RANGE_LENGTH = 256
_CONTRACT_VERSION = r"^[A-Za-z0-9][A-Za-z0-9_.!+-]{0,127}$"
_PORTABLE_CONTRACT_REF = r"^(?:capability|state-contract|binding-definition):[A-Za-z0-9][A-Za-z0-9._:/-]*$"
_MAX_COUNT = 2 ** 31 - 1
_SCHEMA = "adaos.application.cbs_browser_summary.v1"
_REQUIREMENT_STATES = ("admitted", "candidate", "rejected", "unresolved")
_BINDING_BASES = ("workspace_lock", "release_admission", "requirements_only")
_REJECTIONS = (
    "ambiguous_state_attachment", "environment_mismatch", "insufficient_guarantee", "missing_authority",
    "missing_capability_dependency", "missing_evidence", "missing_ingress_guarantee", "package_conflict",
    "stale_evidence", "unavailable_instance", "unmet_requirement",
)
_UNAVAILABLE_SOURCE = (OSError, ValueError, ApplicationStoreError, RuntimeChannelConflict,
                       TrialActivationError, sqlite3.DatabaseError, KeyError, TypeError)


def _one_of(value: Any, values: tuple[str, ...]) -> str:
    return value if value in values else "not_available"


def _count(value: Any) -> int | None:
    return min(value, _MAX_COUNT) if type(value) is int and value >= 0 else None


def _digest(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(_DIGEST, value) else None


def _capability_ref(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(_CAPABILITY_REF, value) else None


def browser_cbs_requirement_source(source: Mapping[str, Any]) -> dict[str, Any]:
    requirements = source.get("requirements") or ()
    return {
        "compilation_digest": _digest(source.get("compilation_digest")),
        "semantic_revision_digest": _digest(source.get("semantic_revision_digest")),
        "requirements_total": _count(len(requirements)),
        "requirements": [
            {"requirement_digest": _digest(item.get("requirement_digest")),
             "capability_ref": _capability_ref(item.get("capability_ref"))}
            for item in requirements[:MAX_REGISTRY_PAGE_ITEMS]
        ],
    }


def browser_cbs_admission(admission: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if admission is None:
        return None
    return {
        "admission_digest": _digest(admission.get("admission_digest")),
        "project_release_digest": _digest(admission.get("project_release_digest")),
        "compilation_digest": _digest(admission.get("compilation_digest")),
        "status": _one_of(admission.get("status"), _STAGE_STATES["resolution"]),
        "requirements_total": _count(admission.get("requirements_total")),
        "requirements_resolved": _count(admission.get("requirements_resolved")),
    }


def _object_schema(**properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def browser_cbs_summary(lifecycle: Mapping[str, Any], *, state: str = "observed") -> dict[str, Any]:
    """Export only the declared state vocabulary and bounded counts."""
    stages = {name: lifecycle.get(name) or {} for name in _STAGE_STATES}
    result = {name: {"status": _one_of(stage.get("status"), _STAGE_STATES[name])}
              for name, stage in stages.items()}
    result["requirement"]["count"] = _count(stages["requirement"].get("count"))
    resolution = stages["resolution"]
    evidence = resolution.get("evidence") or {}
    result["resolution"].update(
        requirements_resolved=_count(resolution.get("requirements_resolved")),
        requirements_total=_count(resolution.get("requirements_total")),
        evidence={"status": _one_of(evidence.get("status"), _EVIDENCE_STATES),
                  "count": _count(evidence.get("count")), "stale_count": _count(evidence.get("stale_count"))},
    )
    review = evidence.get("review")
    if isinstance(review, Mapping):
        reviewed_at = timestamp(review.get("latest_reviewed_at"))
        result["resolution"]["evidence"]["review"] = {
            "count": _count(review.get("count")),
            "latest_reviewed_at": reviewed_at.isoformat() if reviewed_at is not None else None,
        }
    plans = stages["plan"].get("plan_digests")
    result["plan"]["count"] = _count(len(plans)) if isinstance(plans, list) else None
    observations = stages["activation"].get("provider_observations")
    if isinstance(observations, Mapping):
        latest = timestamp(observations.get("latest_observed_at"))
        result["activation"]["provider_observations"] = {
            "status": _one_of(observations.get("status"), ("observed", "not_available")),
            "count": _count(observations.get("count")),
            "latest_observed_at": latest.isoformat() if latest is not None else None,
        }
    return {"schema": _SCHEMA, "state": state,
            "selected_release_digest": _digest(stages["activation"].get("release_digest")),
            "stages": result}


def cbs_browser_summary_schema() -> dict[str, Any]:
    count = {"type": ["integer", "null"], "minimum": 0, "maximum": _MAX_COUNT}
    fields = {name: {"status": {"enum": list(states)}} for name, states in _STAGE_STATES.items()}
    fields["requirement"]["count"] = count
    fields["resolution"].update(requirements_resolved=count, requirements_total=count, evidence=_object_schema(
        status={"enum": list(_EVIDENCE_STATES)}, count=count, stale_count=count,
    ))
    fields["plan"]["count"] = count
    stages = {name: _object_schema(**stage) for name, stage in fields.items()}
    stages["resolution"]["properties"]["evidence"]["properties"]["review"] = _object_schema(
        count=count, latest_reviewed_at={"type": ["string", "null"], "format": "date-time"},
    )
    stages["activation"]["properties"]["provider_observations"] = _object_schema(
        status={"enum": ["observed", "not_available"]}, count=count,
        latest_observed_at={"type": ["string", "null"], "format": "date-time"},
    )
    return _object_schema(
        schema={"const": _SCHEMA}, state={"enum": list(_READ_STATES)},
        selected_release_digest={"type": ["string", "null"], "pattern": _DIGEST},
        stages=_object_schema(**stages),
    )


def observe_cbs_browser_summary(owner: Any, store: ApplicationStore, application_id: str) -> dict[str, Any]:
    """Observe the selected edition and exact CBS record without reading Application history."""
    from adaos.services.application_launcher_events import schedule_application_dashboard_refresh

    expiries: list[datetime] = []
    project = partial(ApplicationCBSService.lifecycle_projection, on_next_evidence_expiry=expiries.append, release_only=True)
    state, projection = _observe_selected_release(owner, store, application_id, project)
    if state == "observed" and expiries:
        schedule_application_dashboard_refresh(store.state_dir, application_id, expiries[0])
    return browser_cbs_summary(projection, state=state)


def _read_lifecycle_workspace_lock(path: Path) -> WorkspaceLock | WorkspaceLockObservation | None:
    try:
        return observe_workspace_lock(path)
    except WorkspaceLockObservationError:
        # Older WorkspaceLocks and locks outside the prepared read bounds
        # still use the existing native compatibility validation.
        return load_workspace_lock(path)


def _observe_selected_release(
    owner: Any, store: ApplicationStore, application_id: str, project: Callable[..., dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    try:
        application = store.get_application(application_id)
    except (FileNotFoundError, NavigationProjectionUnavailable):
        raise
    except _UNAVAILABLE_SOURCE:
        return "unavailable", {}
    state = store.state_dir
    workspace_dir = Path(owner.paths.workspace_dir())
    lock_path = workspace_dir / ".adaos" / "workspace.lock.json"
    require_addressed = bool(getattr(owner, "application_registry_profile_required", False))

    def read_selection():
        cut = store.observe_application_runtime_channel(application_id, require_addressed=require_addressed)
        try:
            installation = store.get_installation(application_id)
        except FileNotFoundError:
            installation = None
        # Application detail follows the logical edition. Attaching that
        # edition in another Workspace does not change its CBS facts.
        return cut.snapshot.selected_edition, cut.snapshot.edition_revision, cut.pending_transitions, installation

    try:
        selection_observation = read_selection()
        edition, _, pending_transitions, installation = selection_observation
        if edition is not None:
            selection = edition.to_dict()
        elif installation is not None and installation.status == "active":
            selection = {"source": "stable_installation", "release_digest": installation.installed_release_digest,
                         "revision": installation.revision}
        else:
            selection = {}
        digest = selection.get("release_digest")
        stable = bool(digest and selection.get("source") == "stable_installation")
        lock = _read_lifecycle_workspace_lock(lock_path) if stable else None
        admission = observe_effective_runtime_admission(state, application_id, edition, installation, store=store,
                                                        transition_pending=bool(pending_transitions))
        runtime = {**admission, "selected": bool(digest), "source": selection.get("source"), "release_digest": digest}
        compatibility = None
        if digest:
            release = store.get_verified_release_projection(application_id, digest)
            entrypoints = effective_release_entrypoints(application.entrypoints, status=release["entrypoint_status"],
                                                        release_entrypoints=release["entrypoints"])
            presentations = {item["presentation_ref"] for item in entrypoints}
            if len(presentations) == 1:
                presentation, = presentations
                # Only a release-owned presentation can name a pre-Application admission.
                if (presentation.startswith(("skill:", "scenario:"))
                        and store.release_owns_source(application_id, digest, presentation)):
                    compatibility = presentation
        projection = project(ApplicationCBSService(state), f"application:{application_id}",
            runtime_selection=selection, runtime_admission=runtime,
            workspace_lock=lock, workspace_dir=workspace_dir, compatibility_application_ref=compatibility,
        )
        if read_selection() != selection_observation:
            return "changing", {}
        if stable:
            current_lock = _read_lifecycle_workspace_lock(lock_path)
            if isinstance(lock, WorkspaceLockObservation) and isinstance(current_lock, WorkspaceLockObservation):
                same_lock = lock.lock_digest == current_lock.lock_digest
            else:
                same_lock = lock == current_lock
            if not same_lock:
                return "changing", {}
    except NavigationProjectionUnavailable:
        raise
    except _UNAVAILABLE_SOURCE:
        return "unavailable", {}
    return "observed", projection


def cbs_requirement_schema() -> dict[str, Any]:
    digest = {"type": "string", "pattern": _DIGEST}
    optional_digest = {"type": ["string", "null"], "pattern": _DIGEST}
    schema = _object_schema(
        requirement_digest=digest, capability_ref={"type": ["string", "null"], "pattern": _CAPABILITY_REF},
        status={"enum": list(_REQUIREMENT_STATES)}, basis={"enum": list(_BINDING_BASES)},
        reasons={"type": "array", "maxItems": len(_REJECTIONS), "uniqueItems": True,
                 "items": {"enum": [*_REJECTIONS, "candidate_not_admitted", "production_resolution_absent"]}},
        provenance=_object_schema(
            resolution_digest=optional_digest, plan_digest=optional_digest, binding_definition_digest=optional_digest,
            binding_instance_digest=optional_digest, delivery_digest=optional_digest, package_digest=optional_digest,
        ),
    )
    schema["properties"]["declaration"] = _object_schema(
        requirement_ref={"type": "string", "pattern": _REQUIREMENT_REF},
        contract_range={"type": "string", "minLength": 1, "maxLength": _MAX_CONTRACT_RANGE_LENGTH},
    )
    schema["properties"]["selected_capability_contract"] = _object_schema(
        capability_ref={"type": "string", "pattern": _CAPABILITY_REF},
        version={"type": "string", "pattern": _CONTRACT_VERSION}, digest=digest,
    )
    return schema


def cbs_requirement_contract_schema() -> dict[str, Any]:
    return _object_schema(
        kind={"enum": list(CBS_CONTRACT_KINDS)},
        ref={"type": "string", "pattern": _PORTABLE_CONTRACT_REF, "maxLength": MAX_REGISTRY_RESOURCE_REF_LENGTH},
        version={"type": ["string", "null"], "pattern": _CONTRACT_VERSION},
        digest={"type": "string", "pattern": _DIGEST},
        resolution_digest={"type": "string", "pattern": _DIGEST},
        basis={"enum": ["workspace_lock", "release_admission"]},
    )


def _requirement_row(requirement: Mapping[str, Any], admission: Mapping[str, Any], basis: str,
                     resolution: Mapping[str, Any], plan: Mapping[str, Any], rejected: Mapping[str, Any]) -> dict[str, Any]:
    instances = resolution.get("binding_instances") or ()
    resolution_digest = _digest(resolution.get("resolution_digest"))
    if not (requirement_digest := _digest(requirement.get("requirement_digest"))):
        raise ValueError("Invalid native CBS requirement address")
    if resolution_digest:
        status = "admitted" if admission.get("status") in {"admitted", "accepted", "resolved"} else "candidate"
        reasons = []
    elif rejected:
        status = "rejected"
        codes = {item.get("code") for item in rejected.get("rejections", ()) if isinstance(item, Mapping)}
        reasons = [code for code in _REJECTIONS if code in codes] or ["candidate_not_admitted"]
    else:
        status = "unresolved"
        reasons = ["production_resolution_absent"]
    result = {
        "requirement_digest": requirement_digest,
        "capability_ref": _capability_ref(requirement.get("capability_ref")),
        "status": status, "basis": basis, "reasons": reasons,
        "provenance": {
            "resolution_digest": resolution_digest,
            "plan_digest": _digest(plan.get("plan_digest")),
            "binding_definition_digest": _digest((resolution.get("binding_definition") or {}).get("digest")),
            "binding_instance_digest": _digest(instances[0].get("revision_digest")) if len(instances) == 1 else None,
            "delivery_digest": _digest((resolution.get("delivery") or {}).get("delivery_digest")),
            "package_digest": _digest((resolution.get("delivery") or {}).get("package_digest")),
        },
    }
    ref, versions = requirement.get("requirement_ref"), requirement.get("contract_range")
    if (isinstance(ref, str) and re.fullmatch(_REQUIREMENT_REF, ref)
            and isinstance(versions, str) and 1 <= len(versions) <= _MAX_CONTRACT_RANGE_LENGTH):
        result["declaration"] = {"requirement_ref": ref, "contract_range": versions}
    if resolution_digest and result["capability_ref"] is not None:
        selected = {
            (item.get("version"), item.get("digest"))
            for item in resolution.get("selected_contracts", ())
            if item.get("kind") == "capability" and item.get("ref") == result["capability_ref"]
        }
        if len(selected) == 1:
            (version, digest), = selected
            if isinstance(version, str) and re.fullmatch(_CONTRACT_VERSION, version) and _digest(digest):
                result["selected_capability_contract"] = {
                    "capability_ref": result["capability_ref"], "version": version, "digest": digest,
                }
    return result


def _observe_release_requirements(
    owner: Any, store: ApplicationStore, application_id: str, *, release_digest: str, project: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    def observe(service: ApplicationCBSService, application_ref: str, *, runtime_selection, runtime_admission,
                workspace_lock, workspace_dir, compatibility_application_ref):
        if runtime_selection.get("release_digest") != release_digest:
            return {"state": "selection_changed"}
        sources = service.observe_lifecycle_sources(application_ref, runtime_selection=runtime_selection,
            workspace_lock=workspace_lock, workspace_dir=workspace_dir,
            compatibility_application_ref=compatibility_application_ref, release_only=True)
        if sources.unavailable_reason:
            return {"state": "unavailable"}
        compilation = sources.compilation or {}
        admission = sources.admission or {}
        if (admission.get("compilation_digest") != compilation.get("compilation_digest")
                or admission.get("project_release_digest") != release_digest):
            admission = {}
        basis = "requirements_only"
        if admission:
            basis = "workspace_lock" if sources.workspace_admission else "release_admission"
        revision_facts = {
            "release": release_digest,
            "selected_revision": runtime_selection.get("revision"),
            "compilation": compilation.get("compilation_digest"),
            "source": compilation.get("requirement_set_digest"),
            "admission": admission.get("admission_digest"),
        }
        return project(compilation, admission, basis, workspace_lock, revision_facts)

    state, projection = _observe_selected_release(owner, store, application_id, observe)
    return projection if state == "observed" else {"state": state}


def observe_cbs_browser_requirements(
    owner: Any, store: ApplicationStore, application_id: str, *, release_digest: str, offset: int, limit: int,
) -> dict[str, Any]:
    """Collect a bounded slice of the exact selected release's native explanations."""
    def project(compilation, admission, basis, workspace_lock, revision_facts):
        requirements = compilation.get("requirements") or ()
        window = requirements[offset:offset + limit]
        identities = {item["requirement_digest"] for item in window}
        resolutions = {item["requirement_digest"]: item for item in admission.get("resolutions", ())
                       if item.get("requirement_digest") in identities}
        rejected = {item["requirement_digest"]: item for item in admission.get("unresolved", ())
                    if item.get("requirement_digest") in identities}
        resolution_ids = {item["resolution_digest"] for item in resolutions.values()}
        plans = {item["application_resolution_digest"]: item for item in admission.get("plans", ())
                 if item.get("application_resolution_digest") in resolution_ids}
        rows = []
        for requirement in window:
            identity = requirement["requirement_digest"]
            resolution = resolutions.get(identity, {})
            rows.append(_requirement_row(requirement, admission, basis, resolution,
                        plans.get(resolution.get("resolution_digest"), {}), rejected.get(identity, {})))
        lock_digest = None
        if basis == "workspace_lock":
            lock_digest = (workspace_lock.lock_digest if isinstance(workspace_lock, WorkspaceLockObservation)
                           else workspace_lock.to_dict()["lock_digest"])
        revision = canonical_payload_digest({**revision_facts, "profile_revision": 3, "workspace_lock": lock_digest})
        return {"state": "observed", "revision": revision, "requirements": rows,
                "has_more": offset + len(rows) < len(requirements)}

    return _observe_release_requirements(owner, store, application_id, release_digest=release_digest, project=project)


def observe_cbs_requirement_contracts(
    owner: Any, store: ApplicationStore, application_id: str, *, release_digest: str, requirement_digest: str,
    offset: int, limit: int,
) -> dict[str, Any]:
    """Page the primary, supporting and state contracts of one exact requirement."""
    def project(compilation, admission, basis, _workspace_lock, revision_facts):
        if not any(item["requirement_digest"] == requirement_digest for item in compilation.get("requirements", ())):
            return {"state": "requirement_not_found"}
        resolution = next((item for item in admission.get("resolutions", ())
                           if item["requirement_digest"] == requirement_digest), None)
        rows = []
        if resolution is not None:
            resolution_digest = resolution["resolution_digest"]
            addresses = {}
            for address in resolution_contract_addresses(resolution):
                ref, version = address["ref"], address["version"]
                if (len(ref) > MAX_REGISTRY_RESOURCE_REF_LENGTH or not re.fullmatch(_PORTABLE_CONTRACT_REF, ref)
                        or (version is not None and not re.fullmatch(_CONTRACT_VERSION, version))):
                    raise ValueError("Invalid native CBS contract address")
                key = (address["kind"], ref, version or "", address["digest"])
                addresses[key] = {**address, "resolution_digest": resolution_digest, "basis": basis}
            rows = [addresses[key] for key in sorted(addresses)]
        # A committed member's exact admission determines this page. A different
        # member can change the WorkspaceLock without changing these addresses.
        revision = canonical_payload_digest({**revision_facts, "profile_revision": 1, "basis": basis,
                                              "requirement": requirement_digest})
        return {"state": "observed", "revision": revision, "contracts": rows[offset:offset + limit],
                "has_more": offset + limit < len(rows)}

    return _observe_release_requirements(owner, store, application_id, release_digest=release_digest, project=project)
