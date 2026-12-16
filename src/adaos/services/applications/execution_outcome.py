"""Classify conclusive native admission failures without inventing runtime effects."""

from collections.abc import Mapping
from typing import Any


_REVIEW_CHANGE_MESSAGES = {
    "runtime_channel_review_changed": "The selected runtime changed. Review the current release and try again.",
    "component_conflicts_review_changed": "A component now uses a different package. Review the current plan.",
    "component_reuse_review_changed": "A package selected for reuse is unavailable. Review the current plan.",
    "shared_dependency_rebinding_review_changed": "A shared dependency changed. Review the current update plan.",
    "component_removal_review_changed": "Another Application or a retained hold now needs a package. Review removal again.",
}


def rejected_before_activation(result: Mapping[str, Any]) -> bool:
    """Recognize the native executor's rejection before snapshot/desired-state writes.

    The bounded legacy shape also repairs operations that older Core versions
    incorrectly marked unknown while checking an absent snapshot. Generic
    failures, exceptions and partial deployment results remain inconclusive.
    """
    admission = result.get("cbs_admission")
    return (
        result.get("ok") is False
        and result.get("status") == "failed"
        and result.get("reason") == "native_cbs_admission_required"
        and isinstance(admission, Mapping)
        and admission.get("schema") == "adaos.application.cbs_admission_failure.v1"
        and admission.get("status") == "failed"
        and result.get("snapshot_receipt") is None
        and not any(result.get(key) for key in (
            "deployment", "deployment_operation", "workspace_activation", "restore_receipt"
        ))
    )


def execution_error(result: Mapping[str, Any]) -> dict[str, Any] | None:
    reason = result.get("error")
    if (result.get("status") == "blocked" and result.get("effects_started") is False
            and isinstance(reason, str) and reason in _REVIEW_CHANGE_MESSAGES):
        return {
            "code": reason,
            "message": _REVIEW_CHANGE_MESSAGES[reason],
            "phase": "review",
            "runtime_changed": False,
            **{name: result[name] for name in ("conflicts", "components", "consumer_application_ids",
                "component_ref", "component_count", "blocker_digest") if name in result},
        }
    admission = result.get("cbs_admission")
    if not isinstance(admission, Mapping) or admission.get("status") != "failed":
        return None
    return {
        "code": admission.get("error_type") or admission.get("reason"),
        "message": admission.get("message") or "Release admission failed before activation.",
        "phase": "admission",
        "runtime_changed": False if rejected_before_activation(result) else None,
        **({"conflict": dict(admission["conflict"])}
           if isinstance(admission.get("conflict"), Mapping) else {}),
    }
