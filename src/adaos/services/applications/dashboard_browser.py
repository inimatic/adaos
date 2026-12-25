"""Compact Application dashboard for an authorized Desktop owner read."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from .lifecycle_contract import INSTALL_ACCESS_REVIEW_MESSAGE, INSTALL_ACCESS_REVIEW_REASON
from .publication_readiness import PublicationPreconditionFailed, STABLE_PREFLIGHT_CHECKS


_REASON_CODE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,80}$")
_CONTROL_FIELDS = (
    "active_release", "application", "attention", "auto_update_enabled", "channels", "conditions", "dashboard",
    "effective_navigation", "effective_release", "execution_placement", "home", "installation",
    "installation_summary", "installed", "installed_release", "lifecycle", "local_development",
    "marketplace_release", "prerelease_following", "prerelease_release", "readme", "setup", "subscription",
    "update_available", "use_prerelease",
)


def browser_application_dashboard(model: Mapping[str, Any], *, administrative_controls: bool = False) -> dict[str, Any]:
    def fields(source: Mapping[str, Any] | None, *names: str) -> dict[str, Any]:
        return {name: source[name] for name in names if source and name in source}

    application = model["application"]
    dashboard = model.get("dashboard") or {}
    positions = (dashboard.get("positions") or ())[:5]
    operation_observation = dashboard.get("operation_observation") or {}
    readiness = ({"ready": False, "state": "initializing", "retry_after_ms": 800}
                 if operation_observation.get("status") == "preparing" else {})
    if administrative_controls:
        # This is the compatibility shape of the existing node-owner Dashboard.
        # The direct node credential admits these controls independently of pairing.
        return {**fields(model, *_CONTROL_FIELDS), **readiness, "items": list(positions), "administrative_controls": True}
    operation = dashboard.get("operation")
    progress = None
    if operation:
        task = operation.get("task") or {}
        lifecycle_operation = (model.get("lifecycle") or {}).get("operation") or {}
        code = operation.get("reason_code")
        matches_review = operation.get("operation_id") and operation["operation_id"] == lifecycle_operation.get("operation_id")
        if code is None and matches_review:
            code = (lifecycle_operation.get("execution_failure") or {}).get("code")
        progress = {
            **fields(operation, "action", "status", "phase", "target_version"),
            **({"reason_code": code} if isinstance(code, str) and _REASON_CODE.fullmatch(code) else {}),
            "task": {
                **fields(task, "status", "started_at", "updated_at", "stage_id"),
                "progress": fields(task.get("progress"), "completed", "total"),
            },
        }
        if code == INSTALL_ACCESS_REVIEW_REASON:
            progress["task"]["message"] = INSTALL_ACCESS_REVIEW_MESSAGE
        if (matches_review and operation.get("action") == "finalize" and operation.get("status") == "failed"
                and lifecycle_operation.get("execution_effects_started") is False):
            check = STABLE_PREFLIGHT_CHECKS.get(task.get("stage_id"))
            summary = PublicationPreconditionFailed.MESSAGES.get(code, "Stable acceptance stopped before cutover.")
            progress["task"]["error"] = (f"{check}. " if check else "") + summary
    dashboard_status = fields(dashboard, "busy", "freshness", "diagnostic")
    if operation_observation:
        dashboard_status["operation_observation"] = fields(operation_observation, "status", "reason")
    return {
        **readiness,
        "application": {
            "application_id": application["application_id"],
            "display": fields(application.get("display"), "title", "summary", "categories"),
            "publisher": fields(application.get("publisher"), "display_name"),
        },
        "installed": bool(model.get("installed")),
        "home": {"pinned": bool((model.get("home") or {}).get("pinned"))},
        "attention": fields(model.get("attention"), "status"),
        "dashboard": {
            **dashboard_status,
            "runtime": fields(dashboard.get("runtime"), "installed_version", "installed_release_digest",
                              "selected_version", "selected_release_digest", "selected_stage", "source",
                              "admission", "integrity", "update_available", "auto_update_enabled"),
            "operation": progress,
        },
        "items": [fields(row, "id", "scope", "stage", "version", "source", "active",
                        "availability", "hidden_on_desktop", "available_at", "updated_at", "expires_at",
                        "admission_kind", "update_version", "update_available_at")
                  for row in positions],
        "administrative_controls": False,
    }
