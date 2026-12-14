"""Bounded Application CBS detail over the native release and admission owners."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Mapping

from adaos.services.artifact_pipeline.trial_activation import load_workspace_lock

from .cbs import ApplicationCBSService
from .lifecycle import observe_effective_runtime_admission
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
_EVIDENCE_STATES = ("assessed", "stale", "none_selected", "not_available")
_READ_STATES = ("observed", "changing", "unavailable")
_DIGEST = r"^sha256:[0-9a-f]{64}$"
_MAX_COUNT = 2 ** 31 - 1
_SCHEMA = "adaos.application.cbs_browser_summary.v1"
_UNAVAILABLE_SOURCE = (OSError, ValueError, ApplicationStoreError, RuntimeChannelConflict,
                       sqlite3.DatabaseError, KeyError, TypeError)


def _one_of(value: Any, values: tuple[str, ...]) -> str:
    return value if value in values else "not_available"


def _count(value: Any) -> int | None:
    return min(value, _MAX_COUNT) if type(value) is int and value >= 0 else None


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
    plans = stages["plan"].get("plan_digests")
    result["plan"]["count"] = _count(len(plans)) if isinstance(plans, list) else None
    selected = stages["activation"].get("release_digest")
    return {"schema": _SCHEMA, "state": state,
            "selected_release_digest": selected if isinstance(selected, str) and re.fullmatch(_DIGEST, selected) else None,
            "stages": result}


def cbs_browser_summary_schema() -> dict[str, Any]:
    def object_schema(**properties: dict) -> dict:
        return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}

    count = {"type": ["integer", "null"], "minimum": 0, "maximum": _MAX_COUNT}
    fields = {name: {"status": {"enum": list(states)}} for name, states in _STAGE_STATES.items()}
    fields["requirement"]["count"] = count
    fields["resolution"].update(requirements_resolved=count, requirements_total=count, evidence=object_schema(
        status={"enum": list(_EVIDENCE_STATES)}, count=count, stale_count=count,
    ))
    fields["plan"]["count"] = count
    return object_schema(
        schema={"const": _SCHEMA}, state={"enum": list(_READ_STATES)},
        selected_release_digest={"type": ["string", "null"], "pattern": _DIGEST},
        stages=object_schema(**{name: object_schema(**stage) for name, stage in fields.items()}),
    )


def observe_cbs_browser_summary(owner: Any, store: ApplicationStore, application_id: str) -> dict[str, Any]:
    """Observe the selected edition and exact CBS record without reading Application history."""
    try:
        application = store.get_application(application_id)
    except (FileNotFoundError, NavigationProjectionUnavailable):
        raise
    except _UNAVAILABLE_SOURCE:
        return browser_cbs_summary({}, state="unavailable")
    state = store.state_dir
    lock_path = Path(owner.paths.workspace_dir()) / ".adaos" / "workspace.lock.json"
    require_addressed = bool(getattr(owner, "application_registry_profile_required", False))

    def read_selection():
        cut = store.observe_application_runtime_channel(application_id, require_addressed=require_addressed)
        try:
            installation = store.get_installation(application_id)
        except FileNotFoundError:
            installation = None
        return cut, installation

    try:
        cut, installation = read_selection()
        edition = cut.snapshot.selected_edition
        if edition is not None:
            selection = edition.to_dict()
        elif installation is not None and installation.status == "active":
            selection = {"source": "stable_installation", "release_digest": installation.installed_release_digest,
                         "revision": installation.revision}
        else:
            selection = {}
        digest = selection.get("release_digest")
        stable = bool(digest and selection.get("source") == "stable_installation")
        lock = load_workspace_lock(lock_path) if stable else None
        admission = observe_effective_runtime_admission(state, application_id, edition, installation, store=store,
                                                        transition_pending=cut.transition_pending)
        runtime = {**admission, "selected": bool(digest), "source": selection.get("source"), "release_digest": digest}
        presentations = {item["presentation_ref"] for item in application.entrypoints}
        # A legacy source must be both unambiguous in the definition and a
        # member of this exact release. A logical presentation is no alias.
        compatibility = next(iter(presentations)) if len(presentations) == 1 else None
        if not (digest and compatibility and compatibility.startswith(("skill:", "scenario:"))
                and store.release_owns_source(application_id, digest, compatibility)):
            compatibility = None
        projection = ApplicationCBSService(state).lifecycle_projection(
            f"application:{application_id}", runtime_selection=selection, runtime_admission=runtime,
            workspace_lock=lock, compatibility_application_ref=compatibility,
        )
        if read_selection() != (cut, installation) or (stable and load_workspace_lock(lock_path) != lock):
            return browser_cbs_summary({}, state="changing")
    except NavigationProjectionUnavailable:
        raise
    except _UNAVAILABLE_SOURCE:
        return browser_cbs_summary({}, state="unavailable")
    return browser_cbs_summary(projection)
