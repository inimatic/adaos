from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import psutil
import yaml
from packaging.version import InvalidVersion, Version

from adaos.build_info import BUILD_INFO
from adaos.domain.development_budget import (
    execution_billable_token_limit,
    execution_prompt_token_limit,
    with_effective_billable_token_limit,
)
from adaos.services.artifact_pipeline.storage import atomic_json_file_identity, atomic_write_json, mutation_lock, read_atomic_json
from adaos.services.builder.workspace import BuilderWorkspaceService
from adaos.services.builder.workflow import (
    BuilderWorkflowService,
    remaining_change_issue_capacity,
    ui_spatial_target_refs,
)
from adaos.services.builder.environment_recovery import (
    BrowserEnvironmentInterruption, browser_environment_interruption,
    environment_interruption, retained_browser_environment_failure,
)
from adaos.services.context_control import ContextControlService
from adaos.services.builder_context import automation_core_projection, context_strategy
from adaos.services.resources.prototype import prototype_webui_digest
from adaos.services.runtime_paths import current_repo_root, current_state_dir
from adaos.services.skill_factory import DEFAULT_TASK_TIMEOUT_SECONDS, SkillFactoryService, task_execution_stages
from adaos.services.skill_factory_sources import (
    is_ephemeral_workfile,
    SourceSnapshotError,
    capture_source_snapshot,
    selected_source_paths_digest,
    source_tree_digest,
)
from adaos.services.skill_factory_worker import (
    LocalSkillFactoryWorker,
    context_packet_prompt_projection,
    failed_revalidation_suites,
    manifest_scope_blocking_feedback_message,
    preservable_blocking_feedback_message,
    recovered_terminal_outcome_message,
    requalified_feedback_message,
    retained_test_timeout_seconds,
    retained_validation_expiry,
)


AUTOMATION_SESSION_SCHEMA = "adaos.builder.automation_session.v1"
STANDARD_PROMPT_VERSION = "adaos-skill-realization/0.18.5"
DESCRIPTOR_DISCOVERY_PROFILE_VERSION = "adaos-descriptor-search/1.1"
FINALIZATION_HEARTBEAT_SECONDS = 10.0
TRIAL_PREPARATION_RECOVERY_GRACE_SECONDS = 300.0
COMPONENT_UPDATE_PROJECTION_MAX_ATTEMPTS = 3
COMPONENT_UPDATE_PROJECTION_RETRY_SECONDS = 1.0
AUTOMATION_PROJECTION_SCHEMA = "adaos.builder.automation_projection.v1"
_LOCK = threading.RLock()
# Browser feedback can queue a bounded repair while the same durable worker is
# still finalizing its candidate. The nested synchronous launch is intentional;
# cross-thread exclusion remains global, while same-thread re-entry must not
# deadlock before the durable worker can claim the queued repair.
_WORKER_LOCK = threading.RLock()
_log = logging.getLogger("adaos.builder.automation")

_ACTIVE_STATUSES = {
    "starting",
    "queued",
    "assigned",
    "workspace_preparing",
    "in_progress",
    "tests_running",
    "commit_ready",
}
_TERMINAL_STATUSES = {"completed", "failed", "cancelled", "expired"}
_STATUS_RANK = {
    "starting": 0,
    "queued": 0,
    "assigned": 1,
    "workspace_preparing": 1,
    "in_progress": 2,
    "tests_running": 3,
    "commit_ready": 4,
    "waiting_for_core": 5,
    "completed": 5,
    "failed": 5,
    "cancelled": 5,
    "expired": 5,
}
_AUTOMATION_STEPS = (
    ("queued", "builder.automation.step.queued", 0),
    ("workspace", "builder.automation.step.workspace", 1),
    ("implementation", "builder.automation.step.implementation", 2),
    ("verification", "builder.automation.step.verification", 3),
    ("result", "builder.automation.step.result", 4),
)
_UNCHANGED_RETRY_INSTRUCTION = (
    "Retry the unchanged accepted implementation after the previous executor "
    "failure. Do not reinterpret or expand the user request."
)
_DEFAULT_PROTOTYPE_EXECUTION_BUDGET = {
    "schema": "adaos.builder.execution_budget.v1",
    "source": "builder.prototype.default",
    # Prototype development is owner-governed and may require long tool loops.
    # Omitting aggregate model/billable token fields disables AdaOS' artificial
    # spend caps; the selected provider/model still enforces its real limits.
    # This is an admission window, not a request to fill the model context.
    "max_context_tokens": 1_000_000,
    "max_wall_seconds": 21_600,
    "max_attempts": 64,
    "max_human_interventions": 16,
    "max_changed_files": 512,
    "token_budget_metric": "fresh_plus_output",
}

_LEGACY_PROTOTYPE_TOKEN_CAP = {
    "source": "builder.prototype.default",
    "max_model_tokens": 20_000_000,
    "max_billable_tokens": 320_000_000,
    "max_context_tokens": 32_000,
}

_PRESERVED_VALIDATION_INSTRUCTION = (
    "Revalidate the explicitly admitted preserved candidate without starting a model turn."
)


def _retained_validation_boundary(run_root: Path, failure: Mapping[str, Any]) -> bool:
    """Recognize an executor-owned test stop, never an authoring precondition stop."""
    try:
        runtime = json.loads((run_root / "runtime" / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(runtime, Mapping):
        return False
    classification = runtime.get("classification")
    return bool(
        runtime.get("status") == "failed"
        and runtime.get("stage") == "deterministic_validation"
        and failure.get("stage") == "deterministic_validation"
        and "Generated project validation failed:" in str(failure.get("message") or "")
        and "Generated project validation failed:" in str(runtime.get("error") or "")
        and isinstance(classification, Mapping)
        and classification.get("schema") == "adaos.builder.failure_classification.v1"
        and classification.get("candidate_checkpoint_ready") is True
    )


def _failure_requires_model_rerun(failure: Mapping[str, Any]) -> bool:
    details = failure.get("details")
    classification = (
        details.get("classification") if isinstance(details, Mapping) else None
    )
    return bool(
        isinstance(classification, Mapping)
        and classification.get("schema")
        == "adaos.builder.failure_classification.v1"
        and classification.get("model_rerun_required") is True
    )


def _retained_retry_brief(session: Mapping[str, Any], checkpoint: Mapping[str, Any] | None) -> str | None:
    brief = str(session.get("last_execution_brief") or "").strip()
    if (
        brief == _PRESERVED_VALIDATION_INSTRUCTION
        and isinstance(checkpoint, Mapping)
        and checkpoint.get("mode") == "resume_preserved_candidate"
    ):
        # The validation-only descendant did not own a new implementation
        # request. Restore the approved brief; the canonical Change supplies
        # the current acceptance criteria during compilation below.
        brief = str(session.get("implementation_brief") or "").strip()
    return brief or None


def _reviewed_change_scope(change: Mapping[str, Any] | None):
    """Identity and authored checks, excluding mutable execution status."""
    if not isinstance(change, Mapping):
        return None
    change_id = change.get("change_id") or change.get("change_set_id")
    issues = change.get("issues")
    if not change_id or not isinstance(issues, list) or not issues:
        return None
    rows = {}
    for issue in issues:
        if not isinstance(issue, Mapping) or not issue.get("issue_id") or issue["issue_id"] in rows:
            return None
        checks = issue.get("acceptance_criteria")
        if not isinstance(checks, list):
            return None
        rows[issue["issue_id"]] = {
            key: copy.deepcopy(issue.get(key))
            for key in ("title", "lane", "acceptance_criteria", "source_message_ids", "structural_status")
        }
        rows[issue["issue_id"]]["scope_status"] = (
            issue["status"] if issue.get("status") in {"deferred", "superseded", "rejected"} else "active"
        )
    return (
        change_id, rows, copy.deepcopy(change.get("request_addenda") or []),
        copy.deepcopy(change.get("acceptance_constraints") or []),
    )


def _retained_finalization_pending(session: Mapping[str, Any]) -> bool:
    task = session.get("task") or {}
    readiness = session.get("completion_readiness") or {}
    result = session.get("last_result")
    task_id = session.get("current_task_id")
    task_result = task.get("result") if isinstance(task, Mapping) else None
    failure = session.get("last_failure") or {}
    return bool(
        session.get("status") == "failed" and task_id
        and isinstance(task, Mapping) and isinstance(readiness, Mapping)
        and task.get("status") == "completed" and task.get("task_id") == task_id
        and (
            readiness.get("stage") in {"activation", "candidate_materialization"}
            or _trial_validation_environment_changed(session)
        )
        and failure.get("stage") == readiness.get("stage")
        and readiness.get("task_id") == task_id
        and not readiness.get("ok")
        and isinstance(result, Mapping) and result.get("task_id") == task_id
        and result.get("commit_hash")
        and isinstance(task_result, Mapping) and task_result.get("commit_hash") == result["commit_hash"]
    )


def _trial_validation_environment_changed(session: Mapping[str, Any]) -> bool:
    """A rejected validation receipt is not an application source defect."""
    readiness = session.get("completion_readiness") or {}
    failure = session.get("last_failure") or {}
    if readiness.get("stage") != "trial_projection" or failure.get("stage") != "trial_projection":
        return False
    details = failure.get("details") or {}
    if (
        details.get("reason") == "project_source_validation_environment_changed"
        and details.get("preserved_task_id") == session.get("current_task_id")
        and details.get("model_rerun_required") is False
    ):
        return True
    # Older finalizers recorded the typed exception only as an error string.
    # Match both of their owner-persisted records, never a caller's error text.
    error = readiness.get("error")
    return (
        isinstance(error, str)
        and error.startswith("SourceValidationEnvironmentChanged:")
        and error == failure.get("message")
    )


def _interrupted_model_candidate_failure(failure: Mapping[str, Any]) -> bool:
    """Admit only the durable worker's exact interrupted-candidate boundary."""

    details = failure.get("details")
    classification = (
        details.get("classification") if isinstance(details, Mapping) else None
    )
    stage = str(failure.get("stage") or "").strip()
    return bool(
        (
            stage == "model_execution"
            or (
                stage == "workspace_preparing"
                and isinstance(classification, Mapping)
                and classification.get("candidate_checkpoint_ready") is True
            )
        )
        and str(failure.get("failure_class") or "").strip() == "platform_failure"
        and "Worker supervisor stopped before Codex turn completed"
        in str(failure.get("message") or "")
        and isinstance(classification, Mapping)
        and classification.get("schema")
        == "adaos.builder.failure_classification.v1"
        and classification.get("failure_class") == "platform_failure"
        and classification.get("model_rerun_required") is True
        and classification.get("recovery_mode") == "resume_preserved_candidate"
    )


def _is_codex_budget_boundary(message: str) -> bool:
    """Recognize advisory and hard Codex token boundaries for candidate recovery."""

    value = str(message or "")
    return any(
        marker in value
        for marker in (
            "Codex token budget exceeded:",
            "Codex token safety cap exceeded:",
        )
    )


def _admitted_execution_budget(
    value: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    budget = dict(value)
    # Builder tool loops repeatedly reuse the same bounded context. Cached
    # input remains visible in provider usage, but it must not exhaust the
    # primary work budget as if every turn were fresh. The independent
    # billable guard still caps aggregate provider usage.
    budget.setdefault("token_budget_metric", "fresh_plus_output")
    return with_effective_billable_token_limit(budget)


def _continuation_execution_budget(execution_budget, session):
    """Use the admitted wall time when a publisher iteration specifies only a token budget."""
    previous = session.get("execution_budget") or {}
    task = session.get("task") or {}
    timeout = task.get("timeout_seconds") if task.get("task_id") == session.get("current_task_id") else None
    inherited_wall = previous.get("max_wall_seconds", timeout or DEFAULT_TASK_TIMEOUT_SECONDS)
    next_budget = _admitted_execution_budget(execution_budget) or {}
    try:
        max_model_tokens = int(
            next_budget.get("max_model_tokens")
            or next_budget.get("max_tokens")
            or 0
        )
        max_wall_seconds = int(next_budget.get("max_wall_seconds", inherited_wall))
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "execution budget limits must be integers"
        ) from exc
    if max_model_tokens and max_model_tokens < 1024:
        raise ValueError(
            "execution budget max_model_tokens must be at least 1024"
        )
    if not 60 <= max_wall_seconds <= 86_400:
        raise ValueError(
            "execution budget max_wall_seconds must be between 60 and 86400"
        )
    next_budget.update(
        {
            "schema": "adaos.builder.execution_budget.v1",
            "source": str(
                next_budget.get("source") or "builder.continuation"
            ).strip()
            or "builder.continuation",
            "max_wall_seconds": max_wall_seconds,
        }
    )
    if max_model_tokens:
        next_budget["max_model_tokens"] = max_model_tokens
    else:
        next_budget.pop("max_model_tokens", None)
        next_budget.pop("max_tokens", None)
        next_budget.pop("max_billable_tokens", None)
    return next_budget


def _prototype_execution_budget(
    value: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Use a larger default for full Prototype revisions without overriding callers."""

    if isinstance(value, Mapping) and value:
        return dict(value)
    return dict(_DEFAULT_PROTOTYPE_EXECUTION_BUDGET)


def _is_legacy_prototype_token_cap(value: Mapping[str, Any] | None) -> bool:
    """Recognize the retired Builder default without rewriting owner budgets."""

    if not isinstance(value, Mapping):
        return False
    return all(
        value.get(key) == expected
        for key, expected in _LEGACY_PROTOTYPE_TOKEN_CAP.items()
    )


def _preserved_candidate_has_changes(run_root: Path) -> bool:
    workspace = run_root / "workspace"
    if not (workspace / ".git").is_dir():
        return False
    return bool(_preserved_candidate_changed_paths(run_root))


def _preserved_candidate_is_clean(run_root: Path) -> bool:
    workspace = run_root / "workspace"
    if not (workspace / ".git").is_dir():
        return False
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=workspace,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and not any(
        line.strip() and not _untracked_agent_scratch_row(line)
        for line in result.stdout.splitlines()
    )


def _untracked_agent_scratch_row(line: str) -> bool:
    """Scratch is not a source candidate; tracked changes remain reviewable."""
    row = line.strip().split(maxsplit=1)
    if len(row) != 2 or row[0] != "??":
        return False
    path = row[1].strip('"').replace("\\", "/")
    return is_ephemeral_workfile(path)


def _preserved_candidate_changed_paths(run_root: Path) -> list[str]:
    workspace = run_root / "workspace"
    if not (workspace / ".git").is_dir():
        return []
    paths: set[str] = set()
    try:
        roots = subprocess.run(['git', 'rev-list', '--max-parents=0', 'HEAD'], cwd=workspace,
            check=False, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    if roots.returncode or not roots.stdout.strip():
        return []
    baseline = roots.stdout.splitlines()[-1].strip()
    for command in (
        ["git", "diff", "--name-only", "-z", baseline],
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
    ):
        try:
            result = subprocess.run(
                command,
                cwd=workspace,
                check=False,
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if result.returncode != 0:
            return []
        for value in result.stdout.split(b"\0"):
            if not value:
                continue
            path = value.decode("utf-8", errors="strict").replace("\\", "/").strip("/")
            if command[1] == "ls-files" and is_ephemeral_workfile(path):
                continue
            paths.add(path)
    return sorted(path for path in paths if path)


def _workspace_path_fingerprint(path: Path) -> tuple[str, str | None]:
    """Return a bounded source identity for one candidate path."""

    if path.is_symlink():
        try:
            return "symlink", os.readlink(path)
        except OSError:
            return "unreadable", None
    if not path.exists():
        return "missing", None
    if not path.is_file():
        return "non_file", None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return "unreadable", None
    return "file", digest.hexdigest()


def _candidate_paths_match_workspace(
    candidate_run_root: Path,
    materialized_run_root: Path,
    paths: Sequence[str],
) -> bool:
    """Prove that a clean materialization contains the retained candidate bytes."""

    if not paths:
        return False
    candidate_workspace = (candidate_run_root / "workspace").resolve()
    materialized_workspace = (materialized_run_root / "workspace").resolve()
    for raw_path in paths:
        relative = str(raw_path or "").replace("\\", "/").strip("/")
        if not relative:
            return False
        candidate_path = (candidate_workspace / relative).resolve(strict=False)
        materialized_path = (materialized_workspace / relative).resolve(strict=False)
        try:
            candidate_path.relative_to(candidate_workspace)
            materialized_path.relative_to(materialized_workspace)
        except ValueError:
            return False
        if _workspace_path_fingerprint(candidate_path) != _workspace_path_fingerprint(
            materialized_path
        ):
            return False
    return True


def _restored_candidate_matches_checkpoint(
    *,
    source_run_root: Path,
    materialized_run_root: Path,
    checkpoint: Mapping[str, Any],
) -> bool:
    """Prove a dirty descendant is the exact governed candidate import."""

    expected_paths = [
        str(item).replace("\\", "/").strip("/")
        for item in checkpoint.get("source_changed_paths") or []
        if str(item).strip()
    ]
    if not expected_paths or set(_preserved_candidate_changed_paths(materialized_run_root)) != set(
        expected_paths
    ):
        return False
    if not _candidate_paths_match_workspace(
        source_run_root,
        materialized_run_root,
        expected_paths,
    ):
        return False
    assignment_path = materialized_run_root / "input" / "assignment.json"
    try:
        assignment = json.loads(assignment_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return False
    request = assignment.get("realize_request") if isinstance(assignment, Mapping) else None
    artifacts = request.get("artifacts") if isinstance(request, Mapping) else None
    imported = artifacts.get("continuation_checkpoint") if isinstance(artifacts, Mapping) else None
    if not isinstance(imported, Mapping):
        return False
    return bool(
        str(imported.get("mode") or "").strip()
        in {"resume_preserved_candidate", "validate_preserved_candidate"}
        and str(imported.get("source_task_id") or "").strip()
        == str(checkpoint.get("source_task_id") or "").strip()
        and str(imported.get("failure_id") or "").strip()
        == str(checkpoint.get("failure_id") or "").strip()
        and imported.get("continuation_contract") == checkpoint.get("continuation_contract")
        and {
            str(item).replace("\\", "/").strip("/")
            for item in imported.get("source_changed_paths") or []
            if str(item).strip()
        }
        == set(expected_paths)
    )


def _repair_hints_with_continuation_paths(
    repair_hints: Mapping[str, Any],
    checkpoint: Mapping[str, Any] | None,
) -> dict[str, Any]:
    merged = dict(repair_hints)
    source_paths = [
        str(item).replace("\\", "/").strip("/")
        for item in (checkpoint or {}).get("source_changed_paths") or []
        if str(item).strip()
    ]
    if not source_paths:
        return merged
    target_files = list(
        dict.fromkeys(
            [
                *[
                    str(item).replace("\\", "/").strip("/")
                    for item in merged.get("target_files") or []
                    if str(item).strip()
                ],
                *source_paths,
            ]
        )
    )
    merged["target_files"] = target_files
    merged["max_changed_files"] = max(
        int(merged.get("max_changed_files") or 0),
        len(target_files),
    )
    return merged


_DEVELOPMENT_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,159}$")
_RUNTIME_DIAGNOSTIC_MAX_FILES = 4096
_RUNTIME_DIAGNOSTIC_MAX_BYTES = 128 * 1024 * 1024
_CONTEXT_BUDGET_MIN = 8_000
_CONTEXT_BUDGET_MAX = 32_000


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _context_budget_window(
    execution_budget: Mapping[str, Any] | None,
    *,
    model_call_expected: bool = True,
) -> tuple[int, int, bool]:
    budget = execution_budget if isinstance(execution_budget, Mapping) else {}
    explicit = int(budget.get("max_context_tokens") or 0)
    if explicit > 0:
        return explicit, explicit, True
    if not model_call_expected:
        return 16_000, _CONTEXT_BUDGET_MAX, False
    model_budget = int(budget.get("max_model_tokens") or budget.get("max_tokens") or 0)
    if model_budget <= 0:
        return 16_000, _CONTEXT_BUDGET_MAX, False
    ceiling = min(_CONTEXT_BUDGET_MAX, execution_prompt_token_limit(model_budget))
    initial = min(
        ceiling,
        max(_CONTEXT_BUDGET_MIN, min(_CONTEXT_BUDGET_MAX, model_budget // 4)),
    )
    return initial, ceiling, False


def _context_plan_failure_message(
    plan: Mapping[str, Any],
    *,
    budget_ceiling: int,
) -> str:
    required_tokens = int(plan.get("required_estimated_tokens") or 0)
    omitted = [
        str(item).strip()
        for item in plan.get("omitted_required_refs") or []
        if str(item).strip()
    ]
    return (
        "Builder Context Plan is insufficient for Automation: "
        f"required_tokens={required_tokens}, "
        f"token_budget={int(plan.get('token_budget') or 0)}, "
        f"budget_ceiling={budget_ceiling}, "
        f"omitted_required={','.join(omitted) or 'none'}, "
        f"denied={len(plan.get('denied') or [])}, "
        f"unavailable={len(plan.get('unavailable') or [])}"
    )


def _context_margin_envelope(
    *,
    used_tokens: int,
    capacity_tokens: int,
    model_call_expected: bool,
) -> dict[str, Any]:
    """Describe and enforce the Builder prompt margin as separate envelopes.

    The compiler packet is only one consumer of the provider window.  Keeping
    completion and recovery capacity explicit prevents a successful context
    compilation from consuming the room needed to act on that context.
    """

    from adaos.services.root_mcp.output_profile import context_pressure_stage

    capacity = max(1, int(capacity_tokens))
    used = max(0, int(used_tokens))
    pressure = context_pressure_stage(
        used_tokens=used,
        capacity_tokens=capacity,
    )
    fixed = max(256, int(capacity * 0.12))
    interaction = max(512, int(capacity * 0.13))
    completion = max(512, int(capacity * 0.08))
    recovery = max(512, int(capacity * 0.10))
    evidence = max(
        0,
        capacity - fixed - interaction - completion - recovery,
    )
    reserve_floor = completion + recovery
    return {
        "schema": "adaos.context.margin.v1",
        "capacity_tokens": capacity,
        "used_tokens": used,
        "remaining_tokens": max(0, capacity - used),
        "envelopes": {
            "fixed": fixed,
            "evidence": evidence,
            "interaction": interaction,
            "completion": completion,
            "recovery_margin": recovery,
        },
        "reserve_floor_tokens": reserve_floor,
        "pressure": pressure,
        "model_call_expected": bool(model_call_expected),
        "new_tool_call_admitted": pressure["stage"] != "reserve",
        "model_compaction_admitted": False,
        "model_compaction_reason": (
            "evaluated_recipe_required"
            if pressure["stage"] == "model_compact"
            else "not_requested"
        ),
    }


def _safe_token(value: Any, *, fallback: str = "project") -> str:
    token = "".join(
        ch if ch.isalnum() or ch in {"-", "_", "."} else "_"
        for ch in str(value or "").strip()
    )
    return token.strip("._") or fallback


def _sanitized_mcp_profile(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    mcp = {
        key: copy.deepcopy(raw_value)
        for key, raw_value in value.items()
        if key not in {"root_mcp", "access_token", "token", "authorization", "secret"}
    }
    root = value.get("root_mcp")
    if isinstance(root, Mapping):
        sanitized_root = {
            key: copy.deepcopy(raw_value)
            for key, raw_value in root.items()
            if key not in {"access_token", "token", "authorization", "secret"}
        }
        if sanitized_root:
            mcp["root_mcp"] = sanitized_root
    return mcp or None


def _builder_subnet_id(session: Mapping[str, Any]) -> str | None:
    links = session.get("links") if isinstance(session.get("links"), Mapping) else {}
    mcp = session.get("mcp") if isinstance(session.get("mcp"), Mapping) else {}
    for value in (
        session.get("subnet_id"),
        links.get("subnet_id"),
        mcp.get("subnet_id"),
    ):
        token = str(value or "").strip()
        if token:
            return token
    try:
        from adaos.services.agent_context import get_ctx

        config = getattr(get_ctx(), "config", None)
        token = str(
            getattr(config, "subnet_id_value", None)
            or getattr(config, "subnet_id", None)
            or ""
        ).strip()
        if token:
            return token
    except Exception:
        pass
    return str(os.getenv("ADAOS_SUBNET_ID") or "").strip() or None


_BOUNDED_DEV_TICKET_REPAIR_SCHEMAS = frozenset(
    {
        "adaos.dev_ticket.autonomous_repair_brief.v1",
        "adaos.dev_ticket.autonomous_repair_package_brief.v1",
    }
)


def _reject_transport_corruption(value: Any, *, field: str) -> None:
    """Reject new durable Automation text after Unicode code points were lost."""

    token = str(value or "")
    # Exact edits may repair already damaged source. Old bytes are guarded
    # preconditions, never proposed content; inspect every other field normally.
    try:
        payload = json.loads(token)
    except (ValueError, TypeError):
        payload = None
    if (
        isinstance(payload, dict)
        and payload.get("schema") in _BOUNDED_DEV_TICKET_REPAIR_SCHEMAS
    ):
        hints = payload.get("repair_hints")
        edits = hints.get("structured_edits") if isinstance(hints, dict) else None
        if isinstance(edits, dict) and edits.get("schema") == "adaos.builder.structured_edit_set.v1":
            for operation in edits.get("operations") or []:
                if not isinstance(operation, dict):
                    continue
                if operation.get("op") == "replace_text":
                    operation.pop("old", None)
                elif operation.get("op") in {"json_replace", "json_remove", "json_move"}:
                    operation.pop("expected", None)
            token = json.dumps(payload, ensure_ascii=False)
    if "\ufffd" in token or "????" in token:
        raise ValueError(
            f"{field} appears transport-corrupted; submit the original text as UTF-8"
        )


def _brief_digest(value: Any) -> str | None:
    try:
        decoded = json.loads(str(value or ""))
    except json.JSONDecodeError:
        return None
    if not isinstance(decoded, Mapping):
        return None
    return str(decoded.get("digest") or "").strip() or None


def _brief_payload(value: Any) -> dict[str, Any]:
    try:
        decoded = json.loads(str(value or ""))
    except (TypeError, json.JSONDecodeError):
        return {}
    return dict(decoded) if isinstance(decoded, Mapping) else {}


def _brief_summary(value: Any) -> str:
    brief = str(value or "").strip()
    payload = _brief_payload(brief)
    repair_hints = (
        payload.get("repair_hints")
        if isinstance(payload.get("repair_hints"), Mapping)
        else {}
    )
    summary = str(
        payload.get("summary") or repair_hints.get("change_summary") or brief
    ).strip()
    return " ".join(summary.split())


def _workflow_request_projection(value: Any) -> str:
    """Project a full implementation brief into the bounded Change request."""

    brief = str(value or "").strip()
    payload = _brief_payload(brief)
    if not payload:
        summary = " ".join(brief.split())
        if len(summary) <= 3800:
            return summary
        return json.dumps(
            {
                "schema": "adaos.builder.workflow_request.v1",
                "summary": summary[:1600].rsplit(" ", 1)[0] + "...",
                "summary_only": True,
                "instruction_source": "Full implementation_brief in the task specification is authoritative.",
                "brief_digest": "sha256:"
                + hashlib.sha256(brief.encode("utf-8")).hexdigest(),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    repair_hints = (
        dict(payload.get("repair_hints"))
        if isinstance(payload.get("repair_hints"), Mapping)
        else {}
    )
    target = (
        dict(payload.get("target"))
        if isinstance(payload.get("target"), Mapping)
        else {}
    )

    def _items(name: str, *, count: int, length: int) -> list[str]:
        return [
            " ".join(str(item).split())[:length]
            for item in repair_hints.get(name) or []
            if str(item).strip()
        ][:count]

    projection = {
        "schema": "adaos.builder.workflow_request.v1",
        "ticket_id": str(payload.get("ticket_id") or "").strip() or None,
        "summary": _brief_summary(brief)[:700],
        "target": {
            "object_type": str(target.get("object_type") or "").strip() or None,
            "object_id": str(target.get("object_id") or "").strip() or None,
            "component_ref": str(payload.get("component_ref") or "").strip() or None,
        },
        "profile": str(repair_hints.get("profile") or "").strip() or None,
        "target_files": _items("target_files", count=6, length=140),
        "target_refs": _items("target_refs", count=6, length=180),
        "acceptance": _items("acceptance_checks", count=4, length=240),
        "brief_digest": "sha256:" + hashlib.sha256(brief.encode("utf-8")).hexdigest(),
    }
    request = json.dumps(projection, ensure_ascii=False, separators=(",", ":"))
    if len(request) <= 3800:
        return request
    fallback = {
        "schema": projection["schema"],
        "ticket_id": projection["ticket_id"],
        "summary": str(projection["summary"])[:1200],
        "target": projection["target"],
        "profile": projection["profile"],
        "brief_digest": projection["brief_digest"],
    }
    return json.dumps(fallback, ensure_ascii=False, separators=(",", ":"))


def _iteration_acceptance_checks(value: Any) -> list[str]:
    """Extract explicit, bounded acceptance checks from one Automation turn."""

    brief = str(value or "").strip()
    payload = _brief_payload(brief)
    hints = (
        dict(payload.get("repair_hints"))
        if isinstance(payload.get("repair_hints"), Mapping)
        else {}
    )
    explicit = hints.get("acceptance_checks") or payload.get("acceptance_checks")
    if isinstance(explicit, Sequence) and not isinstance(explicit, (str, bytes)):
        checks = [
            " ".join(str(item).split())[:800]
            for item in explicit
            if str(item).strip()
        ][:16]
        if checks:
            return checks

    checks: list[str] = []
    in_acceptance = False
    for raw_line in brief.splitlines():
        line = raw_line.strip()
        lowered = line.lower().rstrip(":")
        if lowered in {
            "acceptance",
            "acceptance checks",
            "acceptance criteria",
            "acceptance requirements",
            "criteria",
            "requirements",
        }:
            in_acceptance = True
            continue
        if not in_acceptance:
            continue
        match = re.match(r"^(?:[-*]|\d+[.)])\s+(.+)$", line)
        if match:
            checks.append(" ".join(match.group(1).split())[:800])
            if len(checks) >= 16:
                break
            continue
        if not line and checks:
            break
    if checks:
        return checks
    summary = _brief_summary(brief)
    return (
        [
            "The current Automation iteration is implemented without broadening "
            f"its declared scope: {summary[:600]}"
        ]
        if summary
        else []
    )


def _brief_has_structured_edits(value: Any) -> bool:
    payload = _brief_payload(value)
    repair_hints = (
        payload.get("repair_hints")
        if isinstance(payload.get("repair_hints"), Mapping)
        else {}
    )
    structured = (
        repair_hints.get("structured_edits")
        if isinstance(repair_hints.get("structured_edits"), Mapping)
        else {}
    )
    return bool(
        str(structured.get("schema") or "").strip()
        and any(
            isinstance(item, Mapping) for item in structured.get("operations") or []
        )
    )


def _brief_is_validation_only(value: Any) -> bool:
    payload = _brief_payload(value)
    repair_hints = (
        payload.get("repair_hints")
        if isinstance(payload.get("repair_hints"), Mapping)
        else {}
    )
    return repair_hints.get("validation_only") is True


def _brief_deterministic_strategy(value: Any) -> str:
    if _brief_is_validation_only(value):
        return "validation_only"
    if _brief_has_structured_edits(value):
        return "structured_edits"
    return ""


def _accepted_prototype_validation_brief(
    *,
    kind: str,
    object_id: str,
    source_root: Path,
    prototype_acceptance: Mapping[str, Any] | None,
    implementation_brief: str,
    iteration_instruction: str,
) -> dict[str, Any]:
    """Admit a fully represented literal UI edit without another model turn."""

    if str(kind).strip() != "scenario" or str(iteration_instruction or "").strip():
        return {}
    acceptance = (
        dict(prototype_acceptance) if isinstance(prototype_acceptance, Mapping) else {}
    )
    if str(acceptance.get("decision") or "").strip() != "accepted" or list(
        acceptance.get("prototype_resources") or []
    ):
        return {}
    evaluation = (
        dict(acceptance.get("deterministic_evaluation"))
        if isinstance(acceptance.get("deterministic_evaluation"), Mapping)
        else {}
    )
    qualification = (
        dict(evaluation.get("qualification"))
        if isinstance(evaluation.get("qualification"), Mapping)
        else {}
    )
    requirements = (
        dict(qualification.get("requirements"))
        if isinstance(qualification.get("requirements"), Mapping)
        else {}
    )
    literal_change = requirements.get("literal_text_change")
    postconditions = [
        dict(item)
        for item in evaluation.get("postconditions") or []
        if isinstance(item, Mapping)
    ]
    if (
        not isinstance(literal_change, Mapping)
        or not bool(evaluation.get("ok"))
        or not postconditions
        or any(item.get("ok") is not True for item in postconditions)
        or requirements.get("resource_query") is True
        or list(requirements.get("operation_kinds") or [])
        or requirements.get("drag_drop") is True
    ):
        return {}
    capability_validation = (
        dict(evaluation.get("capability_validation"))
        if isinstance(evaluation.get("capability_validation"), Mapping)
        else {}
    )
    if capability_validation.get("ok") is not True:
        return {}
    webui_path = Path(source_root) / "webui.json"
    try:
        raw = webui_path.read_bytes()
        webui = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(webui, Mapping) or prototype_webui_digest(webui) != str(
        acceptance.get("webui_digest") or ""
    ):
        return {}
    relative_path = f"scenarios/{_safe_token(object_id)}/webui.json"
    return {
        "schema": "adaos.builder.accepted_prototype_validation.v1",
        "summary": _brief_summary(implementation_brief),
        "repair_hints": {
            "profile": "accepted_ui_prototype",
            "validation_only": True,
            "target_files": [relative_path],
            "source_preconditions": [
                {
                    "path": relative_path,
                    "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
                    "size": len(raw),
                }
            ],
            "acceptance_checks": [
                str(item.get("id") or "").strip()
                for item in postconditions
                if str(item.get("id") or "").strip()
            ],
            "requires_root_mcp": False,
        },
        "prototype_acceptance_digest": str(acceptance.get("digest") or "") or None,
    }


def _brief_is_bounded_dev_ticket_repair(value: Any) -> bool:
    payload = _brief_payload(value)
    return (
        str(payload.get("schema") or "").strip()
        in _BOUNDED_DEV_TICKET_REPAIR_SCHEMAS
        and isinstance(payload.get("repair_hints"), Mapping)
        and bool(payload["repair_hints"].get("target_files"))
    )


def _canonical_repair_path(value: Any, *, kind: str, object_id: str) -> str:
    path = str(value or "").replace("\\", "/").strip("/")
    if not path:
        return ""
    if path.split("/", 1)[0] in {"skills", "scenarios", "projects", "docs"}:
        return path
    prefix = {"skill": "skills", "scenario": "scenarios"}.get(str(kind).strip())
    target = _safe_token(object_id, fallback="")
    return f"{prefix}/{target}/{path}" if prefix and target else path


def _canonical_repair_hints(
    value: Mapping[str, Any],
    *,
    kind: str,
    object_id: str,
) -> dict[str, Any]:
    hints = copy.deepcopy(dict(value))
    hints["target_files"] = [
        path
        for item in hints.get("target_files") or []
        for path in [_canonical_repair_path(item, kind=kind, object_id=object_id)]
        if path
    ]
    hints["source_preconditions"] = [
        {
            **copy.deepcopy(dict(item)),
            "path": _canonical_repair_path(
                item.get("path"),
                kind=kind,
                object_id=object_id,
            ),
        }
        for item in hints.get("source_preconditions") or []
        if isinstance(item, Mapping) and str(item.get("path") or "").strip()
    ]
    structured = hints.get("structured_edits")
    if isinstance(structured, Mapping):
        structured_copy = copy.deepcopy(dict(structured))
        operations = []
        for raw in structured_copy.get("operations") or []:
            if not isinstance(raw, Mapping):
                continue
            operation = copy.deepcopy(dict(raw))
            operation["path"] = _canonical_repair_path(
                operation.get("path"),
                kind=kind,
                object_id=object_id,
            )
            operations.append(operation)
        structured_copy["operations"] = operations
        hints["structured_edits"] = structured_copy
    return hints


_CONTEXT_CONTROL_LAZY_FACETS = {
    "application_permissions",
    "data_policy",
    "workflow_definition",
    "ui_capabilities",
}

_CONTEXT_CONTROL_FACET_SUMMARY_KEYS = (
    "status",
    "inspection_status",
    "source",
    "schema",
    "definition_ref",
    "definition_digest",
    "binding_digest",
    "valid",
    "ready",
    "project_ref",
    "manifest_ref",
    "manifest_digest",
    "declaration_status",
    "authority_status",
    "repair_required",
    "profile_digest",
    "selected_profile_id",
    "selected_mode",
    "execution_mode",
    "implementation_mapping",
    "prototype_binding",
    "catalog_ref",
    "catalog_version",
    "catalog_digest",
    "root_item_ids",
    "dependency_closure",
    "required_contracts",
)


def _context_control_prompt_projection(
    context_packet: Mapping[str, Any], *, implementation_brief: str = ""
) -> dict[str, Any]:
    """Mirror the worker's lazy compiler views without embedding their payloads.

    Context Control owns selection, budgeting, and receipts. The worker receives
    the exact digest-addressed context packet separately and materializes large
    compiler facets as files for on-demand model reads. Keeping those same large
    facets inline here both double-counts the prompt and duplicates stable
    project data in every task capsule.
    """

    projected = context_packet_prompt_projection(
        context_packet,
        implementation_brief=implementation_brief,
    )
    facets = (
        dict(projected.get("facets") or {})
        if isinstance(projected.get("facets"), Mapping)
        else {}
    )
    references: list[dict[str, Any]] = []
    for facet_name in _CONTEXT_CONTROL_LAZY_FACETS:
        facet = facets.get(facet_name)
        if not isinstance(facet, Mapping):
            continue
        canonical = json.dumps(
            facet,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(canonical) <= 2048:
            continue
        digest = "sha256:" + hashlib.sha256(canonical).hexdigest()
        summary: dict[str, Any] = {}
        content_counts: dict[str, int] = {}
        content_keys: dict[str, list[str]] = {}
        for key in _CONTEXT_CONTROL_FACET_SUMMARY_KEYS:
            value = facet.get(key)
            if value in (None, "", [], {}):
                continue
            encoded = json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(encoded) <= 1024:
                summary[key] = copy.deepcopy(value)
            elif isinstance(value, list):
                content_counts[key] = len(value)
            elif isinstance(value, Mapping):
                content_keys[key] = sorted(str(item) for item in value)[:20]
        for key in (
            "items",
            "roles",
            "role_matrix",
            "authoring_requirements",
            "diagnostics",
        ):
            value = facet.get(key)
            if isinstance(value, list):
                content_counts[key] = len(value)
        summary["compiler_view"] = {
            "schema": "adaos.builder.compiler_view_ref.v1",
            "registry_ref": f"compiler-view:{facet_name}:{digest}",
            "digest": digest,
            "bytes": len(canonical),
            "source_context_packet_digest": projected.get("digest"),
        }
        if content_counts:
            summary["content_counts"] = content_counts
        if content_keys:
            summary["content_keys"] = content_keys
        facets[facet_name] = summary
        references.append({"facet": facet_name, **summary["compiler_view"]})
    projected["facets"] = facets
    if references:
        projected["compiler_views"] = references
    return projected


def _iteration_context_projection(
    context_packet: Mapping[str, Any],
    *,
    implementation_brief: str,
    packet_ref: str,
    packet_digest: str | None,
    kind: str,
    project_id: str,
) -> dict[str, Any]:
    projection = _context_control_prompt_projection(
        context_packet,
        implementation_brief=implementation_brief,
    )
    execution_strategy = _brief_deterministic_strategy(implementation_brief)
    bounded_repair = _brief_is_bounded_dev_ticket_repair(implementation_brief)
    if not execution_strategy and not bounded_repair:
        return projection
    payload = _brief_payload(implementation_brief)
    repair_hints = (
        dict(payload.get("repair_hints"))
        if isinstance(payload.get("repair_hints"), Mapping)
        else {}
    )
    structured = (
        dict(repair_hints.get("structured_edits"))
        if isinstance(repair_hints.get("structured_edits"), Mapping)
        else {}
    )
    deterministic_input = (
        structured
        if execution_strategy == "structured_edits"
        else repair_hints.get("source_preconditions") or []
    )
    deterministic_digest = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                deterministic_input,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
    )
    result = {
        "schema": (
            "adaos.builder.deterministic_context_projection.v1"
            if execution_strategy
            else "adaos.builder.bounded_repair_context_projection.v1"
        ),
        "target": {"object_type": kind, "object_id": project_id},
        "context_packet": {
            "ref": packet_ref,
            "digest": packet_digest,
        },
        "repair": {
            "ticket_id": str(payload.get("ticket_id") or "").strip() or None,
            "profile": str(repair_hints.get("profile") or "").strip() or None,
            "target_files": [
                str(item).replace("\\", "/").strip("/")
                for item in repair_hints.get("target_files") or []
                if str(item).strip()
            ][:12],
            "target_refs": [
                " ".join(str(item).split())[:300]
                for item in repair_hints.get("target_refs") or []
                if str(item).strip()
            ][:20],
            "acceptance_checks": [
                " ".join(str(item).split())[:500]
                for item in repair_hints.get("acceptance_checks") or []
                if str(item).strip()
            ][:12],
            "deterministic_input_digest": deterministic_digest,
            "structured_edit_set_digest": (
                deterministic_digest
                if execution_strategy == "structured_edits"
                else None
            ),
            "operation_count": len(structured.get("operations") or []),
            "source_precondition_count": len(
                repair_hints.get("source_preconditions") or []
            ),
        },
        "authority": {
            "write_scope": f"{kind}:{project_id}",
            "core_mutation": "denied",
            "execution_strategy": execution_strategy or "bounded_patch_agent",
        },
    }
    # Deterministic repairs still carry the same Prototype authority. The
    # worker compares it with the retained resource handoff before any edits.
    # Removing this small projection made a valid retained acceptance appear
    # absent, even though its immutable identity was present in the envelope.
    prototype = dict(projection.get("artifacts") or {}).get("prototype")
    if isinstance(prototype, Mapping) and isinstance(prototype.get("acceptance"), Mapping):
        result["artifacts"] = {"prototype": copy.deepcopy(dict(prototype))}
    if not execution_strategy:
        result["repair"].pop("deterministic_input_digest", None)
        result["repair"].pop("structured_edit_set_digest", None)
    return result


def _project_context_projection(
    context_packet: Mapping[str, Any],
    *,
    component_ref: str,
    source_snapshot_digest: str | None,
) -> dict[str, Any]:
    """Project-stable context shared by task overlays for one source generation."""

    projected = _context_control_prompt_projection(context_packet)
    facets = dict(projected.get("facets") or {})
    project_facets = {
        key: copy.deepcopy(facets[key])
        for key in (
            "target_structure",
            "abi",
            "workflow_definition",
            "data_policy",
        )
        if isinstance(facets.get(key), Mapping)
    }
    change = dict(context_packet.get("change") or {})
    return {
        "schema": "adaos.builder.project_context_projection.v1",
        "component_ref": component_ref,
        "source_generation": source_snapshot_digest,
        "project": copy.deepcopy(dict(context_packet.get("project") or {})),
        "base": copy.deepcopy(dict(context_packet.get("base") or {})),
        "artifacts": copy.deepcopy(dict(projected.get("artifacts") or {})),
        "dependencies": copy.deepcopy(list(projected.get("dependencies") or []))[
            :200
        ],
        "allowed_paths": copy.deepcopy(list(projected.get("allowed_paths") or []))[
            :200
        ],
        "change": {
            key: copy.deepcopy(change.get(key))
            for key in ("change_id", "route", "gate", "status")
            if change.get(key) not in (None, "", [], {})
        },
        "facets": project_facets,
    }


def _deterministic_project_context_projection(
    context_packet: Mapping[str, Any],
    *,
    component_ref: str,
    source_snapshot_digest: str | None,
    context_packet_ref: str,
    context_packet_digest: str | None,
    execution_strategy: str,
) -> dict[str, Any]:
    """Keep deterministic executor authority without compiling model context."""

    project = dict(context_packet.get("project") or {})
    base = dict(context_packet.get("base") or {})
    change = dict(context_packet.get("change") or {})
    allowed_paths = [
        str(item).replace("\\", "/").strip("/")
        for item in context_packet.get("allowed_paths") or []
        if str(item).strip()
    ]
    return {
        "schema": "adaos.builder.deterministic_project_context.v1",
        "component_ref": component_ref,
        "source_generation": source_snapshot_digest,
        "project": {
            key: copy.deepcopy(project.get(key))
            for key in ("id", "project_id", "kind", "name", "version", "ref")
            if project.get(key) not in (None, "", [], {})
        },
        "base": {
            key: copy.deepcopy(base.get(key))
            for key in ("ref", "version", "digest", "source_revision")
            if base.get(key) not in (None, "", [], {})
        },
        "change": {
            key: copy.deepcopy(change.get(key))
            for key in ("change_id", "route", "gate", "status")
            if change.get(key) not in (None, "", [], {})
        },
        "allowed_paths": {
            "count": len(allowed_paths),
            "digest": "sha256:"
            + hashlib.sha256(
                json.dumps(
                    allowed_paths,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
        },
        "context_packet": {
            "ref": context_packet_ref,
            "digest": context_packet_digest,
        },
        "authority": {
            "write_scope": component_ref,
            "core_mutation": "denied",
            "execution_strategy": execution_strategy,
        },
    }


def _bounded_repair_project_context_projection(
    context_packet: Mapping[str, Any],
    *,
    component_ref: str,
    source_snapshot_digest: str | None,
    context_packet_ref: str,
    context_packet_digest: str | None,
) -> dict[str, Any]:
    """Retain bounded project authority without replaying full workflow history."""

    projected = _context_control_prompt_projection(context_packet)
    change = dict(projected.get("change") or {})
    dependencies = []
    for item in projected.get("dependencies") or []:
        if isinstance(item, Mapping):
            compact = {
                key: copy.deepcopy(item.get(key))
                for key in ("type", "id", "ref", "version", "status")
                if item.get(key) not in (None, "", [], {})
            }
            if compact:
                dependencies.append(compact)
        elif str(item).strip():
            dependencies.append(str(item).strip())
        if len(dependencies) >= 20:
            break
    return {
        "schema": "adaos.builder.bounded_repair_project_context.v1",
        "component_ref": component_ref,
        "source_generation": source_snapshot_digest,
        "project": copy.deepcopy(dict(projected.get("project") or {})),
        "base": copy.deepcopy(dict(projected.get("base") or {})),
        "change": {
            key: copy.deepcopy(change.get(key))
            for key in ("change_id", "route", "gate", "status")
            if change.get(key) not in (None, "", [], {})
        },
        "allowed_paths": copy.deepcopy(list(projected.get("allowed_paths") or []))[:20],
        "dependencies": dependencies,
        "facets": copy.deepcopy(dict(projected.get("facets") or {})),
        "coverage": copy.deepcopy(dict(projected.get("coverage") or {})),
        "context_packet": {
            "ref": context_packet_ref,
            "digest": context_packet_digest,
        },
        "authority": {
            "write_scope": component_ref,
            "core_mutation": "denied",
            "execution_strategy": "bounded_patch_agent",
        },
    }


def _development_session_context_projection(
    session: Mapping[str, Any],
) -> dict[str, Any]:
    """Bounded policy header for an exact immutable Development Session."""

    targets = dict(session.get("targets") or {})
    handoff = dict(session.get("handoff") or {})
    return {
        "schema": "adaos.builder.development_session_context_projection.v1",
        "session_id": session.get("session_id"),
        "project_ref": session.get("project_ref"),
        "base_release": copy.deepcopy(session.get("base_release")),
        "focus_ref": dict(session.get("focus") or {}).get("ref"),
        "target_refs": [
            str(item.get("ref") or "").strip()
            for group in (targets.get("primary") or [], targets.get("secondary") or [])
            for item in group
            if isinstance(item, Mapping) and str(item.get("ref") or "").strip()
        ],
        "context_members": [
            {
                key: copy.deepcopy(item.get(key))
                for key in ("ref", "relation", "access", "context", "paths")
                if item.get(key) not in (None, "", [], {})
            }
            for item in session.get("context_members") or []
            if isinstance(item, Mapping)
        ][:200],
        "subject_refs": copy.deepcopy(list(session.get("subject_refs") or []))[:100],
        "contract_inputs": [
            {
                key: copy.deepcopy(item.get(key))
                for key in ("kind", "ref", "digest", "media_type")
                if item.get(key) not in (None, "")
            }
            for item in session.get("contract_inputs") or []
            if isinstance(item, Mapping)
        ][:200],
        "artifact_inputs": [
            {
                key: copy.deepcopy(item.get(key))
                for key in ("ref", "manifest_digest", "context_digest", "audience")
                if item.get(key) not in (None, "")
            }
            for item in session.get("artifact_inputs") or []
            if isinstance(item, Mapping)
        ][:200],
        "instruction_inputs": [
            {
                key: copy.deepcopy(item.get(key))
                for key in ("ref", "kind", "media_type", "content_digest")
                if item.get(key) not in (None, "")
            }
            for item in session.get("instruction_inputs") or []
            if isinstance(item, Mapping)
        ][:20],
        "acceptance_profiles": copy.deepcopy(
            list(session.get("acceptance_profiles") or [])
        )[:100],
        "acceptance_requirements": copy.deepcopy(
            list(session.get("acceptance_requirements") or [])
        )[:50],
        "handoff": {
            key: copy.deepcopy(handoff.get(key))
            for key in (
                "automation_brief_digest",
                "research_prototype_digest",
                "artifact_manifest_digests",
                "execution_budget",
                "validation_budget",
                "agent_profile",
                "prohibited_actions",
            )
            if handoff.get(key) not in (None, "", [], {})
        },
        "status": session.get("status"),
        "created_at": session.get("created_at"),
        "created_by": session.get("created_by"),
    }


def _context_projection_brief(
    session: Mapping[str, Any],
    iteration_brief: str,
) -> str:
    canonical_brief = str(session.get("implementation_brief") or "")
    # A deterministic brief is authority only for the run that submitted it.
    # Reusing it for a later free-form turn can silently replay one-shot edits
    # and hide the actual instruction from the model context.
    return str(iteration_brief or "").strip() or canonical_brief


def _cleanup_dev_skill_runtime(skill_id: str) -> dict[str, Any]:
    """Invoke the core-owned DEV runtime lifecycle without deleting source."""

    from adaos.adapters.db import SqliteSkillRegistry
    from adaos.services.agent_context import get_ctx
    from adaos.services.skill.manager import SkillManager

    ctx = get_ctx()
    manager = SkillManager(
        repo=ctx.skills_repo,
        registry=SqliteSkillRegistry(ctx.sql),
        git=ctx.git,
        paths=ctx.paths,
        bus=getattr(ctx, "bus", None),
        caps=ctx.caps,
        settings=ctx.settings,
    )
    return dict(manager.cleanup_dev_runtime(skill_id, purge_data=True))


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    atomic_write_json(path, payload)


def _automation_worker_resource_policy(
    command: Sequence[str],
    *,
    platform_name: str | None = None,
) -> tuple[list[str], int, dict[str, Any]]:
    selected_platform = str(platform_name or os.name).strip().lower()
    requested = (
        str(os.getenv("ADAOS_BUILDER_AUTOMATION_RESOURCE_PRIORITY") or "background")
        .strip()
        .lower()
    )
    if requested in {"normal", "off", "disabled"}:
        return (
            list(command),
            0,
            {
                "mode": "normal",
                "cpu_priority": "inherited",
                "io_priority": "inherited",
            },
        )
    if selected_platform == "nt":
        flag = int(getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) or 0)
        return (
            list(command),
            flag,
            {
                "mode": "background",
                "cpu_priority": "below_normal" if flag else "inherited_unavailable",
                "io_priority": "low_requested_in_worker",
                "inherited_by_children": True,
            },
        )

    try:
        nice_value = max(
            1, min(int(os.getenv("ADAOS_BUILDER_AUTOMATION_NICE") or "10"), 19)
        )
    except ValueError:
        nice_value = 10
    wrapped = list(command)
    nice_path = shutil.which("nice")
    ionice_path = shutil.which("ionice")
    if nice_path:
        wrapped = [nice_path, "-n", str(nice_value), *wrapped]
    if ionice_path:
        wrapped = [ionice_path, "-c", "3", *wrapped]
    return (
        wrapped,
        0,
        {
            "mode": "background",
            "cpu_priority": f"nice:{nice_value}"
            if nice_path
            else "inherited_unavailable",
            "io_priority": "idle" if ionice_path else "inherited_unavailable",
            "inherited_by_children": True,
        },
    )


def _prefer_persisted_session(
    previous: Mapping[str, Any],
    incoming: Mapping[str, Any],
) -> bool:
    """Reject a stale projection that would move one task backwards.

    Builder API reads and the durable Automation worker run in separate
    processes.  A process-local lock therefore cannot prevent a slow read from
    persisting an older projection after the worker has committed a terminal
    result.  Explicit recovery remains possible when a validated task has not
    yet produced completion readiness.
    """

    if str(previous.get("session_id") or "") != str(incoming.get("session_id") or ""):
        return False
    previous_task = str(previous.get("current_task_id") or "").strip()
    incoming_task = str(incoming.get("current_task_id") or "").strip()
    if not previous_task:
        return False
    if previous_task != incoming_task:
        # A browser-feedback repair is submitted and may even finish inside the
        # durable worker while an API reader still owns an older, hydrated
        # session value.  The file mutation lock serializes replacement but it
        # cannot by itself stop that older process from replacing the newer
        # task head afterwards.  Fence task identity by the durable Automation
        # iteration and, for compatibility records without a trustworthy
        # iteration, by retained task lineage and timestamp.
        try:
            previous_iteration = int(previous.get("iteration") or 0)
        except (TypeError, ValueError):
            previous_iteration = 0
        try:
            incoming_iteration = int(incoming.get("iteration") or 0)
        except (TypeError, ValueError):
            incoming_iteration = 0
        if previous_iteration != incoming_iteration:
            return previous_iteration > incoming_iteration

        previous_history = {
            str(item).strip()
            for item in previous.get("task_history") or []
            if str(item).strip()
        }
        incoming_history = {
            str(item).strip()
            for item in incoming.get("task_history") or []
            if str(item).strip()
        }
        if incoming_task in previous_history and previous_task not in incoming_history:
            return True
        if previous_task in incoming_history and incoming_task not in previous_history:
            return False

        previous_updated = str(previous.get("updated_at") or "").strip()
        incoming_updated = str(incoming.get("updated_at") or "").strip()
        return bool(
            previous_updated
            and incoming_updated
            and previous_updated > incoming_updated
        )

    previous_status = str(previous.get("status") or "starting").strip() or "starting"
    incoming_status = str(incoming.get("status") or "starting").strip() or "starting"
    previous_readiness = (
        previous.get("completion_readiness")
        if isinstance(previous.get("completion_readiness"), Mapping)
        else {}
    )
    terminal_readiness = bool(
        previous_status == "completed"
        and previous_readiness.get("ok")
        and str(previous_readiness.get("task_id") or "").strip() == previous_task
    )
    incoming_readiness = (
        incoming.get("completion_readiness")
        if isinstance(incoming.get("completion_readiness"), Mapping)
        else {}
    )
    task = incoming.get("task") if isinstance(incoming.get("task"), Mapping) else {}
    explicit_finalization = bool(
        incoming_status == "commit_ready"
        and str(incoming.get("finalizing_task_id") or "").strip() == incoming_task
        and str(task.get("status") or "").strip() == "completed"
        and isinstance(incoming.get("last_result"), Mapping)
    )
    explicit_checkpoint_recovery = bool(
        explicit_finalization
        and (
            incoming.get("reuse_confirmed_checkpoints") is True and (
                not isinstance(previous_readiness.get("workflow_checkpoint"), Mapping)
                or incoming.get("rebind_confirmed_checkpoint") is True
            )
            or incoming.get("complete_checkpoint_coverage") is True
            and bool(BuilderAutomationService.checkpoint_coverage(previous)["missing_refs"])
        )
    )
    if (
        terminal_readiness
        and not explicit_checkpoint_recovery
        and not (
            incoming_status == "completed"
            and incoming_readiness.get("ok")
            and str(incoming_readiness.get("task_id") or "").strip() == incoming_task
        )
    ):
        return True

    previous_rank = _STATUS_RANK.get(previous_status, -1)
    incoming_rank = _STATUS_RANK.get(incoming_status, -1)
    if previous_rank > incoming_rank:
        if not explicit_finalization or (
            terminal_readiness and not explicit_checkpoint_recovery
        ):
            return True

    previous_updated = str(previous.get("updated_at") or "").strip()
    incoming_updated = str(incoming.get("updated_at") or "").strip()
    return bool(
        previous_updated and incoming_updated and previous_updated > incoming_updated
    )


def _canonical_digest(value: Mapping[str, Any]) -> str:
    payload = json.dumps(
        dict(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


@lru_cache(maxsize=1)
def _continuation_contract() -> dict[str, Any]:
    """Fingerprint only the public context that can change a preserved repair."""

    from adaos.sdk.core.exporter import export as export_sdk_metadata

    sdk_projection = dict(export_sdk_metadata(level="mini"))
    sdk_meta = (
        dict(sdk_projection.get("meta"))
        if isinstance(sdk_projection.get("meta"), Mapping)
        else {}
    )
    for volatile_key in ("generated_at", "git_sha", "py"):
        sdk_meta.pop(volatile_key, None)
    sdk_projection["meta"] = sdk_meta
    return {
        "schema": "adaos.builder.continuation_contract.v1",
        "standard_prompt_version": STANDARD_PROMPT_VERSION,
        "descriptor_discovery_profile": DESCRIPTOR_DISCOVERY_PROFILE_VERSION,
        "sdk_contract_digest": _canonical_digest(sdk_projection),
    }


def _checkpoint_for_ui_delta(checkpoint, *, explicit_ui_delta: bool):
    if (explicit_ui_delta and isinstance(checkpoint, Mapping)
            and checkpoint.get("mode") in {"validate_preserved_candidate", "resume_preserved_candidate"}
            and checkpoint.get("model_policy") != "forbid"):
        # Validation-only recovery is useful for an unchanged budget retry.
        # An explicitly admitted UI delta needs the full implementation turn,
        # retaining the same candidate identity and final validation guards.
        resumed = {**checkpoint, "mode": "resume_preserved_candidate"}
        if "source_continuation_contract" not in resumed and isinstance(
            checkpoint.get("continuation_contract"), Mapping
        ):
            # A validation checkpoint pins this exact source contract. The
            # worker requires it separately when the admitted UI delta changes
            # the continuation from validation to implementation.
            resumed["source_continuation_contract"] = copy.deepcopy(
                checkpoint["continuation_contract"]
            )
        return resumed
    return checkpoint


def _continuation_allows_large_manifest_rewrite(
    checkpoint: Mapping[str, Any] | None,
) -> bool:
    """Admit only the preserved candidate rejected by the manifest-size guard."""

    return bool(
        isinstance(checkpoint, Mapping)
        and checkpoint.get("mode")
        in {"validate_preserved_candidate", "resume_preserved_candidate"}
        and (
            (
                checkpoint.get("mode") == "validate_preserved_candidate"
                and checkpoint.get("reason")
                == "manifest_scope_requalified_after_guard"
            )
            or checkpoint.get("allow_large_manifest_rewrite") is True
        )
        and str(checkpoint.get("source_task_id") or "").strip()
        and isinstance(checkpoint.get("continuation_contract"), Mapping)
    )


def _retained_manifest_scope_guard(run_root: Path, failure: Mapping[str, Any]) -> bool:
    if str(failure.get("stage") or "") != "deterministic_validation":
        return False
    try:
        report = json.loads((run_root / "output" / "test_report.json").read_bytes())
    except (OSError, ValueError):
        return False
    if not isinstance(report, Mapping) or report.get("ok") is not False:
        return False
    errors = report.get("errors")
    return (
        isinstance(errors, list)
        and len(errors) == 1
        and str(errors[0]).startswith("large declarative manifest rewrite is not admitted for this bounded Builder task:")
        and errors[0] in str(failure.get("message") or "")
    )


def _retained_restore_manifest_scope_guard(
    run_root: Path, failure: Mapping[str, Any], checkpoint: Mapping[str, Any],
) -> bool:
    message = str(failure.get("message") or "")
    if (failure.get("stage") != "workspace_preparing" or failure.get("failure_class") != "policy_failure"
            or not message.startswith("ValueError: large declarative manifest rewrite is not admitted for this bounded Builder task:")):
        return False
    try:
        assignment = json.loads((run_root / "input" / "assignment.json").read_bytes())
        state = json.loads((run_root / "runtime" / "state.json").read_bytes())
        attempted = assignment["realize_request"]["artifacts"]["continuation_checkpoint"]
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return (
        isinstance(state, Mapping) and state.get("status") == "failed"
        and state.get("stage") == "workspace_preparing" and state.get("error") == message
        and isinstance(attempted, Mapping)
        and all(attempted.get(key) == checkpoint[key] for key in (
            "mode", "model_policy", "source_task_id", "failure_id", "candidate_digest",
            "source_snapshot_digest", "preflight_digest", "continuation_contract",
        ))
    )


def _compact_automation_path(state_dir, kind, identifier):
    return Path(state_dir) / "builder" / "automation" / f"{_safe_token(kind)}.{_safe_token(identifier)}.summary.json"


def _automation_session_path(state_dir, kind, identifier):
    return Path(state_dir) / "builder" / "automation" / f"{_safe_token(kind)}.{_safe_token(identifier)}.json"


def _automation_source_witness(path: Path) -> list[int]:
    """Identity of an actual atomic primary commit, not the summary's age."""
    return list(atomic_json_file_identity(path))


@dataclass(frozen=True, slots=True)
class SavedAutomationObservation:
    state: str
    payload: dict[str, Any] | None = None
    reason: str | None = None
    _primary: Path | None = field(default=None, repr=False)
    _source_identity: tuple[int, ...] | None = field(default=None, repr=False)

    def source_is_current(self) -> bool:
        if self._primary is None or self._source_identity is None:
            return False
        try:
            return tuple(_automation_source_witness(self._primary)) == self._source_identity
        except OSError:
            return False


def observe_saved_automation_status(
    state_dir: Path, kind: str, identifier: str, *, review_permission: bool = False,
) -> SavedAutomationObservation:
    """Observe one native session without DEV discovery, hydration or repair.

    The owner writes the derived summary after committing the primary. Only
    a matching file identity certifies a current summary. Older summaries and
    an interrupted two-file commit use the exact addressed primary, in a
    bounded read/recheck; never reassert old busy/recoverable status.
    """
    if kind not in {"scenario", "skill"} or _safe_token(identifier, fallback="") != identifier:
        return SavedAutomationObservation("unavailable", reason="invalid_automation_ref")
    primary = _automation_session_path(state_dir, kind, identifier)
    summary = _compact_automation_path(state_dir, kind, identifier)
    for _ in range(2):
        try:
            before = _automation_source_witness(primary)
        except FileNotFoundError:
            return SavedAutomationObservation("unavailable", reason="automation_session_not_found")
        except OSError:
            return SavedAutomationObservation("unavailable", reason="automation_session_unavailable")
        try:
            try:
                saved = read_atomic_json(summary)
            except (OSError, ValueError):
                saved = None
            compact = None
            if (isinstance(saved, Mapping)
                    and saved.get("source_witness") == {"schema": "adaos.builder.automation_source.v1", "file_identity": before}
                    and isinstance(saved.get("automation"), Mapping)
                    and isinstance(saved.get("session"), Mapping)
                    and (saved["session"].get("object_type"), saved["session"].get("object_id")) == (kind, identifier)
                    and "model_activity" in saved["automation"]
                    and "execution_stages" in saved["session"]
                    and "publication_permission_ticket_id" in saved["session"]
                    and saved["automation"].get("error") != "RuntimeError: Browser feedback infrastructure failed; no UI repair was queued"):
                compact = {key: value for key, value in saved.items() if key != "source_witness"}
            if compact is None:
                raw = read_atomic_json(primary)
                if not isinstance(raw, Mapping) or (raw.get("object_type"), raw.get("object_id")) != (kind, identifier):
                    return SavedAutomationObservation("unavailable", reason="automation_session_identity_changed")
                if failure := retained_browser_environment_failure(raw):
                    raw = {**raw, "last_failure": failure}
                compact = BuilderAutomationService._compact_status_payload(raw)
            if review_permission:
                compact = _with_saved_trial_permission_review(state_dir, compact)
            if before == _automation_source_witness(primary):
                return SavedAutomationObservation("current", compact, _primary=primary, _source_identity=tuple(before))
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            try:
                if before == _automation_source_witness(primary):
                    return SavedAutomationObservation("unavailable", reason="automation_session_unavailable")
            except OSError:
                pass
    return SavedAutomationObservation("changing", reason="automation_session_changed")


def _write_current_automation_summary(primary: Path, summary: Path, session: Mapping[str, Any]) -> None:
    """Called under the same existing automation owner mutation lock."""
    payload = BuilderAutomationService._compact_status_payload(session)
    payload["source_witness"] = {"schema": "adaos.builder.automation_source.v1",
                                 "file_identity": _automation_source_witness(primary)}
    _write_json(summary, payload)


def _planned_result_stage(worker, task_id):
    progress = worker.get("progress") or {}
    if (worker.get("status") == "commit_ready" and task_id and isinstance(progress, Mapping)
            and progress.get("task_id") == task_id):
        return progress.get("stage")
    return None


def _pending_trial_permission_ticket(state_dir, session):
    ticket_id = session.get("publication_permission_ticket_id") or BuilderAutomationService._publication_permission_ticket_id(session)
    failure = session.get("last_failure") or session.get("failure") or {}
    interrupted_projection = session.get("status") == "failed" and str(
        failure.get("message") or ""
    ).startswith("TrialPermissionReviewRequired")
    if not ticket_id and not interrupted_projection:
        return None
    from adaos.services.development_tickets import DevelopmentTicketService

    tickets = DevelopmentTicketService(state_dir=state_dir)
    candidates = [tickets.get_ticket(ticket_id)] if ticket_id else tickets.list_tickets(
        source="builder_publication_gate", status="accepted,waiting_for_user", target_id=session.get("object_id"))
    for ticket in candidates:
        request = tickets.publication_permission_request(ticket) if ticket else None
        if request and all(request[key] == session.get(field) for key, field in (
            ("object_type", "object_type"), ("object_id", "object_id"), ("task_id", "current_task_id"),
            ("webspace_id", "webspace_id"),
        )) and ticket["metadata"].get("session_id") == session.get("session_id"):
            return ticket["ticket_id"]
    return None


def _with_saved_trial_permission_review(state_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    ticket_id = _pending_trial_permission_ticket(state_dir, payload["session"])
    if not ticket_id:
        return payload

    automation = payload["automation"]
    message = "The validated result is ready. Review Trial permissions to continue the transition to Beta."
    return {**payload, "automation": {
        **automation,
        "status": "awaiting_input",
        "phase": "trial_permission",
        "waiting_for_input": True,
        "busy": False,
        "terminal": False,
        "can_submit": False,
        "retryable": False,
        "error": None,
        "failure_id": None,
        "failure_stage": None,
        "steps": BuilderAutomationService._step_projection("commit_ready"),
        "progress": {
            **(automation.get("progress") or {}),
            "status": "awaiting_input", "stage": "trial_permission", "message": message,
        },
        "diagnostic_hint": "Builder resumes the saved result after approval.",
        "next_action": {"type": "review_trial_permissions", "ticket_id": ticket_id},
    }}


def _same_revalidated_package(state_dir, target, worker, link, history):
    """Verify legacy task handoffs against both immutable assignments when the source came from another iteration."""
    task_ids = (link["task_id"], worker.get("task_id"))
    if not history or history[-1] != task_ids[1] or task_ids[0] not in history[:-1]:
        return False
    expected = worker["links"]
    if not expected.get("builder_repair_id"):
        return False
    for task_id in task_ids:
        if not isinstance(task_id, str) or task_id in {"", ".", ".."} or _safe_token(task_id) != task_id:
            return False
        path = Path(state_dir) / "skill_factory" / "local_runs" / task_id / "input" / "assignment.json"
        try:
            assignment = read_atomic_json(path)
        except (OSError, ValueError):
            return False
        if not isinstance(assignment, Mapping):
            return False
        request, owner = assignment.get("realize_request"), assignment.get("target")
        if not isinstance(request, Mapping) or not isinstance(owner, Mapping):
            return False
        links = request.get("links")
        if not isinstance(links, Mapping):
            return False
        if (assignment.get("task_id") != task_id or (owner.get("type"), owner.get("id")) != tuple(target)
                or links.get("automation_session_id") != link["session_id"]
                or any(links.get(k) != expected.get(k) for k in ("builder_repair_id", "builder_package_id"))):
            return False
    return True


def observe_planned_task(state_dir, target, package_id, link):
    """Read the saved worker phase only when the package, task and reused session all match."""
    if not link.get("task_id") or not link.get("session_id"):
        return None
    observation = observe_saved_automation_status(state_dir, *target)
    if observation.state != "current":
        return None
    result = observation.payload
    worker = result.get("automation") or {}
    if (worker.get("session_id") != link["session_id"]
            or (worker.get("links") or {}).get("builder_package_id") != package_id):
        return None
    sources = worker.get("revalidation_source_tasks") or []
    if worker.get("task_id") != link["task_id"] and link["task_id"] not in sources:
        history = ((result.get("session") or {}).get("task_history") or {}).get("latest")
        if not sources or not _same_revalidated_package(state_dir, target, worker, link, history):
            return None
    observed = {key: worker.get(key) for key in ("task_id", "status", "phase", "updated_at")}
    if stage := _planned_result_stage(worker, worker.get("task_id")):
        observed["result_stage"] = stage
    if sources:
        observed["model_free_recheck"] = True
    session = result.get("session") or {}
    if (worker.get("status") == "failed" and worker.get("task_id") == session.get("current_task_id")
            and worker.get("session_id") == session.get("session_id")):
        if ticket := _pending_trial_permission_ticket(state_dir, session):
            return {**observed, "status": "awaiting_input", "phase": "trial_permission", "permission_ticket_id": ticket}
    if worker.get("status") == "failed" and worker.get("failure_stage") == "deterministic_validation":
        run = Path(state_dir) / "skill_factory/local_runs" / _safe_token(worker["task_id"])
        if seconds := retained_test_timeout_seconds(run):
            observed["validation_timeout_seconds"] = seconds
        elif sources and (suites := failed_revalidation_suites(run)):
            observed["failed_validation_suites"] = sorted(suites)
    return observed


def _publish_automation_changed(projection: Mapping[str, Any]) -> None:
    try:
        from adaos.services.agent_context import get_ctx
        from adaos.services.eventbus import emit

        emit(
            get_ctx().bus,
            "builder.automation.changed",
            dict(projection),
            source="builder.automation",
        )
    except Exception:
        # The service also runs in validation, tests, and early startup where no
        # process-wide AgentContext exists yet. Persistence remains authoritative.
        return


@dataclass(slots=True)
class BuilderAutomationService:
    state_dir: Path
    repo_root: Path
    dev_skills_root: Path
    dev_scenarios_root: Path
    runs_root: Path | None = None
    worker_factory: Callable[[], LocalSkillFactoryWorker] | None = None
    event_sink: Callable[[Mapping[str, Any]], None] | None = None
    workspace_service: BuilderWorkspaceService | None = None
    workflow_service: BuilderWorkflowService | None = None
    context_service: ContextControlService | None = None
    codex_usage_reporter: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None
    browser_feedback_service: Any | None = None
    background: bool = True
    materialize_on_completion: bool = True
    factory: SkillFactoryService = field(init=False)
    _codex_usage_receipt_cache: dict[str, dict[str, Any]] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        self.state_dir = Path(self.state_dir)
        self.repo_root = Path(self.repo_root)
        self.dev_skills_root = Path(self.dev_skills_root)
        self.dev_scenarios_root = Path(self.dev_scenarios_root)
        self.runs_root = Path(
            self.runs_root or (self.state_dir / "skill_factory" / "local_runs")
        )
        self.factory = SkillFactoryService(state_dir=self.state_dir)

    @classmethod
    def from_context(cls, *, background: bool = True) -> "BuilderAutomationService":
        from adaos.services.economic_policy import report_codex_usage_to_root
        from adaos.services.agent_context import get_ctx

        workspace = BuilderWorkspaceService.from_context()
        repo_root = Path(workspace.repo_root or current_repo_root() or Path.cwd())
        dev_skills = workspace.dev_skills_root or (
            repo_root / ".adaos" / "workspace" / "skills"
        )
        dev_scenarios = workspace.dev_scenarios_root or (
            repo_root / ".adaos" / "workspace" / "scenarios"
        )
        env_type = str(get_ctx().settings.env_type or "prod").strip().lower()

        def configured_worker() -> LocalSkillFactoryWorker:
            executor = None
            if env_type != "dev":
                try:
                    from adaos_automation.builder import RemoteCodexExecutor
                except ImportError as exc:
                    raise RuntimeError(
                        "Production Builder requires the adaos-automation remote executor package"
                    ) from exc
                try:
                    executor = RemoteCodexExecutor.from_env()
                except (KeyError, OSError, ValueError) as exc:
                    raise RuntimeError(
                        "Production Builder remote automation identity is not configured"
                    ) from exc
            return LocalSkillFactoryWorker(
                state_dir=Path(workspace.state_dir or current_state_dir()),
                repo_root=repo_root,
                dev_skills_root=Path(dev_skills),
                dev_scenarios_root=Path(dev_scenarios),
                executor=executor,
            )

        return cls(
            state_dir=Path(workspace.state_dir or current_state_dir()),
            repo_root=repo_root,
            dev_skills_root=Path(dev_skills),
            dev_scenarios_root=Path(dev_scenarios),
            event_sink=_publish_automation_changed,
            workspace_service=workspace,
            worker_factory=configured_worker,
            codex_usage_reporter=report_codex_usage_to_root,
            background=background,
        )

    @property
    def root(self) -> Path:
        return self.state_dir / "builder" / "automation"

    def _workflow(self) -> BuilderWorkflowService:
        if self.workflow_service is None:
            try:
                # Keep Automation on the same subnet-scoped DEV roots and
                # workflow event sink as the controlling Builder SDK. The
                # workspace service roots alone are insufficient for projects
                # whose accepted Prototype archive has already been reduced to
                # its immutable receipt during checkpointing.
                self.workflow_service = BuilderWorkflowService.from_context()
            except (AttributeError, RuntimeError):
                # Unit tests and offline workers intentionally run without an
                # AgentContext; preserve their explicitly supplied roots.
                self.workflow_service = BuilderWorkflowService(
                    dev_skills_root=self.dev_skills_root,
                    dev_scenarios_root=self.dev_scenarios_root,
                    state_dir=self.state_dir,
                )
        return self.workflow_service

    def _contexts(self) -> ContextControlService:
        if self.context_service is None:
            self.context_service = ContextControlService(state_dir=self.state_dir)
        return self.context_service

    def _browser_feedback(self):
        if self.browser_feedback_service is None:
            from adaos.services.builder.browser_feedback import (
                BuilderBrowserFeedbackService,
            )

            self.browser_feedback_service = BuilderBrowserFeedbackService(
                state_dir=self.state_dir,
                repo_root=self.repo_root,
                client_url=str(os.getenv('ADAOS_BUILDER_CLIENT_URL') or 'http://127.0.0.1:8100/'),
                performance_profile=str(os.getenv('ADAOS_BUILDER_BROWSER_PERFORMANCE_PROFILE') or 'strict'),
                **({'client_source_root': Path(os.environ['ADAOS_BUILDER_CLIENT_SOURCE'])}
                   if os.getenv('ADAOS_BUILDER_CLIENT_SOURCE') else {}),
            )
        return self.browser_feedback_service

    def prepare_qualified_data_repair(
        self,
        *,
        object_type: str,
        object_id: str,
        ticket_id: str,
        repair_id: str,
        qualification: Mapping[str, Any],
        implementation_brief: str,
    ) -> None:
        """Project an admitted data repair into Change before Prototype admission.

        Called by the ticket service after qualification, source checks and its
        durable handoff. This is not an acceptance override: existing Changes
        and any pending Prototype continue through their original gates.
        """
        hints = qualification
        if (
            qualification.get("ready") is not True
            or not isinstance(hints, Mapping)
            or hints.get("profile") != "surgical_data"
            or not hints.get("target_files")
            or not hints.get("acceptance_checks")
            or not ticket_id
            or not repair_id
        ):
            return
        kind, project_id = self._project_ref(object_type, object_id)
        workflow = self._workflow()
        current = workflow.describe(kind, project_id)
        change = current.get("change_set") or current.get("change") or {}
        prototype = current.get("prototype") or {}
        if (
            current.get("archived")
            or prototype.get("head_revision")
            or prototype.get("acceptance_required")
            or (change and change.get("status") not in {"published", "rejected", "superseded"})
        ):
            return
        digest = hashlib.sha256(f"{kind}:{project_id}:{ticket_id}:{repair_id}".encode()).hexdigest()[:20]
        workflow.transition(
            kind, project_id, "plan_change_set",
            actor="builder.dev_ticket",
            reason="qualified existing-application data repair",
            expected_generation=current.get("generation"),
            metadata={
                "change_set_id": f"CH-repair-{digest}",
                "run_id": f"RUN-plan-{digest}",
                "request": _workflow_request_projection(implementation_brief),
                "issues": [{
                    "issue_id": ticket_id,
                    "title": _brief_summary(implementation_brief)[:240],
                    "lane": "automation", "status": "open",
                    "acceptance_criteria": list(hints["acceptance_checks"]),
                    "source_message_ids": [ticket_id],
                }],
                "source_message_ids": [ticket_id],
                "idempotency_key": f"builder-data-repair:{repair_id}",
            },
        )

    def prepare_installed_iteration(self, *, object_type, object_id, application_id, basis_ref, package_id,
                                    goal, cards, actor, expected_generation, predecessor,
                                    reviewed_trial_repair=None) -> bool:
        """Bind an approved implementation package to its installed Application and predecessor."""
        from .release_basis import require_current

        workflow = self._workflow()
        basis = require_current(workflow.state_dir, basis_ref)["basis"]
        installation = basis.get("installation") or {}
        if (basis["application_id"] != application_id or installation.get("status") not in {"active", "degraded"}
                or not installation.get("release_digest")):
            return False
        issues = [{"issue_id": card["ticket_id"], "title": card["outcome"][:240], "lane": "automation",
                   "status": "open", "acceptance_criteria": card["checks"], "source_message_ids": [card["ticket_id"]]}
                  for card in cards]
        source_refs = [basis_ref]
        if reviewed_trial_repair:
            subject = reviewed_trial_repair["subject"]
            source_refs.extend([
                "candidate:" + subject["candidate_id"] + "@" + subject["package_digest"],
                "release:" + reviewed_trial_repair["release_digest"],
            ])
        workflow.transition(object_type, object_id, "plan_change_set", actor=actor,
                            reason="Start the approved iteration on the installed Application",
                            expected_generation=expected_generation, metadata={
                                "change_set_id": f"CH-{package_id}", "supersedes_change_set_id": predecessor,
                                "request": goal, "issues": issues, "input_refs": source_refs,
                                "source_message_ids": [package_id], "idempotency_key": f"work-plan-change:{package_id}",
                                **({"route": "automation_direct"} if reviewed_trial_repair else {}),
                            })
        return True

    def reconcile_stable_acceptance(self, application_id: str, *, object_type: str, object_id: str) -> bool:
        from adaos.services.applications.store import ApplicationStore
        from .stable_acceptance import reconcile_stable_acceptance

        workflow = self._workflow()
        return reconcile_stable_acceptance(
            workflow, ApplicationStore(workflow.state_dir), application_id,
            target=self._project_ref(object_type, object_id),
        )

    def current_workflow_head(
        self,
        *,
        object_type: str,
        object_id: str,
    ) -> dict[str, Any]:
        """Return the live Change head used for lifecycle routing decisions."""

        kind, project_id = self._project_ref(object_type, object_id)
        workflow = self._workflow().describe(kind, project_id)
        governed = (
            workflow.get("governed")
            if isinstance(workflow.get("governed"), Mapping)
            else {}
        )
        change_set = (
            workflow.get("change_set")
            if isinstance(workflow.get("change_set"), Mapping)
            else {}
        )
        prototype = (
            workflow.get("prototype")
            if isinstance(workflow.get("prototype"), Mapping)
            else {}
        )
        prototype_acceptance = (
            prototype.get("acceptance")
            if isinstance(prototype.get("acceptance"), Mapping)
            else {}
        )
        source_message_ids = [
            str(item).strip()
            for item in change_set.get("source_message_ids") or []
            if str(item).strip()
        ][:32]
        delivery = workflow.get("delivery") or {}
        return {
            "schema": "adaos.builder.workflow_head.v1",
            "object_type": kind,
            "object_id": project_id,
            "state": str(governed.get("state") or "").strip() or None,
            "generation": governed.get("generation"),
            "workflow_generation": workflow.get("generation"),
            "change_set_id": str(change_set.get("change_set_id") or "").strip() or None,
            "change_set_status": str(change_set.get("status") or "").strip() or None,
            "review_trial": {key: delivery.get(key) for key in ("candidate_id", "package_digest", "release_digest")}
                if governed.get("state") == "trial_review" and delivery.get("status") == "trial" and not delivery.get("decided_at") else None,
            # Package routing must bind Automation to the exact accepted
            # Prototype rather than treating any historical package link as
            # sufficient.  Keep this projection intentionally small: callers
            # need identity/digests, not the full (potentially very large)
            # Prototype evidence document.
            "prototype_revision": str(
                prototype_acceptance.get("revision")
                or prototype.get("head_revision")
                or ""
            ).strip()
            or None,
            "prototype_webui_digest": str(
                prototype_acceptance.get("webui_digest") or ""
            ).strip()
            or None,
            "prototype_acceptance_digest": str(
                prototype_acceptance.get("digest") or ""
            ).strip()
            or None,
            "prototype_accepted": bool(
                prototype_acceptance.get("decision") == "accepted"
            ),
            "prototype_acceptance_required": bool(prototype.get("acceptance_required")),
            "source_message_ids": source_message_ids,
        }

    def handoff_reviewed_trial(self, *, object_type, object_id, change_id, actor, candidate_id,
                               package_digest, iteration_id, successor_package_id, reason):
        """Close the reviewed head for the approved successor, recovering either committed step."""
        from .work_plans import TrialDecisionConflict
        target = {"object_type": object_type, "object_id": object_id}
        session = self.get_session(object_type, object_id) or {}
        trial = ((session.get("completion_readiness") or {}).get("aprobation") or {}).get("trial") or {}
        head = self.current_workflow_head(**target)
        if ((session.get("canonical_change_id") or session.get("change_set_id")) != change_id
                or head.get("change_set_id") != change_id):
            raise TrialDecisionConflict("The current change no longer matches the reviewed Trial")
        # A conversational Trial may finish in the Application operation
        # without updating the worker's earlier completion receipt. The
        # canonical head can witness that exact Candidate; decide_aprobation
        # reconstructs the receipt before making any lifecycle decision.
        if not trial:
            observed = head.get("review_trial") or {}
            if (observed.get("candidate_id"), observed.get("package_digest")) == (candidate_id, package_digest):
                trial = {"candidate_id": candidate_id, "candidate_digest": package_digest, "status": "trial"}
        if trial.get("candidate_id") != candidate_id or trial.get("candidate_digest") != package_digest:
            raise TrialDecisionConflict("The current change no longer matches the reviewed Trial")
        if trial.get("decision") != "revise":
            if trial.get("decision") or trial.get("status") != "trial" or head.get("change_set_status") not in {"trial", "changes_requested"}:
                raise TrialDecisionConflict("This Trial already has another decision")
            self.decide_aprobation(**target, decision="revise", actor=actor, reason=reason,
                expected_candidate_id=candidate_id, expected_candidate_digest=package_digest)
            head = self.current_workflow_head(**target)
        if head.get("change_set_id") != change_id:
            raise TrialDecisionConflict("The Builder change moved while recording the Trial decision")
        if head.get("change_set_status") == "superseded":
            return
        if head.get("change_set_status") != "changes_requested" or head.get("workflow_generation") is None:
            raise ValueError("The reviewed Trial is waiting for its recorded rejection")
        self._workflow().transition(object_type, object_id, "supersede_change", actor="builder.work_plan",
            reason="The publisher directed this Trial to the approved rework iteration",
            metadata={"change_id": change_id, "originating_change_id": change_id, "candidate_id": candidate_id,
                      "successor_package_id": successor_package_id, "iteration_id": iteration_id, "initiated_by": actor},
            expected_generation=head["workflow_generation"])

    def supersede_failed_planned_package(
        self, *, object_type: str, object_id: str, previous_package_id: str, successor_package_id: str,
        iteration_id: str, failed_task_id: str, change_set_id: str, actor: str,
    ) -> bool:
        """Retire the exact stopped writer of an approved successor, preserving both work items."""
        from .workflow import BuilderWorkflowError

        with _LOCK:
            snapshot = self.status(object_type=object_type, object_id=object_id)
            session = snapshot.get("session") or {}
            worker = snapshot.get("automation") or {}
            head = self.current_workflow_head(object_type=object_type, object_id=object_id)
            if (not all((previous_package_id, successor_package_id, iteration_id, failed_task_id, change_set_id))
                    or previous_package_id == successor_package_id or head.get("workflow_generation") is None
                    or head.get("change_set_id") != change_set_id or head.get("change_set_status") != "blocked"
                    or worker.get("status") != "failed" or worker.get("task_id") != failed_task_id
                    or worker.get("terminal") is not True or worker.get("busy") is not False
                    or session.get("status") != "failed" or session.get("current_task_id") != failed_task_id
                    or session.get("change_set_id") != change_set_id
                    or (session.get("links") or {}).get("builder_package_id") != previous_package_id):
                return False
            try:
                result = self._workflow().transition(
                    object_type, object_id, "supersede_change", actor="builder.work_plan",
                    reason="The publisher approved a successor iteration for the stopped package",
                    metadata={"change_id": change_set_id, "originating_change_id": change_set_id,
                              "previous_package_id": previous_package_id, "successor_package_id": successor_package_id,
                              "iteration_id": iteration_id, "failed_task_id": failed_task_id, "initiated_by": actor},
                    expected_generation=head["workflow_generation"],
                )
            except BuilderWorkflowError:
                latest = self.current_workflow_head(object_type=object_type, object_id=object_id)
                if latest["workflow_generation"] != head["workflow_generation"] or latest["change_set_id"] != change_set_id:
                    return False
                raise
            return bool(result.get("ok"))

    def release_failed_prototype_launch(
        self,
        *,
        object_type: str,
        object_id: str,
        package_id: str,
        actor: str = "builder.prototype",
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Cancel only the Prototype head opened by a failed package submit.

        Builder records the Change before it calls the model.  If generation
        fails before a Prototype link can be persisted, leaving that Change in
        ``prototype_editing`` prevents the same package or a replacement from
        resuming.  The package message id makes this cleanup ownership-safe.
        """

        package_token = str(package_id or "").strip()
        expected_message_id = f"m.{package_token}.prototype.request"
        head = self.current_workflow_head(
            object_type=object_type,
            object_id=object_id,
        )
        source_message_ids = {
            str(item).strip()
            for item in head.get("source_message_ids") or []
            if str(item).strip()
        }
        if (
            not package_token
            or head.get("state") != "prototype_editing"
            or expected_message_id not in source_message_ids
        ):
            return {
                "ok": True,
                "released": False,
                "reason": "prototype_head_not_owned_by_package",
                "workflow_head": head,
            }
        result = self._workflow().transition(
            object_type,
            object_id,
            "cancel_change",
            actor="builder.prototype",
            reason=str(reason or "prototype_launch_failed"),
            metadata={
                "change_id": head.get("change_set_id"),
                "originating_change_id": head.get("change_set_id"),
                "package_id": package_token,
                "source_message_id": expected_message_id,
                "initiated_by": str(actor or "builder.prototype"),
            },
            expected_generation=(
                int(head["workflow_generation"])
                if head.get("workflow_generation") is not None
                else None
            ),
        )
        return {
            "ok": bool(result.get("ok")),
            "released": bool(result.get("ok")),
            "workflow": result.get("workflow"),
        }

    def _compile_iteration_context(
        self,
        *,
        session: Mapping[str, Any],
        kind: str,
        project_id: str,
        context_packet: Mapping[str, Any],
        source_snapshot: Mapping[str, Any],
        implementation_brief: str,
    ) -> dict[str, Any]:
        compile_started_at = time.perf_counter()
        service = self._contexts()
        now = _now_iso()
        component_ref = f"{kind}:{project_id}"
        project_ref = self._context_project_ref(
            session=session,
            component_ref=component_ref,
            fallback_project_id=project_id,
        )
        effective_brief = _context_projection_brief(session, implementation_brief)
        run_ref = f"builder-run:{session.get('session_id')}:{int(session.get('iteration') or 0)}"
        change_ref = f"change:{session.get('change_set_id')}"
        packet_artifact = service.put_artifact(dict(context_packet))
        projection = _iteration_context_projection(
            context_packet,
            implementation_brief=effective_brief,
            packet_ref=packet_artifact["ref"],
            packet_digest=str(context_packet.get("digest") or "").strip() or None,
            kind=kind,
            project_id=project_id,
        )
        platform = service.register_capsule(
            {
                "kind": "platform",
                "subject_refs": ["platform:adaos"],
                "authority_ref": "core:adaos",
                "trust_class": "accepted",
                "sensitivity": "workspace",
                "license": "internal",
                "retention_class": "accepted_release_lineage",
                "source_digests": {
                    "core": f"git:{BUILD_INFO.git_commit}"
                    if BUILD_INFO.git_commit
                    else BUILD_INFO.version,
                    "prompt_profile": STANDARD_PROMPT_VERSION,
                },
                "valid_from": BUILD_INFO.build_date,
                "recorded_at": BUILD_INFO.build_date,
                "summary": f"AdaOS {BUILD_INFO.version} public Builder and SDK contracts.",
                "content": {
                    "build_version": BUILD_INFO.version,
                    "git_commit": BUILD_INFO.git_commit or None,
                    "standard_prompt_version": STANDARD_PROMPT_VERSION,
                    "authority": "Public SDK/API/ABI only; project Builder cannot mutate core.",
                },
                "metadata": {"utility": 1.0, "cache_class": "stable_prefix"},
            }
        )
        execution_strategy = _brief_deterministic_strategy(effective_brief)
        source_snapshot_digest = (
            str(source_snapshot.get("digest") or "").strip() or None
        )
        if execution_strategy:
            project_projection = _deterministic_project_context_projection(
                context_packet,
                component_ref=component_ref,
                source_snapshot_digest=source_snapshot_digest,
                context_packet_ref=packet_artifact["ref"],
                context_packet_digest=str(context_packet.get("digest") or "").strip()
                or None,
                execution_strategy=execution_strategy,
            )
        elif _brief_is_bounded_dev_ticket_repair(effective_brief):
            project_projection = _bounded_repair_project_context_projection(
                context_packet,
                component_ref=component_ref,
                source_snapshot_digest=source_snapshot_digest,
                context_packet_ref=packet_artifact["ref"],
                context_packet_digest=str(context_packet.get("digest") or "").strip()
                or None,
            )
        else:
            project_projection = _project_context_projection(
                context_packet,
                component_ref=component_ref,
                source_snapshot_digest=source_snapshot_digest,
            )
        optional_facets: dict[str, Any] = {}
        if not execution_strategy and context_strategy(os.getenv("ADAOS_BUILDER_CONTEXT_STRATEGY")) != "full":
            full_projection = copy.deepcopy(projection)
            project_projection = automation_core_projection(project_projection)
            projection = automation_core_projection(projection)
            for key, value in dict(full_projection.get("facets") or {}).items():
                if value != dict(projection.get("facets") or {}).get(key):
                    optional_facets[key] = value
            # Share identical project-generation facts instead of including
            # them in both the required project and task capsules.
            for key in list(projection):
                if key != "facets" and key in project_projection and projection[key] == project_projection[key]:
                    projection.pop(key)
            projection["canonical_packet"] = {
                "ref": packet_artifact["ref"], "digest": packet_artifact["digest"],
            }
        project_context_digest = _canonical_digest(project_projection)
        project: dict[str, Any] | None = None
        try:
            current_project_binding = service.get_binding(
                subject_ref=project_ref,
                purpose="builder.automation",
                audience="builder",
            )
            current_project = service.get_capsule(
                str(current_project_binding.get("capsule_id") or "")
            )
            if (
                str(current_project.get("kind") or "") == "project"
                and str(
                    dict(current_project.get("source_digests") or {}).get(
                        "project_context"
                    )
                    or ""
                )
                == project_context_digest
                and dict(current_project.get("source_digests") or {}).get("platform_capsule")
                == platform["digest"]
            ):
                project = current_project
        except KeyError:
            project = None
        if project is None:
            project = service.register_capsule(
                {
                    "kind": "project",
                    "subject_refs": [project_ref, component_ref],
                    "authority_ref": project_ref,
                    "trust_class": "accepted",
                    "sensitivity": "workspace",
                    "license": "internal",
                    "retention_class": "project_generation",
                    "source_digests": {
                        "source_snapshot": source_snapshot.get("digest"),
                        "project_context": project_context_digest,
                        "platform_capsule": platform["digest"],
                    },
                    "valid_from": str(source_snapshot.get("created_at") or now),
                    "recorded_at": now,
                    "summary": (
                        f"Current {component_ref} source generation and governed Change."
                    ),
                    "content": project_projection,
                    "metadata": {
                        "utility": 1.0,
                        "source_generation": source_snapshot.get("digest"),
                        "cache_class": "project_stable",
                    },
                }
            )
        development_session_ref: str | None = None
        development_session_capsule: dict[str, Any] | None = None
        development_session_id = str(
            session.get("development_session_id") or ""
        ).strip()
        if development_session_id:
            development_session, _ = self._load_development_session(
                development_session_id,
                target_ref=component_ref,
            )
            development_session_ref = f"development-session:{development_session_id}"
            development_session_artifact = service.put_artifact(development_session)
            development_session_capsule = service.register_capsule(
                {
                    "kind": "development_session",
                    "subject_refs": [
                        development_session_ref,
                        project_ref,
                        component_ref,
                    ],
                    "authority_ref": project_ref,
                    "trust_class": "validated",
                    "sensitivity": "workspace",
                    "license": "internal",
                    "retention_class": "development_session",
                    "source_digests": {
                        "development_session": development_session_artifact["digest"],
                        # Required edges belong to this exact selected capsule.
                        # The same source projection can recur in a later run;
                        # sharing its policy would retain earlier project edges.
                        "project_capsule": project["digest"],
                    },
                    "valid_from": development_session.get("created_at") or now,
                    "recorded_at": development_session.get("created_at") or now,
                    "summary": (
                        f"Development Session {development_session_id} for {project_ref}."
                    ),
                    "index": [
                        {
                            "kind": "canonical_development_session",
                            "ref": development_session_artifact["ref"],
                            "digest": development_session_artifact["digest"],
                        }
                    ],
                    "content": _development_session_context_projection(
                        development_session
                    ),
                    "metadata": {
                        "utility": 1.0,
                        "cache_class": "development_session",
                    },
                }
            )
        ticket_ids = [
            str(item).strip()
            for item in [
                dict(session.get("links") or {}).get("development_ticket_id"),
                *(dict(session.get("links") or {}).get("development_ticket_ids") or []),
            ]
            if str(item or "").strip()
        ]
        task = service.register_capsule(
            {
                "kind": "task",
                "subject_refs": [
                    run_ref,
                    change_ref,
                    *[f"dev-ticket:{item}" for item in ticket_ids],
                ],
                "authority_ref": change_ref,
                "trust_class": "validated",
                "sensitivity": "workspace",
                "license": "internal",
                "retention_class": "episodic_run",
                "source_digests": {
                    "builder_context_packet": context_packet.get("digest")
                },
                "valid_from": now,
                "recorded_at": now,
                "summary": effective_brief[:2000],
                "content": {
                    "implementation_brief": effective_brief,
                    "links": dict(session.get("links") or {}),
                    "change_set_id": session.get("change_set_id"),
                    "iteration": session.get("iteration"),
                    "context_packet": {
                        "ref": packet_artifact["ref"],
                        "digest": context_packet.get("digest"),
                        "artifact_digest": packet_artifact["digest"],
                    },
                    "projection": projection,
                },
                "metadata": {"utility": 1.0, "working_context": True},
            }
        )
        service.add_relationship(
            {
                "from_capsule_id": task["capsule_id"],
                "to_capsule_id": project["capsule_id"],
                "relation_type": "implements",
                "required": True,
            }
        )
        for facet_key, facet in sorted(optional_facets.items()):
            optional = service.register_capsule({
                "kind": "contract", "subject_refs": [run_ref, f"facet:{facet_key}"],
                "authority_ref": change_ref, "trust_class": "validated",
                "sensitivity": "workspace", "license": "internal",
                "retention_class": "episodic_run", "valid_from": now, "recorded_at": now,
                "summary": f"Exact optional {facet_key} drill-down; not new execution authority.",
                "index": [{"facet": facet_key, "packet_ref": packet_artifact["ref"],
                           "packet_digest": packet_artifact["digest"]}],
                "content": {"facet": facet_key, "contract": facet},
                "metadata": {"utility": 1.0, "cache_class": "contract_drilldown"},
            }, bind=False)
            service.add_relationship({
                "from_capsule_id": task["capsule_id"], "to_capsule_id": optional["capsule_id"],
                "relation_type": "uses", "required": False,
            })
        if development_session_capsule is not None:
            service.add_relationship(
                {
                    "from_capsule_id": task["capsule_id"],
                    "to_capsule_id": development_session_capsule["capsule_id"],
                    "relation_type": "bounded_by",
                    "required": True,
                }
            )
            service.add_relationship(
                {
                    "from_capsule_id": development_session_capsule["capsule_id"],
                    "to_capsule_id": project["capsule_id"],
                    "relation_type": "scoped_to",
                    "required": True,
                }
            )
        service.add_relationship(
            {
                "from_capsule_id": project["capsule_id"],
                "to_capsule_id": platform["capsule_id"],
                "relation_type": "uses",
                "required": True,
            }
        )
        self._bind_context_subject(
            service,
            subject_ref=project_ref,
            capsule_id=project["capsule_id"],
            reason="source_generation_selected",
        )
        if development_session_capsule is not None and development_session_ref:
            self._bind_context_subject(
                service,
                subject_ref=development_session_ref,
                capsule_id=development_session_capsule["capsule_id"],
                reason="development_session_selected",
            )
        service.bind_subject(
            subject_ref=run_ref,
            capsule_id=task["capsule_id"],
            purpose="builder.automation",
            audience="builder",
            actor_ref="builder.automation",
            reason="automation_iteration_started",
        )
        resolution = service.resolve(
            {
                "subject_refs": [
                    run_ref,
                    *([development_session_ref] if development_session_ref else []),
                    project_ref,
                ],
                "purpose": "builder.automation",
                "audience": "builder",
                "policy": {
                    "minimum_trust": "validated",
                    "allowed_sensitivity": ["public", "subnet", "workspace"],
                    "allow_tainted": False,
                },
            }
        )
        execution_budget = (
            dict(session.get("execution_budget"))
            if isinstance(session.get("execution_budget"), Mapping)
            else {}
        )
        model_call_expected = not bool(_brief_deterministic_strategy(effective_brief))
        context_budget, context_budget_ceiling, context_budget_explicit = (
            _context_budget_window(
                execution_budget,
                model_call_expected=model_call_expected,
            )
        )
        initial_context_budget = context_budget
        plan = service.plan(
            {
                "resolution": resolution,
                "token_budget": context_budget,
                "model_profile": dict(session.get("agent_profile") or {}),
            }
        )
        required_context_tokens = int(plan.get("required_estimated_tokens") or 0)
        if (
            plan["status"] != "ready"
            and not context_budget_explicit
            and resolution.get("status") == "ready"
            and required_context_tokens > context_budget
            and required_context_tokens <= context_budget_ceiling
        ):
            context_budget = required_context_tokens
            plan = service.plan(
                {
                    "resolution": resolution,
                    "token_budget": context_budget,
                    "model_profile": dict(session.get("agent_profile") or {}),
                }
            )
        if plan["status"] != "ready":
            raise ValueError(
                _context_plan_failure_message(
                    plan,
                    budget_ceiling=context_budget_ceiling,
                )
            )
        previous_control = (
            dict(session.get("context_control"))
            if isinstance(session.get("context_control"), Mapping)
            else {}
        )
        base_packet_ref = None
        if (
            str(previous_control.get("project_ref") or "").strip()
            == project_ref
        ):
            base_packet_ref = (
                str(previous_control.get("compiled_context_ref") or "").strip()
                or None
            )
        compile_request = {
            "plan": plan,
            "output_format": "min_json",
            "role_authority": {
                "role": "project_builder",
                "write_scope": component_ref,
                "core_mutation": "denied",
            },
            "output_contract": {"result": "skill_factory.dev_result.v1"},
            **({"base_packet_ref": base_packet_ref} if base_packet_ref else {}),
        }
        try:
            compilation = service.compile(compile_request)
        except KeyError:
            # A retained session may outlive an explicitly pruned disposable
            # projection.  The canonical capsule graph still permits a clean
            # full compilation; authority/purpose mismatches remain fail-closed.
            base_packet_ref = None
            compile_request.pop("base_packet_ref", None)
            compilation = service.compile(compile_request)
        context_margin = _context_margin_envelope(
            used_tokens=int(compilation.get("token_estimate") or 0),
            capacity_tokens=int(plan["token_budget"]),
            model_call_expected=model_call_expected,
        )
        if (
            model_call_expected
            and not bool(context_margin.get("new_tool_call_admitted"))
        ):
            raise ValueError(
                "Builder context reserve is active: the compiled packet uses "
                f"{context_margin['used_tokens']} of "
                f"{context_margin['capacity_tokens']} tokens; free context or "
                "start a digest-bound continuation before another model/tool boundary."
            )
        required_refs = {
            str(item.get("ref") or "").strip()
            for item in plan.get("selected") or []
            if isinstance(item, Mapping) and bool(item.get("required"))
        }
        selected_refs = {
            str(item or "").strip()
            for item in compilation.get("selected_refs") or []
            if str(item or "").strip()
        }
        missing_required_refs = sorted(required_refs - selected_refs)
        if missing_required_refs:
            raise ValueError(
                "Builder context compilation lost must-keep references: "
                + ",".join(missing_required_refs)
            )
        compaction_receipt = {
            "schema": "adaos.context.compaction_receipt.v1",
            "mode": "deterministic_only",
            "base_packet_ref": base_packet_ref,
            "retained_refs": sorted(selected_refs),
            "omitted": copy.deepcopy(plan.get("omitted") or []),
            "loss_report": [],
            "must_keep_coverage": {
                "required": len(required_refs),
                "present": len(required_refs & selected_refs),
                "complete": required_refs.issubset(selected_refs),
            },
            "drilldown_refs": [
                packet_artifact["ref"],
                compilation["packet_ref"],
            ],
            "delta": copy.deepcopy(compilation.get("delta")),
            "model_curator_invoked": False,
            "model_curator_reason": (
                "algorithmic_reductions_applied_first"
                if context_margin["pressure"]["stage"] in {
                    "deterministic_trim",
                    "model_compact",
                }
                else "pressure_below_model_compaction_gate"
            ),
        }
        return {
            "run_ref": run_ref,
            "project_ref": project_ref,
            "development_session_ref": development_session_ref,
            "development_session_capsule_ref": (
                development_session_capsule["capsule_id"]
                if development_session_capsule is not None
                else None
            ),
            "capsule_refs": [
                task["capsule_id"],
                *(
                    [development_session_capsule["capsule_id"]]
                    if development_session_capsule is not None
                    else []
                ),
                project["capsule_id"],
                platform["capsule_id"],
            ],
            "project_context_digest": project_context_digest,
            "context_packet_ref": packet_artifact["ref"],
            "context_packet_digest": context_packet.get("digest"),
            "context_packet_artifact_digest": packet_artifact["digest"],
            "context_projection": projection,
            "resolution_ref": resolution["resolution_ref"],
            "plan_id": plan["plan_id"],
            "plan_ref": plan["plan_ref"],
            "compiled_context_ref": compilation["packet_ref"],
            "compiled_context_digest": compilation["packet_digest"],
            "base_compiled_context_ref": base_packet_ref,
            "model_projection_ref": compilation["model_projection_ref"],
            "model_projection_digest": compilation["model_projection_digest"],
            "context_delta_mode": compilation["delta_mode"],
            "context_delta": compilation.get("delta"),
            "context_margin": context_margin,
            "context_compaction": compaction_receipt,
            "layer_usage": compilation["layer_usage"],
            "selected_refs": compilation["selected_refs"],
            "omitted": plan["omitted"],
            "denied": plan["denied"],
            "unavailable": plan["unavailable"],
            "estimated_tokens": plan["estimated_tokens"],
            "token_budget": plan["token_budget"],
            "initial_token_budget": initial_context_budget,
            "token_budget_adapted": plan["token_budget"] != initial_context_budget,
            "model_call_expected": model_call_expected,
            "context_budget_source": (
                "explicit"
                if context_budget_explicit
                else "model"
                if model_call_expected
                else "deterministic_execution"
            ),
            "required_estimated_tokens": plan.get("required_estimated_tokens", 0),
            "omitted_required_refs": plan.get("omitted_required_refs", []),
            "context_latency_ms": max(
                0,
                int((time.perf_counter() - compile_started_at) * 1000),
            ),
        }

    @staticmethod
    def _bind_context_subject(
        service: ContextControlService,
        *,
        subject_ref: str,
        capsule_id: str,
        reason: str,
    ) -> dict[str, Any]:
        try:
            current = service.get_binding(
                subject_ref=subject_ref,
                purpose="builder.automation",
                audience="builder",
            )
        except KeyError:
            current = None
        if current and str(current.get("capsule_id") or "") == capsule_id:
            return current
        return service.bind_subject(
            subject_ref=subject_ref,
            capsule_id=capsule_id,
            purpose="builder.automation",
            audience="builder",
            actor_ref="builder.automation",
            reason=reason,
        )

    def _context_project_ref(
        self,
        *,
        session: Mapping[str, Any],
        component_ref: str,
        fallback_project_id: str,
    ) -> str:
        development_session_id = str(
            session.get("development_session_id") or ""
        ).strip()
        if development_session_id:
            development_session, _ = self._load_development_session(
                development_session_id,
                target_ref=component_ref,
            )
            project_ref = str(development_session.get("project_ref") or "").strip()
            if project_ref.startswith("project:"):
                return project_ref

        links = dict(session.get("links") or {})
        for key in ("development_ticket_project_ref", "project_ref"):
            project_ref = str(links.get(key) or "").strip()
            if project_ref.startswith("project:"):
                return project_ref
        for key in ("development_ticket_project_id", "project_id"):
            project_id = str(links.get(key) or "").strip()
            if project_id and ":" not in project_id:
                return f"project:{project_id}"

        materialization = (
            links.get("development_source_materialization")
            if isinstance(links.get("development_source_materialization"), Mapping)
            else {}
        )
        materialized_project_id = str(materialization.get("project_id") or "").strip()
        if materialized_project_id and ":" not in materialized_project_id:
            return f"project:{materialized_project_id}"
        try:
            from adaos.sdk.developer import compositions

            owner = compositions.project_for_component(component_ref)
        except Exception:
            owner = None
        if owner is not None:
            return str(owner["ref"])
        return f"project:{fallback_project_id}"

    def _load_development_session(
        self,
        session_id: str,
        *,
        target_ref: str,
    ) -> tuple[dict[str, Any], Path]:
        token = str(session_id or "").strip()
        if not _DEVELOPMENT_SESSION_ID_RE.fullmatch(token):
            raise ValueError("development_session_id is invalid")
        root = (self.state_dir / "builder" / "development_sessions").resolve()
        path = (root / token / "session.json").resolve()
        if path.parent.parent != root or not path.is_file():
            raise ValueError("development session is unavailable")
        try:
            value = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("development session is unreadable") from exc
        if not isinstance(value, Mapping):
            raise ValueError("development session must be an object")
        from adaos.sdk.builder.development_sessions import validate as validate_session

        session = validate_session(value)
        admitted_targets = {
            str(item.get("ref") or "")
            for group in session["targets"].values()
            for item in group
            if isinstance(item, Mapping)
        }
        if target_ref not in admitted_targets:
            raise ValueError("development session does not admit the Automation target")
        if str(session.get("status") or "") not in {"ready", "active"}:
            raise ValueError("development session is not open for Automation")
        return session, path

    def _development_context(
        self,
        session_id: str,
        *,
        target_ref: str,
    ) -> tuple[dict[str, Any], list[tuple[str, Path, str]]]:
        session, state_path = self._load_development_session(
            session_id,
            target_ref=target_ref,
        )
        token = str(session["session_id"])
        context_root = f".adaos_context/{token}"
        attachments: list[tuple[str, Path, str]] = []
        artifact_receipts: list[dict[str, Any]] = []
        for index, item in enumerate(session.get("artifact_inputs") or []):
            source = Path(str(item["root_path"])).resolve()
            if not source.is_dir():
                raise ValueError(
                    f"development artifact input is unavailable: {item['ref']}"
                )
            target_path = f"{context_root}/artifacts/{index:02d}"
            attachments.append(
                (f"development_artifact_{index:02d}", source, target_path)
            )
            artifact_receipts.append(
                {
                    "ref": item["ref"],
                    "access": "read-only",
                    "manifest_digest": item["manifest_digest"],
                    "context_digest": item.get("context_digest"),
                    "audience": item.get("audience"),
                    "path": target_path,
                }
            )
        instruction_receipts: list[dict[str, Any]] = []
        instruction_root = (state_path.parent / "instructions").resolve()
        if session.get("instruction_inputs"):
            if not instruction_root.is_dir():
                raise ValueError("development instruction root is unavailable")
            attachments.append(
                (
                    "development_instructions",
                    instruction_root,
                    f"{context_root}/instructions",
                )
            )
        for item in session.get("instruction_inputs") or []:
            source = Path(str(item["path"])).resolve()
            if source.parent != instruction_root or not source.is_file():
                raise ValueError(
                    f"development instruction is unavailable: {item['kind']}"
                )
            payload = source.read_bytes()
            media_type = str(item.get("media_type") or "").lower()
            digest_mode = str(item.get("digest_mode") or "").strip() or (
                "canonical-json" if media_type == "application/json" else "bytes"
            )
            if digest_mode == "canonical-json":
                try:
                    decoded = json.loads(payload.decode("utf-8-sig"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError(
                        f"development JSON instruction is invalid: {item['kind']}"
                    ) from exc
                if not isinstance(decoded, Mapping):
                    raise ValueError(
                        f"development JSON instruction must be an object: {item['kind']}"
                    )
                content_digest = _canonical_digest(decoded)
            else:
                content_digest = "sha256:" + hashlib.sha256(payload).hexdigest()
            if content_digest != str(item["content_digest"]):
                raise ValueError(
                    f"development instruction digest drifted: {item['kind']}"
                )
            instruction_receipts.append(
                {
                    "ref": item["ref"],
                    "kind": item["kind"],
                    "access": "read-only",
                    "media_type": item["media_type"],
                    "digest_mode": digest_mode,
                    "content_digest": item["content_digest"],
                    "path": f"{context_root}/instructions/{source.name}",
                }
            )
        identity = {
            "schema": "adaos.builder.development_context_receipt.v1",
            "session_id": token,
            "project_ref": session["project_ref"],
            "target_ref": target_ref,
            "request": session["handoff"].get("request"),
            "execution_budget": copy.deepcopy(
                session["handoff"].get("execution_budget")
            ),
            "validation_budget": copy.deepcopy(
                session["handoff"].get("validation_budget")
            ),
            "agent_profile": copy.deepcopy(session["handoff"].get("agent_profile")),
            "artifact_inputs": artifact_receipts,
            "instruction_inputs": instruction_receipts,
            "acceptance_profiles": list(session.get("acceptance_profiles") or []),
            "acceptance_requirements": copy.deepcopy(
                list(session.get("acceptance_requirements") or [])
            ),
            "prohibited_actions": list(session["handoff"]["prohibited_actions"]),
        }
        return {**identity, "digest": _canonical_digest(identity)}, attachments

    def _development_instruction(
        self,
        session_id: str,
        *,
        target_ref: str,
        kind: str,
    ) -> tuple[dict[str, Any], Path]:
        """Load one digest-verified JSON instruction from a Development Session."""

        session, state_path = self._load_development_session(
            session_id,
            target_ref=target_ref,
        )
        descriptor = next(
            (
                dict(item)
                for item in session.get("instruction_inputs") or []
                if isinstance(item, Mapping) and str(item.get("kind") or "") == kind
            ),
            None,
        )
        if descriptor is None:
            raise ValueError(f"development session is missing the {kind} instruction")
        instruction_root = (state_path.parent / "instructions").resolve()
        source = Path(str(descriptor.get("path") or "")).resolve()
        if source.parent != instruction_root or not source.is_file():
            raise ValueError(f"development instruction is unavailable: {kind}")
        try:
            value = json.loads(source.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"development JSON instruction is invalid: {kind}"
            ) from exc
        if not isinstance(value, Mapping):
            raise ValueError(f"development JSON instruction must be an object: {kind}")
        if _canonical_digest(value) != str(descriptor.get("content_digest") or ""):
            raise ValueError(f"development instruction digest drifted: {kind}")
        return dict(value), source

    def _rebind_development_session(
        self,
        session: dict[str, Any],
        *,
        development_session_id: str,
    ) -> bool:
        """Adopt a newer exact Development Session before a terminal retry.

        A long-lived Builder Automation projection may outlive the compilation
        or consumer ABI that created it.  Reusing its old instruction envelope
        would let Codex implement one contract and make the active consumer
        validate another.  Rebinding is therefore explicit, target-scoped and
        digest-verified; it also replaces the cached AutomationBrief with the
        exact brief owned by the incoming Development Session.
        """

        incoming = str(development_session_id or "").strip()
        current = str(session.get("development_session_id") or "").strip()
        if not incoming or incoming == current:
            return False
        kind = str(session.get("object_type") or "").strip()
        project_id = str(session.get("object_id") or "").strip()
        target_ref = f"{kind}:{project_id}"
        brief, brief_path = self._development_instruction(
            incoming,
            target_ref=target_ref,
            kind="automation_brief",
        )
        changed_at = _now_iso()
        session.setdefault("development_session_history", []).append(
            {
                "development_session_id": current or None,
                "automation_brief_digest": _brief_digest(
                    session.get("implementation_brief")
                ),
                "rebound_at": changed_at,
            }
        )
        session["development_session_history"] = session["development_session_history"][
            -20:
        ]
        session["development_session_id"] = incoming
        # Clean materialization/validation belongs to the old input set.
        # A dirty model continuation may retain its candidate: the worker
        # independently checks every edited path against the new source base.
        checkpoint = session.get("pending_continuation_checkpoint")
        if not isinstance(checkpoint, Mapping) or checkpoint.get("mode") != "resume_preserved_candidate":
            session.pop("pending_continuation_checkpoint", None)
        session["implementation_brief"] = json.dumps(
            brief,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        session["brief_path"] = str(brief_path)
        session["development_session_rebound_at"] = changed_at
        session["updated_at"] = changed_at
        return True

    @staticmethod
    def _change_id(*, session_id: str, iteration: int, seed: str) -> str:
        identity = f"{session_id}:{max(0, int(iteration))}:{seed}"
        return (
            "builder_change_automation_"
            + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        )

    def _capture_preview_binding(self, session: dict[str, Any]) -> None:
        """Remember the user's Preview choice so completion cannot overwrite a later one."""

        if (
            str(session.get("object_type") or "").strip().lower().rstrip("s")
            != "scenario"
        ):
            return
        try:
            from adaos.services.builder.workbench import BuilderWorkbenchService

            workbench = BuilderWorkbenchService(state_dir=self.state_dir)
            binding = dict(
                workbench.get_workspace_binding(
                    str(session.get("webspace_id") or "desktop").strip() or "desktop"
                )
                or {}
            )
            target = binding.get("preview_target")
            session["preview_binding_at_submit"] = {
                "captured": True,
                "updated_at": binding.get("updated_at"),
                "target": dict(target) if isinstance(target, Mapping) else None,
            }
        except Exception as exc:
            _log.debug("Builder Preview intent capture skipped: %s", exc)

    @staticmethod
    def _preview_binding_unchanged(
        session: Mapping[str, Any],
        binding: Mapping[str, Any],
    ) -> bool:
        captured = session.get("preview_binding_at_submit")
        if not isinstance(captured, Mapping) or not bool(captured.get("captured")):
            return False
        current_target = binding.get("preview_target")
        normalized_current = (
            dict(current_target) if isinstance(current_target, Mapping) else None
        )
        submitted_target = captured.get("target")
        normalized_submitted = (
            dict(submitted_target) if isinstance(submitted_target, Mapping) else None
        )
        return normalized_current == normalized_submitted and binding.get(
            "updated_at"
        ) == captured.get("updated_at")

    @staticmethod
    def _preview_target_matches_project(
        target: Mapping[str, Any] | None,
        *,
        object_type: str,
        object_id: str,
    ) -> bool:
        if not target:
            return False
        return (
            str(target.get("object_type") or "").strip().lower().rstrip("s")
            == str(object_type or "").strip().lower().rstrip("s")
            and str(target.get("object_id") or "").strip()
            == str(object_id or "").strip()
        ) or (
            target.get("object_type") == "project"
            and str(object_type or "").strip().lower().rstrip("s") == "scenario"
            and str(target.get("scenario_id") or "").strip()
            == str(object_id or "").strip()
        )

    def start_from_execute(
        self,
        *,
        object_type: str,
        object_id: str,
        implementation_brief: str,
        confirmed_technical_application_id: str | None = None,
        webspace_id: str = "desktop",
        conversation_id: str | None = None,
        brief_path: str | None = None,
        change_set_id: str | None = None,
        prototype_handoff: Mapping[str, Any] | None = None,
        development_session_id: str | None = None,
        links: Mapping[str, Any] | None = None,
        execution_budget: Mapping[str, Any] | None = None,
        agent_profile: Mapping[str, Any] | None = None,
        mcp: Mapping[str, Any] | None = None,
        ui_change_authorization: Mapping[str, Any] | None = None,
        companion_manifest_changes: Mapping[str, Any] | None = None,
        expected_prototype_acceptance_digest: str | None = None,
    ) -> dict[str, Any]:
        requested_object_type = str(object_type or "").strip().lower().rstrip("s")
        kind, project_id = self._project_ref(object_type, object_id)
        brief = str(implementation_brief or "").strip()
        if not brief:
            raise ValueError(
                "implementation_brief is required after Prompt IDE Execute"
            )
        _reject_transport_corruption(brief, field="implementation_brief")
        external_links = dict(links) if isinstance(links, Mapping) else {}
        if requested_object_type == "project":
            external_links.setdefault(
                "project_ref", f"project:{str(object_id).strip()}"
            )
            external_links.setdefault("project_id", str(object_id).strip())
        if not str(
            external_links.get("development_ticket_project_ref")
            or external_links.get("project_ref")
            or ""
        ).startswith("project:"):
            try:
                from adaos.sdk.developer import compositions

                owner = compositions.project_for_component(f"{kind}:{project_id}")
            except Exception:
                owner = None
            if owner is not None:
                external_links["project_ref"] = str(owner["ref"])
                external_links["project_id"] = str(owner["id"])
        application_identity_candidates = {
            str(value).strip().split(":", 1)[1]
            for value in (
                external_links.get("development_ticket_project_ref"),
                external_links.get("project_ref"),
                f"project:{str(object_id).strip()}"
                if requested_object_type == "project"
                else None,
            )
            if str(value or "").strip().startswith("project:")
            and str(value).strip().split(":", 1)[1]
        }
        if len(application_identity_candidates) > 1:
            raise ValueError(
                "Automation target has ambiguous technical Application identity: "
                + ", ".join(sorted(application_identity_candidates))
            )
        expected_technical_application_id = next(
            iter(application_identity_candidates), None
        )
        identity_confirmation: dict[str, Any] | None = None
        if expected_technical_application_id:
            confirmed_identity = str(
                confirmed_technical_application_id or ""
            ).strip()
            if not confirmed_identity:
                raise ValueError(
                    "technical Application id confirmation is required before "
                    f"Automation starts: {expected_technical_application_id}"
                )
            if confirmed_identity != expected_technical_application_id:
                raise ValueError(
                    "technical Application id confirmation does not match the "
                    f"Automation target: expected {expected_technical_application_id}, "
                    f"received {confirmed_identity}"
                )
            identity_confirmation = {
                "schema": "adaos.builder.technical_application_identity_confirmation.v1",
                "technical_application_id": expected_technical_application_id,
                "project_ref": f"project:{expected_technical_application_id}",
                "target_ref": f"{kind}:{project_id}",
                "confirmed_at": _now_iso(),
            }
        external_ticket_ids = list(
            dict.fromkeys(
                [
                    str(external_links.get("development_ticket_id") or "").strip(),
                    *[
                        str(item).strip()
                        for item in external_links.get("development_ticket_ids") or []
                        if str(item).strip()
                    ],
                ]
            )
        )
        external_ticket_ids = [item for item in external_ticket_ids if item]
        if external_ticket_ids:
            external_links["development_ticket_id"] = external_ticket_ids[0]
            external_links["development_ticket_ids"] = external_ticket_ids
            external_links["development_ticket_history_ids"] = external_ticket_ids
        admitted_execution_budget = _admitted_execution_budget(
            _prototype_execution_budget(execution_budget)
        )
        admitted_agent_profile = (
            dict(agent_profile) if isinstance(agent_profile, Mapping) else None
        )
        admitted_mcp = _sanitized_mcp_profile(mcp)
        admitted_development_session_id = (
            str(development_session_id or "").strip() or None
        )
        if admitted_development_session_id:
            self._load_development_session(
                admitted_development_session_id,
                target_ref=f"{kind}:{project_id}",
            )
        admitted_handoff: dict[str, Any] | None = None
        if prototype_handoff is not None:
            from adaos.services.builder.prototype_handoff import (
                admit_automation_handoff,
            )

            admitted_handoff = admit_automation_handoff(
                prototype_handoff,
                expected_project_ref=f"{kind}:{project_id}",
            )
        workflow_before = self._workflow().describe(kind, project_id)
        if workflow_before.get("archived"):
            raise ValueError("archived projects cannot start automation")
        validation_only_ticket = (
            _brief_is_bounded_dev_ticket_repair(brief)
            and _brief_deterministic_strategy(brief) == "validation_only"
            and bool(str(external_links.get("development_ticket_id") or "").strip())
            and bool(str(external_links.get("builder_repair_id") or "").strip())
        )
        prototype_acceptance = (
            None
            if validation_only_ticket
            else self._workflow().require_current_prototype_acceptance(
                kind,
                project_id,
            )
        )
        if (expected_prototype_acceptance_digest is not None
                and (prototype_acceptance or {}).get("digest") != expected_prototype_acceptance_digest):
            raise ValueError("Prototype approval changed before Automation started")
        # Compile and register the accepted semantic revision before any
        # implementation task is admitted. This is package-neutral evidence;
        # it does not resolve or activate a binding.
        cbs_application_ref = f"{kind}:{project_id}"
        from adaos.services.builder.cbs import compile_prototype_cbs

        cbs_compilation = (
            compile_prototype_cbs(prototype_acceptance)
            if isinstance(prototype_acceptance, Mapping)
            and prototype_acceptance.get("schema")
            == "adaos.builder.prototype_acceptance.v1"
            else None
        )
        active_change_set = (
            workflow_before.get("change_set")
            if isinstance(workflow_before.get("change_set"), Mapping)
            else {}
        )
        if (
            active_change_set
            and not change_set_id
            and admitted_handoff is None
            and str(active_change_set.get("status") or "").strip().lower()
            not in {"published", "rejected", "superseded"}
            and str(active_change_set.get("gate") or "").strip().lower() != "automation"
            and str(
                (
                    workflow_before.get("governed")
                    if isinstance(workflow_before.get("governed"), Mapping)
                    else {}
                ).get("state")
                or ""
            ).strip()
            in {"verification", "trial_ready", "trial_review"}
        ):
            # A verified checkpoint is still the active unpublished Change.
            # Follow-up Dev Tickets belong to that trial batch, but each one
            # receives a separate Automation task and usage receipt.
            try:
                brief_payload = json.loads(brief)
            except (TypeError, ValueError):
                brief_payload = {}
            if not isinstance(brief_payload, Mapping):
                brief_payload = {}
            repair_hints = (
                brief_payload.get("repair_hints")
                if isinstance(brief_payload.get("repair_hints"), Mapping)
                else {}
            )
            issue_summary = " ".join(
                str(
                    brief_payload.get("summary")
                    or repair_hints.get("change_summary")
                    or brief
                ).split()
            )[:3800]
            existing_issue_ids = {
                str(item.get("issue_id") or "").strip()
                for item in active_change_set.get("issues") or []
                if isinstance(item, Mapping)
            }
            ticket_ids = external_ticket_ids or [""]
            issues: list[dict[str, Any]] = []
            for ticket_id in ticket_ids:
                issue_seed = (
                    ticket_id
                    or hashlib.sha256(brief.encode("utf-8")).hexdigest()[:20]
                )
                issue_id = f"automation-followup-{issue_seed}"[:160]
                if issue_id in existing_issue_ids:
                    repair_revision = str(
                        external_links.get("builder_repair_id")
                        or external_links.get("repair_id")
                        or ""
                    ).strip()
                    revision_seed = repair_revision or brief
                    revision_suffix = hashlib.sha256(
                        f"{revision_seed}:{ticket_id}".encode("utf-8")
                    ).hexdigest()[:12]
                    issue_id = f"{issue_id[:147]}-{revision_suffix}"
                if issue_id in existing_issue_ids:
                    continue
                existing_issue_ids.add(issue_id)
                issues.append(
                    {
                        "issue_id": issue_id,
                        "title": issue_summary[:240],
                        "lane": "automation",
                        "status": "open",
                        "acceptance_criteria": [
                            f"The follow-up implementation satisfies: {issue_summary}"[
                                :500
                            ]
                        ],
                        "source_message_ids": [ticket_id] if ticket_id else [],
                    }
                )
            if issues:
                source_message_ids = [item for item in ticket_ids if item]
                issue_digest = hashlib.sha256(
                    "|".join(item["issue_id"] for item in issues).encode("utf-8")
                ).hexdigest()[:20]
                workflow_service = self._workflow()
                if len(issues) <= remaining_change_issue_capacity(active_change_set):
                    extended = workflow_service.transition(
                        kind,
                        project_id,
                        "change_issues_added",
                        actor="builder.automation.compat",
                        reason="follow-up Dev Ticket admitted into the active trial batch",
                        metadata={
                            "change_set_id": str(
                                active_change_set.get("change_set_id") or ""
                            ),
                            "request": issue_summary,
                            "issues": issues,
                            "source_message_ids": source_message_ids,
                            "idempotency_key": (
                                f"builder-automation-followup:"
                                f"{active_change_set.get('change_set_id')}:{issue_digest}"
                            ),
                        },
                    )
                else:
                    predecessor_id = str(
                        active_change_set.get("change_set_id") or ""
                    ).strip()
                    repair_identity = str(
                        external_links.get("builder_repair_id")
                        or external_links.get("builder_package_id")
                        or issue_digest
                    ).strip()
                    successor_digest = hashlib.sha256(
                        f"{kind}:{project_id}:{repair_identity}".encode("utf-8")
                    ).hexdigest()[:20]
                    extended = workflow_service.transition(
                        kind,
                        project_id,
                        "plan_change_set",
                        actor="builder.automation.compat",
                        reason="active trial Change reached its bounded issue capacity",
                        metadata={
                            "change_set_id": f"CH-followup-{successor_digest}",
                            "run_id": f"RUN-plan-{successor_digest}",
                            "request": issue_summary,
                            "issues": issues,
                            "source_message_ids": source_message_ids,
                            "parallel": True,
                            "supersedes_change_set_id": predecessor_id,
                            "idempotency_key": (
                                f"builder-automation-followup-rollover:"
                                f"{predecessor_id}:{issue_digest}"
                            ),
                        },
                    )
                workflow_before = (
                    extended.get("workflow")
                    if isinstance(extended.get("workflow"), Mapping)
                    else self._workflow().describe(kind, project_id)
                )
                active_change_set = (
                    workflow_before.get("change_set")
                    if isinstance(workflow_before.get("change_set"), Mapping)
                    else {}
                )
        parallel_validation = (
            validation_only_ticket
            and not change_set_id
            and admitted_handoff is None
            and active_change_set.get("gate") == "prototype"
            and active_change_set.get("status") not in {"published", "rejected", "superseded"}
        )
        if parallel_validation:
            observation = self.status(object_type=kind, object_id=project_id)
            if (observation.get("automation") or {}).get("busy"):
                raise ValueError("An Automation task already owns this Project. Wait for it before starting another check.")
        if parallel_validation or not active_change_set or str(
            active_change_set.get("status") or ""
        ).strip().lower() in {
            "published",
            "rejected",
            "superseded",
        }:
            # Compatibility callers may still enter Automation directly. They
            # no longer bypass the target model: project one bounded
            # automation_direct Change before constructing the execution
            # capsule. The normal Builder control path already supplies a
            # richer Change and therefore never uses this fallback.
            planned_at = _now_iso()
            request_digest = hashlib.sha256(
                f"{kind}:{project_id}:{brief}:{planned_at}".encode("utf-8")
            ).hexdigest()[:20]
            workflow_request = _workflow_request_projection(brief)
            issue_summary = _brief_summary(brief)
            planned = self._workflow().transition(
                kind,
                project_id,
                "plan_change_set",
                actor="builder.automation.compat",
                reason=(
                    "validation-only Dev Ticket has its own Change alongside the Prototype"
                    if parallel_validation else "direct Automation entry projected into canonical Change"
                ),
                expected_generation=workflow_before.get("generation") if parallel_validation else None,
                metadata={
                    "change_set_id": f"CH-automation-{request_digest}",
                    "run_id": f"RUN-plan-{request_digest}",
                    "request": workflow_request,
                    "issues": [
                        {
                            "issue_id": f"automation-{request_digest}",
                            "title": issue_summary[:240],
                            "lane": "automation",
                            "status": "open",
                            "acceptance_criteria": [
                                (
                                    f"The checked source passes validation: {issue_summary}"
                                    if parallel_validation else f"The implementation and its tests satisfy: {issue_summary}"
                                )[:500]
                            ],
                        }
                    ],
                    "source_message_ids": external_ticket_ids if parallel_validation else [],
                    "parallel": parallel_validation,
                },
            )
            workflow_before = (
                planned.get("workflow")
                if isinstance(planned.get("workflow"), Mapping)
                else self._workflow().describe(kind, project_id)
            )
            active_change_set = (
                workflow_before.get("change_set")
                if isinstance(workflow_before.get("change_set"), Mapping)
                else {}
            )
        active_change_set_id = str(active_change_set.get("change_set_id") or "").strip()
        requested_change_set_id = (
            str(change_set_id or active_change_set_id).strip() or None
        )
        if (
            change_set_id
            and active_change_set_id
            and str(change_set_id).strip() != active_change_set_id
        ):
            raise ValueError(
                "change_set_id does not match the active Builder change set"
            )
        if (
            active_change_set_id
            and str(active_change_set.get("status") or "")
            not in {"published", "rejected", "superseded"}
            and str(active_change_set.get("gate") or "") != "automation"
        ):
            raise ValueError(
                "the active change set must pass its Prototype approval gate before Automation starts"
            )
        with _LOCK:
            current = self.get_session(kind, project_id)
            if (
                current
                and requested_change_set_id
                and str(current.get("change_set_id") or "").strip()
                != requested_change_set_id
                and str(current.get("status") or "").strip()
                in {
                    "queued",
                    "assigned",
                    "workspace_preparing",
                    "in_progress",
                    "tests_running",
                    "commit_ready",
                }
            ):
                # The durable Automation projection can lag behind its Skill
                # Factory task when nobody has polled the completed predecessor.
                # Do not let that stale, apparently-active projection capture a
                # newly approved Change. Read the exact task first; a genuinely
                # active predecessor still retains exclusive ownership, while a
                # terminal one can be replaced by the successor session below.
                current_task_id = str(current.get("current_task_id") or "").strip()
                if current_task_id:
                    try:
                        current_task = self.factory.read_task(current_task_id)
                    except KeyError:
                        current_task = {}
                    if str(current_task.get("status") or "").strip() in {
                        "completed",
                        "failed",
                        "cancelled",
                        "expired",
                    }:
                        current = {
                            **current,
                            "status": str(current_task.get("status") or "").strip(),
                            "task": current_task,
                            "updated_at": current_task.get("updated_at") or _now_iso(),
                        }
            replaces_terminal_predecessor = bool(
                current
                and str(current.get("status") or "").strip()
                in {"completed", "failed", "cancelled", "expired"}
                and str(
                    (
                        workflow_before.get("governed")
                        if isinstance(workflow_before.get("governed"), Mapping)
                        else {}
                    ).get("state")
                    or ""
                ).strip()
                == "automation_ready"
            )
            successor_change_set_history: list[str] = []
            if replaces_terminal_predecessor and isinstance(current, Mapping):
                successor_change_set_history = [
                    str(item).strip()
                    for item in current.get("change_set_history") or []
                    if str(item).strip()
                ]
                predecessor_change_set_id = str(
                    current.get("change_set_id") or ""
                ).strip()
                if (
                    predecessor_change_set_id
                    and predecessor_change_set_id != requested_change_set_id
                    and predecessor_change_set_id not in successor_change_set_history
                ):
                    successor_change_set_history.append(predecessor_change_set_id)
            if current and current.get("status") in {
                "queued",
                "assigned",
                "workspace_preparing",
                "in_progress",
                "tests_running",
                "commit_ready",
            }:
                current_cbs = (
                    dict(current.get("cbs_compilation"))
                    if isinstance(current.get("cbs_compilation"), Mapping)
                    else None
                )
                if current_cbs and cbs_compilation and current_cbs != cbs_compilation:
                    raise ValueError(
                        "another accepted semantic revision already owns the active Automation session"
                    )
                if current_cbs is None and cbs_compilation is not None:
                    current["cbs_compilation"] = copy.deepcopy(cbs_compilation)
                    current["updated_at"] = _now_iso()
                    self._save_session(current)
                if admitted_handoff is not None:
                    current_handoff = (
                        current.get("prototype_handoff")
                        if isinstance(current.get("prototype_handoff"), Mapping)
                        else None
                    )
                    current_digest = str((current_handoff or {}).get("digest") or "")
                    incoming_digest = str(admitted_handoff.get("digest") or "")
                    if current_digest and current_digest != incoming_digest:
                        raise ValueError(
                            "another Prototype handoff already owns the active Automation session"
                        )
                    if not current_digest:
                        current["prototype_handoff"] = copy.deepcopy(admitted_handoff)
                        current["updated_at"] = _now_iso()
                        self._save_session(current)
                incoming_conversation_id = str(conversation_id or "").strip()
                if (
                    incoming_conversation_id
                    and not str(current.get("conversation_id") or "").strip()
                ):
                    current["conversation_id"] = incoming_conversation_id
                    current["updated_at"] = _now_iso()
                    self._save_session(current)
                current_change_set_id = (
                    str(current.get("change_set_id") or "").strip() or None
                )
                if requested_change_set_id and not current_change_set_id:
                    # One-time migration for pre-Change queued sessions. The
                    # already queued task is retained and linked to the Change
                    # just projected from the same implementation brief; no
                    # second Codex task is submitted.
                    current["change_set_id"] = requested_change_set_id
                    current["canonical_change_id"] = requested_change_set_id
                    current["updated_at"] = _now_iso()
                    self._save_session(current)
                    current_change_set_id = requested_change_set_id
                if (
                    requested_change_set_id
                    and current_change_set_id != requested_change_set_id
                ):
                    raise ValueError(
                        "another Builder change set already owns the active Automation session"
                    )
                if external_links:
                    current_links = (
                        current.get("links")
                        if isinstance(current.get("links"), Mapping)
                        else {}
                    )
                    merged_links = {**dict(current_links), **external_links}
                    merged_links["development_ticket_history_ids"] = list(
                        dict.fromkeys(
                            [
                                str(
                                    current_links.get("development_ticket_id") or ""
                                ).strip(),
                                *[
                                    str(item).strip()
                                    for item in current_links.get(
                                        "development_ticket_ids"
                                    )
                                    or []
                                    if str(item).strip()
                                ],
                                *[
                                    str(item).strip()
                                    for item in current_links.get(
                                        "development_ticket_history_ids"
                                    )
                                    or []
                                    if str(item).strip()
                                ],
                                *external_ticket_ids,
                            ]
                        )
                    )
                    if merged_links != current_links:
                        current["links"] = merged_links
                        current["updated_at"] = _now_iso()
                        self._save_session(current)
                if admitted_mcp:
                    current_mcp = (
                        current.get("mcp")
                        if isinstance(current.get("mcp"), Mapping)
                        else {}
                    )
                    merged_mcp = {**dict(current_mcp), **admitted_mcp}
                    if merged_mcp != current_mcp:
                        current["mcp"] = merged_mcp
                        current["updated_at"] = _now_iso()
                        self._save_session(current)
                current_development_session_id = (
                    str(current.get("development_session_id") or "").strip() or None
                )
                if (
                    admitted_development_session_id
                    and current_development_session_id
                    != admitted_development_session_id
                ):
                    raise ValueError(
                        "another Development Session already owns the active Automation session"
                    )
                refreshed = self.refresh_session(current)
                current_workflow = self._workflow().describe(kind, project_id)
                current_governed = (
                    current_workflow.get("governed")
                    if isinstance(current_workflow.get("governed"), Mapping)
                    else {}
                )
                if (
                    str(current_governed.get("state") or "").strip()
                    == "automation_ready"
                ):
                    # Session/task persistence precedes the canonical workflow
                    # transition. If that last write was interrupted, a
                    # duplicate start must reconcile the same Run before its
                    # durable worker continues; submitting another task would
                    # lose execution identity and spend the model twice.
                    self._workflow().transition(
                        kind,
                        project_id,
                        "automation_started",
                        actor="builder.automation",
                        reason="reconcile persisted Automation session with its approved Change",
                        metadata={
                            "confirmed": True,
                            "source_prototype_revision": (
                                current_workflow.get("prototype", {}).get(
                                    "head_revision"
                                )
                                if isinstance(
                                    current_workflow.get("prototype"), Mapping
                                )
                                else refreshed.get("source_prototype_version")
                            ),
                            "task_id": refreshed.get("current_task_id"),
                            "change_id": refreshed.get("change_id"),
                            "run_id": refreshed.get("current_task_id"),
                            "context_packet_digest": refreshed.get(
                                "context_packet_digest"
                            ),
                        },
                    )
                    refreshed["workflow_start_reconciled_at"] = _now_iso()
                    refreshed["updated_at"] = refreshed["workflow_start_reconciled_at"]
                    self._save_session(refreshed)
                result = {
                    "ok": True,
                    "duplicate": True,
                    "session": refreshed,
                    "automation": self.project_session(refreshed),
                }
                # A queued task may outlive the short-lived caller that created
                # it (for example a CLI tool invocation).  A persistent Builder
                # caller can safely recover that task because it has not been
                # assigned to any worker yet.
                if refreshed.get("status") == "queued":
                    self._launch_worker(str(refreshed.get("session_id") or ""))
                    result["worker_relaunched"] = True
                return result
            governed_before = (
                workflow_before.get("governed")
                if isinstance(workflow_before.get("governed"), Mapping)
                else {}
            )
            governed_state = str(governed_before.get("state") or "").strip()
            if governed_state:
                if governed_state != "automation_ready":
                    raise ValueError(
                        "Automation cannot start from governed state "
                        f"{governed_state}; submit an iteration only for the active Change"
                    )
            elif str(workflow_before.get("active_phase") or "prototype") != "prototype":
                # Legacy state without a canonical governed instance retains
                # the pre-workflow compatibility guard.
                raise ValueError(
                    "Automation is already the active process; submit a new Automation iteration instead"
                )
            from .workspace_owner_bindings import selected_observation_profile, current_observation_owner_scope
            workspace_observation_profile = selected_observation_profile(workflow_before)
            workspace_observation_scope = (current_observation_owner_scope(self.state_dir)
                                           if workspace_observation_profile is not None else None)
            portable_cbs_artifacts = self._ensure_portable_cbs_dependencies(
                kind=kind,
                project_id=project_id,
                links=external_links,
                cbs_compilation=cbs_compilation,
            )
            provider_artifacts = self._ensure_resource_provider_companion(
                kind=kind,
                project_id=project_id,
                links=external_links,
                prototype_acceptance=prototype_acceptance,
            )
            companion_skill_ids = self._resolve_companion_skill_ids(
                kind,
                project_id,
                project_ref=str(
                    external_links.get("development_ticket_project_ref")
                    or external_links.get("project_ref")
                    or ""
                ),
            )
            created_artifacts = [
                *portable_cbs_artifacts,
                *provider_artifacts,
                *self._ensure_automation_artifacts_created(
                    kind=kind,
                    project_id=project_id,
                    companion_skill_ids=companion_skill_ids,
                    implementation_brief=brief,
                ),
            ]
            project_ownership = self._ensure_project_component_ownership(
                links=external_links,
                component_refs=[
                    f"{kind}:{project_id}",
                    *[f"skill:{skill_id}" for skill_id in companion_skill_ids],
                ],
            )
            if created_artifacts:
                refreshed_companion_skill_ids = self._resolve_companion_skill_ids(
                    kind,
                    project_id,
                    project_ref=str(
                        external_links.get("development_ticket_project_ref")
                        or external_links.get("project_ref")
                        or ""
                    ),
                )
                if refreshed_companion_skill_ids != companion_skill_ids:
                    companion_skill_ids = refreshed_companion_skill_ids
            from adaos.services.applications.cbs import ApplicationCBSService

            if cbs_compilation is not None:
                cbs_service = ApplicationCBSService(self.state_dir)
                previous_cbs = cbs_service.inspect(cbs_application_ref)
                cbs_compilation = cbs_service.register(
                    cbs_compilation,
                    expected_previous_digest=(
                        str(previous_cbs.get("compilation_digest") or "")
                        if previous_cbs
                        else None
                    ),
                )
            session = {
                "schema": AUTOMATION_SESSION_SCHEMA,
                "session_id": f"automation.{kind}.{project_id}",
                "object_type": kind,
                "object_id": project_id,
                "companion_skill_ids": companion_skill_ids,
                "webspace_id": str(webspace_id or "desktop"),
                "conversation_id": str(conversation_id or "").strip() or None,
                "topic_id": f"prompt-project:{kind}:{project_id}",
                "implementation_brief": brief,
                "brief_path": str(brief_path or "").strip() or None,
                "change_set_id": requested_change_set_id,
                "canonical_change_id": requested_change_set_id,
                "change_set_history": successor_change_set_history[-50:],
                "source_prototype_version": self._project_prototype_ref(
                    kind, project_id
                ),
                "prototype_acceptance": prototype_acceptance,
                **({"workspace_observation_profile": copy.deepcopy(workspace_observation_profile),
                    "workspace_observation_scope": {key: getattr(workspace_observation_scope, key) for key in
                        ("actor_ref", "subnet_ref", "webspace_id", "node_id")}} if workspace_observation_scope else {}),
                "cbs_compilation": cbs_compilation,
                "prototype_handoff": admitted_handoff,
                "development_session_id": admitted_development_session_id,
                "execution_budget": admitted_execution_budget,
                "agent_profile": admitted_agent_profile,
                "mcp": admitted_mcp,
                "links": external_links,
                "project_ref": str(
                    external_links.get("development_ticket_project_ref")
                    or external_links.get("project_ref")
                    or ""
                )
                or None,
                "project_ownership": project_ownership,
                "technical_application_identity_confirmation": identity_confirmation,
                "standard_prompt_version": STANDARD_PROMPT_VERSION,
                "status": "starting",
                "iteration": 0,
                "turns": [],
                "task_history": [],
                "created_artifacts": created_artifacts,
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            }
            session["change_id"] = self._change_id(
                session_id=str(session["session_id"]),
                iteration=0,
                seed=str(session["created_at"]),
            )
            if ui_change_authorization is not None:
                session['ui_change_authorization'] = self._admit_followup_ui_change(
                    session, ui_change_authorization)
            if companion_manifest_changes is not None:
                session['companion_manifest_authorization'] = self._admit_companion_manifest_changes(
                    session, companion_manifest_changes)
            gate_checkpoint = self._trusted_publication_gate_continuation_checkpoint(
                session
            )
            if gate_checkpoint:
                session["pending_continuation_checkpoint"] = gate_checkpoint
            self._capture_preview_binding(session)
            submitted = self._submit(session, iteration_instruction="")
            session["status"] = "queued"
            session["current_task_id"] = submitted["task"]["task_id"]
            session["task_history"].append(session["current_task_id"])
            self._save_session(
                session,
                # Iterations are monotonic only inside one Change. A successor
                # starts at zero by design, so the generic stale-write guard
                # must not restore the terminal predecessor over this exact
                # newly queued task.
                allow_lineage_rewind=replaces_terminal_predecessor,
            )
            self._workflow().transition(
                kind,
                project_id,
                "automation_started",
                actor="builder.automation",
                reason="approved prototype handed to Automation",
                metadata={
                    "confirmed": True,
                    "source_prototype_revision": (
                        workflow_before.get("prototype", {}).get("head_revision")
                        if isinstance(workflow_before.get("prototype"), Mapping)
                        else session.get("source_prototype_version")
                    ),
                    "task_id": session.get("current_task_id"),
                    "change_id": session.get("change_id"),
                    # The Run is the exact executor task. The development
                    # change id remains lineage evidence, not execution
                    # identity; completion must close this same Run.
                    "run_id": session.get("current_task_id"),
                    "context_packet_digest": session.get("context_packet_digest"),
                },
            )
        session = self._notify_started_session(session)
        self._launch_worker(session["session_id"])
        return {
            "ok": True,
            "duplicate": False,
            "session": session,
            "task": submitted["task"],
            "automation": self.project_session(session),
        }

    def resume_failed_dev_ticket_repair(
        self,
        *,
        object_type: str,
        object_id: str,
        implementation_brief: str,
        links: Mapping[str, Any],
        confirmed_technical_application_id: str | None = None,
        webspace_id: str = "desktop",
        conversation_id: str | None = None,
        execution_budget: Mapping[str, Any] | None = None,
        agent_profile: Mapping[str, Any] | None = None,
        mcp: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resume the same failed ticket while preserving its candidate and usage history."""

        kind, project_id = self._project_ref(object_type, object_id)
        brief = str(implementation_brief or "").strip()
        ticket_id = str(dict(links or {}).get("development_ticket_id") or "").strip()
        if not brief or not ticket_id:
            raise ValueError(
                "failed Dev Ticket repair resume requires its brief and ticket link"
            )
        _reject_transport_corruption(brief, field="implementation_brief")
        with _LOCK:
            session = self.get_session(kind, project_id)
            if not session:
                raise ValueError("automation_session_not_found")
            session = self.refresh_session(session)
            if str(session.get("status") or "").strip() not in {
                "failed",
                "cancelled",
            }:
                raise ValueError(
                    "only a failed or cancelled Automation session can resume a Dev Ticket repair"
                )
            current_links = (
                dict(session.get("links") or {})
                if isinstance(session.get("links"), Mapping)
                else {}
            )
            if (
                str(current_links.get("development_ticket_id") or "").strip()
                != ticket_id
            ):
                raise ValueError(
                    "failed Automation session belongs to another Dev Ticket"
                )
            session["implementation_brief"] = brief
            session["links"] = {**current_links, **dict(links)}
            session["webspace_id"] = str(
                webspace_id or session.get("webspace_id") or "desktop"
            )
            if str(conversation_id or "").strip():
                session["conversation_id"] = str(conversation_id).strip()
            if isinstance(agent_profile, Mapping):
                session["agent_profile"] = dict(agent_profile)
            admitted_mcp = _sanitized_mcp_profile(mcp)
            if admitted_mcp:
                current_mcp = (
                    dict(session.get("mcp") or {})
                    if isinstance(session.get("mcp"), Mapping)
                    else {}
                )
                session["mcp"] = {**current_mcp, **admitted_mcp}
            session["updated_at"] = _now_iso()
            self._save_session(session)

        if (session.get("last_failure") or {}).get("failure_class") == "environment_interruption":
            result = self.retry_failed(object_type=kind, object_id=project_id,
                webspace_id=webspace_id, conversation_id=conversation_id)
            result["resumed_failed_dev_ticket"] = True
            return result
        result = self.submit_turn(
            # Keep the qualified repair envelope authoritative for context
            # projection. A generic resume message would downgrade this turn to
            # the full project context even when no candidate can be reused.
            text=brief,
            object_type=kind,
            object_id=project_id,
            webspace_id=webspace_id,
            conversation_id=conversation_id,
            execution_budget=execution_budget,
        )
        result["resumed_failed_dev_ticket"] = True
        return result

    def resume_waiting_for_core_dev_ticket_repair(
        self,
        *,
        object_type: str,
        object_id: str,
        implementation_brief: str,
        links: Mapping[str, Any],
        confirmed_technical_application_id: str | None = None,
        webspace_id: str = "desktop",
        conversation_id: str | None = None,
        execution_budget: Mapping[str, Any] | None = None,
        agent_profile: Mapping[str, Any] | None = None,
        mcp: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resume a blocked project repair after its Core capability is verified."""

        kind, project_id = self._project_ref(object_type, object_id)
        brief = str(implementation_brief or "").strip()
        ticket_id = str(dict(links or {}).get("development_ticket_id") or "").strip()
        if not brief or not ticket_id:
            raise ValueError(
                "Core-unblocked Dev Ticket repair resume requires its brief and ticket link"
            )
        _reject_transport_corruption(brief, field="implementation_brief")
        with _LOCK:
            session = self.get_session(kind, project_id)
            if not session:
                raise ValueError("automation_session_not_found")
            session = self.refresh_session(session)
            if str(session.get("status") or "").strip() != "waiting_for_core":
                raise ValueError(
                    "only an Automation session waiting for Core can resume this repair"
                )
            current_links = (
                dict(session.get("links") or {})
                if isinstance(session.get("links"), Mapping)
                else {}
            )
            if (
                str(current_links.get("development_ticket_id") or "").strip()
                != ticket_id
            ):
                raise ValueError(
                    "Core-blocked Automation session belongs to another Dev Ticket"
                )
            if execution_budget is not None:
                execution_budget = _continuation_execution_budget(execution_budget, session)
            session["implementation_brief"] = brief
            session["links"] = {**current_links, **dict(links)}
            session["webspace_id"] = str(
                webspace_id or session.get("webspace_id") or "desktop"
            )
            if str(conversation_id or "").strip():
                session["conversation_id"] = str(conversation_id).strip()
            if isinstance(agent_profile, Mapping):
                session["agent_profile"] = dict(agent_profile)
            admitted_mcp = _sanitized_mcp_profile(mcp)
            if admitted_mcp:
                current_mcp = (
                    dict(session.get("mcp") or {})
                    if isinstance(session.get("mcp"), Mapping)
                    else {}
                )
                session["mcp"] = {**current_mcp, **admitted_mcp}
            session["updated_at"] = _now_iso()
            self._save_session(session)

        workflow = self._workflow()
        state = workflow.lifecycle_state(kind, project_id)
        prior = state.get("automation") or {}
        task_id = session.get("current_task_id")
        # A recovered escalation can replace a failure that the workflow
        # already recorded. Advance that exact failed task only once.
        already_failed = bool(
            task_id and state.get("active_phase") == "automation"
            and prior.get("status") == "failed" and prior.get("head_task_id") == task_id
        )
        if not already_failed:
            workflow.transition(
                kind,
                project_id,
                "automation_failed",
                actor="builder.automation",
                reason="the governed Core capability is available; supersede the blocked attempt",
                metadata={
                    "task_id": task_id,
                    "change_id": session.get("change_id"),
                    "error": "waiting_for_core_resolved",
                },
            )
        result = self.submit_turn(
            text=brief,
            object_type=kind,
            object_id=project_id,
            webspace_id=webspace_id,
            conversation_id=conversation_id,
            execution_budget=execution_budget,
        )
        result["resumed_core_unblocked_dev_ticket"] = True
        return result

    def start_followup_dev_ticket_repair(
        self,
        *,
        object_type: str,
        object_id: str,
        implementation_brief: str,
        links: Mapping[str, Any],
        confirmed_technical_application_id: str | None = None,
        webspace_id: str = "desktop",
        conversation_id: str | None = None,
        execution_budget: Mapping[str, Any] | None = None,
        agent_profile: Mapping[str, Any] | None = None,
        mcp: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Add a qualified repair as a new iteration of the active trial Change."""

        kind, project_id = self._project_ref(object_type, object_id)
        brief = str(implementation_brief or "").strip()
        if not brief:
            raise ValueError(
                "follow-up Dev Ticket repair requires its implementation brief"
            )
        _reject_transport_corruption(brief, field="implementation_brief")
        incoming_links = dict(links or {})
        ticket_ids = list(
            dict.fromkeys(
                [
                    str(incoming_links.get("development_ticket_id") or "").strip(),
                    *[
                        str(item).strip()
                        for item in incoming_links.get("development_ticket_ids") or []
                        if str(item).strip()
                    ],
                ]
            )
        )
        ticket_ids = [item for item in ticket_ids if item]
        if not ticket_ids:
            raise ValueError("follow-up Dev Ticket repair requires a ticket link")

        with _LOCK:
            session = self.get_session(kind, project_id)
            if not session:
                raise ValueError("automation_session_not_found")
            session = self.refresh_session(session)
            if str(session.get("status") or "").strip() != "completed":
                raise ValueError(
                    "follow-up Dev Ticket repair requires a completed Automation trial"
                )
            workflow = self._workflow().describe(kind, project_id)
            governed = (
                workflow.get("governed")
                if isinstance(workflow.get("governed"), Mapping)
                else {}
            )
            governed_state = str(governed.get("state") or "").strip()
            change_set = (
                workflow.get("change_set")
                if isinstance(workflow.get("change_set"), Mapping)
                else {}
            )
            change_set_id = str(change_set.get("change_set_id") or "").strip()
            if governed_state == "trial_waiting":
                delivery = (
                    workflow.get("delivery")
                    if isinstance(workflow.get("delivery"), Mapping)
                    else {}
                )
                started_raw = str(delivery.get("activation_started_at") or "").strip()
                age_seconds: float | None = None
                if started_raw:
                    try:
                        started_at = datetime.fromisoformat(
                            started_raw.replace("Z", "+00:00")
                        )
                        if started_at.tzinfo is None:
                            started_at = started_at.replace(tzinfo=timezone.utc)
                        age_seconds = max(
                            0.0,
                            (datetime.now(timezone.utc) - started_at).total_seconds(),
                        )
                    except ValueError:
                        age_seconds = None
                if (
                    age_seconds is not None
                    and age_seconds < TRIAL_PREPARATION_RECOVERY_GRACE_SECONDS
                ):
                    raise ValueError(
                        "follow-up Dev Ticket repair is waiting for active Trial preparation"
                    )
                recovered = self._workflow().transition(
                    kind,
                    project_id,
                    "candidate_preparation_unknown",
                    actor="builder.automation.recovery",
                    reason="stale Trial preparation was interrupted before immutable candidate identity",
                    metadata={
                        "error": "stale_trial_preparation_without_candidate_identity",
                        "idempotency_key": (
                            f"builder-automation-stale-trial:{change_set_id or project_id}:"
                            f"{str(delivery.get('activity_attempt_id') or 'unknown')}"
                        ),
                    },
                )
                workflow = (
                    recovered.get("workflow")
                    if isinstance(recovered.get("workflow"), Mapping)
                    else self._workflow().describe(kind, project_id)
                )
                governed = (
                    workflow.get("governed")
                    if isinstance(workflow.get("governed"), Mapping)
                    else {}
                )
                governed_state = str(governed.get("state") or "").strip()
                change_set = (
                    workflow.get("change_set")
                    if isinstance(workflow.get("change_set"), Mapping)
                    else {}
                )
                change_set_id = str(change_set.get("change_set_id") or "").strip()
            if governed_state not in {
                "verification",
                "trial_ready",
                "trial_review",
                "publication_ready",
                "reconciliation_required",
            }:
                raise ValueError(
                    "follow-up Dev Ticket repair requires an active verification or trial Change"
                )
            if not change_set_id or str(change_set.get("status") or "").strip() in {
                "published",
                "rejected",
                "superseded",
            }:
                raise ValueError(
                    "follow-up Dev Ticket repair requires a non-terminal Change"
                )

            summary = _brief_summary(brief)
            existing_issue_ids = {
                str(item.get("issue_id") or "").strip()
                for item in change_set.get("issues") or []
                if isinstance(item, Mapping)
            }
            issues = []
            for ticket_id in ticket_ids:
                issue_id = f"automation-followup-{ticket_id}"[:160]
                if issue_id in existing_issue_ids:
                    repair_revision = str(
                        incoming_links.get("builder_repair_id")
                        or incoming_links.get("repair_id")
                        or ""
                    ).strip()
                    revision_seed = repair_revision or brief
                    revision_suffix = hashlib.sha256(
                        revision_seed.encode("utf-8")
                    ).hexdigest()[:12]
                    issue_id = f"{issue_id[:147]}-{revision_suffix}"
                if issue_id in existing_issue_ids:
                    continue
                issues.append(
                    {
                        "issue_id": issue_id,
                        "title": summary[:240],
                        "lane": "automation",
                        "status": "open",
                        "acceptance_criteria": [
                            f"The follow-up implementation satisfies: {summary}"[:500]
                        ],
                        "source_message_ids": [ticket_id],
                    }
                )
            if issues:
                ticket_digest = hashlib.sha256(
                    "|".join(ticket_ids).encode("utf-8")
                ).hexdigest()[:20]
                workflow_service = self._workflow()
                if len(issues) <= remaining_change_issue_capacity(change_set):
                    workflow_service.transition(
                        kind,
                        project_id,
                        "change_issues_added",
                        actor="builder.automation.dev_ticket",
                        reason="qualified Dev Tickets joined the active trial batch",
                        metadata={
                            "change_set_id": change_set_id,
                            "request": summary,
                            "issues": issues,
                            "source_message_ids": ticket_ids,
                            "idempotency_key": (
                                f"builder-automation-followup:{change_set_id}:"
                                f"{ticket_digest}"
                            ),
                        },
                    )
                else:
                    repair_identity = str(
                        incoming_links.get("builder_repair_id")
                        or incoming_links.get("builder_package_id")
                        or ticket_digest
                    ).strip()
                    successor_digest = hashlib.sha256(
                        f"{kind}:{project_id}:{repair_identity}".encode("utf-8")
                    ).hexdigest()[:20]
                    planned = workflow_service.transition(
                        kind,
                        project_id,
                        "plan_change_set",
                        actor="builder.automation.dev_ticket",
                        reason="active trial Change reached its bounded issue capacity",
                        metadata={
                            "change_set_id": f"CH-followup-{successor_digest}",
                            "run_id": f"RUN-plan-{successor_digest}",
                            "request": summary,
                            "issues": issues,
                            "source_message_ids": ticket_ids,
                            "parallel": True,
                            "supersedes_change_set_id": change_set_id,
                            "idempotency_key": (
                                f"builder-automation-followup-rollover:"
                                f"{change_set_id}:{ticket_digest}"
                            ),
                        },
                    )
                    workflow = (
                        planned.get("workflow")
                        if isinstance(planned.get("workflow"), Mapping)
                        else workflow_service.describe(kind, project_id)
                    )
                    change_set = (
                        workflow.get("change_set")
                        if isinstance(workflow.get("change_set"), Mapping)
                        else {}
                    )
                    change_set_id = str(
                        change_set.get("change_set_id") or ""
                    ).strip()

            current_links = (
                dict(session.get("links") or {})
                if isinstance(session.get("links"), Mapping)
                else {}
            )
            historical_ticket_ids = list(
                dict.fromkeys(
                    [
                        str(current_links.get("development_ticket_id") or "").strip(),
                        *[
                            str(item).strip()
                            for item in current_links.get("development_ticket_ids")
                            or []
                            if str(item).strip()
                        ],
                        *ticket_ids,
                    ]
                )
            )
            session["links"] = {
                **current_links,
                **incoming_links,
                "development_ticket_id": ticket_ids[0],
                "development_ticket_ids": ticket_ids,
                "development_ticket_history_ids": [
                    item for item in historical_ticket_ids if item
                ],
            }
            session["implementation_brief"] = brief
            session["webspace_id"] = str(
                webspace_id or session.get("webspace_id") or "desktop"
            )
            if str(conversation_id or "").strip():
                session["conversation_id"] = str(conversation_id).strip()
            if isinstance(agent_profile, Mapping):
                session["agent_profile"] = dict(agent_profile)
            admitted_mcp = _sanitized_mcp_profile(mcp)
            if admitted_mcp:
                session["mcp"] = admitted_mcp
            session["updated_at"] = _now_iso()
            self._save_session(session)

        result = self.submit_turn(
            text="Apply the newly qualified Dev Ticket repair from implementation_brief.",
            object_type=kind,
            object_id=project_id,
            webspace_id=webspace_id,
            conversation_id=conversation_id,
            execution_budget=execution_budget,
        )
        result["followup_dev_ticket_repair"] = True
        return result

    def _ensure_automation_artifacts_created(
        self,
        *,
        kind: str,
        project_id: str,
        companion_skill_ids: Sequence[str],
        implementation_brief: str,
    ) -> list[dict[str, Any]]:
        service = self.workspace_service or BuilderWorkspaceService.from_context()
        artifacts = [(kind, project_id)]
        if kind == "scenario":
            artifacts.extend(("skill", skill_id) for skill_id in companion_skill_ids)

        created: list[dict[str, Any]] = []
        for artifact_kind, artifact_id in artifacts:
            root = (
                self.dev_scenarios_root / artifact_id
                if artifact_kind == "scenario"
                else self.dev_skills_root / artifact_id
            )
            if root.exists():
                continue
            try:
                materialized = service.materialize_dev_source(
                    kind=artifact_kind,
                    artifact_id=artifact_id,
                )
            except FileNotFoundError:
                # Missing materialization is never authority to replace a known
                # Project with a fresh scaffold. Ambiguity and I/O errors must
                # retain their original diagnostic instead of creating source.
                resolution = service.resolve_owning_dev_project(kind=artifact_kind, artifact_id=artifact_id)
                if resolution.get('status') in {'ambiguous', 'needs_materialization', 'source_available'}:
                    raise
                materialized = {}
            if root.exists():
                created.append(
                    {
                        "kind": artifact_kind,
                        "name": artifact_id,
                        "draft_id": None,
                        "artifact_root": str(root),
                        "source": "workspace_materialized",
                        "materialization": materialized or None,
                    }
                )
                continue
            result = service.create_draft(
                kind=artifact_kind,
                artifact_id=artifact_id,
                source_idea=implementation_brief,
                template_id="scenario_default"
                if artifact_kind == "scenario"
                else "skill_default",
            )
            created.append(
                {
                    "kind": artifact_kind,
                    "name": artifact_id,
                    "draft_id": str((result.get("draft") or {}).get("draft_id") or "")
                    or None,
                    "artifact_root": str(result.get("artifact_root") or root),
                }
            )
        return created

    @staticmethod
    def _prototype_requires_resource_provider(
        prototype_acceptance: Mapping[str, Any] | None,
    ) -> bool:
        from adaos.services.builder.prototype_stage import prototype_record_evidence

        if prototype_record_evidence(prototype_acceptance or {}):
            return True
        acceptance = (
            prototype_acceptance if isinstance(prototype_acceptance, Mapping) else {}
        )
        evaluation = (
            acceptance.get("deterministic_evaluation")
            if isinstance(acceptance.get("deterministic_evaluation"), Mapping)
            else {}
        )
        qualification = (
            evaluation.get("qualification")
            if isinstance(evaluation.get("qualification"), Mapping)
            else {}
        )
        requirements = (
            qualification.get("requirements")
            if isinstance(qualification.get("requirements"), Mapping)
            else {}
        )
        operations = {
            str(item).strip().lower()
            for item in requirements.get("operation_kinds") or []
            if str(item).strip()
        }
        return bool(requirements.get("resource_query")) and bool(
            operations & {"create", "update", "delete"}
        )

    def _ensure_resource_provider_companion(
        self,
        *,
        kind: str,
        project_id: str,
        links: Mapping[str, Any],
        prototype_acceptance: Mapping[str, Any] | None,
        known_companion_skill_ids: Iterable[str] = (),
    ) -> list[dict[str, Any]]:
        """Materialize authority needed by an accepted writable resource UI."""

        if kind != "scenario" or not self._prototype_requires_resource_provider(
            prototype_acceptance
        ):
            return []
        # Follow-up repair turns retain their already-qualified mutable provider
        # identity in the durable session.  Prefer that identity before parsing
        # the current Project: the reason for the turn may be to repair a Project
        # manifest that strict composition validation cannot read yet.
        known = [
            token
            for value in known_companion_skill_ids
            if (token := _safe_token(value, fallback=""))
            and self._is_mutable_companion_skill(token)
        ]
        if known:
            return []
        existing = self._resolve_companion_skill_ids(
            kind,
            project_id,
            project_ref=str(links.get("project_ref") or "").strip() or None,
        )
        if existing:
            return []
        project_ref = str(
            links.get("development_ticket_project_ref")
            or links.get("project_ref")
            or ""
        ).strip()
        if not project_ref.startswith("project:"):
            raise ValueError(
                "accepted writable resource prototype requires an owning Project"
            )
        owner_project_id = project_ref.split(":", 1)[1].strip()
        if not owner_project_id:
            raise ValueError(
                "accepted writable resource prototype requires an owning Project"
            )
        skill_id = _safe_token(f"{owner_project_id}_skill", fallback="")
        if not skill_id:
            raise ValueError("could not derive the Project resource provider skill id")
        root = self.dev_skills_root / skill_id
        created: dict[str, Any] | None = None
        if not root.is_dir():
            service = self.workspace_service or BuilderWorkspaceService.from_context()
            result = service.create_draft(
                kind="skill",
                artifact_id=skill_id,
                source_idea=(
                    f"Project-owned resource implementation for project:{owner_project_id}. "
                    "Realize the accepted Prototype according to the separate Automation brief."
                ),
                template_id="skill_default",
            )
            created = {
                "kind": "skill",
                "name": skill_id,
                "draft_id": str((result.get("draft") or {}).get("draft_id") or "")
                or None,
                "artifact_root": str(result.get("artifact_root") or root),
                "source": "accepted_resource_provider_scaffold",
            }
        from adaos.sdk.developer import compositions

        ownership = compositions.ensure_owned_component(
            owner_project_id,
            f"skill:{skill_id}",
        )
        if created is not None:
            created["project_ownership"] = {
                "project_ref": project_ref,
                "component_ref": f"skill:{skill_id}",
                "idempotent": bool(ownership.get("idempotent")),
            }
            return [created]
        return []

    def _ensure_portable_cbs_dependencies(
        self,
        *,
        kind: str,
        project_id: str,
        links: Mapping[str, Any],
        cbs_compilation: Mapping[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """Attach installed reusable CBS deliveries as shared dependencies.

        Semantic compilation remains package-neutral.  This is the later
        materialization boundary: an installed delivery may influence the
        mutable Project composition, but never the accepted Application intent.
        """

        if kind != "scenario" or not isinstance(cbs_compilation, Mapping):
            return []
        project_ref = str(
            links.get("development_ticket_project_ref")
            or links.get("project_ref")
            or ""
        ).strip()
        if not project_ref.startswith("project:"):
            return []
        owner_project_id = project_ref.split(":", 1)[1].strip()
        if not owner_project_id:
            return []

        from adaos.services.capability_binding_state import PortableContractCatalog
        from adaos.sdk.developer import compositions

        catalog = PortableContractCatalog(
            self.state_dir / "capability-binding-state" / "portable"
        )
        created: list[dict[str, Any]] = []
        selected_refs: set[str] = set()
        for raw_requirement in cbs_compilation.get("requirements") or []:
            if not isinstance(raw_requirement, Mapping):
                continue
            capability_ref = str(raw_requirement.get("capability_ref") or "")
            if capability_ref == "capability:application.ui.render":
                continue
            matches = catalog.matching_capabilities(
                capability_ref,
                str(raw_requirement.get("contract_range") or ""),
            )
            if not matches:
                continue
            contract = matches[0]
            candidate: tuple[Any, Any] | None = None
            for binding in catalog.matching_bindings(
                contract.capability_ref, contract.version
            ):
                deliveries = catalog.deliveries_for_binding(binding.digest)
                if deliveries:
                    candidate = (binding, deliveries[0])
                    break
            if candidate is None:
                continue
            binding, delivery = candidate
            package = delivery.to_dict()["package"]
            package_kind = str(package.get("kind") or "")
            package_id = _safe_token(str(package.get("id") or ""), fallback="")
            if package_kind not in {"skill", "scenario"} or not package_id:
                continue
            dependency_ref = f"{package_kind}:{package_id}"
            if dependency_ref in selected_refs:
                continue
            source_root = (
                self.dev_skills_root / package_id
                if package_kind == "skill"
                else self.dev_scenarios_root / package_id
            )
            workspace_root = (
                self._workspace_skills_root() / package_id
                if package_kind == "skill"
                else self._workspace_skills_root().parent / "scenarios" / package_id
            )
            if not source_root.is_dir() and not workspace_root.is_dir():
                continue
            owner_project: Mapping[str, Any] = {}
            owner_manifest = (
                self.dev_scenarios_root.parent
                / "projects"
                / owner_project_id
                / "project.yaml"
            )
            if owner_manifest.is_file():
                try:
                    loaded_owner = yaml.safe_load(
                        owner_manifest.read_text(encoding="utf-8")
                    )
                except (OSError, yaml.YAMLError):
                    loaded_owner = None
                if isinstance(loaded_owner, Mapping):
                    owner_project = loaded_owner
            owned_delivery = dependency_ref in {
                str(item.get("ref") or "")
                for item in owner_project.get("components", {}).get("owned", [])
                if isinstance(item, Mapping)
            }
            result = (
                {"ok": True, "idempotent": True}
                if owned_delivery
                else compositions.ensure_dependency(
                    owner_project_id,
                    dependency_ref,
                    version=f"=={package['version']}",
                    relations=("realizes", "uses"),
                )
            )
            selected_refs.add(dependency_ref)
            created.append(
                {
                    "kind": package_kind,
                    "name": package_id,
                    "source": (
                        "portable_cbs_owned_delivery"
                        if owned_delivery
                        else "portable_cbs_shared_dependency"
                    ),
                    "project_ref": project_ref,
                    "component_ref": dependency_ref,
                    "component_version": str(package["version"]),
                    "package_digest": str(package["digest"]),
                    "capability_ref": contract.capability_ref,
                    "capability_digest": contract.digest,
                    "binding_definition_ref": binding.binding_definition_ref,
                    "binding_definition_digest": binding.digest,
                    "delivery_digest": delivery.digest,
                    "idempotent": bool(result.get("idempotent")),
                }
            )
        return created

    @staticmethod
    def _ensure_project_component_ownership(
        *,
        links: Mapping[str, Any],
        component_refs: Sequence[str],
    ) -> list[dict[str, Any]]:
        project_ref = str(
            links.get("development_ticket_project_ref")
            or links.get("project_ref")
            or ""
        ).strip()
        if not project_ref.startswith("project:"):
            return []
        project_id = project_ref.split(":", 1)[1].strip()
        if not project_id:
            return []
        from adaos.sdk.developer import compositions

        try:
            compositions.get(project_id)
        except (
            compositions.ProjectCompositionNotFound,
            AttributeError,
            RuntimeError,
        ):
            # Legacy ticket links may name a future Project before its source
            # has been materialized. Publication retains the strict closure gate.
            return []
        receipts: list[dict[str, Any]] = []
        for component_ref in dict.fromkeys(
            str(item).strip() for item in component_refs if str(item).strip()
        ):
            result = compositions.ensure_owned_component(project_id, component_ref)
            project = (
                result.get("project")
                if isinstance(result.get("project"), Mapping)
                else {}
            )
            receipts.append(
                {
                    "component_ref": component_ref,
                    "idempotent": bool(result.get("idempotent")),
                    "manifest_digest": str(project.get("manifest_digest") or "")
                    or None,
                }
            )
        return receipts

    def _workspace_skills_root(self) -> Path:
        if (
            self.workspace_service is not None
            and self.workspace_service.skills_root is not None
        ):
            return Path(self.workspace_service.skills_root)
        return self.repo_root / ".adaos" / "workspace" / "skills"

    def _installed_companion_contracts(
        self, scenario_id: str, companion_ids: Sequence[str],
    ) -> dict[str, tuple[Path, str]]:
        """Locate published CBS reference material for the selected companions."""
        skills_root = self._workspace_skills_root().resolve()
        attachments = {}
        for skill_id in sorted(set(companion_ids)):
            contracts = skills_root / skill_id / "contracts"
            if (
                contracts.is_symlink()
                or not contracts.resolve().is_relative_to(skills_root)
                or not (contracts / "capability.contract.json").is_file()
                or not (contracts / "binding.definition.json").is_file()
            ):
                continue
            attachments[f"current_publication_cbs_{skill_id}"] = (
                contracts,
                f"scenarios/{scenario_id}/.builder_current_publication/components/skills/{skill_id}/contracts",
            )
        return attachments

    def _is_mutable_companion_skill(self, skill_id: str) -> bool:
        """Separate project-owned DEV sources from installed runtime dependencies."""

        token = _safe_token(skill_id, fallback="")
        if not token:
            return False
        if (self.dev_skills_root / token).is_dir():
            return True
        # An installed-only skill is a versioned dependency contract.  It must
        # not be copied into an isolated change set or replaced by a blank DEV
        # scaffold merely because a scenario declares it as required at runtime.
        return not (self._workspace_skills_root() / token).is_dir()

    def _resolve_companion_skill_ids(
        self,
        kind: str,
        project_id: str,
        *,
        project_ref: str | None = None,
    ) -> list[str]:
        """Resolve mutable skills from the owning ``adaos.project.v1`` manifest."""
        if kind != "scenario":
            return [project_id]
        from adaos.sdk.developer.compositions import ProjectCompositionError, validate

        owner: Mapping[str, Any] | None = None
        owner_ref = str(project_ref or "").strip()
        projects_root = self.dev_scenarios_root.parent / "projects"
        candidates = (
            [projects_root / owner_ref.split(":", 1)[1] / "project.yaml"]
            if owner_ref.startswith("project:")
            else sorted(projects_root.glob("*/project.yaml"))
        )
        for manifest_path in candidates:
            if not manifest_path.is_file():
                continue
            try:
                value = (
                    yaml.safe_load(manifest_path.read_text(encoding="utf-8-sig")) or {}
                )
                manifest = validate(value)
            except (OSError, ValueError, yaml.YAMLError, ProjectCompositionError):
                continue
            owned = manifest["components"]["owned"]
            if owner_ref.startswith("project:") or any(
                str(item.get("ref") or "") == f"scenario:{project_id}" for item in owned
            ):
                owner = manifest
                break
        if owner is None:
            return []
        components = owner.get("components")
        owned = components.get("owned") if isinstance(components, Mapping) else []
        skill_ids = [
            _safe_token(str(item.get("ref") or "").split(":", 1)[1], fallback="")
            for item in owned or []
            if isinstance(item, Mapping)
            and str(item.get("ref") or "").startswith("skill:")
        ]
        return [
            skill_id
            for skill_id in skill_ids
            if skill_id and self._is_mutable_companion_skill(skill_id)
        ]

    def _resolve_project_application_scenario_ids(
        self,
        *,
        project_id: str,
        component_ref: str,
    ) -> list[str]:
        """Return existing application scenarios from one validated owner Project.

        A skill-only Automation task still needs the owning application's
        release-contract tests before it can enter Trial.  These scenarios are
        captured as validation inputs, not added to the task's editable sparse
        paths, so project closure cannot widen the skill repair authority.
        """

        project_token = _safe_token(project_id, fallback="")
        component_token = str(component_ref or "").strip()
        if not project_token or component_token.count(":") != 1:
            return []
        from adaos.sdk.developer.compositions import ProjectCompositionError, validate

        manifest_path = (
            self.dev_scenarios_root.parent
            / "projects"
            / project_token
            / "project.yaml"
        )
        try:
            value = yaml.safe_load(manifest_path.read_text(encoding="utf-8-sig")) or {}
            manifest = validate(value)
        except (OSError, ValueError, yaml.YAMLError, ProjectCompositionError):
            return []
        if str(manifest.get("id") or "").strip() != project_token:
            return []
        owned = manifest.get("components", {}).get("owned", [])
        owned_refs = {
            str(item.get("ref") or "").strip()
            for item in owned
            if isinstance(item, Mapping)
        }
        if component_token not in owned_refs:
            return []
        result: list[str] = []
        for item in owned:
            if not isinstance(item, Mapping):
                continue
            ref = str(item.get("ref") or "").strip()
            if not ref.startswith("scenario:") or not (
                str(item.get("exposure") or "").strip() == "application"
                or str(item.get("role") or "").strip() == "primary"
            ):
                continue
            scenario_id = _safe_token(ref.split(":", 1)[1], fallback="")
            if (
                scenario_id
                and (self.dev_scenarios_root / scenario_id).is_dir()
                and scenario_id not in result
            ):
                result.append(scenario_id)
        return result

    @staticmethod
    def _session_companion_skill_ids(session: Mapping[str, Any]) -> list[str]:
        values = session.get("companion_skill_ids")
        if not isinstance(values, (list, tuple)):
            return []
        result: list[str] = []
        for value in values:
            token = _safe_token(value, fallback="")
            if token and token not in result:
                result.append(token)
        return result

    @classmethod
    def _session_changed_companion_skill_ids(
        cls,
        session: Mapping[str, Any],
    ) -> list[str]:
        """Return only companion skills changed by the trusted worker result."""

        companion_ids = cls._session_companion_skill_ids(session)
        result = (
            session.get("last_result")
            if isinstance(session.get("last_result"), Mapping)
            else {}
        )
        changed_paths_value: Any = result.get("changed_paths")
        provenance = (
            result.get("provenance")
            if isinstance(result.get("provenance"), Mapping)
            else {}
        )
        if (
            isinstance(changed_paths_value, list)
            and str(result.get("execution_strategy") or "").strip() == "validation_only"
        ):
            validation_only = (
                provenance.get("validation_only")
                if isinstance(provenance.get("validation_only"), Mapping)
                else {}
            )
            changed_paths_value = [
                *changed_paths_value,
                *[
                    path
                    for path in validation_only.get("guarded_paths") or []
                    if str(path or "").strip()
                ],
            ]
        if not isinstance(changed_paths_value, list):
            receipt = (
                provenance.get("structured_edit_receipt")
                if isinstance(provenance.get("structured_edit_receipt"), Mapping)
                else {}
            )
            changed_paths_value = receipt.get("changed_files")
        if not isinstance(changed_paths_value, list):
            # Compatibility with completed sessions produced before workers
            # reported a qualified changed-path manifest.
            return companion_ids

        changed_paths = {
            str(path or "").replace("\\", "/").lstrip("./")
            for path in changed_paths_value
            if str(path or "").strip()
        }
        created_skills = {
            str(item.get("name") or item.get("id") or "").strip()
            for item in session.get("created_artifacts") or []
            if isinstance(item, Mapping)
            and str(item.get("kind") or "").strip().lower().rstrip("s") == "skill"
        }
        return [
            skill_id
            for skill_id in companion_ids
            if skill_id in created_skills
            or any(
                path == f"skills/{skill_id}" or path.startswith(f"skills/{skill_id}/")
                for path in changed_paths
            )
        ]

    def _refresh_session_companion_skill_ids(
        self,
        session: dict[str, Any],
    ) -> list[str]:
        """Merge durable session companions with current functional lineage."""

        existing = [
            skill_id
            for skill_id in self._session_companion_skill_ids(session)
            if self._is_mutable_companion_skill(skill_id)
        ]
        resolved = self._resolve_companion_skill_ids(
            str(session.get("object_type") or ""),
            str(session.get("object_id") or ""),
            project_ref=str(session.get("project_ref") or ""),
        )
        companions: list[str] = []
        # ``resolved`` contains only DEV-owned or not-yet-created sources;
        # installed-only dependencies were filtered above and remain immutable.
        for value in [*resolved, *existing]:
            token = _safe_token(value, fallback="")
            if token and token not in companions:
                companions.append(token)
        session["companion_skill_ids"] = companions
        return companions

    @staticmethod
    def _request_prototype_acceptance_digest(
        request: Mapping[str, Any] | None,
    ) -> str:
        """Read the accepted Prototype identity bound to one realization request."""

        if not isinstance(request, Mapping):
            return ""
        links = request.get("links")
        linked_digest = (
            str(links.get("prototype_acceptance_digest") or "").strip()
            if isinstance(links, Mapping)
            else ""
        )
        if linked_digest:
            return linked_digest
        artifacts = request.get("artifacts")
        acceptance = (
            artifacts.get("prototype_acceptance")
            if isinstance(artifacts, Mapping)
            else None
        )
        return (
            str(acceptance.get("digest") or "").strip()
            if isinstance(acceptance, Mapping)
            else ""
        )

    def _request_matches_current_prototype_acceptance(
        self,
        session: Mapping[str, Any],
        request: Mapping[str, Any] | None,
    ) -> bool:
        current = session.get("prototype_acceptance")
        current_digest = (
            str(current.get("digest") or "").strip()
            if isinstance(current, Mapping)
            else ""
        )
        if not current_digest:
            return True
        return self._request_prototype_acceptance_digest(request) == current_digest

    def _task_matches_current_prototype_acceptance(
        self,
        session: Mapping[str, Any],
        task_id: str,
    ) -> bool:
        token = str(task_id or "").strip()
        if not token:
            return False
        try:
            task = self.factory.read_task(token)
        except (KeyError, RuntimeError):
            return False
        request = task.get("realize_request") if isinstance(task, Mapping) else None
        return self._request_matches_current_prototype_acceptance(session, request)

    def _qualified_continuation_checkpoint(
        self,
        session: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        gate_checkpoint = self._trusted_publication_gate_continuation_checkpoint(
            session
        )
        if gate_checkpoint and self._checkpoint_matches_current_prototype_acceptance(
            session, gate_checkpoint
        ):
            return gate_checkpoint
        checkpoint = self._budget_continuation_checkpoint(session)
        if checkpoint and not self._checkpoint_matches_current_prototype_acceptance(
            session, checkpoint
        ):
            checkpoint = None
        if checkpoint and checkpoint.get("mode") in {
            "resume_preserved_candidate",
            "resume_materialized_candidate",
        }:
            return checkpoint
        if checkpoint and checkpoint.get("reason") in {
            "manifest_scope_requalified_after_guard",
            "validation_scope_requalified_after_guard",
            "repair_envelope_requalified_after_path_guard",
        }:
            return checkpoint
        # A follow-up iteration owns its execution brief. The durable base brief
        # can still describe an older deterministic repair and must not suppress
        # preservation of the current model candidate at a token boundary.
        strategy = _brief_deterministic_strategy(
            session.get("last_execution_brief") or session.get("implementation_brief")
        )
        if not strategy:
            return checkpoint
        if (
            strategy == "structured_edits"
            and checkpoint
            and checkpoint.get("reason") == "deterministic_validation_failure"
        ):
            return checkpoint
        return None

    def _checkpoint_matches_current_prototype_acceptance(
        self,
        session: Mapping[str, Any],
        checkpoint: Mapping[str, Any],
    ) -> bool:
        current = session.get("prototype_acceptance")
        current_digest = (
            str(current.get("digest") or "").strip()
            if isinstance(current, Mapping)
            else ""
        )
        source_task_id = str(checkpoint.get("source_task_id") or "").strip()
        if not current_digest or not source_task_id:
            return True
        return self._task_matches_current_prototype_acceptance(
            session, source_task_id
        )

    def _trusted_publication_gate_continuation_checkpoint(
        self,
        session: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Recover a gate candidate across repair sessions without trusting user refs."""

        links = (
            session.get("links") if isinstance(session.get("links"), Mapping) else {}
        )
        if (
            str(links.get("development_ticket_source") or "").strip()
            != "builder_publication_gate"
        ):
            return None
        source_task_id = str(
            links.get("development_ticket_gate_parent_task_id") or ""
        ).strip()
        parent_ticket_ids = {
            str(item).strip()
            for item in links.get("development_ticket_gate_parent_ticket_ids") or []
            if str(item).strip()
        }
        if not source_task_id or not parent_ticket_ids:
            return None
        try:
            source_task = self.factory.read_task(source_task_id)
        except (KeyError, RuntimeError):
            return None
        if str(source_task.get("status") or "").strip() != "failed":
            return None
        failures = [
            dict(item)
            for item in source_task.get("failure_history") or []
            if isinstance(item, Mapping)
        ]
        source_failure = failures[-1] if failures else {}
        if "Generated project validation failed:" not in str(
            source_failure.get("message") or ""
        ):
            return None
        run_root = Path(self.runs_root) / _safe_token(source_task_id)
        if not (run_root / "workspace" / ".git").is_dir():
            return None
        assignment_path = run_root / "input" / "assignment.json"
        try:
            assignment = json.loads(assignment_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None
        request = (
            dict(assignment.get("realize_request") or {})
            if isinstance(assignment, Mapping)
            else {}
        )
        target = (
            request.get("target") if isinstance(request.get("target"), Mapping) else {}
        )
        if not self._preview_target_matches_project(
            {
                "object_type": target.get("object_type") or target.get("type"),
                "object_id": target.get("object_id") or target.get("id"),
            },
            object_type=str(session.get("object_type") or ""),
            object_id=str(session.get("object_id") or ""),
        ):
            return None
        source_links = (
            request.get("links") if isinstance(request.get("links"), Mapping) else {}
        )
        source_ticket_ids = {
            str(item).strip()
            for item in [
                source_links.get("development_ticket_id"),
                *(source_links.get("development_ticket_ids") or []),
                *(source_links.get("development_ticket_history_ids") or []),
            ]
            if str(item or "").strip()
        }
        if not source_ticket_ids.intersection(parent_ticket_ids):
            return None
        artifacts = (
            dict(request.get("artifacts") or {})
            if isinstance(request.get("artifacts"), Mapping)
            else {}
        )
        continuation_contract = _continuation_contract()
        if artifacts.get("continuation_contract") != continuation_contract:
            return None
        if not _preserved_candidate_has_changes(run_root):
            return None
        source_changed_paths = _preserved_candidate_changed_paths(run_root)
        source_constraints = (
            dict(request.get("constraints") or {})
            if isinstance(request.get("constraints"), Mapping)
            else {}
        )
        source_allowed_paths = {
            str(item).replace("\\", "/").strip("/")
            for item in source_constraints.get("exact_changed_paths") or []
            if str(item).strip()
        }
        if (
            not source_changed_paths
            or not source_allowed_paths
            or not set(source_changed_paths).issubset(source_allowed_paths)
        ):
            return None
        return {
            "schema": "adaos.builder.automation_continuation_checkpoint.v1",
            "mode": "validate_preserved_candidate",
            "source_task_id": source_task_id,
            "failure_id": str(source_failure.get("failure_id") or "").strip() or None,
            "trigger_failure_id": None,
            "reason": "publication_gate_validation_failure",
            "source_changed_paths": source_changed_paths,
            "continuation_contract": continuation_contract,
            "created_at": _now_iso(),
        }

    def _preserved_candidate_admission(
        self,
        session: Mapping[str, Any],
        *,
        source_task_id: str | None = None,
    ) -> dict[str, Any]:
        """Qualify one blocking-feedback candidate for an exact no-model replay."""

        checks: list[dict[str, Any]] = []
        blockers: list[dict[str, str]] = []

        def record(check_id: str, passed: bool, message: str) -> None:
            checks.append(
                {
                    "id": check_id,
                    "status": "passed" if passed else "blocked",
                    "message": message,
                }
            )
            if not passed:
                blockers.append({"code": check_id, "message": message})

        history = [
            str(item).strip()
            for item in session.get("task_history") or []
            if str(item).strip()
        ]
        explicitly_selected = bool(str(source_task_id or "").strip())
        selected_task_id = str(source_task_id or "").strip()
        selected_from_history = False
        if selected_task_id:
            selected_from_history = selected_task_id in history
        else:
            candidate = self._latest_blocking_candidate_source(
                session,
                exclude_task_id="",
            )
            if candidate is not None:
                selected_task_id = candidate[0]
                selected_from_history = selected_task_id in history
            record(
                "source_task_selected",
                bool(selected_task_id),
                (
                    "latest preserved blocking-feedback candidate was selected"
                    if selected_task_id
                    else "no preserved blocking-feedback candidate exists in the session lineage"
                ),
            )
            if not selected_task_id:
                return {
                    "schema": "adaos.builder.preserved_candidate_preflight.v1",
                    "eligible": False,
                    "model_policy": "forbid",
                    "source_task_id": None,
                    "checks": checks,
                    "blockers": blockers,
                    "checkpoint": None,
                }

        try:
            source_task = self.factory.read_task(selected_task_id)
        except (KeyError, RuntimeError):
            source_task = {}
        task_available = bool(source_task)
        record(
            "source_task_available",
            task_available,
            (
                "source task is available"
                if task_available
                else "source task is unavailable"
            ),
        )
        if not task_available:
            return {
                "schema": "adaos.builder.preserved_candidate_preflight.v1",
                "eligible": False,
                "model_policy": "forbid",
                "source_task_id": selected_task_id,
                "checks": checks,
                "blockers": blockers,
                "checkpoint": None,
            }

        source_status = str(source_task.get("status") or "").strip()
        source_failed = source_status == "failed"
        source_cancelled_at = str(source_task.get("cancelled_at") or "").strip()
        explicitly_cancelled = bool(
            explicitly_selected
            and source_status == "cancelled"
            and int(source_task.get("attempts") or 0) > 0
            and source_cancelled_at
        )
        run_root = Path(self.runs_root) / _safe_token(selected_task_id)
        expired_at = retained_validation_expiry(run_root, source_task) if explicitly_selected else None
        record(
            "source_task_replayable",
            bool(source_failed or explicitly_cancelled or expired_at),
            (
                "source task is a failed immutable candidate"
                if source_failed
                else "explicitly selected cancelled task has a retained candidate"
                if explicitly_cancelled
                else "expired executor retained a candidate at a test timeout"
                if expired_at
                else "source task has no replayable terminal outcome"
            ),
        )
        failures = [
            dict(item)
            for item in source_task.get("failure_history") or []
            if isinstance(item, Mapping)
        ]
        source_failure = failures[-1] if failures else {}
        failure_id = str(source_failure.get("failure_id") or "").strip()
        cancellation_identity = (
            "cancelled:"
            + hashlib.sha256(
                f"{selected_task_id}\0{source_cancelled_at}".encode("utf-8")
            ).hexdigest()
            if explicitly_cancelled
            else ""
        )
        record(
            "source_stop_identity",
            bool(failure_id or cancellation_identity or expired_at),
            (
                "source failure identity is present"
                if failure_id
                else "source cancellation identity is present"
                if cancellation_identity
                else "source expiration time is present"
                if expired_at
                else "source task has no durable stop identity"
            ),
        )

        manifest_scope_feedback = manifest_scope_blocking_feedback_message(
            run_root, source_failure
        )
        blocking_feedback = manifest_scope_feedback or preservable_blocking_feedback_message(
            run_root, source_failure
        )
        validation_stopped = source_failed and _retained_validation_boundary(run_root, source_failure)
        completed_turn = source_failed and bool(recovered_terminal_outcome_message(run_root, source_failure))
        record(
            "blocking_feedback",
            bool(blocking_feedback or explicitly_cancelled or validation_stopped or completed_turn or expired_at),
            (
                "structured blocking development feedback is preserved"
                if blocking_feedback
                else "explicit cancellation will be replayed only through full no-model validation"
                if explicitly_cancelled
                else "the expired candidate requires full no-model validation"
                if expired_at
                else "executor retained the candidate at deterministic validation; all checks must run again"
                if validation_stopped
                else "model output is complete and the worker must verify the retained candidate"
                if completed_turn
                else "source task has no preserved structured blocking development feedback"
            ),
        )
        workspace = run_root / "workspace"
        workspace_available = (workspace / ".git").is_dir()
        record(
            "candidate_workspace",
            workspace_available,
            (
                "candidate workspace is available"
                if workspace_available
                else "candidate workspace is unavailable"
            ),
        )
        changed_paths = (
            _preserved_candidate_changed_paths(run_root)
            if workspace_available
            else []
        )
        record(
            "candidate_changes",
            bool(changed_paths),
            (
                f"candidate contains {len(changed_paths)} changed path(s)"
                if changed_paths
                else "candidate contains no preserved changes"
            ),
        )

        assignment_path = run_root / "input" / "assignment.json"
        try:
            source_assignment = json.loads(assignment_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            source_assignment = {}
        assignment_available = isinstance(source_assignment, Mapping) and bool(
            source_assignment
        )
        record(
            "source_assignment",
            assignment_available,
            (
                "source assignment is available"
                if assignment_available
                else "source assignment is unavailable or invalid"
            ),
        )

        source_request = (
            dict(source_assignment.get("realize_request") or {})
            if assignment_available
            else {}
        )
        source_links = (
            dict(source_request.get("links") or {})
            if isinstance(source_request.get("links"), Mapping)
            else {}
        )
        durable_session_id = str(session.get("session_id") or "").strip()
        source_session_id = str(
            source_links.get("automation_session_id") or ""
        ).strip()
        persistent_lineage = bool(
            durable_session_id and source_session_id == durable_session_id
        )
        source_in_lineage = selected_from_history or persistent_lineage
        record(
            "source_task_lineage",
            source_in_lineage,
            (
                "source task belongs to the current task history"
                if selected_from_history
                else "source task belongs to the same durable Automation session"
                if persistent_lineage
                else "source task is not present in the Automation session lineage"
            ),
        )

        source_artifacts = (
            dict(source_request.get("artifacts") or {})
            if isinstance(source_request.get("artifacts"), Mapping)
            else {}
        )
        current_contract = _continuation_contract()
        source_contract = source_artifacts.get("continuation_contract")
        contract_matches = source_contract == current_contract
        record(
            "continuation_contract",
            contract_matches,
            (
                "source and current continuation contracts match exactly"
                if contract_matches
                else "source continuation contract differs from the current worker contract"
            ),
        )

        source_target = (
            dict(source_assignment.get("target") or {})
            if assignment_available
            else {}
        )
        expected_type = str(session.get("object_type") or "").strip().lower().rstrip("s")
        expected_id = str(session.get("object_id") or "").strip()
        target_matches = (
            str(source_target.get("type") or "").strip().lower().rstrip("s")
            == expected_type
            and str(source_target.get("id") or "").strip() == expected_id
        )
        record(
            "candidate_target",
            target_matches,
            (
                "candidate targets the current Automation object"
                if target_matches
                else "candidate targets a different Automation object"
            ),
        )

        source_snapshot = (
            dict((source_assignment.get("forge") or {}).get("source_snapshot") or {})
            if assignment_available
            else {}
        )
        snapshot_available = bool(str(source_snapshot.get("digest") or "").strip())
        record(
            "source_snapshot_identity",
            snapshot_available,
            (
                "source snapshot identity is present"
                if snapshot_available
                else "source snapshot identity is missing"
            ),
        )
        attachments = [
            dict(item)
            for item in source_snapshot.get("attachments") or []
            if isinstance(item, Mapping)
        ]
        source_attachment_names = {
            str(item.get("name") or "").strip() for item in attachments
        }
        current_attachments: dict[str, tuple[Path, str]] = {}
        if expected_type == "scenario" and expected_id:
            automation_snapshot = (
                self.state_dir
                / "builder"
                / "workflow_snapshots"
                / "scenario"
                / expected_id
                / "automation"
            )
            if automation_snapshot.is_dir():
                current_attachments["previous_automation"] = (
                    automation_snapshot,
                    f"scenarios/{expected_id}/.builder_previous_automation",
                )
            workspace_scenarios_root = (
                Path(self.workspace_service.scenarios_root)
                if self.workspace_service is not None
                and self.workspace_service.scenarios_root is not None
                else self.repo_root / ".adaos" / "workspace" / "scenarios"
            )
            current_publication = workspace_scenarios_root / expected_id
            if current_publication.is_dir():
                current_attachments["current_publication"] = (
                    current_publication,
                    f"scenarios/{expected_id}/.builder_current_publication",
                )
            # Earlier snapshots have no companion publication attachment to verify.
            if any(name.startswith("current_publication_cbs_") for name in source_attachment_names):
                current_attachments.update(self._installed_companion_contracts(
                    expected_id, self._session_companion_skill_ids(session),
                ))
        development_session_id = str(
            session.get("development_session_id") or ""
        ).strip()
        development_attachments_available = True
        development_attachment_error = ""
        if development_session_id and expected_type and expected_id:
            try:
                _, development_attachments = self._development_context(
                    development_session_id,
                    target_ref=f"{expected_type}:{expected_id}",
                )
                current_attachments.update(
                    {
                        str(name): (Path(path), str(target_path))
                        for name, path, target_path in development_attachments
                    }
                )
            except (FileNotFoundError, OSError, RuntimeError, ValueError) as exc:
                development_attachments_available = False
                development_attachment_error = str(exc)
        record(
            "development_snapshot_attachments",
            development_attachments_available,
            (
                "development attachment inputs are available"
                if development_attachments_available
                else development_attachment_error
                or "development attachment inputs are unavailable"
            ),
        )
        attachment_set_matches = source_attachment_names == set(current_attachments)
        record(
            "source_snapshot_attachment_set",
            attachment_set_matches,
            (
                "source snapshot attachment set matches current inputs"
                if attachment_set_matches
                else "source snapshot attachment set differs from current inputs"
            ),
        )
        for row in attachments:
            attachment_name = str(row.get("name") or "").strip()
            current_attachment = current_attachments.get(attachment_name)
            digest_matches = False
            digest_error = ""
            if current_attachment is not None:
                attachment_root, target_path = current_attachment
                if target_path == str(row.get("target_path") or "").strip():
                    try:
                        digest_matches = source_tree_digest(
                            attachment_root
                        ) == str(row.get("digest") or "").strip()
                    except (OSError, SourceSnapshotError) as exc:
                        digest_error = str(exc)
            record(
                f"source_attachment:{attachment_name or 'unknown'}",
                digest_matches,
                (
                    "current attachment matches the candidate source snapshot"
                    if digest_matches
                    else digest_error
                    or "current attachment differs from the candidate source snapshot"
                ),
            )
        artifact_rows = [
            dict(item)
            for item in source_snapshot.get("artifacts") or []
            if isinstance(item, Mapping)
        ]
        record(
            "source_snapshot_artifacts",
            bool(artifact_rows),
            (
                f"source snapshot declares {len(artifact_rows)} artifact(s)"
                if artifact_rows
                else "source snapshot declares no artifacts"
            ),
        )
        for row in artifact_rows:
            artifact_kind = str(row.get("kind") or "").strip().lower().rstrip("s")
            artifact_id = str(row.get("id") or "").strip()
            if artifact_kind == "skill":
                artifact_root = self.dev_skills_root / artifact_id
            elif artifact_kind == "scenario":
                artifact_root = self.dev_scenarios_root / artifact_id
            elif artifact_kind == "project":
                artifact_root = self.dev_skills_root.parent / "projects" / artifact_id
            else:
                artifact_root = Path()
            digest_matches = False
            digest_error = ""
            if artifact_kind in {"skill", "scenario", "project"} and artifact_id:
                try:
                    digest_matches = source_tree_digest(
                        artifact_root,
                        excluded_dirs=frozenset({"artifacts"}),
                    ) == str(row.get("activation_source_digest") or row.get("digest") or "").strip()
                except (OSError, SourceSnapshotError) as exc:
                    digest_error = str(exc)
            check_id = f"source_artifact:{artifact_kind or 'unknown'}:{artifact_id or 'unknown'}"
            record(
                check_id,
                digest_matches,
                (
                    "current DEV artifact matches the candidate source snapshot"
                    if digest_matches
                    else digest_error
                    or "current DEV artifact differs from the candidate source snapshot"
                ),
            )

        candidate_digest = ""
        if changed_paths and workspace_available:
            try:
                candidate_digest = selected_source_paths_digest(workspace, changed_paths)
            except (OSError, SourceSnapshotError):
                candidate_digest = ""
        record(
            "candidate_digest",
            bool(candidate_digest),
            (
                "candidate content digest was captured"
                if candidate_digest
                else "candidate content digest could not be captured"
            ),
        )

        checkpoint: dict[str, Any] | None = None
        if not blockers:
            checkpoint_seed = {
                "source_task_id": selected_task_id,
                "failure_id": failure_id or None,
                "cancellation_identity": cancellation_identity or None,
                "candidate_digest": candidate_digest,
                "source_snapshot_digest": source_snapshot.get("digest"),
                "continuation_contract": current_contract,
            }
            if expired_at:
                checkpoint_seed["source_expired_at"] = expired_at
            preflight_digest = "sha256:" + hashlib.sha256(
                json.dumps(
                    checkpoint_seed,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            checkpoint = {
                "schema": "adaos.builder.automation_continuation_checkpoint.v1",
                "mode": "validate_preserved_candidate",
                "model_policy": "forbid",
                "source_task_id": selected_task_id,
                "failure_id": failure_id or None,
                "cancellation_identity": cancellation_identity or None,
                "source_cancelled_at": source_cancelled_at or None,
                "trigger_failure_id": None,
                "reason": (
                    "operator_cancelled_revalidation"
                    if explicitly_cancelled
                    else "expired_validation_timeout"
                    if expired_at
                    else "deterministic_validation_failure"
                    if validation_stopped
                    else "terminal_outcome_recovered"
                    if completed_turn
                    else "manifest_scope_requalified_after_guard"
                    if manifest_scope_feedback
                    else "blocking_development_feedback"
                ),
                "source_changed_paths": changed_paths,
                "source_continuation_contract": source_contract,
                "candidate_digest": candidate_digest,
                "source_snapshot_digest": source_snapshot.get("digest"),
                "preflight_digest": preflight_digest,
                "continuation_contract": current_contract,
                "created_at": _now_iso(),
            }
            if expired_at:
                checkpoint["source_expired_at"] = expired_at
            if manifest_scope_feedback:
                checkpoint["allow_large_manifest_rewrite"] = True
        from adaos.services.builder.retained_work import plan_increment
        reuse_plan = plan_increment(base=None, candidate=None, current=None)
        if workspace_available and source_in_lineage and target_matches and expected_type == "scenario":
            # Read the original Git base, paid candidate and admitted DEV source
            # independently. This diagnostic never relaxes the checks above.
            try:
                baseline = subprocess.check_output(["git", "rev-list", "--max-parents=0", "HEAD"],
                    cwd=workspace, text=True, encoding="utf-8").splitlines()[-1]
                current_root = self.dev_scenarios_root / expected_id
                name = "semantic.webui.json" if (current_root / "semantic.webui.json").is_file() else "webui.json"
                relative = f"scenarios/{expected_id}/{name}"
                base = json.loads(subprocess.check_output(["git", "show", f"{baseline}:{relative}"],
                    cwd=workspace, encoding="utf-8", stderr=subprocess.DEVNULL))
                candidate = json.loads((workspace / relative).read_text(encoding="utf-8-sig"))
                current = json.loads((current_root / name).read_text(encoding="utf-8-sig"))
                old_change = dict(dict(source_artifacts.get("development_context") or {}).get("change") or {})
                new_change = dict(self._workflow().describe(expected_type, expected_id).get("change") or {})
                reuse_plan = plan_increment(base=base, candidate=candidate, current=current,
                    old_contract=source_contract, new_contract=current_contract,
                    old_obligations=old_change.get("issues"), new_obligations=new_change.get("issues"), scope=name)
            except (OSError, ValueError, IndexError, subprocess.SubprocessError, KeyError):
                pass  # Missing historical bytes remain explicit missing evidence.
        current_task = str(session.get("current_task_id") or "").strip()
        latest_failure = session.get("last_failure") or {}
        review_available = bool(checkpoint and (
            _retained_manifest_scope_guard(run_root, source_failure)
            or (current_task and current_task != selected_task_id and latest_failure.get("task_id") == current_task
                and _retained_restore_manifest_scope_guard(
                    Path(self.runs_root) / _safe_token(current_task), latest_failure, checkpoint,
                ))
        ))
        return {
            "schema": "adaos.builder.preserved_candidate_preflight.v1",
            "eligible": not blockers,
            "model_policy": "forbid",
            "source_task_id": selected_task_id,
            "manifest_scope_review_available": review_available,
            "checks": checks,
            "blockers": blockers,
            "checkpoint": checkpoint,
            "reuse_plan": reuse_plan,
        }

    def preflight_preserved_candidate(
        self,
        *,
        object_type: str,
        object_id: str,
        source_task_id: str | None = None,
    ) -> dict[str, Any]:
        """Report every known admission blocker without creating a task."""

        with _LOCK:
            session = self.get_session(object_type, object_id)
            if not session:
                raise ValueError("automation_session_not_found")
            admission = self._preserved_candidate_admission(
                session,
                source_task_id=source_task_id,
            )
            busy = str(session.get("status") or "").strip() in _ACTIVE_STATUSES
            if busy:
                admission["eligible"] = False
                admission["checks"].append(
                    {
                        "id": "automation_idle",
                        "status": "blocked",
                        "message": "Automation already has an active task",
                    }
                )
                admission["blockers"].append(
                    {
                        "code": "automation_idle",
                        "message": "Automation already has an active task",
                    }
                )
                admission["checkpoint"] = None
            return {
                "ok": True,
                "handled": True,
                "status": (
                    "preserved_candidate_ready"
                    if admission["eligible"]
                    else "preserved_candidate_blocked"
                ),
                "model_started": False,
                "session_id": session.get("session_id"),
                "iteration": int(session.get("iteration") or 0),
                "preflight": admission,
            }

    def _task_belongs_to_durable_session(
        self,
        session: Mapping[str, Any],
        task_id: str,
    ) -> bool:
        """Keep candidate lineage across a package replan for the same session.

        ``task_history`` is a convenience projection and can be replaced when a
        Dev Ticket package is requalified. The immutable assignment remains the
        authority: it must name the same durable Automation session and target.
        """

        task_id = str(task_id or "").strip()
        if not task_id:
            return False
        if task_id in {
            str(item).strip()
            for item in session.get("task_history") or []
            if str(item).strip()
        }:
            return True
        assignment_path = (
            Path(self.runs_root) / _safe_token(task_id) / "input" / "assignment.json"
        )
        try:
            assignment = json.loads(assignment_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return False
        request = (
            dict(assignment.get("realize_request") or {})
            if isinstance(assignment, Mapping)
            else {}
        )
        links = (
            dict(request.get("links") or {})
            if isinstance(request.get("links"), Mapping)
            else {}
        )
        target = (
            dict(assignment.get("target") or {})
            if isinstance(assignment, Mapping)
            else {}
        )
        return bool(
            str(session.get("session_id") or "").strip()
            and str(links.get("automation_session_id") or "").strip()
            == str(session.get("session_id") or "").strip()
            and str(target.get("type") or "").strip().lower().rstrip("s")
            == str(session.get("object_type") or "").strip().lower().rstrip("s")
            and str(target.get("id") or "").strip()
            == str(session.get("object_id") or "").strip()
        )

    def validation_retry_offer(self, session: Mapping[str, Any]) -> dict[str, Any] | None:
        """A bounded, exact candidate offer for the attended Repeat checks action.

        Only requested by the explicit diagnosis/review surface. The full
        preflight is deliberately not part of routine status polling.
        """
        from adaos.domain.development_validation import (
            MAX_PACKAGED_PYTEST_WALL_SECONDS, MAX_PRESERVED_PYTEST_WALL_SECONDS, preserved_test_wall_limit,
        )

        task_id = str(session.get("current_task_id") or "").strip()
        failure = session.get("last_failure") or {}
        failure_id = str(failure.get("failure_id") or "").strip()
        session_id = str(session.get("session_id") or "").strip()
        if (session.get("status") != "failed" or not task_id or not session_id or not failure_id
                or failure.get("task_id") != task_id):
            return None
        run = Path(self.runs_root) / _safe_token(task_id)
        timeout = retained_test_timeout_seconds(run)
        if not timeout or not _retained_validation_boundary(run, failure):
            return None
        wall = preserved_test_wall_limit(session.get("execution_budget"))
        next_timeout = min(max(timeout * 2, MAX_PACKAGED_PYTEST_WALL_SECONDS),
                           wall, MAX_PRESERVED_PYTEST_WALL_SECONDS)
        if next_timeout <= timeout:
            return None
        try:
            checked = self.preflight_preserved_candidate(object_type=session["object_type"],
                object_id=session["object_id"], source_task_id=task_id)
        except (KeyError, ValueError):
            return None
        admission = checked.get("preflight") or {}
        checkpoint = admission.get("checkpoint") or {}
        if (not admission.get("eligible") or checkpoint.get("model_policy") != "forbid"
                or checkpoint.get("source_task_id") != task_id or checkpoint.get("failure_id") != failure_id
                or checked.get("session_id") != session_id
                or checked.get("iteration") != int(session.get("iteration") or 0)):
            return None
        return {
            "schema": "adaos.builder.validation_retry_offer.v1", "model_policy": "forbid",
            "session_id": session_id, "iteration": checked["iteration"],
            "source_task_id": task_id, "failure_id": failure_id,
            "candidate_digest": checkpoint["candidate_digest"],
            "source_snapshot_digest": checkpoint["source_snapshot_digest"],
            "preflight_digest": checkpoint["preflight_digest"],
            "timeout_seconds": timeout, "next_timeout_seconds": next_timeout,
        }

    def validate_preserved_candidate(
        self,
        *,
        object_type: str,
        object_id: str,
        source_task_id: str | None = None,
        repair_brief: Mapping[str, Any] | None = None,
        validation_timeout_seconds: int | None = None,
        reviewed_manifest_preflight: str | None = None,
    ) -> dict[str, Any]:
        """Validate retained source, optionally applying exact guarded edits."""

        from adaos.domain.development_validation import (
            MAX_PACKAGED_PYTEST_WALL_SECONDS, MAX_PRESERVED_PYTEST_WALL_SECONDS, preserved_test_wall_limit,
        )
        if validation_timeout_seconds is not None:
            if (type(validation_timeout_seconds) is not int
                    or not 1 <= validation_timeout_seconds <= MAX_PRESERVED_PYTEST_WALL_SECONDS):
                raise ValueError("validation timeout is outside platform bounds")
        instruction = _PRESERVED_VALIDATION_INSTRUCTION
        if repair_brief is not None:
            encoded = json.dumps(dict(repair_brief), ensure_ascii=False)
            if (not _brief_is_bounded_dev_ticket_repair(encoded)
                    or _brief_deterministic_strategy(encoded) != "structured_edits"):
                raise ValueError("preserved candidate repair requires bounded structured edits")
            instruction = encoded

        with _LOCK:
            preflight = self.preflight_preserved_candidate(
                object_type=object_type,
                object_id=object_id,
                source_task_id=source_task_id,
            )
            admission = dict(preflight.get("preflight") or {})
            if admission.get("eligible") is not True:
                return preflight
            # Preflight proved exact source/lineage. Re-admit the already
            # approved component scopes through their normal source-bound
            # gates; a no-model successor must not silently lose UI authority.
            session = self.get_session(object_type, object_id) or {}
            checkpoint = dict(admission.get("checkpoint") or {})
            if reviewed_manifest_preflight is not None:
                if (admission.get("manifest_scope_review_available") is not True
                        or reviewed_manifest_preflight != checkpoint.get("preflight_digest")
                        or repair_brief is not None):
                    raise ValueError("Manifest scope review does not match the retained candidate")
                checkpoint.update(reason="manifest_scope_requalified_after_guard", allow_large_manifest_rewrite=True)
            wall = preserved_test_wall_limit(session.get("execution_budget"))
            if validation_timeout_seconds is None and wall and checkpoint.get("source_task_id"):
                run = Path(self.runs_root) / _safe_token(checkpoint["source_task_id"])
                prior = retained_test_timeout_seconds(run)
                if prior:
                    validation_timeout_seconds = min(max(prior * 2, MAX_PACKAGED_PYTEST_WALL_SECONDS),
                                                     wall, MAX_PRESERVED_PYTEST_WALL_SECONDS)
                elif suites := failed_revalidation_suites(run):
                    validation_timeout_seconds = min(max(suites.values()), wall, MAX_PRESERVED_PYTEST_WALL_SECONDS)
            if validation_timeout_seconds is not None:
                if not wall or validation_timeout_seconds > wall:
                    raise ValueError("validation timeout exceeds execution authority")
                checkpoint["validation_budget"] = {
                    "schema": "adaos.builder.validation_budget.v1",
                    "packaged_pytest_wall_seconds": validation_timeout_seconds,
                    "execution_max_wall_seconds": wall,
                    "source": "builder.operator_revalidation",
                }
            retained_scope = {}
            ui_scope = session.get("ui_change_authorization")
            if ui_scope:
                retained_scope["ui_change_authorization"] = {
                    key: ui_scope[key] for key in ("reason", "source_message_ids")}
            companion_scope = session.get("companion_manifest_authorization")
            if companion_scope:
                retained_scope["companion_manifest_changes"] = {
                    "skill_ids": list(companion_scope["sources"]),
                    **{key: companion_scope[key] for key in ("reason", "source_message_ids")}}
            result = self.submit_turn(
                text=instruction,
                object_type=object_type,
                object_id=object_id,
                expected_session_id=str(preflight.get("session_id") or ""),
                expected_iteration=int(preflight.get("iteration") or 0),
                _continuation_checkpoint_override=checkpoint,
                **retained_scope,
            )
            result["preflight"] = admission
            result["model_policy"] = "forbid"
            return result

    def _refresh_followup_cbs_compilation(
        self,
        session: dict[str, Any],
        *,
        prototype: Mapping[str, Any],
    ) -> None:
        """Keep a reused Automation session bound to the current acceptance.

        Automation sessions outlive individual Prototype revisions.  A
        follow-up used to retain the CBS compilation captured when the session
        was first created, so Trial admission compared the current immutable
        acceptance with stale semantic evidence and failed after packaging.
        Refreshing the package-neutral compilation here preserves the
        optimistic registry boundary while keeping Trial admission exact.
        """

        if str(session.get("object_type") or "").strip().lower().rstrip("s") != (
            "scenario"
        ):
            return
        acceptance = (
            prototype.get("acceptance")
            if isinstance(prototype.get("acceptance"), Mapping)
            else None
        )
        if not isinstance(acceptance, Mapping) or acceptance.get("schema") != (
            "adaos.builder.prototype_acceptance.v1"
        ):
            return

        from adaos.services.applications.cbs import ApplicationCBSService
        from adaos.services.builder.cbs import compile_prototype_cbs

        compiled = compile_prototype_cbs(acceptance)
        service = ApplicationCBSService(self.state_dir)
        previous = service.inspect(str(compiled.get("application_ref") or ""))
        previous_digest = (
            str(previous.get("compilation_digest") or "")
            if isinstance(previous, Mapping)
            else None
        )
        if previous_digest == str(compiled.get("compilation_digest") or ""):
            registered = compiled
        else:
            registered = service.register(
                compiled,
                expected_previous_digest=previous_digest,
            )
        session["cbs_compilation"] = copy.deepcopy(registered)
        session["prototype_acceptance"] = copy.deepcopy(dict(acceptance))

    def _refresh_followup_prototype_acceptance(
        self,
        session: dict[str, Any],
        *,
        workflow: Mapping[str, Any],
    ) -> None:
        """Expose the current accepted Prototype before continuation admission."""

        if str(session.get("object_type") or "").strip().lower().rstrip("s") != (
            "scenario"
        ):
            return
        governed = (
            workflow.get("governed")
            if isinstance(workflow.get("governed"), Mapping)
            else {}
        )
        if (
            str(workflow.get("active_phase") or "").strip() != "prototype"
            or str(governed.get("state") or "").strip() != "automation_ready"
        ):
            return
        prototype = (
            workflow.get("prototype")
            if isinstance(workflow.get("prototype"), Mapping)
            else {}
        )
        acceptance = (
            prototype.get("acceptance")
            if isinstance(prototype.get("acceptance"), Mapping)
            else None
        )
        if isinstance(acceptance, Mapping) and acceptance.get("schema") == (
            "adaos.builder.prototype_acceptance.v1"
        ):
            session["prototype_acceptance"] = copy.deepcopy(dict(acceptance))

    def _admit_followup_ui_change(self, session: Mapping[str, Any], value: Mapping[str, Any]) -> dict[str, Any]:
        """Bind explicit UI authority without accepting/replacing a working Prototype."""
        from .ui_change_authorization import admit_ui_change, webui_source_revision
        if session.get("object_type") == "scenario":
            scenario_id = str(session["object_id"])
            revision = str(dict(session.get("prototype_acceptance") or {}).get("revision") or "")
            if not revision:
                revision = webui_source_revision((self.dev_scenarios_root / scenario_id / "webui.json").read_bytes())
            return admit_ui_change(value, project_id=scenario_id, prototype_revision=revision)
        project_ref = str(session.get("project_ref") or "")
        if session.get("object_type") != "skill" or not project_ref.startswith("project:"):
            raise ValueError("UI change authorization requires an owned application scenario")
        scenarios = self._resolve_project_application_scenario_ids(
            project_id=project_ref.split(":", 1)[1], component_ref=f"skill:{session['object_id']}")
        if len(scenarios) != 1:
            raise ValueError("UI change authorization requires one unambiguous owned application scenario")
        path = self.dev_scenarios_root / scenarios[0] / "webui.json"
        # This is a source-bound technical correction, not an invented acceptance
        # of the application's separate, possibly unfinished Prototype.
        revision = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        return admit_ui_change(value, project_id=scenarios[0], prototype_revision=revision)

    def _admit_companion_manifest_changes(self, session: Mapping[str, Any], value: Mapping[str, Any]) -> dict[str, Any]:
        """Explicit component maintenance scope, distinct from UI/design authority."""
        if (not isinstance(value, Mapping) or set(value) != {"skill_ids", "reason", "source_message_ids"}
                or not isinstance(value["reason"], str) or not value["reason"].strip()
                or len(value["reason"]) > 4000 or not isinstance(value["skill_ids"], list)
                or not 1 <= len(value["skill_ids"]) <= 16
                or not isinstance(value["source_message_ids"], list) or not 1 <= len(value["source_message_ids"]) <= 20
                or any(not isinstance(ref, str) or not ref.strip() or len(ref) > 300 for ref in value["source_message_ids"])):
            raise ValueError("companion manifest change requires bounded explicit component scope and source evidence")
        project_ref = str(session.get("project_ref") or "")
        if session.get("object_type") != "skill" or not project_ref.startswith("project:"):
            raise ValueError("companion manifest change requires an owned skill application")
        owned = self._resolve_companion_skill_ids("scenario", project_ref.split(":", 1)[1], project_ref=project_ref)
        requested = value["skill_ids"]
        if session["object_id"] not in owned or any(not isinstance(item, str) or item not in owned or item == session["object_id"] for item in requested):
            raise ValueError("companion manifest change is outside the owned mutable application")
        sources = {}
        for skill_id in sorted(set(requested)):
            path = self.dev_skills_root / skill_id / "skill.yaml"
            sources[skill_id] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        return {"schema": "adaos.builder.companion_manifest_authorization.v1", "project_ref": project_ref,
                "sources": sources, "reason": value["reason"].strip(), "source_message_ids": list(dict.fromkeys(value["source_message_ids"]))}

    def submit_turn(
        self,
        *,
        text: str,
        object_type: str | None = None,
        object_id: str | None = None,
        webspace_id: str | None = None,
        conversation_id: str | None = None,
        workflow_transition: str | None = None,
        development_session_id: str | None = None,
        execution_budget: Mapping[str, Any] | None = None,
        expected_session_id: str | None = None,
        expected_iteration: int | None = None,
        agent_profile: Mapping[str, Any] | None = None,
        clarification_response: Mapping[str, Any] | None = None,
        ui_change_authorization: Mapping[str, Any] | None = None,
        companion_manifest_changes: Mapping[str, Any] | None = None,
        _continuation_checkpoint_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        instruction = str(text or "").strip()
        if not instruction:
            raise ValueError("automation chat text is required")
        _reject_transport_corruption(instruction, field="automation chat text")
        payload = _brief_payload(instruction)
        hints = payload.get("repair_hints") or {}
        if isinstance(hints, Mapping) and hints.get("structured_edits"):
            from .structured_edits import validate_structured_edit_set
            validate_structured_edit_set(hints["structured_edits"], allowed_paths=hints.get("target_files") or [])
        with _LOCK:
            session = (
                self.get_session(str(object_type), str(object_id))
                if object_type and object_id
                else self.find_active_session(webspace_id=webspace_id)
            )
            if not session:
                return {
                    "ok": False,
                    "handled": False,
                    "error": "automation_session_not_found",
                }
            if instruction.split(maxsplit=1)[0].casefold() == "/note":
                if len(instruction.split(maxsplit=1)) != 2:
                    raise ValueError("automation note text is required")
                if expected_session_id is not None or expected_iteration is not None:
                    if (
                        not expected_session_id
                        or type(expected_iteration) is not int
                        or session.get("session_id") != expected_session_id
                        or int(session.get("iteration") or 0) != expected_iteration
                    ):
                        raise ValueError("Automation note does not match the expected session iteration")
                # The calling chat surface retains the turn. Never refresh,
                # resume clarification, replace a brief or invalidate delivery.
                return {
                    "ok": True,
                    "handled": True,
                    "status": "automation_note_recorded",
                    "message": "Заметка принята без запуска новой итерации.",
                    "session_id": session.get("session_id"),
                    "iteration": session.get("iteration"),
                    "model_calls": 0,
                    "automation": self.project_session(session),
                }
            incoming = str(conversation_id or "").strip()
            if incoming and (not session.get("conversation_id") or session.get("conversation_binding_source") == "generated_builder_topic"):
                session["conversation_id"] = incoming
                session["conversation_binding_source"] = "explicit_ingress"
                self._save_session(session, emit_projection=False)
            session = self.refresh_session(session)
            resume_only = bool(re.fullmatch(
                r"(?:продолжи(?:ть)?|продолжай|возобнови(?:ть)?|возобновляй|resume|continue|retry)(?:\s+(?:работу|выполнение|automation))?[.!]?",
                instruction, re.IGNORECASE))
            retained_result = ((session.get("task") or {}).get("status") == "completed" and bool(session.get("last_result")))
            interrupted_finalizer = bool(
                resume_only and session.get('status') == 'commit_ready' and retained_result
                and session.get('current_task_id')
                and session.get('finalizing_task_id') == session['current_task_id']
                and (session.get('task') or {}).get('task_id') == session['current_task_id']
                and not self._detached_worker_is_active(str(session.get('session_id') or '')))
            if (resume_only and (interrupted_finalizer or session.get("status") == "failed"
                and (retained_result or (session.get("last_failure") or {}).get("failure_class") == "environment_interruption"))):
                if expected_session_id is not None or expected_iteration is not None:
                    if (session.get("session_id") != expected_session_id
                        or type(expected_iteration) is not int or session.get("iteration") != expected_iteration):
                        raise ValueError("Automation follow-up does not match the expected session iteration")
                if (session.get("last_failure") or {}).get("failure_class") == "environment_interruption":
                    return self.retry_failed(object_type=str(session["object_type"]), object_id=str(session["object_id"]),
                                             webspace_id=webspace_id or "desktop", conversation_id=conversation_id)
                if (session.get("last_failure") or {}).get("stage") == "forge_checkpoint":
                    recovered = self.reconcile_checkpoint(object_type=str(session["object_type"]), object_id=str(session["object_id"]))
                    recovered.update(resumed_exact_checkpoint=True, model_started=False)
                    return recovered
                # Older checkpoints may predate cause-aware classification.
                # The recovery owner still verifies the retained task and gates.
                recovered = self.recover_validated_result(object_type=str(session["object_type"]), object_id=str(session["object_id"]))
                recovered.update(resumed_exact_checkpoint=True, model_started=False)
                return recovered
            if session.get("status") == "commit_ready":
                # A retained finalizer owns this iteration even when it cannot
                # be recovered. Do not refresh acceptance or admit a new turn.
                if expected_session_id is not None or expected_iteration is not None:
                    if (session.get("session_id") != expected_session_id
                        or type(expected_iteration) is not int or session.get("iteration") != expected_iteration):
                        raise ValueError("Automation follow-up does not match the expected session iteration")
                return {"ok": True, "handled": True, "status": "automation_busy",
                        "session": session, "automation": self.project_session(session)}
            transition_token = str(workflow_transition or "").strip() or None
            workflow_before: Mapping[str, Any] = {}
            if transition_token != "return_to_prototype":
                workflow_before = self._workflow().describe(
                    str(session.get("object_type") or ""),
                    str(session.get("object_id") or ""),
                )
                self._refresh_followup_prototype_acceptance(
                    session,
                    workflow=workflow_before,
                )
            if ui_change_authorization is not None:
                session['ui_change_authorization'] = self._admit_followup_ui_change(session, ui_change_authorization)
            elif (instruction != _UNCHANGED_RETRY_INSTRUCTION
                  and not isinstance(session.get('pending_browser_feedback'), Mapping)):
                session.pop('ui_change_authorization', None)
            if companion_manifest_changes is not None:
                session['companion_manifest_authorization'] = self._admit_companion_manifest_changes(session, companion_manifest_changes)
                session['companion_skill_ids'] = list(dict.fromkeys([
                    *self._session_companion_skill_ids(session),
                    *session['companion_manifest_authorization']['sources']]))
            elif instruction not in {_UNCHANGED_RETRY_INSTRUCTION, _PRESERVED_VALIDATION_INSTRUCTION}:
                session.pop('companion_manifest_authorization', None)
            previous_failure = (
                dict(session.get("last_failure") or {})
                if isinstance(session.get("last_failure"), Mapping)
                else {}
            )
            feedback_retry_brief = ""
            if (
                str(session.get("status") or "").strip() == "failed"
                and str(previous_failure.get("stage") or "").strip()
                == "development_feedback"
                and not _brief_deterministic_strategy(instruction)
                and not (instruction == session.get("implementation_brief")
                         and _brief_is_bounded_dev_ticket_repair(instruction))
                and self._task_matches_current_prototype_acceptance(
                    session,
                    str(session.get("current_task_id") or ""),
                )
            ):
                # A development-feedback turn that produced no admitted
                # candidate is a continuation of the same implementation
                # decision, not a replacement brief.  Preserve the exact
                # failed execution brief while applying the new chat text as
                # a delta; otherwise a short "resume after context repair"
                # instruction silently drops the requirements that caused the
                # feedback in the first place.
                feedback_retry_brief = str(
                    session.get("last_execution_brief") or ""
                ).strip()
            clarification_source = None
            clarification_input = None
            needs_input = (session.get("last_failure") or {}).get(
                "failure_class"
            ) == "user_input_required"
            if needs_input or clarification_response:
                from adaos.services.builder.clarification import (
                    BuilderClarificationService,
                )

                if not clarification_response:
                    raise ValueError(
                        "Answer the current clarification questions and explicitly continue Automation"
                    )
                clarification_service = BuilderClarificationService(self.state_dir)
                clarification_input = clarification_service.resume_input(
                    session, **dict(clarification_response)
                )
                clarification_source = copy.deepcopy(session)
                instruction = clarification_input["text"]
            if expected_session_id is not None or expected_iteration is not None:
                if (
                    not expected_session_id
                    or type(expected_iteration) is not int
                    or expected_iteration < 0
                    or session.get("session_id") != expected_session_id
                    or int(session.get("iteration") or 0) != expected_iteration
                ):
                    raise ValueError(
                        "Automation follow-up does not match the expected session iteration"
                    )
            incoming_conversation_id = str(conversation_id or "").strip()
            if (
                incoming_conversation_id
                and not str(session.get("conversation_id") or "").strip()
            ):
                session["conversation_id"] = incoming_conversation_id
                session["updated_at"] = _now_iso()
                self._save_session(session)
            if session.get("status") == "completed":
                session = self._notify_completed_session(session)
            if session.get("status") in {
                "queued",
                "assigned",
                "workspace_preparing",
                "in_progress",
                "tests_running",
                "commit_ready",
            }:
                return {
                    "ok": True,
                    "handled": True,
                    "status": "automation_busy",
                    "message": "Локальный Codex ещё выполняет предыдущую итерацию. Дождитесь завершения и отправьте уточнение повторно.",
                    "session": session,
                    "automation": self.project_session(session),
                }
            # A newly qualified deterministic repair supersedes a preserved
            # candidate from an earlier model-budget failure. Reusing that
            # candidate would validate stale source and skip the exact edits.
            if _continuation_checkpoint_override is not None:
                continuation_checkpoint = dict(_continuation_checkpoint_override)
                source_task_id = str(
                    continuation_checkpoint.get("source_task_id") or ""
                ).strip()
                if (
                    continuation_checkpoint.get("mode")
                    != "validate_preserved_candidate"
                    or continuation_checkpoint.get("model_policy") != "forbid"
                    or not source_task_id
                    or not self._task_belongs_to_durable_session(
                        session, source_task_id
                    )
                ):
                    raise ValueError(
                        "preserved candidate checkpoint failed internal admission"
                    )
            elif _brief_deterministic_strategy(instruction):
                continuation_checkpoint = None
            else:
                continuation_checkpoint = self._qualified_continuation_checkpoint(
                    session
                )
            continuation_checkpoint = _checkpoint_for_ui_delta(
                continuation_checkpoint, explicit_ui_delta=ui_change_authorization is not None)
            if continuation_checkpoint:
                session["pending_continuation_checkpoint"] = continuation_checkpoint
            else:
                session.pop("pending_continuation_checkpoint", None)
            development_session_rebound = self._rebind_development_session(
                session,
                development_session_id=str(development_session_id or ""),
            )
            canonical_change_rebound = False
            if transition_token == "return_to_prototype" and execution_budget is None:
                execution_budget = _prototype_execution_budget(None)
            if execution_budget is None and _is_legacy_prototype_token_cap(
                session.get("execution_budget")
            ):
                # Existing Prototype sessions must not retain the old 24k usable
                # prompt window or aggregate Codex spend caps after the platform
                # default is relaxed. Explicit owner-authored budgets have a
                # different source/value tuple and remain authoritative.
                execution_budget = _prototype_execution_budget(None)
            if execution_budget is None and not (
                isinstance(session.get("execution_budget"), Mapping)
                and session.get("execution_budget")
            ):
                # Sessions created before execution budgets became mandatory must
                # not silently fall back to the executor's small legacy limits on
                # their first chat-driven continuation.
                execution_budget = _prototype_execution_budget(None)
            if isinstance(execution_budget, Mapping):
                previous_budget = (
                    dict(session.get("execution_budget"))
                    if isinstance(session.get("execution_budget"), Mapping)
                    else {}
                )
                next_budget = _continuation_execution_budget(execution_budget, session)
                history = [
                    dict(item)
                    for item in session.get("execution_budget_history") or []
                    if isinstance(item, Mapping)
                ]
                if previous_budget:
                    history.append(
                        {
                            **previous_budget,
                            "replaced_at": _now_iso(),
                            "replaced_by_iteration": int(session.get("iteration") or 0)
                            + 1,
                        }
                    )
                session["execution_budget_history"] = history[-20:]
                session["execution_budget"] = next_budget
            starts_automation = False
            if transition_token != "return_to_prototype":
                governed = (
                    workflow_before.get("governed")
                    if isinstance(workflow_before.get("governed"), Mapping)
                    else {}
                )
                governed_state = str(governed.get("state") or "").strip()
                active_phase = str(workflow_before.get("active_phase") or "").strip()
                starts_automation = (
                    active_phase == "prototype"
                    and governed_state == "automation_ready"
                )
                if governed_state in {
                    "trial_ready",
                    "trial_review",
                    "publication_ready",
                }:
                    delivery = (
                        workflow_before.get("delivery")
                        if isinstance(workflow_before.get("delivery"), Mapping)
                        else {}
                    )
                    workflow_before = self._workflow().transition(
                        str(session.get("object_type") or ""),
                        str(session.get("object_id") or ""),
                        "candidate_stale",
                        actor="builder.automation",
                        reason="a reviewed Automation correction supersedes the current checkpoint or trial",
                        metadata={
                            "confirmed": True,
                            "candidate_id": str(delivery.get("candidate_id") or ""),
                            "rebase_plan": {
                                "stale_reason": "automation_iteration_requested",
                                "source_change_id": session.get("change_id"),
                            },
                        },
                    )["workflow"]
                    governed = (
                        workflow_before.get("governed")
                        if isinstance(workflow_before.get("governed"), Mapping)
                        else {}
                    )
                    governed_state = str(governed.get("state") or "").strip()
                if governed_state and governed_state not in {
                    "automation_ready",
                    "automation_waiting",
                    "verification",
                }:
                    raise ValueError(
                        f"Automation iteration is unavailable from governed state {governed_state}"
                    )
                active_change_set = (
                    workflow_before.get("change_set")
                    if isinstance(workflow_before.get("change_set"), Mapping)
                    else {}
                )
                active_change_set_id = str(
                    active_change_set.get("change_set_id") or ""
                ).strip()
                session_change_set_id = str(session.get("change_set_id") or "").strip()
                if (
                    active_change_set_id
                    and active_change_set_id != session_change_set_id
                ):
                    # Automation sessions are durable per project, while Builder
                    # Changes are deliberately short-lived review envelopes.  A
                    # terminal session may therefore be reused for an approved
                    # successor Change.  Rebind explicitly before the context
                    # packet is built and retain the previous binding as lineage;
                    # _submit still verifies the freshly built packet against the
                    # new canonical Change, so this does not weaken admission.
                    if str(active_change_set.get("gate") or "") != "automation":
                        raise ValueError(
                            "the active Builder change set must pass its Prototype "
                            "approval gate before an Automation iteration starts"
                        )
                    if str(active_change_set.get("status") or "") in {
                        "published",
                        "rejected",
                        "superseded",
                    }:
                        raise ValueError(
                            "a terminal Builder change set cannot own an Automation iteration"
                        )
                    if session_change_set_id:
                        history = [
                            str(item).strip()
                            for item in session.get("change_set_history") or []
                            if str(item).strip()
                        ]
                        if session_change_set_id not in history:
                            history.append(session_change_set_id)
                        session["change_set_history"] = history[-50:]
                    session["change_set_id"] = active_change_set_id
                    session["canonical_change_id"] = active_change_set_id
                    canonical_change_rebound = True
                    session["browser_feedback_repair_count"] = 0
                    session.pop("pending_browser_feedback", None)
                    session.pop("context_packet_digest", None)
                prototype_before = (
                    workflow_before.get("prototype")
                    if isinstance(workflow_before.get("prototype"), Mapping)
                    else {}
                )
                self._refresh_followup_cbs_compilation(
                    session,
                    prototype=prototype_before,
                )
                if starts_automation and bool(
                    prototype_before.get("acceptance_required")
                ):
                    # Admission must happen before the session iteration and
                    # factory task are created. A rejected Prototype handoff
                    # must not leave a durable queued task with no matching
                    # workflow transition.
                    session["prototype_acceptance"] = (
                        self._workflow().require_current_prototype_acceptance(
                            str(session.get("object_type") or ""),
                            str(session.get("object_id") or ""),
                        )
                    )
                elif starts_automation and canonical_change_rebound:
                    # Optional Prototype acceptance is represented by absence,
                    # never by carrying the immutable receipt of the previous
                    # Change into the successor task.
                    session.pop("prototype_acceptance", None)
                if starts_automation and canonical_change_rebound:
                    session["source_prototype_version"] = self._project_prototype_ref(
                        str(session.get("object_type") or ""),
                        str(session.get("object_id") or ""),
                    )
            if agent_profile is not None:
                from adaos.services.codex_profiles import normalize_codex_profile

                next_profile = normalize_codex_profile(agent_profile)
                if next_profile != session.get("agent_profile"):
                    history = list(session.get("agent_profile_history") or [])
                    history.append(
                        {
                            "iteration": int(session.get("iteration") or 0),
                            "task_id": session.get("current_task_id"),
                            "profile": copy.deepcopy(session.get("agent_profile")),
                            "replaced_at": _now_iso(),
                        }
                    )
                    session["agent_profile_history"] = history[-50:]
                    session["agent_profile"] = next_profile
            if session.get('status') == 'completed':
                # A newly admitted user increment has its own bounded repair
                # episode. Keep the predecessor's expense/history, but do not
                # spend its already consumed repair allowance a second time.
                previous_repairs = int(session.get('browser_feedback_repair_count') or 0)
                if previous_repairs:
                    history = list(session.get('browser_feedback_repair_episodes') or [])
                    history.append({'task_id': session.get('current_task_id'),
                                    'repair_count': previous_repairs, 'ended_at': _now_iso()})
                    session['browser_feedback_repair_episodes'] = history[-50:]
                session['browser_feedback_repair_count'] = 0
                session.pop('pending_browser_feedback', None)
            session["iteration"] = int(session.get("iteration") or 0) + 1
            changed_at = _now_iso()
            previous_change_id = str(session.get("change_id") or "").strip()
            if previous_change_id:
                session.setdefault("change_history", []).append(previous_change_id)
            session["change_id"] = self._change_id(
                session_id=str(session.get("session_id") or ""),
                iteration=int(session["iteration"]),
                seed=clarification_input["response_id"]
                if clarification_input
                else changed_at,
            )
            if clarification_input:
                session["clarification_continuation"] = {
                    key: value
                    for key, value in clarification_input.items()
                    if key != "text"
                }
            else:
                session.pop("clarification_continuation", None)
            session.setdefault("turns", []).append(
                {
                    "iteration": session["iteration"],
                    "text": instruction,
                    "created_at": changed_at,
                }
            )
            if transition_token == "return_to_prototype":
                workflow_before = self._workflow().describe(
                    str(session.get("object_type") or ""),
                    str(session.get("object_id") or ""),
                )
                capabilities = (
                    workflow_before.get("capabilities")
                    if isinstance(workflow_before.get("capabilities"), Mapping)
                    else {}
                )
                if not bool(capabilities.get("can_return_to_prototype")):
                    raise ValueError(
                        "return to Prototype requires the current completed Automation result"
                    )
            if transition_token:
                session["pending_workflow_transition"] = transition_token
            elif instruction != _UNCHANGED_RETRY_INSTRUCTION:
                # A failed/cancelled derivation can be rehydrated from its task
                # artifacts. A new ordinary instruction is a new Runtime turn,
                # not an implicit retry of that old workflow operation.
                session.pop("pending_workflow_transition", None)
            previous_readiness = session.get("completion_readiness")
            if isinstance(previous_readiness, Mapping):
                history = [
                    dict(item)
                    for item in session.get("completion_history") or []
                    if isinstance(item, Mapping)
                ]
                history.append(
                    {
                        "task_id": str(session.get("current_task_id") or "").strip()
                        or None,
                        "iteration": max(0, int(session.get("iteration") or 1) - 1),
                        **dict(previous_readiness),
                    }
                )
                session["completion_history"] = history[-20:]
            current_usage = session.get("codex_usage_accounting")
            if isinstance(current_usage, Mapping):
                self._retain_codex_usage_receipt(session, current_usage)
            for stale_key in (
                "completion_readiness",
                "completion_notified_task_id",
                "completion_notified_at",
                "finalizing_task_id",
                "finalization_started_at",
                "last_result",
                "last_failure",
                "local_run",
                "progress",
                "task",
                "codex_usage_accounting",
                "clarification",
            ):
                session.pop(stale_key, None)
            portable_cbs_artifacts = self._ensure_portable_cbs_dependencies(
                kind=str(session["object_type"]),
                project_id=str(session["object_id"]),
                links=dict(session.get("links") or {}),
                cbs_compilation=(
                    session.get("cbs_compilation")
                    if isinstance(session.get("cbs_compilation"), Mapping)
                    else None
                ),
            )
            provider_artifacts = self._ensure_resource_provider_companion(
                kind=str(session["object_type"]),
                project_id=str(session["object_id"]),
                links=dict(session.get("links") or {}),
                prototype_acceptance=session.get("prototype_acceptance"),
                known_companion_skill_ids=self._session_companion_skill_ids(session),
            )
            session.setdefault("created_artifacts", []).extend(
                [*portable_cbs_artifacts, *provider_artifacts]
            )
            self._refresh_session_companion_skill_ids(session)
            incoming_host = str(webspace_id or "").strip()
            previous_host = str(session.get("webspace_id") or "desktop").strip()
            if incoming_host and incoming_host != previous_host:
                # A project session survives its originating Builder host. An
                # admitted successor turn must capture and deliver to its actual
                # ingress, rather than replacing an older host's pinned Preview.
                history = list(session.get("ingress_history") or [])
                history.append({
                    "webspace_id": previous_host,
                    "conversation_id": session.get("conversation_id"),
                    "task_id": session.get("current_task_id"),
                    "rebound_at": changed_at,
                })
                session["ingress_history"] = history[-20:]
                session["webspace_id"] = incoming_host
                if incoming:
                    session["conversation_id"] = incoming
                    session["conversation_binding_source"] = "explicit_ingress"
            self._capture_preview_binding(session)
            submitted = self._submit(
                session,
                iteration_instruction=instruction,
                canonical_brief_authority=development_session_rebound,
                canonical_change_authority=(
                    canonical_change_rebound
                    or instruction == _UNCHANGED_RETRY_INSTRUCTION
                    or isinstance(session.get("pending_browser_feedback"), Mapping)
                ),
                execution_brief_override=(
                    _retained_retry_brief(session, continuation_checkpoint)
                    if instruction == _UNCHANGED_RETRY_INSTRUCTION
                    else feedback_retry_brief or None
                ),
            )
            if continuation_checkpoint:
                history = [
                    dict(item)
                    for item in session.get("continuation_history") or []
                    if isinstance(item, Mapping)
                ]
                history.append(
                    {
                        **continuation_checkpoint,
                        "replaced_task_id": session.get("current_task_id"),
                        "builder_package_id": (session.get("links") or {}).get("builder_package_id"),
                        "resumed_by_task_id": submitted["task"]["task_id"],
                    }
                )
                session["continuation_history"] = history[-20:]
            session.pop("pending_continuation_checkpoint", None)
            session["status"] = "queued"
            session["current_task_id"] = submitted["task"]["task_id"]
            session.setdefault("task_history", []).append(session["current_task_id"])
            session["updated_at"] = _now_iso()
            self._save_session(session)
            if clarification_source is not None:
                clarification_service.complete(
                    clarification_source,
                    interaction_id=clarification_response["interaction_id"],
                    expected_generation=clarification_response["expected_generation"],
                    continuation_task_id=session["current_task_id"],
                )
            if transition_token == "return_to_prototype":
                self._workflow().transition(
                    str(session.get("object_type") or ""),
                    str(session.get("object_id") or ""),
                    "request_return_to_prototype",
                    actor="builder.automation",
                    reason="Automation result is being adapted into a safe prototype",
                    metadata={
                        "confirmed": True,
                        "task_id": session.get("current_task_id"),
                        "change_id": session.get("change_id"),
                        "run_id": session.get("change_id"),
                        "context_packet_digest": session.get("context_packet_digest"),
                    },
                )
            else:
                self._workflow().transition(
                    str(session.get("object_type") or ""),
                    str(session.get("object_id") or ""),
                    (
                        "automation_started"
                        if starts_automation
                        else "automation_iteration_started"
                    ),
                    actor="builder.automation",
                    reason=(
                        "a new Automation was queued from the accepted Prototype"
                        if starts_automation
                        else "a new Automation iteration was queued"
                    ),
                    metadata={
                        "confirmed": True,
                        "task_id": session.get("current_task_id"),
                        "change_id": session.get("change_id"),
                        "run_id": session.get("change_id"),
                        "context_packet_digest": session.get("context_packet_digest"),
                    },
                )
        session = self._notify_started_session(session)
        self._launch_worker(session["session_id"])
        return {
            "ok": True,
            "handled": True,
            "status": "automation_queued",
            "message": f"Локальный Codex принял итерацию {session['iteration']}: {instruction}",
            "session": session,
            "task": submitted["task"],
            "automation": self.project_session(session),
        }

    def _clarification_matches_change(self, session: Mapping[str, Any]) -> bool:
        workflow = self._workflow().describe(
            session["object_type"], session["object_id"]
        )
        change = workflow.get("change_set") or {}
        return bool(
            change.get("change_set_id")
            and change["change_set_id"]
            == (session.get("canonical_change_id") or session.get("change_set_id"))
            and change.get("status") not in {"published", "rejected", "superseded"}
        )

    def clarification_state(
        self, *, object_type: str, object_id: str
    ) -> dict[str, Any]:
        from adaos.services.builder.clarification import BuilderClarificationService

        # Clarification is exceptional state.  The compact projection is
        # written together with every durable session checkpoint and already
        # carries the exact ``waiting_for_input`` decision.  Do not hydrate a
        # potentially very large historical session and Skill Factory task on
        # the overwhelmingly common negative read path: that made every
        # completed Builder workbench wait on the complete factory ledger.
        compact = self._read_compact_status(object_type, object_id)
        compact_automation = (
            compact.get("automation")
            if isinstance(compact, Mapping)
            and isinstance(compact.get("automation"), Mapping)
            else {}
        )
        if compact_automation and not bool(
            compact_automation.get("waiting_for_input")
        ):
            return {"pending": False, "questions": [], "can_resume": False}

        with _LOCK:
            session = self.get_session(object_type, object_id)
            if not session:
                return {"pending": False, "questions": [], "can_resume": False}
            session = self.refresh_session(session)
            if (session.get("last_failure") or {}).get(
                "failure_class"
            ) != "user_input_required" or not self._clarification_matches_change(
                session
            ):
                return {"pending": False, "questions": [], "can_resume": False}
            return {
                "pending": True,
                **BuilderClarificationService(self.state_dir).project(session),
            }

    def answer_clarification(
        self, *, object_type: str, object_id: str, **answer
    ) -> dict[str, Any]:
        from adaos.services.builder.clarification import BuilderClarificationService

        with _LOCK:
            session = self.get_session(object_type, object_id)
            if not session:
                raise ValueError("automation_session_not_found")
            session = self.refresh_session(session)
            if not self._clarification_matches_change(session):
                raise ValueError("Clarification belongs to another or closed Change")
            result = BuilderClarificationService(self.state_dir).answer(
                session, **answer
            )
            return {"ok": True, "clarification": result}

    def resume_clarification(
        self,
        *,
        object_type: str,
        object_id: str,
        interaction_id: str,
        expected_generation: int,
        confirmed: bool,
    ) -> dict[str, Any]:
        from adaos.services import conversation_store
        from adaos.services.artifact_pipeline.storage import mutation_lock
        from adaos.services.policy.caller import current_caller

        token = hashlib.sha256(interaction_id.encode("utf-8")).hexdigest()
        with (
            _LOCK,
            mutation_lock(
                self.state_dir / "builder/clarifications" / (token + ".resume.lock")
            ),
        ):
            session = self.get_session(object_type, object_id)
            record = conversation_store.get_interaction(interaction_id)
            caller = current_caller()
            if not record or caller is None or caller.ref() != record["owner"]:
                raise PermissionError("Clarification requires its verified owner")
            if not session or confirmed is not True:
                raise ValueError(
                    "Current Automation and explicit continuation consent are required"
                )
            if not self._clarification_matches_change(session):
                raise ValueError("Clarification belongs to another or closed Change")
            binding = record["metadata"].get("binding") or {}
            if (
                binding.get("object_type"),
                binding.get("object_id"),
                binding.get("change_id"),
            ) != (
                session.get("object_type"),
                session.get("object_id"),
                session.get("canonical_change_id") or session.get("change_set_id"),
            ):
                raise ValueError("Clarification belongs to another Project/Change")
            receipt = session.get("clarification_continuation") or {}
            if receipt.get("interaction_id") == interaction_id:
                if type(expected_generation) is not int or record["generation"] not in {
                    expected_generation,
                    expected_generation + 1,
                }:
                    raise ValueError(
                        "Clarification changed; reopen the current questions"
                    )
                task_id = session.get("current_task_id")
                source = {
                    **session,
                    **binding,
                    "current_task_id": binding["run_id"],
                    "last_failure": {
                        "failure_class": "user_input_required",
                        "details": {
                            "clarification_questions": record["metadata"]["questions"]
                        },
                    },
                }
                from adaos.services.builder.clarification import (
                    BuilderClarificationService,
                )

                BuilderClarificationService(self.state_dir).complete(
                    source,
                    interaction_id=interaction_id,
                    expected_generation=expected_generation,
                    continuation_task_id=task_id,
                )
                task = self.factory.read_task(task_id)
                if task.get("status") == "queued":
                    workflow = self._workflow().describe(object_type, object_id)
                    governed = workflow.get("governed") or {}
                    head = (workflow.get("automation") or {}).get("head_task_id")
                    if head != task_id:
                        event = (
                            "automation_started"
                            if governed.get("state") == "automation_ready"
                            else "automation_iteration_started"
                        )
                        self._workflow().transition(
                            object_type,
                            object_id,
                            event,
                            actor="builder.automation",
                            metadata={
                                "confirmed": True,
                                "task_id": task_id,
                                "change_id": session.get("change_id"),
                                "run_id": session.get("change_id"),
                                "context_packet_digest": session.get(
                                    "context_packet_digest"
                                ),
                            },
                        )
                    self._launch_worker(session["session_id"])
                return {
                    "ok": True,
                    "duplicate": True,
                    "session": session,
                    "automation": self.project_session(session),
                }
            return self.submit_turn(
                text="Continue after explicit user clarification.",
                object_type=object_type,
                object_id=object_id,
                expected_session_id=session["session_id"],
                expected_iteration=session["iteration"],
                clarification_response={
                    "interaction_id": interaction_id,
                    "expected_generation": expected_generation,
                    "confirmed": confirmed,
                },
            )

    def retry_failed(
        self,
        *,
        object_type: str,
        object_id: str,
        webspace_id: str = "desktop",
        conversation_id: str | None = None,
        execution_budget: Mapping[str, Any] | None = None,
        agent_profile: Mapping[str, Any] | None = None,
        expected_retained_recovery: Mapping[str, Any] | None = None,
        expected_validation_retry: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Retry the unchanged governed request after a terminal executor failure."""

        kind, project_id = self._project_ref(object_type, object_id)
        observed = self.get_session(kind, project_id)
        if expected_validation_retry is not None:
            # The rendered Repeat checks action promises no new model turn.
            # The exact displayed candidate/failed check must still be admitted.
            if expected_retained_recovery is not None or execution_budget is not None or agent_profile is not None:
                raise ValueError("Repeat checks cannot replace the admitted execution scope")
            with _LOCK:
                current = self.get_session(kind, project_id)
                actual = self.validation_retry_offer(self.refresh_session(current)) if current else None
                if not actual or actual != dict(expected_validation_retry):
                    raise ValueError("The retained validation offer changed; review the current failed check")
                result = self.validate_preserved_candidate(object_type=kind, object_id=project_id,
                    source_task_id=actual["source_task_id"], validation_timeout_seconds=actual["next_timeout_seconds"])
                result.update(retried_unchanged_request=True, model_started=False)
                return result
        if expected_retained_recovery is not None:
            actual = self.retained_recovery_offer(kind, project_id, session=observed or {})
            if not actual or actual != dict(expected_retained_recovery):
                raise ValueError("The retained recovery changed; review the current task")
            # The signed offer promises no model work. Never fall through
            # to the generic source retry if its original effect changed.
            recover = (self.reconcile_checkpoint if actual["recovery_command"] == "reconcile_checkpoint"
                       else self.recover_validated_result)
            recovered = recover(object_type=kind, object_id=project_id, expected_retained_recovery=actual)
            recovered.update(retried_unchanged_request=True, model_started=False)
            return recovered
        if observed:
            observed = self.refresh_session(observed)
            observed_failure = (
                dict(observed.get("last_failure") or {})
                if isinstance(observed.get("last_failure"), Mapping)
                else {}
            )
            observed_details = (
                dict(observed_failure.get("details") or {})
                if isinstance(observed_failure.get("details"), Mapping)
                else {}
            )
            if observed.get("status") == "failed" and observed_failure.get("stage") == "forge_checkpoint":
                recovered = self.reconcile_checkpoint(object_type=kind, object_id=project_id)
                recovered.update(retried_unchanged_request=True, model_started=False)
                return recovered
            if _retained_finalization_pending(observed):
                # DEV activation happens after the immutable model result has
                # passed the worker gate. A retry of that unchanged reviewed
                # Change must resume finalization, not buy a second model
                # implementation. An amended plan still needs a new turn.
                retained = (
                    ((observed["task"].get("realize_request") or {}).get("artifacts") or {}).get("change_set")
                )
                current = self._workflow().describe(kind, project_id)
                retained_scope = _reviewed_change_scope(retained)
                if retained_scope is not None and retained_scope == _reviewed_change_scope(
                    current.get("change") or current.get("change_set")
                ):
                    recovered = self.recover_validated_result(object_type=kind, object_id=project_id)
                    recovered.update(retried_unchanged_request=True, model_started=False)
                    return recovered
            classification = (
                dict(observed_details.get("classification") or {})
                if isinstance(observed_details.get("classification"), Mapping)
                else {}
            )
            checkpoint = (
                dict(observed_details.get("checkpoint") or {})
                if isinstance(observed_details.get("checkpoint"), Mapping)
                else {}
            )
            if observed_failure.get("failure_class") == "environment_interruption":
                # An ordinary Continue/Retry must not turn an environment
                # interruption into another paid source-implementation attempt.
                task = dict(observed.get("task") or {})
                if not (observed.get("status") == "failed"
                        and task.get("status") == "completed" and observed.get("last_result")
                        and observed_details.get("preserved_task_id") == observed.get("current_task_id")
                        and observed_details.get("model_rerun_required") is False
                        and observed_details.get("recovery_command") == "recover_validated_result"):
                    raise ValueError("environment interruption requires its original validated result; a paid retry is not permitted")
                recovered = self.recover_validated_result(object_type=kind, object_id=project_id)
                recovered.update(retried_unchanged_request=True, resumed_environment_interruption=True, model_started=False)
                return recovered
            exact_platform_resume = bool(
                str(observed.get("status") or "").strip() == "failed"
                and str(observed_failure.get("failure_class") or "").strip()
                == "platform_failure"
                and classification.get("model_rerun_required") is False
                and checkpoint.get("model_policy") == "forbid"
                and checkpoint.get("model_rerun_required") is False
                and checkpoint.get("recovery_command")
                == "recover_validated_result"
                and str(checkpoint.get("task_id") or "").strip()
                == str(observed.get("current_task_id") or "").strip()
                and str(checkpoint.get("checkpoint_digest") or "").startswith(
                    "sha256:"
                )
            )
            if exact_platform_resume:
                recovered = self.recover_validated_result(
                    object_type=kind,
                    object_id=project_id,
                )
                recovered.update(
                    {
                        "retried_unchanged_request": True,
                        "resumed_exact_checkpoint": True,
                        "model_started": False,
                        "checkpoint_digest": checkpoint.get("checkpoint_digest"),
                    }
                )
                return recovered
            task_id = str(observed.get("current_task_id") or "").strip()
            validate_retained = False
            unchanged_profile = agent_profile is None or (
                isinstance(agent_profile, Mapping) and dict(agent_profile) == observed.get("agent_profile")
            )
            if task_id and observed.get("status") in {"failed", "expired"} and execution_budget is None and unchanged_profile:
                run_root = Path(self.runs_root) / _safe_token(task_id)
                if observed["status"] == "expired":
                    try:
                        source_task = self.factory.read_task(task_id)
                    except KeyError:
                        source_task = {}
                    validate_retained = bool(retained_validation_expiry(run_root, source_task))
                else:
                    # A retained candidate is a source checkpoint, not proof
                    # that another identical validation can satisfy its
                    # failed checks. Respect the owner's typed classification.
                    # A recovered terminal model result is independently
                    # qualified by its evidence contract.
                    boundary = _retained_validation_boundary(run_root, observed_failure)
                    # A complete worker report containing only packaged-test
                    # timeouts proves an exhausted check allowance, not an
                    # application-code defect. Older/generic failure
                    # classifications may conservatively request a model
                    # repair; first re-admit the exact retained candidate with
                    # the bounded validation allowance. Mixed/actual findings
                    # still follow the typed repair decision.
                    exact_timeout = boundary and retained_test_timeout_seconds(run_root) is not None
                    validate_retained = (
                        exact_timeout or (boundary and not _failure_requires_model_rerun(observed_failure))
                        or bool(recovered_terminal_outcome_message(run_root, observed_failure))
                    )
            if validate_retained:
                # The mutation already ran. An ordinary retry must validate its
                # exact retained result, rather than apply the old patch twice.
                recovered = self.validate_preserved_candidate(
                    object_type=kind, object_id=project_id,
                    source_task_id=task_id)
                recovered.update(retried_unchanged_request=True, model_started=False)
                return recovered
        with _LOCK:
            session = self.get_session(kind, project_id)
            if not session:
                raise ValueError("automation_session_not_found")
            session = self.refresh_session(session)
            if (session.get("last_failure") or {}).get(
                "failure_class"
            ) == "user_input_required":
                raise ValueError(
                    "Answer the current clarification questions before continuing Automation"
                )
            status = str(session.get("status") or "").strip()
            if status == "queued":
                turns = [
                    dict(item)
                    for item in session.get("turns") or []
                    if isinstance(item, Mapping)
                ]
                task_id = str(session.get("current_task_id") or "").strip()
                try:
                    task = self.factory.read_task(task_id)
                except KeyError as exc:
                    raise ValueError("queued retry task is unavailable") from exc
                if str(task.get("status") or "").strip() != "queued":
                    raise ValueError("queued retry task is already owned by a worker")
                workflow = self._workflow()
                projection = workflow.describe(kind, project_id)
                active_phase = str(projection.get("active_phase") or "").strip()
                governed = (
                    projection.get("governed")
                    if isinstance(projection.get("governed"), Mapping)
                    else {}
                )
                automation_state = (
                    projection.get("automation")
                    if isinstance(projection.get("automation"), Mapping)
                    else {}
                )
                unchanged_retry = bool(
                    turns
                    and str(turns[-1].get("text") or "").strip()
                    == _UNCHANGED_RETRY_INSTRUCTION
                )
                queued_browser_repair = bool(
                    active_phase == "automation"
                    and isinstance(session.get("pending_browser_feedback"), Mapping)
                    and turns
                    and str(turns[-1].get("text") or "").strip()
                    == str(session.get("last_execution_brief") or "").strip()
                    and str(automation_state.get("head_task_id") or "").strip()
                    == task_id
                )
                orphaned_before_transition = bool(
                    active_phase == "automation"
                    and str(automation_state.get("status") or "").strip()
                    in {"completed", "failed"}
                    and str(automation_state.get("head_task_id") or "").strip()
                    != task_id
                )
                if (
                    not unchanged_retry
                    and not queued_browser_repair
                    and not orphaned_before_transition
                ):
                    raise ValueError("only a failed Automation session can be retried")
                if active_phase == "prototype" and str(governed.get("state") or "") == (
                    "automation_ready"
                ):
                    prototype_state = (
                        projection.get("prototype")
                        if isinstance(projection.get("prototype"), Mapping)
                        else {}
                    )
                    if bool(prototype_state.get("acceptance_required")):
                        session["prototype_acceptance"] = (
                            workflow.require_current_prototype_acceptance(
                                kind, project_id
                            )
                        )
                        session["updated_at"] = _now_iso()
                        self._save_session(session)
                    workflow.transition(
                        kind,
                        project_id,
                        "automation_started",
                        actor="builder.automation",
                        reason="resume the queued retry from the accepted Prototype",
                        metadata={
                            "confirmed": True,
                            "task_id": task_id,
                            "change_id": session.get("change_id"),
                            "run_id": session.get("change_id"),
                            "context_packet_digest": session.get(
                                "context_packet_digest"
                            ),
                        },
                    )
                elif orphaned_before_transition:
                    workflow.transition(
                        kind,
                        project_id,
                        "automation_iteration_started",
                        actor="builder.automation",
                        reason="recover a queued Automation task created before its workflow transition",
                        metadata={
                            "confirmed": True,
                            "reconciliation": True,
                            "task_id": task_id,
                            "change_id": session.get("change_id"),
                            "run_id": session.get("change_id"),
                            "context_packet_digest": session.get(
                                "context_packet_digest"
                            ),
                        },
                    )
                elif active_phase != "automation":
                    raise ValueError(
                        "queued retry cannot resume from the current Builder workflow state"
                    )
                self._launch_worker(str(session.get("session_id") or ""))
                return {
                    "ok": True,
                    "handled": True,
                    "status": "automation_queued",
                    "message": "Resumed the unchanged queued Automation retry.",
                    "session": session,
                    "task": task,
                    "automation": self.project_session(session),
                    "retried_unchanged_request": True,
                    "recovered_queued_retry": True,
                    "recovered_browser_feedback_repair": queued_browser_repair,
                    "recovered_queued_submission": orphaned_before_transition,
                }
            if status != "failed":
                raise ValueError("only a failed Automation session can be retried")
            workflow = self._workflow()
            workflow_projection = workflow.describe(kind, project_id)
            active_phase = str(
                workflow_projection.get("active_phase") or ""
            ).strip()
            if active_phase != "automation" and isinstance(
                session.get("prototype_acceptance"), Mapping
            ):
                session["prototype_acceptance"] = (
                    workflow.require_current_prototype_acceptance(
                        kind,
                        project_id,
                    )
                )
            if not str(session.get("last_execution_brief") or "").strip():
                task_id = str(session.get("current_task_id") or "").strip()
                try:
                    failed_task = self.factory.read_task(task_id) if task_id else {}
                except (KeyError, RuntimeError):
                    failed_task = {}
                failed_request = (
                    failed_task.get("realize_request")
                    if isinstance(failed_task.get("realize_request"), Mapping)
                    else {}
                )
                failed_artifacts = (
                    failed_request.get("artifacts")
                    if isinstance(failed_request.get("artifacts"), Mapping)
                    else {}
                )
                session["last_execution_brief"] = str(
                    failed_artifacts.get("implementation_brief")
                    or session.get("implementation_brief")
                    or ""
                ).strip()
            session["updated_at"] = _now_iso()
            self._save_session(session)

        result = self.submit_turn(
            text=_UNCHANGED_RETRY_INSTRUCTION,
            object_type=kind,
            object_id=project_id,
            webspace_id=webspace_id,
            conversation_id=conversation_id,
            execution_budget=execution_budget,
            agent_profile=agent_profile,
        )
        result["retried_unchanged_request"] = True
        return result

    def _budget_continuation_checkpoint(
        self, session: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        task_id = str(session.get("current_task_id") or "").strip()
        if not task_id:
            return None
        try:
            task = self.factory.read_task(task_id)
        except (KeyError, RuntimeError):
            return None
        inherited = self._resumable_checkpoint_through_clean_descendants(
            session,
            current_task_id=task_id,
        )
        if inherited is not None:
            return self._prefer_latest_model_completed_candidate(
                session,
                current_task_id=task_id,
                inherited=inherited,
            )
        if str(task.get("status") or "").strip() != "failed":
            return None
        failures = [
            dict(item)
            for item in task.get("failure_history") or []
            if isinstance(item, Mapping)
        ]
        failure = failures[-1] if failures else {}
        failure_message = str(failure.get("message") or "")
        source_task_id = task_id
        source_failure = failure
        reason = "codex_token_budget_exceeded"
        trigger_failure_id: str | None = None
        if not _is_codex_budget_boundary(failure_message):
            retry_reason = None
            if (
                "large declarative manifest rewrite is not admitted" in failure_message
                and not (
                    "Generated project validation failed:" in failure_message
                    and _failure_requires_model_rerun(failure)
                )
            ):
                retry_reason = "manifest_scope_requalified_after_guard"
            elif "Generated project validation failed:" in failure_message:
                retry_reason = "deterministic_validation_failure"
            elif requalified_feedback_message(
                Path(self.runs_root) / _safe_token(task_id), failure
            ):
                retry_reason = "development_feedback_requalified"
            elif recovered_terminal_outcome_message(
                Path(self.runs_root) / _safe_token(task_id), failure
            ):
                retry_reason = "terminal_outcome_recovered"
            elif manifest_scope_blocking_feedback_message(
                Path(self.runs_root) / _safe_token(task_id), failure
            ):
                retry_reason = "manifest_scope_requalified_after_guard"
            elif preservable_blocking_feedback_message(
                Path(self.runs_root) / _safe_token(task_id), failure
            ):
                retry_reason = "blocking_development_feedback"
            elif "changed paths outside the exact repair files:" in failure_message:
                retry_reason = "repair_envelope_requalified_after_path_guard"
            elif (
                "validation-only repair requires source preconditions"
                in failure_message
            ):
                retry_reason = "validation_scope_requalified_after_guard"
            elif (
                "accepted Prototype canonical webui.json does not match its acceptance digest"
                in failure_message
            ):
                retry_reason = "continuation_identity_verification_retry"
            elif (
                "continuation source task did not stop at an eligible preservation boundary"
                in failure_message
            ):
                retry_reason = "continuation_preservation_boundary_retry"
            elif any(
                marker in failure_message
                for marker in (
                    "requires successful Root MCP evidence",
                    "task-scoped Root MCP validation call failed",
                    "requires an authenticated task-scoped Root MCP route",
                    "task-scoped Root MCP policy admits no deterministic validation tool",
                    "structured edits cannot satisfy a required Root MCP check without trusted evidence",
                )
            ):
                retry_reason = "trusted_root_mcp_validation_retry"
            elif (
                "Worker supervisor stopped before Codex turn completed"
                in failure_message
            ):
                retry_reason = "interrupted_model_execution"
            if retry_reason is None:
                prior_candidate = (
                    self._latest_blocking_candidate_source(
                        session,
                        exclude_task_id=task_id,
                    )
                    if (str(failure.get("stage") or "").strip() == "model_execution"
                        or (str(failure.get("stage") or "").strip() == "workspace_preparing"
                            and "continuation candidate source snapshot is stale" in failure_message))
                    else None
                )
                if prior_candidate is None:
                    return None
                source_task_id, source_failure, _ = prior_candidate
                trigger_failure_id = (
                    str(failure.get("failure_id") or "").strip() or None
                )
                retry_reason = (
                    "interrupted_model_execution"
                    if _interrupted_model_candidate_failure(source_failure)
                    else "blocking_development_feedback"
                )
            if retry_reason == "manifest_scope_requalified_after_guard":
                failed_run_root = Path(self.runs_root) / _safe_token(task_id)
                assignment_path = failed_run_root / "input" / "assignment.json"
                try:
                    failed_assignment = json.loads(
                        assignment_path.read_text(encoding="utf-8")
                    )
                except (FileNotFoundError, OSError, json.JSONDecodeError):
                    failed_assignment = {}
                failed_request = (
                    dict(failed_assignment.get("realize_request") or {})
                    if isinstance(failed_assignment, Mapping)
                    else {}
                )
                failed_artifacts = (
                    dict(failed_request.get("artifacts") or {})
                    if isinstance(failed_request.get("artifacts"), Mapping)
                    else {}
                )
                prior_checkpoint = (
                    dict(failed_artifacts.get("continuation_checkpoint") or {})
                    if isinstance(
                        failed_artifacts.get("continuation_checkpoint"), Mapping
                    )
                    else {}
                )
                continuation_contract = _continuation_contract()
                if (
                    prior_checkpoint.get("mode") == "resume_preserved_candidate"
                    and prior_checkpoint.get("reason")
                    == "blocking_development_feedback"
                    and prior_checkpoint.get("continuation_contract")
                    == continuation_contract
                ):
                    model_ran = any(
                        path.is_file()
                        for path in (
                            failed_run_root / "runtime" / "codex-final.md",
                            *sorted(
                                (failed_run_root / "runtime").glob(
                                    "codex-final-repair-*.md"
                                )
                            ),
                        )
                    )
                    resumed = {
                        **prior_checkpoint,
                        "trigger_failure_id": str(
                            failure.get("failure_id") or ""
                        ).strip()
                        or None,
                        "guard_retry_reason": retry_reason,
                        "created_at": _now_iso(),
                    }
                    # A pre-model admission failure must retry the repaired
                    # continuation path, not silently waive the same guard.
                    # Requalification remains available only after a model
                    # actually had a chance to apply the bounded repair.
                    resumed["allow_large_manifest_rewrite"] = bool(model_ran)
                    return resumed
                if not prior_checkpoint and (
                    failed_artifacts.get("continuation_contract")
                    == continuation_contract
                    and _preserved_candidate_has_changes(failed_run_root)
                ):
                    return {
                        "schema": "adaos.builder.automation_continuation_checkpoint.v1",
                        "mode": "validate_preserved_candidate",
                        "source_task_id": task_id,
                        "failure_id": str(failure.get("failure_id") or "").strip()
                        or None,
                        "trigger_failure_id": None,
                        "reason": retry_reason,
                        "continuation_contract": continuation_contract,
                        "created_at": _now_iso(),
                    }
            if retry_reason in {
                "deterministic_validation_failure",
                "development_feedback_requalified",
                "terminal_outcome_recovered",
                "blocking_development_feedback",
                "interrupted_model_execution",
            }:
                reason = retry_reason
            else:
                failed_run_root = Path(self.runs_root) / _safe_token(task_id)
                assignment_path = failed_run_root / "input" / "assignment.json"
                try:
                    assignment = json.loads(assignment_path.read_text(encoding="utf-8"))
                except (FileNotFoundError, OSError, json.JSONDecodeError):
                    return None
                request = (
                    dict(assignment.get("realize_request") or {})
                    if isinstance(assignment, Mapping)
                    else {}
                )
                artifacts = (
                    dict(request.get("artifacts") or {})
                    if isinstance(request.get("artifacts"), Mapping)
                    else {}
                )
                checkpoint = (
                    dict(artifacts.get("continuation_checkpoint") or {})
                    if isinstance(artifacts.get("continuation_checkpoint"), Mapping)
                    else {}
                )
                source = (
                    dict(request.get("source") or {})
                    if isinstance(request.get("source"), Mapping)
                    else {}
                )
                if (
                    retry_reason == "continuation_identity_verification_retry"
                    and checkpoint.get("mode") != "validate_preserved_candidate"
                    and str(source.get("type") or "").strip()
                    == "builder_automation_chat"
                ):
                    # The first run of a governed follow-up may predate the
                    # retained Prototype identity receipt. Retry its current
                    # source snapshot instead of reviving an older candidate.
                    return None
                if checkpoint.get("mode") != "validate_preserved_candidate":
                    for prior_task_id in reversed(
                        [
                            str(item).strip()
                            for item in session.get("task_history") or []
                            if str(item).strip() and str(item).strip() != task_id
                        ]
                    ):
                        prior_assignment_path = (
                            Path(self.runs_root)
                            / _safe_token(prior_task_id)
                            / "input"
                            / "assignment.json"
                        )
                        try:
                            prior_assignment = json.loads(
                                prior_assignment_path.read_text(encoding="utf-8")
                            )
                        except (FileNotFoundError, OSError, json.JSONDecodeError):
                            continue
                        prior_request = (
                            dict(prior_assignment.get("realize_request") or {})
                            if isinstance(prior_assignment, Mapping)
                            else {}
                        )
                        prior_artifacts = (
                            dict(prior_request.get("artifacts") or {})
                            if isinstance(prior_request.get("artifacts"), Mapping)
                            else {}
                        )
                        prior_checkpoint = (
                            dict(prior_artifacts.get("continuation_checkpoint") or {})
                            if isinstance(
                                prior_artifacts.get("continuation_checkpoint"),
                                Mapping,
                            )
                            else {}
                        )
                        if (
                            prior_checkpoint.get("mode")
                            == "validate_preserved_candidate"
                        ):
                            checkpoint = prior_checkpoint
                            break
                if checkpoint.get("mode") != "validate_preserved_candidate":
                    return None
                source_task_id = str(checkpoint.get("source_task_id") or "").strip()
                if not source_task_id or source_task_id == task_id:
                    return None
                try:
                    source_task = self.factory.read_task(source_task_id)
                except (KeyError, RuntimeError):
                    return None
                source_failures = [
                    dict(item)
                    for item in source_task.get("failure_history") or []
                    if isinstance(item, Mapping)
                ]
                source_failure = source_failures[-1] if source_failures else {}
                source_failure_message = str(source_failure.get("message") or "")
                source_reason = str(checkpoint.get("reason") or "").strip()
                source_is_budget_boundary = _is_codex_budget_boundary(
                    source_failure_message
                )
                source_is_validation_boundary = (
                    source_reason == "deterministic_validation_failure"
                    and "Generated project validation failed:" in source_failure_message
                )
                source_is_manifest_boundary = (
                    source_reason == "manifest_scope_requalified_after_guard"
                    and "large declarative manifest rewrite is not admitted"
                    in source_failure_message
                )
                if str(source_task.get("status") or "").strip() != "failed" or not (
                    source_is_budget_boundary
                    or source_is_validation_boundary
                    or source_is_manifest_boundary
                ):
                    return None
                trigger_failure_id = (
                    str(failure.get("failure_id") or "").strip() or None
                )
                reason = (
                    "deterministic_validation_failure"
                    if source_is_validation_boundary
                    else "manifest_scope_requalified_after_guard"
                    if source_is_manifest_boundary
                    else retry_reason
                )
        run_root = Path(self.runs_root) / _safe_token(source_task_id)
        if reason == "blocking_development_feedback" and (
            "large declarative manifest rewrite is not admitted"
            in str(source_failure.get("message") or "")
            or manifest_scope_blocking_feedback_message(run_root, source_failure)
        ):
            reason = "manifest_scope_requalified_after_guard"
        source_has_changes = _preserved_candidate_has_changes(run_root)
        if reason == "blocking_development_feedback" and not source_has_changes:
            materialized = self._materialized_feedback_checkpoint(
                session=session,
                run_root=run_root,
                source_task_id=source_task_id,
                source_failure=source_failure,
                trigger_failure_id=trigger_failure_id,
            )
            if materialized is not None:
                return materialized
            prior_candidate = self._latest_blocking_candidate_source(
                session,
                exclude_task_id=task_id,
            )
            if prior_candidate is not None:
                source_task_id, source_failure, run_root = prior_candidate
                source_has_changes = True
                reason = (
                    "interrupted_model_execution"
                    if _interrupted_model_candidate_failure(source_failure)
                    else "blocking_development_feedback"
                )
                trigger_failure_id = (
                    str(failure.get("failure_id") or "").strip() or None
                )
        if not (run_root / "workspace" / ".git").is_dir():
            return None
        source_assignment_path = run_root / "input" / "assignment.json"
        if not source_assignment_path.is_file():
            return None
        try:
            source_assignment = json.loads(
                source_assignment_path.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError):
            return None
        source_request = (
            dict(source_assignment.get("realize_request"))
            if isinstance(source_assignment, Mapping)
            and isinstance(source_assignment.get("realize_request"), Mapping)
            else {}
        )
        if not self._request_matches_current_prototype_acceptance(
            session,
            source_request,
        ):
            return None
        source_artifacts = (
            dict(source_request.get("artifacts"))
            if isinstance(source_request.get("artifacts"), Mapping)
            else {}
        )
        continuation_contract = _continuation_contract()
        source_continuation_contract = source_artifacts.get("continuation_contract")
        # A classified source repair must run against current SDK contracts.
        # Reuse the old uncommitted source only as input to that new model
        # turn; the Worker separately checks its exact editable base, imports
        # only admitted paths and validates the entire result anew.
        refresh_for_source_repair = (
            reason == "deterministic_validation_failure"
            and _failure_requires_model_rerun(source_failure)
            and isinstance(source_continuation_contract, Mapping)
            and bool(source_continuation_contract.get("sdk_contract_digest"))
            and {
                **source_continuation_contract,
                "sdk_contract_digest": continuation_contract["sdk_contract_digest"],
            } == continuation_contract
        )
        if (
            reason != "blocking_development_feedback"
            and source_continuation_contract != continuation_contract
            and not refresh_for_source_repair
        ):
            return None
        if reason == "blocking_development_feedback" and not isinstance(
            source_continuation_contract, Mapping
        ):
            return None
        if not source_has_changes:
            return None
        source_changed_paths = _preserved_candidate_changed_paths(run_root)
        if not source_changed_paths:
            return None
        model_result_completed = (run_root / "runtime" / "codex-final.md").is_file()
        resume_incomplete_budget_candidate = bool(
            reason == "codex_token_budget_exceeded" and not model_result_completed
        )
        from .automation_contracts import retained_external_tool_ids
        return {
            "schema": "adaos.builder.automation_continuation_checkpoint.v1",
            "mode": (
                "validate_preserved_candidate"
                if reason == "terminal_outcome_recovered"
                else "resume_preserved_candidate"
                if reason == "blocking_development_feedback"
                or resume_incomplete_budget_candidate
                or _failure_requires_model_rerun(source_failure)
                else "validate_preserved_candidate"
            ),
            "source_task_id": source_task_id,
            "failure_id": str(source_failure.get("failure_id") or "").strip() or None,
            "trigger_failure_id": trigger_failure_id,
            "reason": reason,
            "source_changed_paths": source_changed_paths,
            "required_external_tool_ids": retained_external_tool_ids(run_root, source_artifacts),
            "source_continuation_contract": source_continuation_contract,
            "allow_large_manifest_rewrite": bool(
                (
                    source_artifacts.get("allow_large_manifest_rewrite") is True
                    or reason == "manifest_scope_requalified_after_guard"
                )
                and not (
                    _failure_requires_model_rerun(source_failure)
                    and reason in {
                        "deterministic_validation_failure",
                        "manifest_scope_requalified_after_guard",
                    }
                )
            ),
            "continuation_contract": continuation_contract,
            "created_at": _now_iso(),
        }

    def _resumable_checkpoint_through_clean_descendants(
        self,
        session: Mapping[str, Any],
        *,
        current_task_id: str,
    ) -> dict[str, Any] | None:
        """Recover an incomplete candidate across pre-model platform failures.

        A continuation can fail before its model turn while importing the dirty
        candidate. The candidate authority remains the original failed task, not
        the clean failed descendant. Only a contiguous lineage of clean platform
        failures or explicit cancellations may retain that authority.
        """

        history = [
            str(item).strip()
            for item in session.get("task_history") or []
            if str(item).strip()
        ]
        if current_task_id not in history:
            return None
        current_index = len(history) - 1 - history[::-1].index(current_task_id)
        continuation_contract = _continuation_contract()
        receipts = [
            dict(item)
            for item in session.get("continuation_history") or []
            if isinstance(item, Mapping)
        ]
        for receipt in reversed(receipts):
            receipt_mode = str(receipt.get("mode") or "").strip()
            admitted_contract = receipt.get("continuation_contract")
            sdk_changed = admitted_contract != continuation_contract
            if (
                receipt_mode
                not in {
                    "resume_preserved_candidate",
                    "validate_preserved_candidate",
                }
                or not isinstance(admitted_contract, Mapping)
                or (
                    sdk_changed and (
                        receipt_mode != "resume_preserved_candidate"
                        or not admitted_contract.get("sdk_contract_digest")
                        or {**admitted_contract, "sdk_contract_digest": continuation_contract["sdk_contract_digest"]}
                        != continuation_contract
                    )
                )
            ):
                continue
            resumed_task_id = str(receipt.get("resumed_by_task_id") or "").strip()
            if resumed_task_id not in history:
                continue
            if sdk_changed and resumed_task_id != current_task_id:
                continue
            resumed_index = history.index(resumed_task_id)
            if resumed_index > current_index:
                continue

            source_task_id = str(receipt.get("source_task_id") or "").strip()
            if not source_task_id or source_task_id not in history[:resumed_index]:
                continue
            source_run_root = Path(self.runs_root) / _safe_token(source_task_id)

            descendant_ids = history[resumed_index : current_index + 1]
            trigger_failure_id: str | None = None
            descendants_admitted = True
            for descendant_id in descendant_ids:
                try:
                    descendant = self.factory.read_task(descendant_id)
                except (KeyError, RuntimeError):
                    descendants_admitted = False
                    break
                run_root = Path(self.runs_root) / _safe_token(descendant_id)
                status = str(descendant.get("status") or "").strip()
                # Only a completed, unchanged capability request can resume
                # against the new SDK that supplies that capability.
                if sdk_changed and status != "completed":
                    descendants_admitted = False
                    break
                if status == "completed":
                    result = descendant.get("result") or {}
                    if not (
                        isinstance(result, Mapping)
                        and result.get("no_source_change") is True
                        and result.get("changed_paths") == []
                        and isinstance(result.get("provenance"), Mapping)
                        and result["provenance"].get("execution_strategy") == "core_capability_escalation"
                        and result.get("development_escalations")
                        and receipt_mode == "resume_preserved_candidate"
                        and _restored_candidate_matches_checkpoint(
                            source_run_root=source_run_root,
                            materialized_run_root=run_root,
                            checkpoint=receipt,
                        )
                    ):
                        descendants_admitted = False
                        break
                    continue
                if not _preserved_candidate_is_clean(run_root) and not (
                    receipt_mode == "resume_preserved_candidate"
                    and _restored_candidate_matches_checkpoint(
                        source_run_root=source_run_root,
                        materialized_run_root=run_root,
                        checkpoint=receipt,
                    )
                ):
                    descendants_admitted = False
                    break
                if status == "cancelled":
                    if not (
                        descendant.get("cancellation_requested") is True
                        and str(descendant.get("cancelled_at") or "").strip()
                    ):
                        descendants_admitted = False
                        break
                    continue
                failures = [
                    dict(item)
                    for item in descendant.get("failure_history") or []
                    if isinstance(item, Mapping)
                ]
                failure = failures[-1] if failures else {}
                if not (
                    status == "failed"
                    and str(failure.get("stage") or "").strip()
                    in {"workspace_preparing", "model_execution"}
                    and str(failure.get("failure_class") or "").strip()
                    == "platform_failure"
                ):
                    descendants_admitted = False
                    break
                trigger_failure_id = (
                    str(failure.get("failure_id") or "").strip()
                    or trigger_failure_id
                )
            if not descendants_admitted:
                continue

            try:
                source_task = self.factory.read_task(source_task_id)
            except (KeyError, RuntimeError):
                continue
            source_failures = [
                dict(item)
                for item in source_task.get("failure_history") or []
                if isinstance(item, Mapping)
            ]
            source_failure = source_failures[-1] if source_failures else {}
            if (
                str(source_task.get("status") or "").strip() != "failed"
                or str(receipt.get("failure_id") or "").strip()
                != str(source_failure.get("failure_id") or "").strip()
            ):
                continue
            source_requires_model = _failure_requires_model_rerun(source_failure)
            if (
                receipt_mode == "validate_preserved_candidate"
                and not source_requires_model
            ):
                continue
            reason = str(receipt.get("reason") or "").strip()
            failure_message = str(source_failure.get("message") or "")
            if reason == "codex_token_budget_exceeded":
                source_boundary_admitted = _is_codex_budget_boundary(failure_message)
            elif reason == "deterministic_validation_failure":
                source_boundary_admitted = (
                    "Generated project validation failed:" in failure_message
                )
            elif reason == "manifest_scope_requalified_after_guard":
                source_boundary_admitted = (
                    "large declarative manifest rewrite is not admitted"
                    in failure_message
                    or manifest_scope_blocking_feedback_message(source_run_root, source_failure)
                )
            elif reason == "interrupted_model_execution":
                source_boundary_admitted = _interrupted_model_candidate_failure(
                    source_failure
                )
            elif reason == "blocking_development_feedback":
                if (
                    "large declarative manifest rewrite is not admitted" in failure_message
                    or manifest_scope_blocking_feedback_message(source_run_root, source_failure)
                ):
                    reason = "manifest_scope_requalified_after_guard"
                    source_boundary_admitted = True
                elif _interrupted_model_candidate_failure(source_failure):
                    # Older automation versions mislabeled this exact durable
                    # boundary while retaining the correct source failure id.
                    # Canonicalize it before handing the checkpoint to Worker.
                    reason = "interrupted_model_execution"
                    source_boundary_admitted = True
                else:
                    source_boundary_admitted = preservable_blocking_feedback_message(
                        source_run_root,
                        source_failure,
                    )
            else:
                source_boundary_admitted = False
            if not source_boundary_admitted:
                continue

            if not _preserved_candidate_has_changes(source_run_root):
                continue
            source_assignment_path = source_run_root / "input" / "assignment.json"
            try:
                source_assignment = json.loads(
                    source_assignment_path.read_text(encoding="utf-8")
                )
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                continue
            source_request = (
                dict(source_assignment.get("realize_request") or {})
                if isinstance(source_assignment, Mapping)
                else {}
            )
            source_artifacts = (
                dict(source_request.get("artifacts") or {})
                if isinstance(source_request.get("artifacts"), Mapping)
                else {}
            )
            if (
                not self._task_belongs_to_durable_session(session, source_task_id)
                or not self._request_matches_current_prototype_acceptance(
                    session, source_request
                )
                or source_artifacts.get("continuation_contract")
                != receipt.get("source_continuation_contract")
            ):
                continue
            changed_paths = _preserved_candidate_changed_paths(source_run_root)
            expected_paths = [
                str(item).replace("\\", "/").strip("/")
                for item in receipt.get("source_changed_paths") or []
                if str(item).strip()
            ]
            if not changed_paths or (
                expected_paths and set(changed_paths) != set(expected_paths)
            ):
                continue
            return {
                **{
                    key: value
                    for key, value in receipt.items()
                    if key != "resumed_by_task_id"
                    and not (source_requires_model and key == "model_policy")
                },
                "mode": (
                    "resume_preserved_candidate"
                    if source_requires_model
                    else receipt_mode
                ),
                "trigger_failure_id": trigger_failure_id,
                "reason": reason,
                "source_changed_paths": changed_paths,
                "allow_large_manifest_rewrite": bool(
                    (
                        receipt.get("allow_large_manifest_rewrite") is True
                        or reason == "manifest_scope_requalified_after_guard"
                    )
                    and not (
                        source_requires_model
                        and reason in {
                            "deterministic_validation_failure",
                            "manifest_scope_requalified_after_guard",
                        }
                    )
                ),
                "recovered_through_task_ids": descendant_ids,
                "continuation_contract": continuation_contract,
                "created_at": _now_iso(),
            }
        return None

    def _prefer_latest_model_completed_candidate(
        self,
        session: Mapping[str, Any],
        *,
        current_task_id: str,
        inherited: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Keep a completed model generation as the continuation high-water mark.

        A pre-model platform failure can leave an exact dirty copy of an older
        ancestor.  Recency of that copy must not make it authoritative when a
        later model turn in the same accepted Prototype already produced a
        durable candidate.  Otherwise repeated recovery silently loses files
        and reintroduces findings that the later generation had fixed.
        """

        selected = dict(inherited)
        source_task_id = str(selected.get("source_task_id") or "").strip()
        history = [
            str(item).strip()
            for item in session.get("task_history") or []
            if str(item).strip()
        ]
        if (
            not source_task_id
            or source_task_id not in history
            or current_task_id not in history
        ):
            return selected

        source_run_root = Path(self.runs_root) / _safe_token(source_task_id)
        source_assignment_path = source_run_root / "input" / "assignment.json"
        try:
            source_assignment = json.loads(
                source_assignment_path.read_text(encoding="utf-8")
            )
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            source_assignment = {}
        source_request = (
            dict(source_assignment.get("realize_request") or {})
            if isinstance(source_assignment, Mapping)
            else {}
        )
        source_artifacts = (
            dict(source_request.get("artifacts") or {})
            if isinstance(source_request.get("artifacts"), Mapping)
            else {}
        )
        source_checkpoint = (
            dict(source_artifacts.get("continuation_checkpoint") or {})
            if isinstance(source_artifacts.get("continuation_checkpoint"), Mapping)
            else {}
        )
        lineage_root_id = str(
            source_checkpoint.get("source_task_id") or source_task_id
        ).strip()
        if lineage_root_id not in history:
            lineage_root_id = source_task_id
        lineage_root_index = history.index(lineage_root_id)
        current_index = len(history) - 1 - history[::-1].index(current_task_id)
        continuation_contract = _continuation_contract()

        for candidate_task_id in reversed(
            history[lineage_root_index + 1 : current_index]
        ):
            if candidate_task_id == source_task_id:
                continue
            candidate_run_root = Path(self.runs_root) / _safe_token(candidate_task_id)
            if not (candidate_run_root / "runtime" / "codex-final.md").is_file():
                continue
            if not _preserved_candidate_has_changes(candidate_run_root):
                continue
            try:
                candidate_task = self.factory.read_task(candidate_task_id)
            except (KeyError, RuntimeError):
                continue
            if str(candidate_task.get("status") or "").strip() != "failed":
                continue
            failures = [
                dict(item)
                for item in candidate_task.get("failure_history") or []
                if isinstance(item, Mapping)
            ]
            candidate_failure = failures[-1] if failures else {}
            failure_message = str(candidate_failure.get("message") or "")
            if "Generated project validation failed:" in failure_message:
                reason = "deterministic_validation_failure"
            elif preservable_blocking_feedback_message(
                candidate_run_root, candidate_failure
            ):
                reason = "blocking_development_feedback"
            elif _is_codex_budget_boundary(failure_message):
                reason = "codex_token_budget_exceeded"
            else:
                continue

            assignment_path = candidate_run_root / "input" / "assignment.json"
            try:
                assignment = json.loads(assignment_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                continue
            request = (
                dict(assignment.get("realize_request") or {})
                if isinstance(assignment, Mapping)
                else {}
            )
            artifacts = (
                dict(request.get("artifacts") or {})
                if isinstance(request.get("artifacts"), Mapping)
                else {}
            )
            source_contract = artifacts.get("continuation_contract")
            if (
                not self._task_belongs_to_durable_session(
                    session, candidate_task_id
                )
                or not self._request_matches_current_prototype_acceptance(
                    session, request
                )
                or source_contract != continuation_contract
            ):
                continue
            changed_paths = _preserved_candidate_changed_paths(candidate_run_root)
            if not changed_paths:
                continue

            from .automation_contracts import retained_external_tool_ids

            return {
                "schema": "adaos.builder.automation_continuation_checkpoint.v1",
                "mode": (
                    "resume_preserved_candidate"
                    if _failure_requires_model_rerun(candidate_failure)
                    or reason == "blocking_development_feedback"
                    else "validate_preserved_candidate"
                ),
                "source_task_id": candidate_task_id,
                "failure_id": str(
                    candidate_failure.get("failure_id") or ""
                ).strip()
                or None,
                "trigger_failure_id": str(
                    selected.get("trigger_failure_id")
                    or selected.get("failure_id")
                    or ""
                ).strip()
                or None,
                "reason": reason,
                "source_changed_paths": changed_paths,
                "required_external_tool_ids": retained_external_tool_ids(
                    candidate_run_root, artifacts
                ),
                "source_continuation_contract": source_contract,
                "allow_large_manifest_rewrite": bool(
                    artifacts.get("allow_large_manifest_rewrite") is True
                ),
                "continuation_contract": continuation_contract,
                "recovered_from_regressive_task_id": source_task_id,
                "created_at": _now_iso(),
            }
        return selected

    def _materialized_feedback_checkpoint(
        self,
        *,
        session: Mapping[str, Any],
        run_root: Path,
        source_task_id: str,
        source_failure: Mapping[str, Any],
        trigger_failure_id: str | None,
    ) -> dict[str, Any] | None:
        """Resume feedback against an already-materialized immutable snapshot.

        A browser-gate repair can legitimately produce no diff when its source
        snapshot already contains the candidate under review. In that case an
        older dirty workspace is not the repair authority: restoring it would
        discard trusted compiler/browser normalization applied during the gate.
        Pin the next turn to the clean task's exact source snapshot instead.
        """

        assignment_path = run_root / "input" / "assignment.json"
        try:
            assignment = json.loads(assignment_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None
        if not isinstance(assignment, Mapping):
            return None
        request = assignment.get("realize_request")
        # A newly accepted Prototype replaces the old clean materialization.
        # Dirty candidates already enforce this boundary; clean feedback retries
        # must not pin a task to a superseded acceptance either.
        if not self._request_matches_current_prototype_acceptance(session, request):
            return None
        artifacts = (
            dict(request.get("artifacts") or {})
            if isinstance(request, Mapping)
            and isinstance(request.get("artifacts"), Mapping)
            else {}
        )
        source_contract = artifacts.get("continuation_contract")
        source_checkpoint = artifacts.get("continuation_checkpoint")
        if isinstance(source_checkpoint, Mapping) and source_checkpoint.get("mode") in {
            "resume_preserved_candidate", "resume_materialized_candidate",
        }:
            # An older worker could silently skip a refused restore and report
            # clean feedback against the base tree. That tree is not a new
            # materialized candidate when required ancestor files are missing.
            # Keep the dirty ancestor available for normal governed recovery.
            prior = self._latest_blocking_candidate_source(session, exclude_task_id=source_task_id)
            if prior is not None:
                _prior_id, _prior_failure, prior_run = prior
                try:
                    prior_assignment = json.loads((prior_run / "input" / "assignment.json").read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    prior_assignment = {}
                if self._request_matches_current_prototype_acceptance(session, prior_assignment.get("realize_request")):
                    prior_paths = _preserved_candidate_changed_paths(prior_run)
                    if prior_paths and not _candidate_paths_match_workspace(
                        prior_run,
                        run_root,
                        prior_paths,
                    ):
                        return None
        snapshot = (
            dict((assignment.get("forge") or {}).get("source_snapshot") or {})
            if isinstance(assignment.get("forge"), Mapping)
            else {}
        )
        snapshot_digest = str(snapshot.get("digest") or "").strip()
        target = assignment.get("target")
        if (
            not isinstance(source_contract, Mapping)
            or not snapshot_digest
            or not isinstance(target, Mapping)
            or not str(target.get("id") or "").strip()
        ):
            return None
        return {
            "schema": "adaos.builder.automation_continuation_checkpoint.v1",
            "mode": "resume_materialized_candidate",
            "source_task_id": source_task_id,
            "failure_id": str(source_failure.get("failure_id") or "").strip()
            or None,
            "trigger_failure_id": trigger_failure_id,
            "reason": "blocking_development_feedback",
            "source_snapshot_digest": snapshot_digest,
            "source_changed_paths": [],
            "source_continuation_contract": dict(source_contract),
            "allow_large_manifest_rewrite": False,
            "continuation_contract": _continuation_contract(),
            "created_at": _now_iso(),
        }

    def _latest_blocking_candidate_source(
        self,
        session: Mapping[str, Any],
        *,
        exclude_task_id: str,
    ) -> tuple[str, dict[str, Any], Path] | None:
        committed_paths: set[str] = set()
        for prior_task_id in reversed(
            [
                str(item).strip()
                for item in session.get("task_history") or []
                if str(item).strip() and str(item).strip() != exclude_task_id
            ]
        ):
            try:
                prior_task = self.factory.read_task(prior_task_id)
            except (KeyError, RuntimeError):
                continue
            result = prior_task.get("result")
            if (str(prior_task.get("status") or "").strip() == "completed"
                    and isinstance(result, Mapping)
                    and str(result.get("commit_hash") or "").strip()):
                # A later committed implementation supersedes the old dirty
                # candidate on exactly the paths it changed. Its subsequent
                # browser/infra failure must not revive an earlier partial
                # implementation over that newer source. Uncommitted paths
                # remain eligible; never infer coverage merely from status.
                committed_paths.update(
                    str(path).replace("\\", "/").strip("/")
                    for path in result.get("changed_paths") or []
                    if str(path).strip()
                )
            prior_failures = [
                dict(item)
                for item in prior_task.get("failure_history") or []
                if isinstance(item, Mapping)
            ]
            prior_failure = prior_failures[-1] if prior_failures else {}
            prior_run_root = Path(self.runs_root) / _safe_token(prior_task_id)
            if (
                str(prior_task.get("status") or "").strip() == "failed"
                and (
                    preservable_blocking_feedback_message(
                        prior_run_root, prior_failure
                    )
                    or _interrupted_model_candidate_failure(prior_failure)
                    or _retained_validation_boundary(prior_run_root, prior_failure)
                )
                and _preserved_candidate_has_changes(prior_run_root)
            ):
                if committed_paths:
                    candidate_paths = set(_preserved_candidate_changed_paths(prior_run_root))
                    if candidate_paths and candidate_paths <= committed_paths:
                        continue
                return prior_task_id, prior_failure, prior_run_root
        return None

    def retained_recovery_offer(self, object_type: str, object_id: str, *, session=None) -> dict[str, Any] | None:
        """Current owner evidence for an explicitly model-free retry."""
        session = session if session is not None else self.get_session(object_type, object_id)
        if not isinstance(session, Mapping) or session.get("status") not in {"failed", "completed"}:
            return None
        task_id = session.get("current_task_id")
        task = session.get("task") or {}
        result = session.get("last_result") or {}
        ready = session.get("completion_readiness") or {}
        failure = session.get("last_failure") or {}
        if not (
            task_id and task.get("task_id") == task_id and task.get("status") == "completed"
            and result.get("task_id") == task_id and result.get("commit_hash")
            and (task.get("result") or {}).get("commit_hash") == result["commit_hash"]
            and ready.get("task_id") == task_id
        ):
            return None
        browser_fault = (ready.get("browser_feedback") or {}).get("fault_attribution") or {}
        interrupted_coverage = session.get("complete_checkpoint_coverage") is True and (
            failure.get("stage") == "forge_checkpoint" and (failure.get("details") or {}).get("model_rerun_required") is False
            or failure.get("stage") == "browser_feedback" and browser_fault.get("classification") == "environment"
            and browser_fault.get("source_rewrite_authorized") is False)
        incomplete_legacy = session.get("status") == "completed" and ready.get("ok") or interrupted_coverage
        if incomplete_legacy:
            preliminary = self.checkpoint_coverage(session)
            if preliminary["ok"] or preliminary["unexpected_refs"]:
                return None
            current = self._workflow().describe(object_type, object_id)
            receipts = self._coverage_recovery_receipts(session, current)
            coverage = self.checkpoint_coverage(session, receipts)
            if not coverage["missing_refs"] or coverage["unexpected_refs"]:
                return None
            delivery = current.get("delivery") or {}
            state = current.get("automation") or {}
            retained = ((task.get("realize_request") or {}).get("artifacts") or {}).get("change_set")
            scope = _reviewed_change_scope(retained)
            primary = next((row for row in receipts if row.get("ok")
                            and row.get("kind") == object_type and row.get("name") == object_id), None)
            if (primary and scope and scope == _reviewed_change_scope(current.get("change") or current.get("change_set"))
                    and state.get("status") == "completed" and state.get("head_task_id") == task_id
                    and delivery.get("status") == "checkpoint" and delivery.get("checkpoint_change_id") == session.get("change_id")
                    and delivery.get("package_digest") == primary.get("package_digest")
                    and delivery.get("source_revision") == (primary.get("source_revision") or primary.get("commit"))):
                return {"task_id": task_id, "command": "start_trial", "operation": "builder.trial.prepare",
                    "recovery_command": "reconcile_checkpoint", "model_policy": "forbid",
                    "failed_stage": "checkpoint_coverage", "write_outcome": "reconcile_required",
                    "confirmation_required": True, "missing_refs": coverage["missing_refs"]}
        if session.get("status") == "completed" or ready.get("ok"):
            return None
        stage = failure.get("stage")
        if stage == "forge_checkpoint" and ready.get("stage") == stage:
            details = failure.get("details") or {}
            failed = [row for row in ready.get("vcs_checkpoints") or [] if not row.get("ok")]
            if (not failed or not session.get("change_id")
                    or details.get("preserved_task_id") != task_id
                    or details.get("recovery_command") != "reconcile_checkpoint"
                    or details.get("model_rerun_required") is not False):
                return None
            write_outcome = ("not_started" if len(failed) == len(ready.get("vcs_checkpoints") or [])
                             and all((row.get("recovery") or {}).get("write_outcome") == "not_started" for row in failed)
                             else "reconcile_required")
            recovery_command = "reconcile_checkpoint"
        elif _retained_finalization_pending(session):
            retained = ((task.get("realize_request") or {}).get("artifacts") or {}).get("change_set")
            current = self._workflow().describe(object_type, object_id)
            scope = _reviewed_change_scope(retained)
            if scope is None or scope != _reviewed_change_scope(current.get("change") or current.get("change_set")):
                return None
            recovery_command, write_outcome = "recover_validated_result", "not_applicable"
        else:
            return None
        return {"task_id": task_id, "command": "retry_automation", "operation": "builder.implementation.iterate",
                "recovery_command": recovery_command, "model_policy": "forbid",
                "failed_stage": stage, "write_outcome": write_outcome, "confirmation_required": True}

    def reconcile_checkpoint(
        self, *, object_type: str, object_id: str,
        expected_retained_recovery: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Explicitly reconcile failed Forge checkpoints for a validated task.

        This recovery never submits or runs Codex.  When a paired checkpoint is
        partial, it retains the original change id so already committed artifacts
        are verified and returned idempotently while only missing artifacts write.
        """

        with _LOCK:
            session = self.get_session(object_type, object_id)
            if not session:
                raise ValueError("automation_session_not_found")
            current = self.refresh_session(session)
            coverage_recovery = False
            if expected_retained_recovery is not None:
                actual = self.retained_recovery_offer(object_type, object_id, session=current)
                if actual != dict(expected_retained_recovery):
                    raise ValueError("The retained recovery changed; review the current task")
                coverage_recovery = actual.get("failed_stage") == "checkpoint_coverage"
                if coverage_recovery:
                    readiness = dict(current.get("completion_readiness") or {})
                    readiness["vcs_checkpoints"] = self._coverage_recovery_receipts(
                        current, self._workflow().describe(object_type, object_id))
                    current = {**current, "completion_readiness": readiness}
                    self._verify_coverage_recovery_sources(current, actual["missing_refs"])
            failure = (
                current.get("last_failure")
                if isinstance(current.get("last_failure"), Mapping)
                else {}
            )
            readiness = (
                current.get("completion_readiness")
                if isinstance(current.get("completion_readiness"), Mapping)
                else {}
            )
            checkpoints = [
                dict(item)
                for item in readiness.get("vcs_checkpoints") or []
                if isinstance(item, Mapping)
            ]
            task = (
                current.get("task") if isinstance(current.get("task"), Mapping) else {}
            )
            result = (
                current.get("last_result")
                if isinstance(current.get("last_result"), Mapping)
                else {}
            )
            if not coverage_recovery and (
                str(current.get("status") or "") != "failed"
                or str(failure.get("stage") or "") != "forge_checkpoint"
            ):
                raise ValueError(
                    "checkpoint reconciliation requires a Forge checkpoint failure"
                )
            if str(task.get("status") or "") != "completed" or not result:
                raise ValueError(
                    "checkpoint reconciliation requires a validated completed Codex result"
                )
            if not coverage_recovery and (not checkpoints or not any(
                not bool(item.get("ok")) for item in checkpoints
            )):
                raise ValueError(
                    "checkpoint reconciliation requires at least one failed artifact"
                )

            task_id = str(current.get("current_task_id") or "").strip()
            previous_change_id = str(current.get("change_id") or "").strip()
            partial_checkpoint = any(bool(item.get("ok")) for item in checkpoints)
            if not previous_change_id:
                raise ValueError(
                    "checkpoint reconciliation requires the original change id"
                )
            # A timeout can occur after Forge accepted the write. Reusing the
            # original idempotency identity is required even when no sibling
            # artifact was confirmed locally; minting a new change id could
            # turn one unresolved transaction into a duplicate commit.
            reconciliation_id = previous_change_id
            history = [
                dict(item)
                for item in current.get("reconciliation_history") or []
                if isinstance(item, Mapping)
            ]
            history.append(
                {
                    "stage": "forge_checkpoint",
                    "task_id": task_id,
                    "previous_change_id": previous_change_id or None,
                    "change_id": reconciliation_id,
                    "mode": "complete_coverage" if coverage_recovery else "resume_partial" if partial_checkpoint else "retry_exact",
                    "requested_at": _now_iso(),
                }
            )
            current["reconciliation_history"] = history[-20:]
            current["change_id"] = reconciliation_id
            current["status"] = "commit_ready"
            current["finalizing_task_id"] = task_id or None
            current.pop("reuse_confirmed_checkpoints", None)
            if coverage_recovery:
                current["complete_checkpoint_coverage"] = True
            current.pop("last_failure", None)
            current["updated_at"] = _now_iso()
            current["progress"] = {
                "task_id": task_id, "status": "commit_ready", "stage": "checkpoint_reconciliation",
                "message": "Reconciling the saved Forge checkpoint without repeating model work",
                "updated_at": current["updated_at"],
            }
            self._save_session(current)

        if self.background:
            self._launch_worker(str(current["session_id"]), recovery_only=True)
            return {"ok": True, "status": "automation_recovery_queued", "reconciled": False,
                    "model_started": False, "change_id": reconciliation_id,
                    "message": "Продолжается сохранение проверенного результата в Forge. Модель повторно не запускается.",
                    "session": current, "automation": self.project_session(current)}
        self._finalize_completed_session(current)
        reconciled = self.get_session(object_type, object_id) or current
        return {
            "ok": str(reconciled.get("status") or "") == "completed",
            "reconciled": True,
            "change_id": reconciliation_id,
            "session": reconciled,
            "automation": self.project_session(reconciled),
        }

    def _coverage_recovery_receipts(self, session: Mapping[str, Any], workflow: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Recover a lost *derived* primary receipt from the actual owner.

        Never infer a successful companion checkpoint from the primary alone.
        This compatibility recovery is needed if an earlier finalizer replaced
        its readiness projection before another gate failed.
        """
        rows = [dict(row) for row in (session.get("completion_readiness") or {}).get("vcs_checkpoints") or []
                if isinstance(row, Mapping)]
        kind, name = session.get("object_type"), session.get("object_id")
        if any(row.get("ok") and row.get("kind") == kind and row.get("name") == name for row in rows):
            return rows
        if session.get("complete_checkpoint_coverage") is not True or kind not in {"skill", "scenario"} or not name:
            return rows
        delivery, automation = workflow.get("delivery") or {}, workflow.get("automation") or {}
        change_id = session.get("change_id")
        if (delivery.get("status") != "checkpoint" or delivery.get("checkpoint_change_id") != change_id
                or automation.get("status") != "completed" or automation.get("head_task_id") != session.get("current_task_id")):
            return rows
        from adaos.services.agent_context import get_ctx
        from adaos.services.root.service import RootDeveloperService
        try:
            ctx = get_ctx()
            owner = RootDeveloperService(ctx=getattr(ctx, "authority_context", None) or ctx)
            publication = owner._artifact_publication_service(owner._load_config(), migrate_legacy_layouts=False)
            record = publication.load_pushed_source(kind, name)
            if (record.kind != kind or record.artifact_id != name or change_id not in record.change_ids
                    or record.source_ref.revision != delivery.get("source_revision")
                    or record.package.digest != delivery.get("package_digest") or not record.source_tree):
                return rows
            live = (self.dev_skills_root if kind == "skill" else self.dev_scenarios_root) / name
            publication.verify_pushed_source_content(record, live)
        except Exception:
            return rows
        return [*rows, {"ok": True, "kind": kind, "name": name, "version": record.package.version,
                       "source_revision": record.source_ref.revision, "commit": record.source_ref.revision,
                       "package_digest": record.package.digest, "source_tree": record.source_tree,
                       "reconciled_from": "pushed_source_receipt"}]

    def _verify_coverage_recovery_sources(self, session: Mapping[str, Any], missing_refs: Sequence[str]) -> None:
        """Do not extend an old completion to later, unqualified source edits."""
        from adaos.services.artifact_pipeline.source_snapshots import SourceSnapshot
        from adaos.services.artifact_pipeline.project_source_sync import project_component_source
        from adaos.services.root.service import create_zip_bytes

        task_id = str(session.get("current_task_id") or "")
        if not task_id or Path(task_id).name != task_id:
            raise ValueError("Invalid retained task identity")
        root = self.runs_root / task_id / "workspace"
        def git(*args):
            return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                  check=True, timeout=20, text=True, encoding="utf-8").stdout.strip()
        if git("rev-parse", "HEAD") != (session.get("last_result") or {}).get("commit_hash"):
            raise ValueError("Retained implementation revision has changed")
        for kind, name in self._required_checkpoint_artifacts(session):
            if f"{kind}:{name}" not in missing_refs:
                continue
            relative = f"{kind}s/{name}"
            if git("status", "--porcelain", "--untracked-files=normal", "--", relative):
                raise ValueError(f"Retained implementation source has changed: {kind}:{name}")
            live = (self.dev_skills_root if kind == "skill" else self.dev_scenarios_root) / name
            original = project_component_source(SourceSnapshot.from_archive(create_zip_bytes(root / relative)))
            current = project_component_source(SourceSnapshot.from_archive(create_zip_bytes(live)))
            if original.digest != current.digest:
                raise ValueError(f"DEV source differs from the retained implementation: {kind}:{name}")

    def repackage_checkpoint(
        self,
        *,
        object_type: str,
        object_id: str,
        publication_project_ref: str,
        actor: str,
        idempotency_key: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Reserve a new Project version for an unchanged validated checkpoint.

        Build-policy and release-ABI changes can make bytes rebuilt from an old
        Project version differ from the immutable release already cached under
        that version.  Resolving that conflict is trusted Forge work: the
        implementing model must not edit release metadata or rerun unchanged
        source.  This operation reuses exact successful component checkpoints,
        advances only the owning Project composition and rebinds the canonical
        Builder delivery checkpoint.
        """

        project_ref = str(publication_project_ref or "").strip()
        if (
            not project_ref.startswith("project:")
            or not project_ref.split(":", 1)[1].strip()
        ):
            raise ValueError(
                "checkpoint repackage requires publication_project_ref=project:<id>"
            )
        actor_ref = str(actor or "").strip()
        operation_key = str(idempotency_key or "").strip()
        if not actor_ref or not operation_key:
            raise ValueError("checkpoint repackage requires actor and idempotency key")

        with _LOCK:
            session = self.get_session(object_type, object_id)
            if not session:
                raise ValueError("automation_session_not_found")
            current = self.refresh_session(session)
            if str(current.get("status") or "") != "completed":
                raise ValueError("checkpoint repackage requires completed Automation")
            readiness = (
                current.get("completion_readiness")
                if isinstance(current.get("completion_readiness"), Mapping)
                else {}
            )
            checkpoints = [
                dict(item)
                for item in readiness.get("vcs_checkpoints") or []
                if isinstance(item, Mapping) and bool(item.get("ok"))
            ]
            if not checkpoints:
                raise ValueError(
                    "checkpoint repackage requires confirmed Forge checkpoints"
                )

            workflow = self._workflow().describe(object_type, object_id)
            workflow_automation = (
                workflow.get("automation")
                if isinstance(workflow.get("automation"), Mapping)
                else {}
            )
            delivery = (
                workflow.get("delivery")
                if isinstance(workflow.get("delivery"), Mapping)
                else {}
            )
            if str(workflow_automation.get("status") or "") != "completed":
                raise ValueError(
                    "checkpoint repackage requires completed canonical Automation"
                )
            delivery_status = str(delivery.get("status") or "")
            if delivery_status not in {"checkpoint", "rejected"}:
                raise ValueError(
                    "checkpoint repackage requires an exact retryable checkpoint "
                    "or a rejected immutable Trial"
                )

            primary = next(
                (
                    item
                    for item in checkpoints
                    if str(item.get("kind") or "").strip().lower().rstrip("s")
                    == str(object_type or "").strip().lower().rstrip("s")
                    and str(item.get("name") or "").strip()
                    == str(object_id or "").strip()
                ),
                None,
            )
            package_digest = str(
                primary.get("package_digest")
                if delivery_status == "rejected"
                else delivery.get("package_digest")
                or ""
            ).strip()
            source_revision = str(
                primary.get("source_revision") or primary.get("commit") or ""
                if delivery_status == "rejected"
                else delivery.get("source_revision") or ""
            ).strip()
            if not primary or (
                str(primary.get("package_digest") or "").strip() != package_digest
                or str(
                    primary.get("source_revision") or primary.get("commit") or ""
                ).strip()
                != source_revision
            ):
                raise ValueError(
                    "canonical delivery no longer matches the validated Forge checkpoint"
                )

            links = (
                current.get("links")
                if isinstance(current.get("links"), Mapping)
                else {}
            )
            linked_project_ref = str(
                links.get("development_ticket_project_ref")
                or links.get("project_ref")
                or ""
            ).strip()
            if linked_project_ref and linked_project_ref != project_ref:
                raise ValueError(
                    "checkpoint repackage Project does not match the Automation session"
                )

            repackage_id = self._change_id(
                session_id=str(current.get("session_id") or ""),
                iteration=int(current.get("iteration") or 0),
                seed=(
                    f"repackage:{operation_key}:{project_ref}:"
                    f"{package_digest}:{source_revision}"
                ),
            )
            repackage_session = {
                **current,
                "change_id": repackage_id,
                "current_task_id": str(
                    workflow_automation.get("head_task_id")
                    or current.get("current_task_id")
                    or ""
                ).strip(),
                "links": {**dict(links), "project_ref": project_ref},
            }
            # Canonical Builder has already accepted the old verification and
            # is therefore in trial_ready. Repackaging is a recovery Run, not
            # another implementation turn: explicitly invalidate that delivery,
            # re-enter Automation without increasing the model iteration, and
            # record the same validated task before reserving the new version.
            common_metadata = {
                "confirmed": True,
                "change_id": repackage_id,
                "task_id": repackage_session.get("current_task_id"),
                "purpose": "recovery",
            }
            if delivery_status == "checkpoint":
                self._workflow().transition(
                    object_type,
                    object_id,
                    "candidate_stale",
                    actor=actor_ref,
                    reason="Invalidate the old Project release identity before zero-model repackage",
                    metadata={
                        **common_metadata,
                        "candidate_id": str(delivery.get("candidate_id") or ""),
                        "rebase_plan": {
                            "stale_reason": "release_abi_repackage",
                            "source_change_id": str(
                                delivery.get("checkpoint_change_id") or ""
                            ),
                        },
                        "run_id": f"repackage:{operation_key}:invalidate",
                        "idempotency_key": f"{operation_key}:invalidate",
                    },
                )
            self._workflow().transition(
                object_type,
                object_id,
                "automation_iteration_started",
                actor=actor_ref,
                reason="Admit unchanged validated source for zero-model repackage",
                metadata={
                    **common_metadata,
                    "reconciliation": True,
                    "run_id": f"repackage:{operation_key}:admit",
                    "idempotency_key": f"{operation_key}:admit",
                },
            )
            self._workflow().transition(
                object_type,
                object_id,
                "automation_completed",
                actor=actor_ref,
                reason="Reuse the exact validated Automation task for Project repackage",
                metadata={
                    **common_metadata,
                    "version": self._project_version(object_type, object_id),
                    "snapshot_path": (
                        readiness.get("automation_snapshot", {}).get("path")
                        if isinstance(readiness.get("automation_snapshot"), Mapping)
                        else None
                    ),
                    "run_id": f"repackage:{operation_key}:complete",
                    "idempotency_key": f"{operation_key}:complete",
                },
            )
            project_checkpoint = self._ensure_project_composition_checkpoint(
                repackage_session,
                checkpoints=checkpoints,
            )
            transitioned = self._workflow().transition(
                object_type,
                object_id,
                "checkpoint_recorded",
                actor=actor_ref,
                reason=(
                    str(reason or "").strip()
                    or "Repackage an unchanged validated checkpoint after release ABI drift"
                ),
                metadata={
                    "confirmed": True,
                    "change_id": repackage_id,
                    "package_digest": package_digest,
                    "source_revision": source_revision,
                    "version": project_checkpoint.get("version"),
                    "checkpoint_ref": project_ref,
                    "task_id": repackage_session.get("current_task_id"),
                    "run_id": f"repackage:{operation_key}",
                    "idempotency_key": f"{operation_key}:checkpoint",
                    "purpose": "recovery",
                    "evidence_refs": [
                        f"project-checkpoint:{project_ref}@{project_checkpoint.get('version')}",
                        f"source:{source_revision}",
                    ],
                },
            )
            history = [
                dict(item)
                for item in current.get("repackage_history") or []
                if isinstance(item, Mapping)
            ]
            receipt = {
                "schema": "adaos.builder.checkpoint_repackage.v1",
                "operation_id": operation_key,
                "change_id": repackage_id,
                "project_ref": project_ref,
                "version": project_checkpoint.get("version"),
                "package_digest": package_digest,
                "source_revision": source_revision,
                "model_started": False,
                "recorded_at": _now_iso(),
            }
            history.append(receipt)
            current["repackage_history"] = history[-20:]
            current["updated_at"] = receipt["recorded_at"]
            self._save_session(current)

        return {
            "ok": True,
            "repackaged": True,
            "model_started": False,
            "receipt": receipt,
            "project_checkpoint": project_checkpoint,
            "workflow": transitioned.get("workflow"),
        }

    def recover_validated_result(
        self,
        *,
        object_type: str,
        object_id: str,
        permission_decision: Mapping[str, Any] | None = None,
        expected_retained_recovery: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Activate a preserved validated task result without rerunning Codex."""

        with _LOCK:
            session = self.get_session(object_type, object_id)
            if not session:
                raise ValueError("automation_session_not_found")
            current = self.refresh_session(session)
            if expected_retained_recovery is not None and self.retained_recovery_offer(
                object_type, object_id, session=current
            ) != dict(expected_retained_recovery):
                raise ValueError("The retained recovery changed; review the current task")
            current = self._restore_cancelled_browser_feedback_source(current)
            if permission_decision is not None:
                current["trial_permission_decision"] = (
                    self._record_trial_permission_decision(
                        current, permission_decision
                    )
                )
            task = (
                current.get("task") if isinstance(current.get("task"), Mapping) else {}
            )
            failure = (
                current.get("last_failure")
                if isinstance(current.get("last_failure"), Mapping)
                else {}
            )
            current_status = str(current.get("status") or "")
            task_id = str(current.get("current_task_id") or "").strip()
            task_status = str(task.get("status") or "")
            if current_status == "waiting_for_core" and task_status == "completed":
                current = self.refresh_session(current)
                return {
                    "ok": True, "status": current["status"], "recovered": False,
                    "model_started": False, "session": current,
                }
            pending_transition = str(
                current.get("pending_workflow_transition") or ""
            ).strip()
            readiness = (
                current.get("completion_readiness")
                if isinstance(current.get("completion_readiness"), Mapping)
                else {}
            )
            confirmed_primary_checkpoint = next(
                (
                    item
                    for item in readiness.get("vcs_checkpoints") or []
                    if isinstance(item, Mapping)
                    and bool(item.get("ok"))
                    and str(item.get("kind") or "").strip().lower().rstrip("s")
                    == str(current.get("object_type") or "").strip().lower().rstrip("s")
                    and str(item.get("name") or "").strip()
                    == str(current.get("object_id") or "").strip()
                    and str(item.get("package_digest") or "").strip()
                    and str(
                        item.get("source_revision") or item.get("commit") or ""
                    ).strip()
                ),
                None,
            )
            workflow_checkpoint_pending = bool(
                current_status == "completed"
                and readiness.get("ok")
                and confirmed_primary_checkpoint
                and not isinstance(readiness.get("workflow_checkpoint"), Mapping)
                and str(current.get("change_id") or "").strip()
            )
            trial_checkpoint_rebind_pending = False
            if (
                current_status == "completed"
                and readiness.get("ok")
                and confirmed_primary_checkpoint
                and isinstance(readiness.get("workflow_checkpoint"), Mapping)
                and str(current.get("change_id") or "").strip()
            ):
                try:
                    workflow = self._workflow().describe(
                        str(current.get("object_type") or ""),
                        str(current.get("object_id") or ""),
                    )
                except Exception:
                    workflow = {}
                workflow_automation = (
                    workflow.get("automation")
                    if isinstance(workflow.get("automation"), Mapping)
                    else {}
                )
                workflow_delivery = (
                    workflow.get("delivery")
                    if isinstance(workflow.get("delivery"), Mapping)
                    else {}
                )
                trial_checkpoint_rebind_pending = bool(
                    str(workflow_automation.get("status") or "") == "completed"
                    and str(workflow_automation.get("head_task_id") or "") == task_id
                    and str(workflow_delivery.get("status") or "") == "idle"
                    and str(workflow_delivery.get("reconciled_at") or "").strip()
                    and str(workflow_delivery.get("checkpoint_change_id") or "").strip()
                    == str(current.get("change_id") or "").strip()
                    and str(workflow_delivery.get("package_digest") or "").strip()
                    == str(
                        confirmed_primary_checkpoint.get("package_digest") or ""
                    ).strip()
                    and str(workflow_delivery.get("source_revision") or "").strip()
                    == str(
                        confirmed_primary_checkpoint.get("source_revision")
                        or confirmed_primary_checkpoint.get("commit")
                        or ""
                    ).strip()
                )
            recovered_transition_pending = (
                current_status == "completed"
                and bool(pending_transition)
                and isinstance(current.get("last_result"), Mapping)
                and not isinstance(current.get("completion_readiness"), Mapping)
            )
            validated_activation_pending = (
                current_status == "completed"
                and task_status == "completed"
                and isinstance(current.get("last_result"), Mapping)
                and not isinstance(current.get("completion_readiness"), Mapping)
            )
            interrupted_finalization_pending = (
                current_status == "commit_ready"
                and task_status == "completed"
                and isinstance(current.get("last_result"), Mapping)
                and str(current.get("finalizing_task_id") or "").strip() == task_id
            )
            if (
                current_status != "failed"
                and not recovered_transition_pending
                and not workflow_checkpoint_pending
                and not trial_checkpoint_rebind_pending
                and not validated_activation_pending
                and not interrupted_finalization_pending
            ):
                raise ValueError(
                    "validated result recovery requires a failed Automation task"
                )
            failure_stage = str(failure.get("stage") or "")
            native_activation_pending = bool(
                current_status == "failed"
                and task_status == "completed"
                and readiness.get("stage") == "activation"
                and readiness.get("task_id") == task_id
                and not readiness.get("ok")
                and isinstance(current.get("last_result"), Mapping)
            )
            if (
                recovered_transition_pending
                or workflow_checkpoint_pending
                or trial_checkpoint_rebind_pending
                or validated_activation_pending
                or interrupted_finalization_pending
                or native_activation_pending
                or task_status == "completed"
                and failure_stage
                in {
                    "snapshot",
                    "candidate_materialization",
                    "browser_feedback",
                    "preview_restoration",
                    "live_readiness",
                    "project_checkpoint",
                    "ui_materialization",
                    "aprobation_activation",
                    "trial_projection",
                }
                and isinstance(current.get("last_result"), Mapping)
            ):
                recovered_result = {
                    "ok": True,
                    "task_id": task_id,
                    "reused_validated_result": True,
                    "recovery_stage": (
                        "workflow_transition"
                        if recovered_transition_pending
                        else "workflow_checkpoint"
                        if workflow_checkpoint_pending
                        else "trial_checkpoint_rebind"
                        if trial_checkpoint_rebind_pending
                        else "validated_activation"
                        if validated_activation_pending
                        else "interrupted_finalization"
                        if interrupted_finalization_pending
                        else "activation"
                        if native_activation_pending
                        else failure_stage
                    ),
                }
                if (
                    bool(readiness.get("vcs_checkpoints"))
                    and self.checkpoint_coverage(current)["ok"]
                    and not recovered_transition_pending
                    and not validated_activation_pending
                ):
                    current["reuse_confirmed_checkpoints"] = True
                if trial_checkpoint_rebind_pending:
                    # The operator-facing reconciliation deliberately cleared
                    # an unknown Trial outcome.  Only a system-validated,
                    # previously persisted Forge receipt may restore the exact
                    # checkpoint; callers cannot supply replacement identities.
                    current["rebind_confirmed_checkpoint"] = True
            else:
                if task_status != "failed":
                    raise ValueError(
                        "validated result recovery requires a failed Automation task"
                    )
                if not bool(failure.get("retryable")):
                    raise ValueError(
                        "validated result recovery requires a retryable task failure"
                    )
                worker = (
                    self.worker_factory()
                    if self.worker_factory
                    else LocalSkillFactoryWorker(
                        state_dir=self.state_dir,
                        repo_root=self.repo_root,
                        dev_skills_root=self.dev_skills_root,
                        dev_scenarios_root=self.dev_scenarios_root,
                        runs_root=self.runs_root,
                        progress_callback=lambda recovered_task_id,
                        status,
                        message: self._on_worker_progress(
                            str(current.get("session_id") or ""),
                            recovered_task_id,
                            status,
                            message,
                        ),
                    )
                )
                recovered_result = worker.recover_validated_run(task_id)
                current = self.refresh_session(current)
                if current.get("status") == "waiting_for_core":
                    return {"ok": True, "status": "waiting_for_core", "recovered": True,
                            "model_started": False, "worker": recovered_result, "session": current}
                if str(current.get("status") or "") != "completed" or not isinstance(
                    current.get("last_result"), Mapping
                ):
                    raise RuntimeError(
                        "validated result recovery did not complete the Automation task"
                    )
            current["status"] = "commit_ready"
            current["finalizing_task_id"] = task_id
            current["progress"] = {
                "task_id": task_id,
                "status": "commit_ready",
                "message": "Finalizing recovered DEV activation and Forge checkpoints",
                "updated_at": _now_iso(),
            }
            current["updated_at"] = current["progress"]["updated_at"]
            if current.get("last_failure"):
                current.setdefault("recovery_history", []).append({
                    "task_id": task_id, "failure": current.pop("last_failure"), "resumed_at": current["updated_at"],
                })
            self._save_session(current)

        if self.background:
            self._launch_worker(str(current["session_id"]), recovery_only=True)
            return {"ok": True, "status": "automation_recovery_queued", "recovered": False,
                    "model_started": False, "worker": recovered_result,
                    "message": "Восстановление сохранённого результата выполняется. Новая модельная итерация не запускается.",
                    "session": current, "automation": self.project_session(current)}
        self._finalize_completed_session(current)
        reconciled = self.get_session(object_type, object_id) or current
        return {
            "ok": str(reconciled.get("status") or "") == "completed",
            "recovered": True,
            "worker": recovered_result,
            "session": reconciled,
            "automation": self.project_session(reconciled),
        }

    def _restore_cancelled_browser_feedback_source(
        self,
        session: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Rewind a source-clean browser repair to its validated source.

        Besides cancellation, a repair model may correctly report a blocking
        Core/Client development feedback item, or fail during platform setup,
        and make no candidate changes.
        Once the operator repairs that platform layer, explicit validated-result
        recovery must be able to rerun the independent gates without asking the
        model to rediscover or edit the already validated application.
        """

        current = copy.deepcopy(dict(session))
        task = current.get("task") if isinstance(current.get("task"), Mapping) else {}
        failure = (
            current.get("last_failure")
            if isinstance(current.get("last_failure"), Mapping)
            else {}
        )
        cancelled_repair = bool(
            str(current.get("status") or "") == "cancelled"
            and str(task.get("status") or "") == "cancelled"
        )
        platform_feedback_repair = bool(
            str(current.get("status") or "") == "failed"
            and str(task.get("status") or "") == "failed"
            and str(failure.get("stage") or "") == "development_feedback"
            and str(failure.get("failure_class") or "") == "capability_blocked"
        )
        platform_setup_repair = bool(
            str(current.get("status") or "") == "failed"
            and str(task.get("status") or "") == "failed"
            and str(failure.get("stage") or "")
            in {"workspace_preparing", "model_execution"}
            and str(failure.get("failure_class") or "") == "platform_failure"
        )
        if (
            not (cancelled_repair or platform_feedback_repair or platform_setup_repair)
            or not isinstance(current.get("pending_browser_feedback"), Mapping)
            or int(current.get("browser_feedback_repair_count") or 0) <= 0
        ):
            return current

        current_task_id = str(current.get("current_task_id") or "").strip()
        attempts = max(0, int(task.get("attempts") or 0))
        if attempts > 0 and not _preserved_candidate_is_clean(
            Path(self.runs_root) / _safe_token(current_task_id)
        ):
            return current
        task_history = [
            str(item).strip()
            for item in current.get("task_history") or []
            if str(item).strip()
        ]
        if not current_task_id or current_task_id not in task_history:
            return current
        current_index = len(task_history) - 1 - task_history[::-1].index(current_task_id)
        if current_index <= 0:
            return current
        completion_history = [
            dict(item)
            for item in current.get("completion_history") or []
            if isinstance(item, Mapping)
        ]

        def clean_platform_repair(task_id: str) -> bool:
            try:
                linked_task = self.factory.read_task(task_id)
            except (KeyError, RuntimeError):
                return False
            status = str(linked_task.get("status") or "").strip()
            if status not in {"cancelled", "failed"}:
                return False
            task_attempts = max(0, int(linked_task.get("attempts") or 0))
            if task_attempts > 0 and not _preserved_candidate_is_clean(
                Path(self.runs_root) / _safe_token(task_id)
            ):
                return False
            if status == "cancelled":
                return True
            if task_id == current_task_id:
                return platform_feedback_repair or platform_setup_repair
            failures = [
                dict(item)
                for item in linked_task.get("failure_history") or []
                if isinstance(item, Mapping)
            ]
            return bool(
                failures
                and str(failures[-1].get("stage") or "").strip()
                in {
                    "development_feedback",
                    "workspace_preparing",
                    "model_execution",
                }
                and (
                    str(failures[-1].get("stage") or "").strip()
                    == "development_feedback"
                    or str(failures[-1].get("failure_class") or "").strip()
                    == "platform_failure"
                )
            )

        source_task_id = ""
        completion: dict[str, Any] | None = None
        restored: dict[str, Any] | None = None
        skipped_repair_task_ids: list[str] = []
        for candidate_completion in reversed(completion_history):
            candidate_source = str(candidate_completion.get("task_id") or "").strip()
            repair = candidate_completion.get("browser_feedback_repair")
            if (
                not candidate_source
                or candidate_source not in task_history[:current_index]
                or not isinstance(repair, Mapping)
                or str(repair.get("status") or "").strip() != "queued"
            ):
                continue
            source_index = task_history.index(candidate_source)
            skipped = task_history[source_index + 1 : current_index + 1]
            if not skipped or not all(clean_platform_repair(item) for item in skipped):
                continue
            candidate_session = self._session_for_linked_task(
                current, candidate_source
            )
            candidate_task = (
                candidate_session.get("task")
                if isinstance(candidate_session, Mapping)
                and isinstance(candidate_session.get("task"), Mapping)
                else {}
            )
            if (
                not isinstance(candidate_session, Mapping)
                or str(candidate_task.get("status") or "") != "completed"
                or not isinstance(candidate_session.get("last_result"), Mapping)
            ):
                continue
            source_task_id = candidate_source
            completion = self._hydrate_readiness_compatibility(candidate_completion)
            restored = dict(candidate_session)
            skipped_repair_task_ids = list(skipped)
            break
        if not source_task_id or completion is None or restored is None:
            return current

        restored["iteration"] = max(0, int(completion.get("iteration") or 0))
        restored["task_history"] = task_history
        restored["completion_history"] = copy.deepcopy(
            list(current.get("completion_history") or [])
        )
        recovery_history = [
            dict(item)
            for item in current.get("cancelled_repair_recovery_history") or []
            if isinstance(item, Mapping)
        ]
        recovery_receipt = {
            "schema": "adaos.builder.cancelled_repair_recovery.v1",
            "cancelled_task_id": current_task_id,
            "source_task_id": source_task_id,
            "reason": (
                "clean_platform_setup_browser_repair_resolved"
                if platform_setup_repair
                else
                "clean_platform_feedback_browser_repair_resolved"
                if platform_feedback_repair
                else
                "clean_started_browser_feedback_repair_cancelled"
                if attempts > 0
                else "unstarted_browser_feedback_repair_cancelled"
            ),
            "recovered_at": _now_iso(),
        }
        if len(skipped_repair_task_ids) > 1:
            recovery_receipt["skipped_repair_task_ids"] = skipped_repair_task_ids
        recovery_history.append(recovery_receipt)
        restored["cancelled_repair_recovery_history"] = recovery_history[-20:]
        restored["updated_at"] = recovery_history[-1]["recovered_at"]
        self._save_session(restored, allow_lineage_rewind=True)
        return restored

    def status(
        self,
        *,
        object_type: str,
        object_id: str,
        include_session: bool = True,
    ) -> dict[str, Any]:
        if not include_session:
            cached = self._read_compact_status(object_type, object_id)
            if isinstance(cached, Mapping) and isinstance(cached.get("automation"), Mapping):
                return dict(cached)
        session = self.get_session(object_type, object_id)
        if not session:
            return {"ok": False, "error": "automation_session_not_found"}
        return self._with_trial_permission_review({
            "ok": True,
            "session": session if include_session else self.compact_session(session),
            "automation": self.project_session(session),
            "detail_available": not include_session,
        })

    def settle_worker_session(self, session: Mapping[str, Any]) -> dict[str, Any]:
        """Finish durable reconciliation from the owning worker, never a read."""
        current = self.refresh_session(session)
        current = self._reconcile_required_aprobation(current)
        if current.get('status') == 'completed':
            current = self._notify_completed_session(current)
        return current

    @staticmethod
    def _publication_permission_ticket_id(session: Mapping[str, Any]) -> str | None:
        if session.get("status") != "failed":
            return None
        gate = (session.get("completion_readiness") or {}).get("publication_gate_failure") or {}
        if gate.get("requires_user_decision") is True:
            return str(gate.get("ticket_id") or "").strip() or None
        return None

    @staticmethod
    def compact_session(session: Mapping[str, Any]) -> dict[str, Any]:
        from adaos.services.builder.repair import _aggregate_codex_usage

        task_history = [
            str(item).strip()
            for item in session.get("task_history") or []
            if str(item).strip()
        ]
        links = (
            session.get("links") if isinstance(session.get("links"), Mapping) else {}
        )
        compact_links = {
            key: copy.deepcopy(links.get(key))
            for key in (
                "development_ticket_id",
                "development_ticket_ids",
                "builder_repair_id",
                "builder_package_id",
                "development_ticket_component_ref",
                "development_ticket_owner_area",
                "development_ticket_project_ref",
                "development_ticket_project_id",
            )
            if links.get(key) not in (None, "", [])
        }
        readiness = (
            session.get("completion_readiness")
            if isinstance(session.get("completion_readiness"), Mapping)
            else {}
        )
        approval = (
            readiness.get("aprobation")
            if isinstance(readiness.get("aprobation"), Mapping)
            else {}
        )
        trial = (
            approval.get("trial")
            if isinstance(approval.get("trial"), Mapping)
            else approval
        )
        checks = [
            {
                key: item.get(key)
                for key in ("id", "status", "required", "message")
                if item.get(key) not in (None, "")
            }
            for item in readiness.get("checks") or []
            if isinstance(item, Mapping)
        ][:20]
        receipt = (
            session.get("codex_usage_accounting")
            if isinstance(session.get("codex_usage_accounting"), Mapping)
            else {}
        )
        current_usage = {
            key: receipt.get(key)
            for key in (
                "task_id",
                "status",
                "accuracy",
                "model_tokens",
                "input_tokens",
                "cached_input_tokens",
                "output_tokens",
                "reasoning_tokens",
                "total_tokens",
                "billable_tokens",
                "root_event_id",
                "recorded_at",
            )
            if receipt.get(key) is not None
        }
        failure = (
            session.get("last_failure")
            if isinstance(session.get("last_failure"), Mapping)
            else {}
        )
        progress = (
            session.get("progress")
            if isinstance(session.get("progress"), Mapping)
            else {}
        )
        usage_receipts = [
            dict(item)
            for item in session.get("codex_usage_history") or []
            if isinstance(item, Mapping)
        ]
        if receipt:
            usage_receipts.append(dict(receipt))
        unique_usage_receipts = {
            str(
                item.get("root_event_id")
                or item.get("idempotency_key")
                or item.get("task_id")
                or f"receipt:{index}"
            ).strip(): item
            for index, item in enumerate(usage_receipts)
        }
        return {
            "schema": "adaos.builder.automation_session_summary.v1",
            "execution_stages": task_execution_stages(session["task"])[-64:]
            if session.get("current_task_id") and isinstance(session.get("task"), Mapping)
            and session["current_task_id"] == session["task"].get("task_id")
            else [],
            "session_id": str(session.get("session_id") or "") or None,
            "object_type": str(session.get("object_type") or "") or None,
            "object_id": str(session.get("object_id") or "") or None,
            "status": str(session.get("status") or "starting"),
            "current_task_id": str(session.get("current_task_id") or "") or None,
            "task_history": {
                "count": len(task_history),
                "latest": task_history[-10:],
            },
            "iteration": int(session.get("iteration") or 0),
            "change_set_id": str(session.get("change_set_id") or "") or None,
            "change_id": str(session.get("change_id") or "") or None,
            "conversation_id": str(session.get("conversation_id") or "") or None,
            "webspace_id": str(session.get("webspace_id") or "desktop"),
            "links": compact_links,
            "progress": {
                key: progress.get(key)
                for key in ("task_id", "status", "message", "updated_at")
                if progress.get(key) not in (None, "")
            }
            or None,
            "completion": {
                "ok": bool(readiness.get("ok")),
                "task_id": readiness.get("task_id"),
                "checks": checks,
                "trial": {
                    **{
                        key: approval.get(key)
                        for key in ("ok", "mode")
                        if approval.get(key) not in (None, "")
                    },
                    **{
                        key: trial.get(key)
                        for key in (
                            "candidate_id",
                            "candidate_digest",
                            "version",
                            "status",
                        )
                        if trial.get(key) not in (None, "")
                    },
                },
            }
            if readiness
            else None,
            "publication_permission_ticket_id": BuilderAutomationService._publication_permission_ticket_id(session),
            "usage": {
                "current": current_usage,
                "aggregate": _aggregate_codex_usage(session),
                "receipt_count": len(unique_usage_receipts),
            },
            "failure": {
                key: failure.get(key)
                for key in ("failure_id", "stage", "error", "message", "retryable")
                if failure.get(key) not in (None, "")
            }
            or None,
            "created_at": session.get("created_at"),
            "updated_at": session.get("updated_at"),
        }

    def decide_aprobation(
        self,
        *,
        object_type: str,
        object_id: str,
        decision: str,
        actor: str,
        reason: str = "",
        rejection_class: str | None = None,
        expected_candidate_id: str | None = None,
        expected_candidate_digest: str | None = None,
    ) -> dict[str, Any]:
        """Accept, revise, or roll back one user-visible Builder Trial."""

        decision_token = str(decision or "").strip().lower()
        if decision_token not in {"accept", "accept_result", "revise", "rollback"}:
            raise ValueError("Trial decision must be accept, accept_result, revise, or rollback")
        actor_token = str(actor or "").strip()
        if not actor_token:
            raise ValueError("Trial decision requires actor")
        rejection_token = str(rejection_class or "").strip().lower()
        from adaos.services.development_feedback import REJECTION_CLASSES

        if rejection_token and rejection_token not in REJECTION_CLASSES:
            raise ValueError(f"unsupported Builder rejection class: {rejection_token}")
        if decision_token in {"accept", "accept_result"} and rejection_token:
            raise ValueError("an accepted Builder Trial cannot have a rejection class")
        kind, project_id = self._project_ref(object_type, object_id)
        with _LOCK:
            session = self.get_session(kind, project_id)
            if not session:
                raise ValueError("automation_session_not_found")
            current = self.refresh_session(session)
            readiness = (
                dict(current.get("completion_readiness"))
                if isinstance(current.get("completion_readiness"), Mapping)
                else {}
            )
            aprobation = (
                dict(readiness.get("aprobation"))
                if isinstance(readiness.get("aprobation"), Mapping)
                else {}
            )
            if not bool(aprobation.get("ok")):
                # A Trial can be entered through the canonical Builder
                # lifecycle without originating from a Dev Ticket.  Those
                # projects still need the same immutable Candidate receipt
                # before a desktop decision is accepted.  Reconstruct it
                # from the canonical Trial rather than treating the missing
                # ticket-specific projection as a missing RuntimeSelection.
                try:
                    aprobation = self._ensure_governed_aprobation_trial(
                        current,
                        aprobation,
                        record_update=False,
                    )
                except RuntimeError:
                    aprobation = {}
                if bool(aprobation.get("ok")):
                    readiness["aprobation"] = aprobation
                    current["completion_readiness"] = readiness
                    current = self._save_session(current)
            trial = (
                dict(aprobation.get("trial"))
                if isinstance(aprobation.get("trial"), Mapping)
                else {}
            )
            candidate_id = str(trial.get("candidate_id") or "").strip()
            candidate_digest = str(trial.get("candidate_digest") or "").strip()
            if (
                not bool(aprobation.get("ok"))
                or not candidate_id
                or not candidate_digest
            ):
                raise ValueError("reviewable Builder Trial is unavailable")
            expected_id = str(expected_candidate_id or "").strip()
            expected_digest = str(expected_candidate_digest or "").strip()
            if expected_id and expected_id != candidate_id:
                raise ValueError(
                    "Builder Trial candidate changed since it was displayed; refresh before deciding"
                )
            if expected_digest and expected_digest != candidate_digest:
                raise ValueError(
                    "Builder Trial candidate digest changed since it was displayed; refresh before deciding"
                )

        from adaos.sdk.builder import lifecycle

        accepted = decision_token in {"accept", "accept_result"}
        rollback: dict[str, Any] | None = None
        workflow_before = self._workflow().describe(kind, project_id)
        governed_before = (
            dict(workflow_before.get("governed"))
            if isinstance(workflow_before.get("governed"), Mapping)
            else {}
        )
        governed_state = str(governed_before.get("state") or "").strip()
        delivery_before = (
            dict(workflow_before.get("delivery"))
            if isinstance(workflow_before.get("delivery"), Mapping)
            else {}
        )
        publication_before = (
            dict(workflow_before.get("publication"))
            if isinstance(workflow_before.get("publication"), Mapping)
            else {}
        )
        release_record_before = (
            dict(publication_before.get("release_record"))
            if isinstance(publication_before.get("release_record"), Mapping)
            else {}
        )
        current_delivery = (
            str(delivery_before.get("candidate_id") or "").strip() == candidate_id
        )
        accepted_trial_recorded = any(
            isinstance(item, Mapping)
            and str(item.get("status") or "").strip().lower() == "accepted"
            for item in delivery_before.get("decision_observations") or []
        )
        current_publication = (
            str(publication_before.get("status") or "").strip() == "published"
            and str(
                release_record_before.get("candidate_id")
                or publication_before.get("candidate_id")
                or ""
            ).strip()
            == candidate_id
        )
        accepted_already = (
            accepted
            and current_delivery
            and (
                governed_state
                in {
                    "publication_ready",
                    "publication_waiting",
                    "published",
                }
                or accepted_trial_recorded
            )
        )
        published_already = accepted and current_publication
        if accepted_already:
            decision_result = {
                "ok": True,
                "accepted": True,
                "duplicate": True,
                "workflow": workflow_before,
            }
        else:
            decision_result = lifecycle.decide_trial(
                kind,
                project_id,
                accepted=accepted,
                actor=actor_token,
                idempotency_key=f"trial-decision:{candidate_id}:{decision_token}",
                expected_candidate_id=candidate_id,
                expected_candidate_digest=candidate_digest,
            )
        if not accepted:
            decided_candidate = (
                dict(decision_result.get("candidate"))
                if isinstance(decision_result.get("candidate"), Mapping)
                else {}
            )
            decided_trials = [
                dict(item)
                for item in decided_candidate.get("trials") or []
                if isinstance(item, Mapping)
            ]
            rollback = (
                dict(decided_trials[-1].get("rollback_receipt"))
                if decided_trials
                and isinstance(decided_trials[-1].get("rollback_receipt"), Mapping)
                else None
            )
            if rollback is None:
                raise RuntimeError("rejected Builder Trial has no rollback receipt")
        publication: dict[str, Any] | None = None
        component_update: dict[str, Any] | None = None
        component_update_projection: dict[str, Any] | None = None
        persisted = dict(current)
        persisted_aprobation = dict(aprobation)
        if decision_token == "accept_result":
            if published_already:
                raise ValueError("This Candidate is already published")
            persisted, reviewed = self._persist_aprobation_trial_state(
                persisted, persisted_aprobation, trial, status="reviewed",
                decision=decision_token, actor=actor_token,
            )
            self._record_component_update(persisted, reviewed)
            return {"ok": True, "status": "reviewed", "candidate_id": candidate_id,
                    "candidate_digest": candidate_digest, "workspace_committed": False}
        if accepted and not published_already:
            persisted, persisted_aprobation = self._persist_aprobation_trial_state(
                persisted,
                persisted_aprobation,
                trial,
                status="accepted",
                decision=decision_token,
                actor=actor_token,
            )
            # Persist the accepted notice, but do not rebuild the user
            # webspace for this transient state. Publication owns source
            # promotion and is followed by one final projection below.
            recorded_update = self._record_component_update(
                persisted,
                persisted_aprobation,
            )
            if recorded_update is None:
                raise RuntimeError(
                    "Builder Trial component update notice was not persisted"
                )
            component_update = dict(recorded_update)
            persisted_aprobation["component_update"] = component_update

        try:
            if accepted:
                publication = (
                    {
                        "ok": True,
                        "status": "published",
                        "duplicate": True,
                        "workflow": workflow_before,
                    }
                    if published_already
                    else lifecycle.publish_candidate(
                        kind,
                        project_id,
                        actor=actor_token,
                        idempotency_key=f"trial-publication:{candidate_id}",
                        expected_candidate_id=candidate_id,
                        expected_candidate_digest=candidate_digest,
                    )
                )
                if not bool(publication.get("ok", True)) or publication.get("error"):
                    raise RuntimeError(
                        str(
                            publication.get("error")
                            or "Builder Trial publication failed"
                        )
                    )

            workflow = self._workflow().describe(kind, project_id)
            delivery = (
                dict(workflow.get("delivery"))
                if isinstance(workflow.get("delivery"), Mapping)
                else {}
            )
            publication_state = (
                dict(workflow.get("publication"))
                if isinstance(workflow.get("publication"), Mapping)
                else {}
            )
            published_release_record = (
                dict(publication_state.get("release_record"))
                if isinstance(publication_state.get("release_record"), Mapping)
                else {}
            )
            if accepted and (
                str(publication_state.get("status") or "").strip() != "published"
                or str(
                    published_release_record.get("candidate_id")
                    or publication_state.get("candidate_id")
                    or ""
                ).strip()
                != candidate_id
            ):
                raise RuntimeError(
                    "Builder Trial publication did not durably publish the accepted candidate"
                )
        except Exception as exc:
            if accepted:
                failure_workflow = self._workflow().describe(kind, project_id)
                failure_publication = (
                    dict(failure_workflow.get("publication"))
                    if isinstance(failure_workflow.get("publication"), Mapping)
                    else {}
                )
                publication_status = (
                    str(failure_publication.get("status") or "publication_failed")
                    .strip()
                    .lower()
                )
                failure_status = (
                    "publication_unknown"
                    if publication_status in {"unknown", "publication_unknown"}
                    else "publication_failed"
                )
                error_text = str(exc).strip() or "Builder Trial publication failed"
                gate_result: dict[str, Any] | None = None
                try:
                    gate_result = self._report_publication_gate_failure(
                        persisted,
                        gate="publication",
                        error=error_text,
                        candidate_id=candidate_id,
                        evidence_refs=[
                            {
                                "type": "project_release",
                                "id": candidate_id,
                                "status": "failed",
                                "error": error_text,
                            }
                        ],
                    )
                except Exception:
                    _log.exception(
                        "failed to capture publication gate ticket project=%s:%s",
                        kind,
                        project_id,
                    )
                failure = {
                    "stage": "publication",
                    "status": failure_status,
                    "error": error_text,
                    "candidate_id": candidate_id,
                    "ticket_id": (
                        str(
                            (gate_result or {}).get("ticket", {}).get("ticket_id") or ""
                        ).strip()
                        or None
                    ),
                    "recorded_at": _now_iso(),
                }
                try:
                    persisted, persisted_aprobation = (
                        self._persist_aprobation_trial_state(
                            persisted,
                            persisted_aprobation,
                            trial,
                            status=failure_status,
                            decision=decision_token,
                            actor=actor_token,
                            failure=failure,
                        )
                    )
                    self._project_aprobation_state(persisted, persisted_aprobation)
                except Exception:
                    _log.exception(
                        "failed to project publication gate failure project=%s:%s",
                        kind,
                        project_id,
                    )
            raise RuntimeError(str(exc)) from exc
        evidence_refs = [
            {
                "type": "builder_trial",
                "id": candidate_id,
                "digest": candidate_digest,
                "status": "accepted" if accepted else "rejected",
                "decision": decision_token,
            }
        ]
        if accepted:
            evidence_refs.append(
                {
                    "type": "project_release",
                    "id": str(
                        publication_state.get("release")
                        or delivery.get("release")
                        or candidate_id
                    ),
                    "version": publication_state.get("version")
                    or delivery.get("version")
                    or trial.get("version"),
                    "digest": publication_state.get("release_digest")
                    or delivery.get("release_digest"),
                    "status": "published",
                }
            )
        elif rollback:
            rollback_status = str(rollback.get("status") or "").strip().lower()
            evidence_refs.append(
                {
                    "type": "trial_workspace_rollback",
                    "id": candidate_id,
                    "status": (
                        "completed"
                        if rollback_status in {"rolled_back", "detached", "completed"}
                        else "failed"
                    ),
                }
            )

        from adaos.services.development_tickets import DevelopmentTicketService

        ticket_service = DevelopmentTicketService(state_dir=self.state_dir)
        links = (
            dict(current.get("links"))
            if isinstance(current.get("links"), Mapping)
            else {}
        )
        ticket_ids = list(
            dict.fromkeys(
                [
                    str(links.get("development_ticket_id") or "").strip(),
                    *[
                        str(item).strip()
                        for item in links.get("development_ticket_ids") or []
                        if str(item).strip()
                    ],
                ]
            )
        )
        development_feedback: dict[str, Any] | None = None
        development_feedback_error: str | None = None
        if not accepted:
            try:
                development_feedback = self._record_trial_rejection_feedback(
                    current,
                    object_type=kind,
                    object_id=project_id,
                    decision=decision_token,
                    actor=actor_token,
                    reason=str(reason or "").strip(),
                    rejection_class=rejection_token or None,
                    candidate_id=candidate_id,
                    candidate_digest=candidate_digest,
                    ticket_ids=ticket_ids,
                    evidence_refs=evidence_refs,
                )
                evidence_refs.append(
                    {
                        "type": "development_feedback",
                        "id": development_feedback["feedback_id"],
                        "category": development_feedback["category"],
                        "status": development_feedback["status"],
                    }
                )
            except Exception as exc:
                development_feedback_error = f"{type(exc).__name__}: {exc}"
                _log.exception(
                    "failed to capture Builder Trial rejection feedback project=%s:%s candidate=%s",
                    kind,
                    project_id,
                    candidate_id,
                )
        persisted, persisted_aprobation = self._persist_aprobation_trial_state(
            persisted,
            persisted_aprobation,
            trial,
            status="published" if accepted else "rejected",
            decision=decision_token,
            actor=actor_token,
        )
        if development_feedback:
            persisted_aprobation["development_feedback_ref"] = development_feedback[
                "feedback_id"
            ]
        if rollback is not None:
            persisted_aprobation["rollback"] = rollback
        persisted, persisted_aprobation, component_update_projection = (
            self._project_aprobation_state(persisted, persisted_aprobation)
        )
        component_update = dict(persisted_aprobation["component_update"])
        closed_gate_failures = (
            ticket_service.close_publication_gate_failures(
                component_type=kind,
                component_id=project_id,
                actor=actor_token,
                evidence_refs=evidence_refs,
                resolved_by_version=str(
                    publication_state.get("version")
                    or delivery.get("version")
                    or trial.get("version")
                    or ""
                ).strip()
                or None,
                resolved_by_overlay=candidate_id,
            )
            if accepted
            else []
        )
        reopened_gate_failures = (
            []
            if accepted
            else ticket_service.reopen_publication_gate_failures(
                component_type=kind,
                component_id=project_id,
                actor=actor_token,
                reason=str(reason or "").strip()
                or "The validated Trial candidate was rejected.",
                evidence_refs=evidence_refs,
                exclude_ticket_ids=ticket_ids,
            )
        )

        # Tickets become verified/closed only after the accepted release and
        # its user-visible notice are both projected into the target runtime.
        tickets: list[dict[str, Any]] = []
        for ticket_id in (item for item in ticket_ids if item):
            ticket = ticket_service.get_ticket(ticket_id)
            if not ticket:
                continue
            if accepted:
                if str(ticket.get("status") or "") == "resolved":
                    ticket = ticket_service.verify_ticket(
                        ticket_id,
                        actor=actor_token,
                        evidence_refs=evidence_refs,
                        notes=str(reason or "").strip()
                        or "User accepted the Builder Trial.",
                    )["ticket"]
                if str(ticket.get("status") or "") == "verified":
                    ticket = ticket_service.close_ticket(
                        ticket_id,
                        actor=actor_token,
                        reason="verified",
                        evidence_refs=evidence_refs,
                    )
            else:
                ticket = ticket_service.reopen_ticket(
                    ticket_id,
                    actor=actor_token,
                    reason=str(reason or "").strip()
                    or (
                        "User requested another Builder iteration."
                        if decision_token == "revise"
                        else "User rolled back the trial update."
                    ),
                    evidence_refs=evidence_refs,
                )
                ticket = ticket_service.comment_ticket(
                    ticket_id,
                    actor=actor_token,
                    body=str(reason or "").strip()
                    or (
                        "Trial rejected; prepare a revised candidate."
                        if decision_token == "revise"
                        else "Trial rolled back to the previous runtime."
                    ),
                    evidence_refs=evidence_refs,
                )
            tickets.append(ticket)

        return {
            "ok": True,
            "decision": decision_token,
            "candidate_id": candidate_id,
            "decision_result": decision_result,
            "publication": publication,
            "rollback": rollback,
            "workflow": workflow,
            "tickets": tickets,
            "evidence_refs": evidence_refs,
            "component_update": component_update,
            "component_update_projection": component_update_projection,
            "closed_publication_gate_failures": closed_gate_failures,
            "reopened_publication_gate_failures": reopened_gate_failures,
            "development_feedback": development_feedback,
            "development_feedback_error": development_feedback_error,
        }

    def _record_trial_rejection_feedback(
        self,
        session: Mapping[str, Any],
        *,
        object_type: str,
        object_id: str,
        decision: str,
        actor: str,
        reason: str,
        rejection_class: str | None,
        candidate_id: str,
        candidate_digest: str,
        ticket_ids: Sequence[str],
        evidence_refs: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Record a rejected Trial as evidence without guessing its diagnosis."""

        from adaos.services.development_feedback import DevelopmentFeedbackService

        route_by_class = {
            "requirement_ambiguity": "user_clarification",
            "builder_misread_user": "builder_retry",
            "sdk_doc_ambiguity": "sdk_documentation",
            "sdk_capability_gap": "sdk_api_implementation",
            "weak_patch": "builder_retry",
            "insufficient_validation": "validation_expansion",
        }
        links = (
            session.get("links") if isinstance(session.get("links"), Mapping) else {}
        )
        relation_refs = [
            {
                "type": "builder_session",
                "id": str(session.get("session_id") or "").strip(),
            },
            {"type": "builder_trial", "id": candidate_id},
        ]
        current_task_id = str(session.get("current_task_id") or "").strip()
        if current_task_id:
            relation_refs.append({"type": "builder_task", "id": current_task_id})
        for repair_id in dict.fromkeys(
            str(value).strip()
            for value in (
                links.get("builder_repair_id"),
                links.get("repair_id"),
                *(links.get("builder_repair_ids") or []),
            )
            if str(value or "").strip()
        ):
            relation_refs.append({"type": "builder_repair", "id": repair_id})
        for ticket_id in dict.fromkeys(
            str(value).strip() for value in ticket_ids if str(value).strip()
        ):
            relation_refs.append({"type": "development_ticket", "id": ticket_id})
        relation_refs = [item for item in relation_refs if item.get("id")]
        component_ref = f"{object_type}:{object_id}"
        try:
            project_ref = self._context_project_ref(
                session=session,
                component_ref=component_ref,
                fallback_project_id=object_id,
            )
        except (OSError, ValueError):
            project_ref = f"project:{object_id}"
        ticket_component_ref = str(
            links.get("development_ticket_component_ref") or ""
        ).strip()
        target_refs = list(
            dict.fromkeys(
                value
                for value in (project_ref, component_ref, ticket_component_ref)
                if value
            )
        )
        qualification_status = "qualified" if rejection_class else "needs_qualification"
        route_hint = route_by_class.get(rejection_class or "", "bounded_qualification")
        recommendation = (
            f"Route the rejection to {route_hint.replace('_', ' ')}."
            if rejection_class
            else (
                "Qualify the rejection before choosing user clarification, Builder retry, "
                "SDK/API work, or validation expansion."
            )
        )
        observed_reason = (
            reason or "The user rejected the current Builder Trial without a note."
        )
        result = DevelopmentFeedbackService(state_dir=self.state_dir).capture(
            source="human_review",
            category="result_rejected",
            summary=f"Builder Trial result rejected for {component_ref}",
            blocking=True,
            confidence=1.0,
            impact=["correctness", "comprehension"],
            target_refs=target_refs,
            details=observed_reason,
            recommendation=recommendation,
            evidence_refs=[
                *evidence_refs,
                {
                    "type": "user_response",
                    "actor": actor,
                    "decision": decision,
                    "reason": reason or None,
                    "candidate_id": candidate_id,
                    "candidate_digest": candidate_digest,
                },
            ],
            relation_refs=relation_refs,
            classification={
                "schema": "adaos.builder.rejection_qualification.v1",
                "status": qualification_status,
                "rejection_class": rejection_class,
                "diagnosis_confidence": 1.0 if rejection_class else 0.0,
                "route_hint": route_hint,
                "decision": decision,
            },
            dedup_key=f"builder-trial-rejection:{candidate_digest or candidate_id}:{decision}",
            actor=actor,
            idempotent_replay=True,
        )
        return dict(result["feedback"])

    def projection(
        self,
        *,
        object_type: str | None = None,
        object_id: str | None = None,
        webspace_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Read persisted state only; execution and recovery belong to workers.

        In particular, a browser poll must not adopt its conversation, finalize
        a candidate, report usage, or publish a completion notification.
        ``conversation_id`` remains accepted for SDK compatibility, not authority.
        """
        compact_reader = getattr(self, '_read_compact_status', None)
        if object_type and object_id and callable(compact_reader):
            cached = compact_reader(str(object_type), str(object_id))
            identity = (cached or {}).get('session') or {}
            if (identity.get('object_type') == str(object_type)
                    and identity.get('object_id') == str(object_id)
                    and isinstance((cached or {}).get('automation'), Mapping)
                    and 'model_activity' in cached['automation']):
                return dict(cached)
        session = (
            self.get_session(str(object_type), str(object_id))
            if object_type and object_id
            else self.find_active_session(webspace_id=webspace_id)
        )
        if not session:
            return {
                "ok": False,
                "error": "automation_session_not_found",
                "automation": self.empty_projection(webspace_id=webspace_id),
            }
        return self._with_trial_permission_review({
            "ok": True,
            "session": session,
            "automation": self.project_session(session),
        })

    def _reconcile_required_aprobation(
        self,
        session: Mapping[str, Any],
    ) -> dict[str, Any]:
        current = dict(session)
        readiness = (
            current.get("completion_readiness")
            if isinstance(current.get("completion_readiness"), Mapping)
            else {}
        )
        aprobation = (
            readiness.get("aprobation")
            if isinstance(readiness.get("aprobation"), Mapping)
            else {}
        )
        if (
            str(current.get("status") or "").strip() == "completed"
            and bool(readiness.get("ok"))
            and self._session_requires_aprobation_trial(current)
            and not self._aprobation_trial_ready(aprobation)
        ):
            _log.info(
                "reconciling required Dev Ticket aprobation session=%s task=%s",
                current.get("session_id"),
                current.get("current_task_id"),
            )
            reconciled = self._reconcile_completed_workflow(current)
            if reconciled is None:
                _log.warning(
                    "Dev Ticket aprobation reconciliation declined by workflow guard "
                    "session=%s task=%s change=%s",
                    current.get("session_id"),
                    current.get("current_task_id"),
                    current.get("change_id"),
                )
            return reconciled or current
        if (
            str(current.get("status") or "").strip() == "completed"
            and bool(readiness.get("ok"))
            and self._session_requires_aprobation_trial(current)
            and self._aprobation_trial_ready(aprobation)
            and (
                not isinstance(aprobation.get("component_update_projection"), Mapping)
                or not bool(aprobation.get("component_update_projection", {}).get("ok"))
            )
        ):
            _log.info(
                "reconciling missing component update projection session=%s task=%s",
                current.get("session_id"),
                current.get("current_task_id"),
            )
            notice = self._record_component_update(current, aprobation)
            if notice is None:
                raise RuntimeError(
                    "Builder Trial component update notice was not persisted"
                )
            projection = self._refresh_component_update_projection(current, aprobation)
            reconciled_aprobation = dict(aprobation)
            reconciled_aprobation["component_update"] = notice
            if projection is not None:
                reconciled_aprobation["component_update_projection"] = projection
            reconciled_readiness = dict(readiness)
            reconciled_readiness["aprobation"] = reconciled_aprobation
            current["completion_readiness"] = reconciled_readiness
            current["updated_at"] = _now_iso()
            self._save_session(current)
            readiness = reconciled_readiness
        if (
            str(current.get("status") or "").strip() == "completed"
            and bool(readiness.get("ok"))
            and self._session_requires_aprobation_trial(current)
            and self._aprobation_trial_ready(
                readiness.get("aprobation")
                if isinstance(readiness.get("aprobation"), Mapping)
                else {}
            )
            and readiness.get("resolved_publication_gate_failures") is None
        ):
            reconciled_readiness = dict(readiness)
            reconciled_readiness["resolved_publication_gate_failures"] = (
                self._resolve_publication_gate_findings_for_trial(
                    current,
                    reconciled_readiness,
                )
            )
            current["completion_readiness"] = reconciled_readiness
            current["updated_at"] = _now_iso()
            self._save_session(current)
        return current

    @staticmethod
    def _aprobation_trial_ready(value: Mapping[str, Any] | None) -> bool:
        receipt = dict(value) if isinstance(value, Mapping) else {}
        if (
            not bool(receipt.get("ok"))
            or str(receipt.get("mode") or "").strip()
            != "immutable_candidate_trial_workspace"
        ):
            return False
        trial = (
            dict(receipt.get("trial"))
            if isinstance(receipt.get("trial"), Mapping)
            else {}
        )
        if (
            str(trial.get("status") or "").strip()
            not in {"trial", "accepted", "published"}
            or not str(trial.get("candidate_id") or "").strip()
            or not str(trial.get("candidate_digest") or "").strip()
        ):
            return False
        activation = (
            dict(receipt.get("activation"))
            if isinstance(receipt.get("activation"), Mapping)
            else {}
        )
        binding = (
            dict(activation.get("runtime_binding"))
            if isinstance(activation.get("runtime_binding"), Mapping)
            else {}
        )
        activation_candidate = (
            dict(activation.get("candidate_ref"))
            if isinstance(activation.get("candidate_ref"), Mapping)
            else {}
        )
        candidate_id = str(trial.get("candidate_id") or "").strip()
        bound_path = Path(str(binding.get("path") or "").strip())
        canonical_shape = bool(
            bound_path.name == candidate_id and bound_path.parent.name == "trials"
        )
        materialized = bool(
            not bound_path.is_absolute()
            or (bound_path / ".adaos" / "workspace.lock.json").is_file()
        )
        return bool(
            str(activation.get("status") or "").strip() in {"active", "completed"}
            and str(activation_candidate.get("candidate_id") or candidate_id).strip()
            == candidate_id
            and str(binding.get("kind") or "").strip() == "isolated_trial_workspace"
            and str(binding.get("authority") or "").strip() == "immutable_candidate"
            and canonical_shape
            and materialized
        )

    @staticmethod
    def empty_projection(*, webspace_id: str | None = None) -> dict[str, Any]:
        return {
            "schema": AUTOMATION_PROJECTION_SCHEMA,
            "stage": "automation",
            "status": "idle",
            "phase": "idle",
            "model_activity": None,
            "busy": False,
            "terminal": False,
            "can_submit": False,
            "webspace_id": str(webspace_id or "desktop"),
            "project": None,
            "iteration": 0,
            "task_id": None,
            "steps": BuilderAutomationService._step_projection("idle"),
            "created_at": None,
            "updated_at": None,
        }

    @staticmethod
    def _model_activity(
        session_id: str | None,
        task_id: str,
        task: Mapping[str, Any],
        result: Mapping[str, Any],
        result_task_id: str,
    ) -> dict[str, Any]:
        """Only evidence owned by this invocation can settle a model activity."""
        state = "unobserved"
        origin = {}
        evidence = None
        if task_id and task.get("task_id") == task_id:
            request = task.get("realize_request") or {}
            links = request.get("links") or {}
            if links.get("automation_session_id") == session_id:
                scope = links.get("reply_scope") or links
                origin = {key: scope[key] for key in ("webspace_id", "conversation_id", "topic_id")
                          if isinstance(scope.get(key), str) and scope[key]}
            if task.get("status") == "queued":
                state = "queued"
            elif task.get("status") == "assigned":
                state = "awaiting_result"
            history = task.get("failure_history") or []
            failure = history[-1] if history and isinstance(history[-1], Mapping) else {}
            classification = (failure.get("details") or {}).get("classification") or {}
            if (classification.get("model_outcome") == "unconfirmed" or (
                    failure.get("stage") == "model_execution"
                    and failure.get("message") == "Worker supervisor stopped before Codex turn completed")):
                state, evidence = "reconciliation_required", "worker_interruption"
        if task_id and result_task_id == task_id and result.get("status") == "completed":
            provenance = result.get("provenance") or {}
            if provenance.get("model_outcome") == "completed" or provenance.get("execution_strategy") in {
                "codex", "codex_continuation"
            }:
                state, evidence = "result_recorded", "task_result"
        return {
            "session_id": session_id,
            "task_id": task_id or None,
            "status": state,
            "evidence": evidence,
            "reply_scope": origin,
            "next_action": "get_diagnostics" if state == "reconciliation_required" else None,
        }

    @staticmethod
    def project_session(session: Mapping[str, Any]) -> dict[str, Any]:
        status = str(session.get("status") or "starting").strip() or "starting"
        task = session.get("task") if isinstance(session.get("task"), Mapping) else {}
        current_task_id = str(session.get('current_task_id') or task.get('task_id') or '').strip()
        result = (
            session.get("last_result")
            if isinstance(session.get("last_result"), Mapping)
            else {}
        )
        result_task_id = str(result.get('task_id') or dict(result.get('provenance') or {}).get('task_id')
            or str(result.get('local_run_ref') or '').removeprefix('skill-factory-run:')).strip()
        if current_task_id and result_task_id and result_task_id != current_task_id:
            result = {}
        provenance = (
            result.get("provenance")
            if isinstance(result.get("provenance"), Mapping)
            else {}
        )
        usage_receipt = (
            session.get("codex_usage_accounting")
            if isinstance(session.get("codex_usage_accounting"), Mapping)
            else {}
        )
        if (current_task_id and usage_receipt.get('task_id')
                and usage_receipt['task_id'] != current_task_id):
            usage_receipt = {}
        forge = task.get("forge") if isinstance(task.get("forge"), Mapping) else {}
        failure = (
            session.get("last_failure")
            if isinstance(session.get("last_failure"), Mapping)
            else {}
        )
        progress = (
            session.get("progress")
            if isinstance(session.get("progress"), Mapping)
            else {}
        )
        local_run = (
            session.get("local_run")
            if isinstance(session.get("local_run"), Mapping)
            else {}
        )
        budget_usage = BuilderAutomationService._budget_usage_projection(
            status=status,
            task=task,
            local_run=local_run,
            declared_budget=(
                session.get("execution_budget")
                if isinstance(session.get("execution_budget"), Mapping)
                else None
            ),
            usage_receipt=usage_receipt,
            execution_strategy=str(
                result.get("execution_strategy")
                or provenance.get("execution_strategy")
                or usage_receipt.get("execution_strategy")
                or ""
            ).strip()
            or None,
        )
        readiness = (
            session.get("completion_readiness")
            if isinstance(session.get("completion_readiness"), Mapping)
            else {}
        )
        aprobation = (
            readiness.get("aprobation")
            if isinstance(readiness.get("aprobation"), Mapping)
            else {}
        )
        error = (
            str(
                failure.get("error")
                or failure.get("message")
                or task.get("error")
                or ""
            ).strip()
            or None
        )
        clarification = (
            session.get("clarification")
            if failure.get("failure_class") == "user_input_required"
            else None
        )
        awaiting_input = (
            bool(clarification) and clarification.get("status") != "completed"
        )
        local_run_ref = str(result.get("local_run_ref") or "").strip()
        if (
            not local_run_ref
            and current_task_id
            and Path(current_task_id).name == current_task_id
        ):
            local_run_ref = f"skill-factory-run:{current_task_id}"
        return {
            "schema": AUTOMATION_PROJECTION_SCHEMA,
            "stage": "automation",
            "session_id": str(session.get("session_id") or "") or None,
            "status": "awaiting_input" if awaiting_input else status,
            "run_status": status,
            "model_activity": BuilderAutomationService._model_activity(
                session.get("session_id"), current_task_id, task, result, result_task_id
            ),
            "run_terminal": status in _TERMINAL_STATUSES,
            "waiting_for_input": awaiting_input,
            "clarification": copy.deepcopy(clarification),
            "phase": "clarification"
            if awaiting_input
            else BuilderAutomationService._phase_for_status(status),
            "busy": status in _ACTIVE_STATUSES,
            "terminal": not awaiting_input and status in _TERMINAL_STATUSES,
            "can_submit": not bool(clarification)
            and status
            in {"waiting_for_core", "completed", "failed", "cancelled", "expired"},
            "webspace_id": str(session.get("webspace_id") or "desktop"),
            "project": {
                "type": str(session.get("object_type") or ""),
                "id": str(session.get("object_id") or ""),
                "companion_skill_ids": BuilderAutomationService._session_companion_skill_ids(
                    session
                ),
            },
            "source_prototype_version": str(
                session.get("source_prototype_version") or ""
            ).strip()
            or None,
            "prototype_handoff_digest": str(
                dict(session.get("prototype_handoff") or {}).get("digest") or ""
            )
            or None,
            "iteration": int(session.get("iteration") or 0),
            "task_id": current_task_id or None,
            "change_set_id": str(session.get("change_set_id") or "").strip() or None,
            "change_id": str(session.get("change_id") or "").strip() or None,
            "result_branch": str(
                result.get("branch") or forge.get("branch") or ""
            ).strip()
            or None,
            "steps": BuilderAutomationService._step_projection(
                "in_progress" if awaiting_input else status
            ),
            "progress": dict(progress) if progress else None,
            "summary": str(result.get("summary") or result.get("message") or "").strip()
            or None,
            "budget_usage": budget_usage,
            "delivery": {
                "aprobation_required": BuilderAutomationService._session_requires_aprobation_trial(
                    session
                ),
                "aprobation_ready": bool(aprobation.get("ok")),
                "mode": str(aprobation.get("mode") or "").strip() or None,
            },
            "error": None if awaiting_input else error,
            "failure_id": str(failure.get("failure_id") or "").strip() or None,
            "failure_stage": str(failure.get("stage") or "").strip() or None,
            "retryable": bool(failure.get("retryable")) if failure else None,
            "recovery": copy.deepcopy(failure.get("details"))
                if failure.get("failure_class") == "environment_interruption" else None,
            "links": dict(session.get("links"))
            if isinstance(session.get("links"), Mapping)
            else {},
            "diagnostic_hint": (
                "Ответьте на вопросы и явно подтвердите продолжение Автоматизации."
                if awaiting_input
                else "Исправьте причину и отправьте уточнение в Автоматизации, чтобы запустить новую итерацию."
                if error
                else None
            ),
            "evidence": {
                "local_run_ref": local_run_ref or None,
                "diagnostics_available": bool(current_task_id),
            }
            if local_run
            else None,
            # ``created_at`` is the durable Automation-start boundary.  It is
            # intentionally projected alongside ``updated_at`` so independent
            # schedulers and evaluators can prove a preregistered execution
            # order without reading Builder's private session file.
            "created_at": session.get("created_at"),
            "updated_at": session.get("updated_at"),
        }

    @staticmethod
    def _budget_usage_projection(
        *,
        status: str,
        task: Mapping[str, Any],
        local_run: Mapping[str, Any],
        declared_budget: Mapping[str, Any] | None = None,
        usage_receipt: Mapping[str, Any] | None = None,
        execution_strategy: str | None = None,
    ) -> dict[str, Any] | None:
        realize_request = (
            task.get("realize_request")
            if isinstance(task.get("realize_request"), Mapping)
            else {}
        )
        artifacts = (
            realize_request.get("artifacts")
            if isinstance(realize_request.get("artifacts"), Mapping)
            else {}
        )
        declared = (
            dict(artifacts.get("execution_budget"))
            if isinstance(artifacts.get("execution_budget"), Mapping)
            else dict(declared_budget)
            if isinstance(declared_budget, Mapping)
            else None
        )
        usage = BuilderAutomationService._codex_run_usage(local_run)
        if not usage and isinstance(usage_receipt, Mapping):
            usage = {
                key: usage_receipt.get(key)
                for key in (
                    "model_tokens",
                    "input_tokens",
                    "cached_input_tokens",
                    "output_tokens",
                    "reasoning_tokens",
                    "attempts",
                    "accuracy",
                )
                if usage_receipt.get(key) is not None
            }
        started_raw = str(
            task.get("assigned_at") or task.get("created_at") or ""
        ).strip()
        finished_raw = str(task.get("updated_at") or "").strip()
        wall_seconds = 0.0
        try:
            started = datetime.fromisoformat(started_raw.replace("Z", "+00:00"))
            if status in _TERMINAL_STATUSES and finished_raw:
                finished = datetime.fromisoformat(finished_raw.replace("Z", "+00:00"))
            else:
                finished = datetime.now(timezone.utc)
            wall_seconds = max(0.0, (finished - started).total_seconds())
        except (TypeError, ValueError):
            pass
        if declared is None and not usage and not started_raw:
            return None
        declared_model_tokens = 0
        if declared:
            try:
                declared_model_tokens = int(
                    declared.get("max_model_tokens") or declared.get("max_tokens") or 0
                )
            except (TypeError, ValueError):
                declared_model_tokens = 0
        observed_model_tokens = int(usage.get("model_tokens") or 0)
        declared_billable_tokens = execution_billable_token_limit(declared)
        budget_metric = str(
            (declared or {}).get("token_budget_metric") or "model_tokens"
        ).strip()
        observed_budget_tokens = observed_model_tokens
        if budget_metric == "fresh_plus_output":
            observed_budget_tokens = max(
                0,
                int(usage.get("input_tokens") or 0)
                - int(usage.get("cached_input_tokens") or 0),
            ) + int(usage.get("output_tokens") or 0)
        budget_status = "unknown"
        overrun_tokens = 0
        billable_status = "unknown"
        billable_overrun_tokens = 0
        if declared_model_tokens > 0 and observed_budget_tokens > 0:
            if observed_budget_tokens > declared_model_tokens:
                budget_status = "exceeded"
                overrun_tokens = observed_budget_tokens - declared_model_tokens
            else:
                budget_status = "within_budget"
        if declared_billable_tokens > 0 and observed_model_tokens > 0:
            if observed_model_tokens > declared_billable_tokens:
                billable_status = "exceeded"
                billable_overrun_tokens = (
                    observed_model_tokens - declared_billable_tokens
                )
                budget_status = "exceeded"
            else:
                billable_status = "within_budget"
        elif (
            declared_model_tokens > 0
            and status in _TERMINAL_STATUSES
            and (
                str(execution_strategy or "").strip()
                in {"preserved_candidate", "structured_edits", "validation_only"}
                or (
                    isinstance(artifacts.get("continuation_checkpoint"), Mapping)
                    and artifacts["continuation_checkpoint"].get("mode")
                    == "validate_preserved_candidate"
                )
                or bool(artifacts.get("structured_edits"))
                or bool(
                    dict(artifacts.get("repair_hints") or {}).get("validation_only")
                )
            )
        ):
            budget_status = "not_applicable"
            billable_status = "not_applicable"
        # A missing receipt is not a zero-token execution. Only a terminal,
        # admitted model-free path can supply that zero without provider facts.
        zero_model = budget_status == "not_applicable"
        def observed_count(name: str):
            value = usage.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
            return 0 if zero_model else None
        observed_tokens = observed_count("model_tokens")
        budget_tokens_known = (observed_tokens is not None if budget_metric != "fresh_plus_output" else
            all(observed_count(key) is not None for key in ("input_tokens", "cached_input_tokens", "output_tokens")))
        if not budget_tokens_known:
            # Missing cache facts make the fresh-token metric unknown; they
            # cannot erase an independently proven billable-token violation.
            budget_status = "exceeded" if billable_status == "exceeded" else "unknown"
            overrun_tokens = 0
        return {
            "declared": declared,
            "usage_state": "zero_model" if zero_model else "partial" if usage and not budget_tokens_known else "observed" if usage else "unknown",
            "observed": {
                "model_tokens": observed_tokens,
                "input_tokens": observed_count("input_tokens"),
                "cached_input_tokens": observed_count("cached_input_tokens"),
                "output_tokens": observed_count("output_tokens"),
                "reasoning_tokens": observed_count("reasoning_tokens"),
                "budget_metric": budget_metric,
                "budget_tokens": observed_budget_tokens if budget_tokens_known else None,
                "billable_tokens": observed_tokens,
                "attempts": observed_count("attempts"),
                "wall_seconds": wall_seconds,
                "terminal": status in _TERMINAL_STATUSES,
            },
            "status": budget_status,
            "overrun_tokens": overrun_tokens if budget_tokens_known else None,
            "billable_limit_tokens": declared_billable_tokens,
            "billable_status": billable_status,
            "billable_overrun_tokens": billable_overrun_tokens,
        }

    @staticmethod
    def _codex_journal_usage(path_value: str) -> dict[str, int]:
        path = Path(str(path_value or "").strip())
        if not path.is_file():
            return {}
        try:
            if path.stat().st_size > 16 * 1024 * 1024:
                return {}
            values: dict[str, int] = {}
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                usage = (
                    event.get("usage")
                    if isinstance(event.get("usage"), Mapping)
                    else None
                )
                if usage is None and isinstance(event.get("turn"), Mapping):
                    turn = event["turn"]
                    usage = (
                        turn.get("usage")
                        if isinstance(turn.get("usage"), Mapping)
                        else None
                    )
                if usage is None:
                    continue
                aliases = {
                    "input_tokens": ("input_tokens",),
                    "cached_input_tokens": ("cached_input_tokens",),
                    "output_tokens": ("output_tokens",),
                    "reasoning_tokens": ("reasoning_tokens", "reasoning_output_tokens"),
                }
                for key, candidates in aliases.items():
                    try:
                        observed = next(
                            (
                                usage.get(candidate)
                                for candidate in candidates
                                if usage.get(candidate) is not None
                            ),
                            0,
                        )
                        values[key] = max(values.get(key, 0), int(observed or 0))
                    except (TypeError, ValueError):
                        continue
            if values:
                values["model_tokens"] = int(values.get("input_tokens") or 0) + int(
                    values.get("output_tokens") or 0
                )
            return values
        except OSError:
            return {}

    @staticmethod
    def _codex_run_usage(local_run: Mapping[str, Any]) -> dict[str, Any]:
        run_root = Path(str(local_run.get("path") or "").strip())
        runtime_root = run_root / "runtime"
        paths = (
            sorted(runtime_root.glob("codex-events*.jsonl"))
            if runtime_root.is_dir()
            else []
        )
        if not paths:
            event_path = str(local_run.get("events_path") or "").strip()
            paths = [Path(event_path)] if event_path else []
        total: dict[str, Any] = {}
        observed_models: set[str] = set()
        unresolved_models = False
        for path in paths:
            usage = BuilderAutomationService._codex_journal_usage(str(path))
            accuracy = "provider_reported"
            if not usage:
                budget_path = path.with_name(
                    path.name.replace("codex-events", "codex-token-budget").replace(
                        ".jsonl",
                        ".json",
                    )
                )
                if budget_path.is_file():
                    try:
                        receipt = json.loads(budget_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        receipt = {}
                    estimated = (
                        receipt.get("usage") if isinstance(receipt, Mapping) else {}
                    )
                    if (
                        isinstance(estimated, Mapping)
                        and int(estimated.get("model_tokens") or 0) > 0
                    ):
                        usage = {
                            key: int(estimated.get(key) or 0)
                            for key in (
                                "input_tokens",
                                "cached_input_tokens",
                                "output_tokens",
                                "reasoning_tokens",
                                "model_tokens",
                            )
                        }
                        accuracy = str(estimated.get("accuracy") or "estimated")
            if usage:
                total["attempts"] = int(total.get("attempts") or 0) + 1
                if accuracy != "provider_reported":
                    total["accuracy"] = accuracy
                profile_path = path.with_name(
                    path.name.replace(
                        "codex-events", "codex-execution-profile"
                    ).replace(".jsonl", ".json")
                )
                try:
                    profile = json.loads(profile_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    profile = {}
                model = (
                    str(profile.get("model") or "")
                    if isinstance(profile, Mapping)
                    else ""
                )
                if model:
                    observed_models.add(model)
                else:
                    unresolved_models = True
            for key, value in usage.items():
                if key == "model_tokens":
                    continue
                total[key] = int(total.get(key) or 0) + int(value or 0)
        if total:
            total["model_tokens"] = int(total.get("input_tokens") or 0) + int(
                total.get("output_tokens") or 0
            )
            total["model"] = (
                next(iter(observed_models))
                if len(observed_models) == 1 and not unresolved_models
                else None
            )
            total["model_accuracy"] = "explicit_cli" if total["model"] else "unresolved"
        return total

    @staticmethod
    def _retain_codex_usage_receipt(
        session: dict[str, Any],
        receipt: Mapping[str, Any],
    ) -> None:
        task_id = str(receipt.get("task_id") or "").strip()
        if not task_id:
            return
        history = [
            dict(item)
            for item in session.get("codex_usage_history") or []
            if isinstance(item, Mapping)
            and str(item.get("task_id") or "").strip() != task_id
        ]
        history.append(dict(receipt))
        session["codex_usage_history"] = history[-50:]

    @staticmethod
    def _codex_usage_attribution(
        session: Mapping[str, Any],
        *,
        task_id: str,
    ) -> dict[str, Any]:
        """Return the stable application/iteration identity for one model turn.

        A Builder session is a durable projection and can contain receipts from
        many earlier iterations.  Provider usage is therefore attributed to
        the task head that produced it, rather than to whichever session
        snapshot happens to expose the receipt later.
        """

        control = (
            session.get("context_control")
            if isinstance(session.get("context_control"), Mapping)
            else {}
        )
        object_type = str(session.get("object_type") or "").strip()
        object_id = str(session.get("object_id") or "").strip()
        session_id = str(session.get("session_id") or "").strip()
        project_ref = str(
            control.get("project_ref")
            or session.get("project_ref")
            or ""
        ).strip()
        confirmation = session.get("technical_application_identity_confirmation")
        confirmation = confirmation if isinstance(confirmation, Mapping) else {}
        application_id = str(
            confirmation.get("technical_application_id")
            or session.get("application_id")
            or (project_ref.partition(":")[2] if project_ref.startswith("project:") else "")
            or ""
        ).strip()
        raw_iteration = session.get("iteration")
        try:
            iteration = int(raw_iteration) if raw_iteration is not None else None
        except (TypeError, ValueError):
            iteration = None
        if isinstance(raw_iteration, bool) or (iteration is not None and iteration < 0):
            iteration = None
        return {
            "application_id": application_id or object_id or None,
            "application_type": "project" if application_id else object_type or None,
            "project_ref": project_ref or None,
            "builder_session_id": session_id or None,
            "builder_task_id": task_id,
            "builder_iteration": iteration,
            "context_run_ref": str(control.get("run_ref") or "").strip() or None,
        }

    @staticmethod
    def _zero_model_execution(
        session: Mapping[str, Any],
        task_id: str,
    ) -> dict[str, str] | None:
        preserved_candidate = any(
            str(item.get("mode") or "").strip() == "validate_preserved_candidate"
            and str(item.get("resumed_by_task_id") or "").strip() == task_id
            for item in session.get("continuation_history") or []
            if isinstance(item, Mapping)
        )
        if preserved_candidate:
            return {
                "strategy": "preserved_candidate",
                "reason": "Validated a preserved candidate without starting a model turn.",
            }
        result = (
            dict(session.get("last_result"))
            if isinstance(session.get("last_result"), Mapping)
            else {}
        )
        provenance = (
            dict(result.get("provenance"))
            if isinstance(result.get("provenance"), Mapping)
            else {}
        )
        strategy = str(
            result.get("execution_strategy")
            or provenance.get("execution_strategy")
            or ""
        ).strip()
        if strategy in {"structured_edits", "validation_only"}:
            return {
                "strategy": strategy,
                "reason": (
                    "Validated the qualified source snapshot without starting a model turn."
                    if strategy == "validation_only"
                    else "Applied qualified structured edits and validation without starting a model turn."
                ),
            }
        return None

    @staticmethod
    def _is_zero_model_continuation(session: Mapping[str, Any], task_id: str) -> bool:
        execution = BuilderAutomationService._zero_model_execution(session, task_id)
        return bool(execution and execution.get("strategy") == "preserved_candidate")

    @staticmethod
    def _source_slice_coverage(session: Mapping[str, Any]) -> dict[str, Any] | None:
        local_run = (
            dict(session.get("local_run"))
            if isinstance(session.get("local_run"), Mapping)
            else {}
        )
        run_path = str(local_run.get("path") or "").strip()
        if not run_path:
            return None
        packet_path = Path(run_path) / "input" / "packet.json"
        try:
            packet = json.loads(packet_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        target = (
            dict(packet.get("repair_target_context"))
            if isinstance(packet, Mapping)
            and isinstance(packet.get("repair_target_context"), Mapping)
            else {}
        )
        coverage = target.get("coverage")
        return dict(coverage) if isinstance(coverage, Mapping) else None

    def _record_context_attribution(
        self,
        session: Mapping[str, Any],
        *,
        task_id: str,
        task_status: str,
        usage: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        current = dict(session)
        control = (
            dict(current.get("context_control"))
            if isinstance(current.get("context_control"), Mapping)
            else {}
        )
        run_ref = str(control.get("run_ref") or "").strip()
        plan_ref = str(control.get("plan_ref") or "").strip()
        if not run_ref or not plan_ref:
            return current
        existing = (
            dict(current.get("context_attribution_receipt"))
            if isinstance(current.get("context_attribution_receipt"), Mapping)
            else {}
        )
        if existing.get("status") == "recorded" and existing.get("task_id") == task_id:
            return current
        usage_value = dict(usage or {})
        validation = (
            dict(current.get("last_validation"))
            if isinstance(current.get("last_validation"), Mapping)
            else {}
        )
        project_ref = str(control.get("project_ref") or "").strip()
        if not project_ref:
            project_ref = (
                f"project:{current.get('object_id')}"
                if current.get("object_id")
                else ""
            )
        development_session_ref = str(
            control.get("development_session_ref") or ""
        ).strip()
        zero_model = self._zero_model_execution(current, task_id)
        result = dict(current.get("last_result") or {})
        provenance = dict(result.get("provenance") or {})
        context_use = dict(provenance.get("context_use") or result.get("context_use") or {})
        final_input_budget = dict(provenance.get("final_input_budget") or result.get("final_input_budget") or {})
        local_path = str(dict(current.get("local_run") or {}).get("path") or "")
        if local_path:
            for name, destination in (("context-use-summary.json", context_use),
                                      ("final-input-budget.json", final_input_budget)):
                if destination:
                    continue
                try:
                    retained = json.loads((Path(local_path) / "runtime" / name).read_text(encoding="utf-8"))
                    if isinstance(retained, Mapping):
                        destination.update(retained)
                except (OSError, ValueError):
                    pass
        try:
            receipt = self._contexts().record_receipt(
                {
                    "run_ref": run_ref,
                    "plan_ref": plan_ref,
                    "logical_task_ref": f"change:{current['change_set_id']}" if current.get("change_set_id") else None,
                    "subject_refs": [
                        run_ref,
                        *([development_session_ref] if development_session_ref else []),
                        *([project_ref] if project_ref else []),
                    ],
                    "purpose": "builder.automation",
                    "audience": "builder",
                    "selected_refs": control.get("selected_refs") or [],
                    "omitted": control.get("omitted") or [],
                    "denied": control.get("denied") or [],
                    "unavailable": control.get("unavailable") or [],
                    "layer_usage": control.get("layer_usage") or [],
                    "context_margin": control.get("context_margin") or {},
                    "compaction": control.get("context_compaction") or {},
                    "usage": {
                        "provider_input_tokens": int(
                            usage_value.get("input_tokens") or 0
                        ),
                        "cached_input_tokens": int(
                            usage_value.get("cached_input_tokens") or 0
                        ),
                        "output_tokens": int(usage_value.get("output_tokens") or 0),
                        "reasoning_tokens": int(
                            usage_value.get("reasoning_tokens") or 0
                        ),
                        "model_tokens": int(usage_value.get("model_tokens") or 0),
                    },
                    "tool_boundary_count": int(context_use.get("tool_boundary_count") or 0),
                    "context_use": context_use,
                    "context_misses": context_use.get("context_misses") or [],
                    "final_input_budget": final_input_budget,
                    "source_slice_coverage": self._source_slice_coverage(current),
                    "execution_route": (
                        f"skill_factory.{zero_model['strategy']}"
                        if zero_model
                        else "skill_factory.local_codex"
                    ),
                    "validation": {
                        "task_status": task_status,
                        "ok": task_status == "completed",
                        "summary": validation.get("summary"),
                    },
                    "evidence_refs": [
                        {"type": "builder_task", "ref": task_id},
                        *(
                            [
                                {
                                    "type": "context_model_projection",
                                    "ref": control.get("model_projection_ref"),
                                    "digest": control.get("model_projection_digest"),
                                }
                            ]
                            if control.get("model_projection_ref")
                            else []
                        ),
                        *(
                            [
                                {
                                    "type": "root_usage_event",
                                    "ref": usage_value.get("root_event_id"),
                                }
                            ]
                            if usage_value.get("root_event_id")
                            else []
                        ),
                    ],
                    "latency_ms": int(control.get("context_latency_ms") or 0),
                    "created_at": str(current.get("updated_at") or _now_iso()),
                }
            )
            current["context_attribution_receipt"] = {
                "status": "recorded",
                "task_id": task_id,
                **self._codex_usage_attribution(current, task_id=task_id),
                "run_ref": run_ref,
                "plan_ref": plan_ref,
                "receipt_id": receipt.get("receipt_id"),
                "receipt_ref": receipt.get("receipt_ref"),
                "usage": receipt.get("usage"),
            }
        except Exception as exc:
            current["context_attribution_receipt"] = {
                "status": "record_failed",
                "task_id": task_id,
                "run_ref": run_ref,
                "plan_ref": plan_ref,
                "error": f"{type(exc).__name__}: {exc}"[:2000],
            }
        return current

    def _report_terminal_codex_usage(
        self,
        session: Mapping[str, Any],
        *,
        task_status: str,
    ) -> dict[str, Any]:
        """Report one terminal Codex usage event and retain an auditable receipt."""

        current = dict(session)
        task_id = str(current.get("current_task_id") or "").strip()
        if not task_id or task_status not in _TERMINAL_STATUSES:
            return current
        attribution = self._codex_usage_attribution(current, task_id=task_id)
        accounting = (
            current.get("codex_usage_accounting")
            if isinstance(current.get("codex_usage_accounting"), Mapping)
            else {}
        )
        cache_key = f"{str(current.get('session_id') or '').strip()}:{task_id}"
        if (
            accounting.get("status") == "reported"
            or (
                accounting.get("status") == "not_applicable"
                and self.codex_usage_reporter is None
            )
        ) and str(accounting.get("task_id") or "") == task_id:
            retained = dict(accounting)
            for key, value in attribution.items():
                retained.setdefault(key, value)
            current["codex_usage_accounting"] = retained
            self._retain_codex_usage_receipt(current, retained)
            self._codex_usage_receipt_cache[cache_key] = dict(retained)
            return current
        cached_receipt = self._codex_usage_receipt_cache.get(cache_key)
        if isinstance(cached_receipt, Mapping):
            # Finalization stages intentionally persist independent snapshots.
            # A stale in-process stage must not replay the same idempotent Root
            # request and entitlement refresh merely because its copy predates
            # the terminal accounting field.
            retained = dict(cached_receipt)
            for key, value in attribution.items():
                retained.setdefault(key, value)
            current["codex_usage_accounting"] = retained
            self._retain_codex_usage_receipt(current, retained)
            return current
        local_run = (
            current.get("local_run")
            if isinstance(current.get("local_run"), Mapping)
            else {}
        )
        usage = self._codex_run_usage(local_run)
        if not usage:
            zero_model_execution = self._zero_model_execution(current, task_id)
            if (
                not zero_model_execution
                and accounting.get("status") == "unavailable"
                and str(accounting.get("task_id") or "") == task_id
            ):
                return current
            if zero_model_execution:
                receipt = {
                    "schema": "adaos.builder.codex_usage_receipt.v1",
                    "task_id": task_id,
                    **attribution,
                    "status": "not_applicable",
                    "accuracy": "exact",
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                    "model_tokens": 0,
                    "total_tokens": 0,
                    "billable_tokens": 0,
                    "idempotency_key": (
                        f"builder:{current.get('session_id') or 'session'}:"
                        f"{task_id}:codex-usage:v1"
                    ),
                    "execution_strategy": zero_model_execution["strategy"],
                    "reason": zero_model_execution["reason"],
                    "checked_at": _now_iso(),
                }
                if self.codex_usage_reporter is not None:
                    event = {
                        "idempotency_key": receipt["idempotency_key"],
                        "run_id": task_id,
                        "job_id": task_id,
                        "status": task_status,
                        "source": "builder_automation",
                        "accuracy": "reported",
                        "metering_disposition": "zero_model",
                        "input_tokens": 0,
                        "cached_input_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_tokens": 0,
                        "total_tokens": 0,
                        "billable_tokens": 0,
                        "occurred_at": str(current.get("updated_at") or _now_iso()),
                        "change_id": str(current.get("change_id") or "").strip()
                        or None,
                        "note": (
                            f"builder_status={task_status}; "
                            f"deterministic_strategy={zero_model_execution['strategy']}"
                        ),
                        **attribution,
                    }
                    object_type = str(current.get("object_type") or "").strip()
                    object_id = str(current.get("object_id") or "").strip()
                    if object_type == "scenario" and object_id:
                        event["scenario_id"] = object_id
                    elif object_id:
                        event["project_id"] = object_id
                    try:
                        reported = dict(self.codex_usage_reporter(event))
                        root_event = (
                            reported.get("event")
                            if isinstance(reported.get("event"), Mapping)
                            else {}
                        )
                        receipt.update(
                            {
                                "status": "reported",
                                "root_event_id": root_event.get("event_id"),
                                "duplicate": bool(reported.get("duplicate")),
                                "reported_at": _now_iso(),
                            }
                        )
                    except Exception as exc:
                        receipt.update(
                            {
                                "status": "report_failed",
                                "error": f"{type(exc).__name__}: {exc}"[:2000],
                            }
                        )
            else:
                receipt = {
                    "schema": "adaos.builder.codex_usage_receipt.v1",
                    "task_id": task_id,
                    **attribution,
                    "status": "unavailable",
                    "accuracy": "unavailable",
                    "total_tokens": None,
                    "reason": "No provider usage was found in the terminal Codex journal.",
                    "checked_at": _now_iso(),
                }
            current["codex_usage_accounting"] = receipt
            self._retain_codex_usage_receipt(current, receipt)
            if receipt.get("status") == "reported":
                self._codex_usage_receipt_cache[cache_key] = dict(receipt)
            if zero_model_execution or accounting:
                current["updated_at"] = _now_iso()
            return self._record_context_attribution(
                current,
                task_id=task_id,
                task_status=task_status,
                usage=receipt if zero_model_execution else None,
            )
        if self.codex_usage_reporter is None:
            usage_accuracy = str(usage.get("accuracy") or "provider_reported")
            receipt = {
                "schema": "adaos.builder.codex_usage_receipt.v1",
                "task_id": task_id,
                **attribution,
                "status": "reporter_unavailable",
                "accuracy": usage_accuracy,
                **usage,
                "total_tokens": int(usage.get("model_tokens") or 0),
                "billable_tokens": int(usage.get("model_tokens") or 0),
                "checked_at": _now_iso(),
            }
            current["codex_usage_accounting"] = receipt
            self._retain_codex_usage_receipt(current, receipt)
            current["updated_at"] = _now_iso()
            return self._record_context_attribution(
                current,
                task_id=task_id,
                task_status=task_status,
                usage=receipt,
            )
        idempotency_key = (
            f"builder:{current.get('session_id') or 'session'}:{task_id}:codex-usage:v1"
        )
        object_type = str(current.get("object_type") or "").strip()
        object_id = str(current.get("object_id") or "").strip()
        usage_accuracy = str(usage.get("accuracy") or "provider_reported")
        event = {
            "idempotency_key": idempotency_key,
            "run_id": task_id,
            "job_id": task_id,
            "status": task_status,
            "source": "builder_automation",
            "accuracy": "reported"
            if usage_accuracy == "provider_reported"
            else "estimated",
            "model": usage.get("model"),
            "input_tokens": int(usage.get("input_tokens") or 0),
            "cached_input_tokens": int(usage.get("cached_input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "reasoning_tokens": int(usage.get("reasoning_tokens") or 0),
            "total_tokens": int(usage.get("model_tokens") or 0),
            "billable_tokens": int(usage.get("model_tokens") or 0),
            "occurred_at": str(current.get("updated_at") or _now_iso()),
            "change_id": str(current.get("change_id") or "").strip() or None,
            "note": f"builder_status={task_status}; attempts={int(usage.get('attempts') or 0)}",
            **attribution,
        }
        if object_type == "scenario" and object_id:
            event["scenario_id"] = object_id
        elif object_id:
            event["project_id"] = object_id
        try:
            reported = dict(self.codex_usage_reporter(event))
            root_event = (
                reported.get("event")
                if isinstance(reported.get("event"), Mapping)
                else {}
            )
            receipt = {
                "schema": "adaos.builder.codex_usage_receipt.v1",
                "task_id": task_id,
                **attribution,
                "status": "reported",
                "accuracy": usage_accuracy,
                **usage,
                "total_tokens": int(usage.get("model_tokens") or 0),
                "billable_tokens": int(usage.get("model_tokens") or 0),
                "idempotency_key": idempotency_key,
                "root_event_id": root_event.get("event_id"),
                "duplicate": bool(reported.get("duplicate")),
                "reported_at": _now_iso(),
            }
        except Exception as exc:
            receipt = {
                "schema": "adaos.builder.codex_usage_receipt.v1",
                "task_id": task_id,
                **attribution,
                "status": "report_failed",
                "accuracy": usage_accuracy,
                **usage,
                "total_tokens": int(usage.get("model_tokens") or 0),
                "billable_tokens": int(usage.get("model_tokens") or 0),
                "idempotency_key": idempotency_key,
                "error": f"{type(exc).__name__}: {exc}"[:2000],
                "checked_at": _now_iso(),
            }
        current["codex_usage_accounting"] = receipt
        self._retain_codex_usage_receipt(current, receipt)
        if receipt.get("status") == "reported":
            self._codex_usage_receipt_cache[cache_key] = dict(receipt)
        current["updated_at"] = _now_iso()
        return self._record_context_attribution(
            current,
            task_id=task_id,
            task_status=task_status,
            usage=receipt,
        )

    @staticmethod
    def _phase_for_status(status: str) -> str:
        return {
            "starting": "queued",
            "queued": "queued",
            "assigned": "workspace",
            "workspace_preparing": "workspace",
            "in_progress": "implementation",
            "tests_running": "verification",
            "commit_ready": "result",
            "waiting_for_core": "waiting_for_core",
            "completed": "completed",
            "failed": "error",
            "cancelled": "cancelled",
            "expired": "expired",
        }.get(status, "unknown")

    @staticmethod
    def _step_projection(status: str) -> list[dict[str, Any]]:
        current_rank = _STATUS_RANK.get(status, -1)
        failed = status in {"failed", "cancelled", "expired"}
        steps: list[dict[str, Any]] = []
        for step_id, label_key, rank in _AUTOMATION_STEPS:
            if failed and step_id == "result":
                state = "error"
            elif status == "completed" or current_rank > rank:
                state = "completed"
            elif current_rank == rank:
                state = "current"
            else:
                state = "pending"
            steps.append(
                {"id": step_id, "label_i18n": {"key": label_key}, "state": state}
            )
        return steps

    def get_session(self, object_type: str, object_id: str) -> dict[str, Any] | None:
        try:
            kind, project_id = self._project_ref(object_type, object_id)
        except ValueError:
            return None
        path = self._session_path(kind, project_id)
        try:
            # Writers replace atomically. Retry only Windows sharing failures;
            # a read must neither create a mutation lock nor wait on execution.
            raw = read_atomic_json(path)
        except (FileNotFoundError, json.JSONDecodeError):
            return None
        if not isinstance(raw, Mapping):
            return None
        session = self._hydrate_session_compatibility(raw)
        if failure := retained_browser_environment_failure(session):
            session["last_failure"] = failure
        return session

    def diagnostics(
        self,
        *,
        object_type: str,
        object_id: str,
        stream: str = "events",
        query: str = "",
        cursor: str | None = None,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """Read a bounded Automation log through a project-addressed contract.

        The caller never supplies a filesystem path. The current task and its
        allowlisted stream are resolved from Builder's durable session.
        """

        from adaos.services.root_mcp.logs import search_text_content

        kind, project_id = self._project_ref(object_type, object_id)
        stream_token = str(stream or "events").strip().lower()
        stream_files = {
            "events": "codex-live.jsonl",
            "stderr": "codex-live.stderr.log",
        }
        if stream_token not in stream_files:
            raise ValueError("automation_diagnostic_stream_invalid")
        session = self.get_session(kind, project_id)
        if not session:
            raise ValueError("automation_session_not_found")
        task = session.get("task") if isinstance(session.get("task"), Mapping) else {}
        task_id = str(
            session.get("current_task_id") or task.get("task_id") or ""
        ).strip()
        if not task_id or _safe_token(task_id) != task_id:
            raise ValueError("automation_task_id_invalid")

        runs_root = Path(self.runs_root).resolve()
        output_root = (runs_root / task_id / "output").resolve()
        if not output_root.is_relative_to(runs_root):
            raise ValueError("automation_diagnostic_scope_invalid")
        source = (output_root / stream_files[stream_token]).resolve()
        if source.parent != output_root:
            raise ValueError("automation_diagnostic_scope_invalid")
        candidates = [source] if source.is_file() else []
        search = search_text_content(
            candidates,
            query=query,
            cursor=cursor,
            page_size=page_size,
            cursor_scope=f"automation:{kind}:{project_id}:{task_id}:{stream_token}",
        )
        return {
            "schema": "adaos.builder.automation_diagnostics.v1",
            "project": {"type": kind, "id": project_id},
            "task_id": task_id,
            "stream": stream_token,
            "available": bool(candidates),
            "content_search": search,
        }

    def release_candidate_runtime(
        self,
        *,
        object_type: str,
        object_id: str,
        development_session_id: str,
    ) -> dict[str, Any]:
        """Release a terminal candidate's DEV runtime while retaining evidence.

        The exact Development Session binding prevents a caller from using a
        stale result to release a newer candidate.  Only skill candidates are
        admitted because scenarios do not own Python runtimes.
        """

        kind, project_id = self._project_ref(object_type, object_id)
        if kind != "skill":
            raise ValueError("candidate runtime release requires object_type=skill")
        expected_session_id = str(development_session_id or "").strip()
        if not expected_session_id or not _DEVELOPMENT_SESSION_ID_RE.fullmatch(
            expected_session_id
        ):
            raise ValueError("a valid development_session_id is required")

        with _LOCK:
            session = self.get_session(kind, project_id)
            if not session:
                raise ValueError("automation_session_not_found")
            actual_session_id = str(session.get("development_session_id") or "").strip()
            if actual_session_id != expected_session_id:
                raise ValueError(
                    "development_session_id does not match the candidate Automation session"
                )
            status = str(session.get("status") or "").strip().lower()
            if status not in _TERMINAL_STATUSES:
                raise ValueError(
                    "candidate runtime may be released only after terminal Automation"
                )

            previous = session.get("runtime_release")
            if isinstance(previous, Mapping):
                if (
                    str(previous.get("development_session_id") or "")
                    != expected_session_id
                ):
                    raise ValueError(
                        "stored runtime release belongs to a different Development Session"
                    )
                if str(previous.get("status") or "released") == "released":
                    return {
                        "ok": True,
                        "idempotent": True,
                        "runtime_release": dict(previous),
                    }

            diagnostics = (
                dict(previous.get("diagnostics") or {})
                if isinstance(previous, Mapping)
                and isinstance(previous.get("diagnostics"), Mapping)
                else self._archive_candidate_runtime_diagnostics(
                    project_id=project_id,
                    development_session_id=expected_session_id,
                )
            )
            cleanup_attempts = (
                int(previous.get("cleanup_attempts") or 0) + 1
                if isinstance(previous, Mapping)
                else 1
            )
            cleanup: dict[str, Any]
            cleanup_error: OSError | None = None
            try:
                cleanup = _cleanup_dev_skill_runtime(project_id)
            except OSError as exc:
                if not self._retryable_runtime_cleanup_error(exc):
                    raise
                cleanup_error = exc
                cleanup = {
                    "runtime_existed": True,
                    "runtime_removed": False,
                    "purged_data": False,
                }
            released = bool(cleanup.get("runtime_removed"))
            attempted_at = _now_iso()
            receipt = {
                "schema": "adaos.builder.runtime_release.v1",
                "object_type": kind,
                "object_id": project_id,
                "development_session_id": expected_session_id,
                "automation_status": status,
                "status": "released" if released else "cleanup_pending",
                "cleanup_attempts": cleanup_attempts,
                "attempted_at": attempted_at,
                "runtime_removed": bool(cleanup.get("runtime_removed")),
                "runtime_existed": bool(cleanup.get("runtime_existed")),
                "purged_data": bool(cleanup.get("purged_data")),
                "retryable": not released,
            }
            if diagnostics is not None:
                receipt["diagnostics"] = diagnostics
            if released:
                receipt["released_at"] = attempted_at
            else:
                receipt["pending_reason"] = (
                    "native_module_mapped_by_runtime_process"
                    if cleanup_error is not None
                    else "runtime_not_removed"
                )
                if cleanup_error is not None:
                    receipt["cleanup_error"] = {
                        "type": type(cleanup_error).__name__,
                        "errno": cleanup_error.errno,
                        "winerror": getattr(cleanup_error, "winerror", None),
                    }
            session["runtime_release"] = receipt
            session["updated_at"] = attempted_at
            self._save_session(session)
            return {
                "ok": True,
                "idempotent": False,
                "cleanup_pending": not released,
                "runtime_release": receipt,
            }

    @staticmethod
    def _retryable_runtime_cleanup_error(exc: OSError) -> bool:
        """Recognize OS errors caused by a still-mapped native module."""

        if isinstance(exc, PermissionError):
            return True
        return getattr(exc, "winerror", None) in {5, 32, 145}

    def _archive_candidate_runtime_diagnostics(
        self,
        *,
        project_id: str,
        development_session_id: str,
    ) -> dict[str, Any] | None:
        """Move runtime diagnostics into Builder-owned durable evidence.

        Candidate ``data`` belongs to the candidate skill and is captured by
        its scientific consumer.  Build and packaged-test diagnostics belong
        to the Automation session instead.  Preserve the latter before the
        ephemeral candidate runtime (including its vendored dependencies and
        data) is purged.
        """

        source = (
            self.dev_skills_root / ".runtime" / project_id / "diagnostics"
        ).resolve()
        runtime_root = (self.dev_skills_root / ".runtime" / project_id).resolve()
        if source.parent != runtime_root or not source.is_dir():
            return None

        evidence_root = (
            self.state_dir
            / "builder"
            / "automation-evidence"
            / "runtime-diagnostics"
            / _safe_token(project_id)
        ).resolve()
        destination = (evidence_root / _safe_token(development_session_id)).resolve()
        if destination.parent != evidence_root:
            raise ValueError(
                "candidate diagnostic destination escaped its evidence root"
            )

        def manifest_for(root: Path) -> tuple[list[dict[str, Any]], int]:
            entries: list[dict[str, Any]] = []
            total_bytes = 0
            for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
                if path.is_symlink():
                    raise RuntimeError(
                        "candidate runtime diagnostics must not contain symlinks"
                    )
                if not path.is_file():
                    continue
                resolved = path.resolve()
                if root not in resolved.parents:
                    raise RuntimeError(
                        "candidate runtime diagnostic escaped its evidence root"
                    )
                size = int(path.stat().st_size)
                total_bytes += size
                if len(entries) >= _RUNTIME_DIAGNOSTIC_MAX_FILES:
                    raise RuntimeError(
                        "candidate runtime diagnostics exceed the file-count limit"
                    )
                if total_bytes > _RUNTIME_DIAGNOSTIC_MAX_BYTES:
                    raise RuntimeError(
                        "candidate runtime diagnostics exceed the byte limit"
                    )
                entries.append(
                    {
                        "path": path.relative_to(root).as_posix(),
                        "bytes": size,
                        "digest": "sha256:"
                        + hashlib.sha256(path.read_bytes()).hexdigest(),
                    }
                )
            return entries, total_bytes

        if destination.is_dir():
            entries, total_bytes = manifest_for(destination)
        else:
            entries, total_bytes = manifest_for(source)
            evidence_root.mkdir(parents=True, exist_ok=True)
            staging = evidence_root / f".staging-{_safe_token(development_session_id)}"
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir(parents=True)
            try:
                for entry in entries:
                    relative = Path(str(entry["path"]))
                    target = staging / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source / relative, target)
                staging.replace(destination)
                entries, total_bytes = manifest_for(destination)
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
                raise

        manifest = {
            "schema": "adaos.builder.runtime_diagnostics.v1",
            "object_type": "skill",
            "object_id": project_id,
            "development_session_id": development_session_id,
            "files": entries,
            "file_count": len(entries),
            "bytes": total_bytes,
        }
        return {
            **manifest,
            "root": str(destination),
            "digest": _canonical_digest(manifest),
        }

    def find_active_session(
        self, *, webspace_id: str | None = None
    ) -> dict[str, Any] | None:
        candidates: list[dict[str, Any]] = []
        for path in self.root.glob("*.json"):
            if path.name.endswith('.summary.json'):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(raw, Mapping):
                continue
            session = dict(raw)
            if webspace_id and str(session.get("webspace_id") or "") != str(
                webspace_id
            ):
                continue
            if session.get("status") not in {"cancelled"}:
                candidates.append(session)
        if not candidates:
            return None
        selected = max(
            candidates,
            key=lambda item: str(
                item.get("updated_at") or item.get("created_at") or ""
            ),
        )
        return self._hydrate_session_compatibility(selected)

    def refresh_session(self, session: Mapping[str, Any]) -> dict[str, Any]:
        current = dict(session)
        task_id = str(current.get("current_task_id") or "").strip()
        if not task_id:
            return current
        try:
            task = self.factory.read_task(task_id)
        except KeyError:
            return current
        recovered = self._recover_orphaned_task(current, task)
        if recovered is not None:
            return recovered
        # A failed one-shot reconciliation updates the authoritative factory
        # task before returning.  Refresh the snapshot so this read exposes the
        # failure instead of preserving the stale in-progress projection.
        try:
            task = self.factory.read_task(task_id)
        except KeyError:
            pass
        task_status = task.get("status")
        materialization_pending = bool(
            task_status == "completed"
            and self.materialize_on_completion
            and not isinstance(current.get("completion_readiness"), Mapping)
        )
        finalization_in_progress = bool(
            task_status == "completed"
            and self.materialize_on_completion
            and str(current.get("finalizing_task_id") or "").strip() == task_id
        )
        current["status"] = (
            "commit_ready"
            if materialization_pending or finalization_in_progress
            else task_status
        )
        if materialization_pending:
            # The Skill Factory result is only an intermediate checkpoint.
            # Mark finalization ownership before publishing any projection so
            # readers can never mistake a validated candidate for a fully
            # activated/checkpointed terminal Automation result.
            current["finalizing_task_id"] = task_id
        current["task"] = task
        current["updated_at"] = task.get("updated_at") or _now_iso()
        realize_request = (
            task.get("realize_request")
            if isinstance(task.get("realize_request"), Mapping)
            else {}
        )
        request_artifacts = (
            realize_request.get("artifacts")
            if isinstance(realize_request.get("artifacts"), Mapping)
            else {}
        )
        recovered_transition = str(
            request_artifacts.get("workflow_transition") or ""
        ).strip()
        if (
            task_status == "completed"
            and recovered_transition
            and not str(current.get("pending_workflow_transition") or "").strip()
            and not isinstance(current.get("completion_readiness"), Mapping)
        ):
            # A retryable worker failure clears the pending transition so the
            # old Automation remains authoritative.  If that same preserved
            # task is later recovered, restore its original transition before
            # finalization; otherwise the safe Prototype would be applied to
            # DEV but never entered in the workflow state machine.
            current["pending_workflow_transition"] = recovered_transition
        run_dir = Path(self.runs_root) / _safe_token(task_id)
        current["local_run"] = {
            "path": str(run_dir),
            "events_path": str(run_dir / "output" / "codex-live.jsonl"),
            "stderr_path": str(run_dir / "output" / "codex-live.stderr.log"),
            "result_path": str(run_dir / "output" / "result.json"),
        }
        if task.get("result"):
            current["last_result"] = task.get("result")
            current.pop("last_failure", None)
        if task_status != "completed" and task.get("failure_history"):
            current["last_failure"] = task.get("failure_history")[-1]
            current.pop("last_result", None)
        # Deterministic executions declare their zero-model strategy in the
        # result. Retain it before metering so the first terminal projection
        # records an exact zero-token receipt instead of a transient
        # unavailable receipt that needs a later status poll to repair.
        current = self._report_terminal_codex_usage(
            current,
            task_status=str(task_status or ""),
        )
        development_escalations = (
            current.get("last_result", {}).get("development_escalations")
            if isinstance(current.get("last_result"), Mapping)
            else None
        )
        if (
            task_status == "completed"
            and isinstance(development_escalations, list)
            and development_escalations
        ):
            return self._wait_for_core_capability(
                current,
                development_escalations=development_escalations,
            )
        readiness = current.get("completion_readiness")
        finalizing = str(current.get("finalizing_task_id") or "").strip() == task_id
        if (
            task_status == "completed"
            and isinstance(readiness, Mapping)
            and str(readiness.get("task_id") or "").strip() == task_id
            and not finalizing
        ):
            checkpoints = [
                item
                for item in readiness.get("vcs_checkpoints") or []
                if isinstance(item, Mapping)
            ]
            failed_checkpoints = [
                item for item in checkpoints if not bool(item.get("ok"))
            ]
            if failed_checkpoints:
                failed_refs = ", ".join(
                    f"{item.get('kind') or 'artifact'}:{item.get('name') or '?'}"
                    for item in failed_checkpoints
                )
                error = f"Forge checkpoint failed for {failed_refs}"
                readiness = {**dict(readiness), "ok": False, "error": error}
                current["completion_readiness"] = readiness
                current["status"] = "failed"
                current["last_failure"] = {
                    "stage": "forge_checkpoint",
                    "message": error,
                    "updated_at": readiness.get("completed_at")
                    or current.get("updated_at"),
                }
            elif not bool(readiness.get("ok", False)):
                error = str(
                    readiness.get("error")
                    or "Automation result is validated but live readiness is not confirmed"
                )
                readiness = {**dict(readiness), "ok": False, "error": error}
                current["completion_readiness"] = readiness
                current["status"] = "failed"
                current["last_failure"] = {
                    "stage": "live_readiness",
                    "message": error,
                    "updated_at": readiness.get("completed_at")
                    or current.get("updated_at"),
                }
        terminal_readiness = bool(
            task_status == "completed"
            and isinstance(readiness, Mapping)
            and bool(readiness.get("ok"))
            and str(readiness.get("task_id") or "").strip() == task_id
        )
        aprobation = (
            readiness.get("aprobation")
            if isinstance(readiness, Mapping)
            and isinstance(readiness.get("aprobation"), Mapping)
            else {}
        )
        if (
            terminal_readiness
            and self._session_requires_aprobation_trial(current)
            and not bool(aprobation.get("ok"))
        ):
            reconciled = self._reconcile_completed_workflow(current)
            if reconciled is not None:
                return reconciled
        task_progress = (
            task.get("progress") if isinstance(task.get("progress"), list) else []
        )
        if terminal_readiness:
            existing_progress = (
                current.get("progress")
                if isinstance(current.get("progress"), Mapping)
                else {}
            )
            current["status"] = "completed"
            current["progress"] = {
                "task_id": task_id,
                "status": "completed",
                "message": (
                    existing_progress.get("message")
                    if str(existing_progress.get("status") or "") == "completed"
                    else "Automation result activated and checkpointed"
                ),
                "updated_at": readiness.get("completed_at")
                or current.get("updated_at"),
            }
            current["updated_at"] = max(
                str(current.get("updated_at") or ""),
                str(current["progress"]["updated_at"] or ""),
            )
            current.pop("last_failure", None)
        elif (
            task_progress and isinstance(task_progress[-1], Mapping) and not finalizing
        ):
            current["progress"] = dict(task_progress[-1])
        if current.get("status") == "failed" and isinstance(
            current.get("last_failure"), Mapping
        ):
            failure = current["last_failure"]
            current["progress"] = {
                "task_id": task_id,
                "status": "failed",
                "stage": failure.get("stage") or "failed",
                "message": failure.get("message")
                or failure.get("error")
                or "Automation failed",
                "updated_at": failure.get("reported_at") or current.get("updated_at"),
            }
            if failure.get("failure_class") == "user_input_required":
                from adaos.services.builder.clarification import (
                    BuilderClarificationService,
                )

                current["clarification"] = BuilderClarificationService(
                    self.state_dir
                ).project(current)
                current["progress"].update(
                    status="awaiting_input",
                    message="Answer the clarification questions, then continue Automation",
                )
            else:
                current.pop("clarification", None)
        self._save_session(current)
        needs_detached_finalization = bool(
            self.materialize_on_completion
            and task_status == "completed"
            and finalizing
            and isinstance(current.get("last_result"), Mapping)
            and not isinstance(current.get("completion_readiness"), Mapping)
        )
        if needs_detached_finalization:
            # A node-level orphan recovery may finish the validated Skill
            # Factory task after the Automation worker process has died.  The
            # durable finalizing_task_id is the ownership marker that makes
            # this replay bounded; finalization itself reconciles an existing
            # workflow checkpoint before performing any writes.
            if self._detached_worker_is_active(str(current.get("session_id") or "")):
                # The worker remains responsible after the nested Skill
                # Factory run becomes terminal.  In particular, dependency
                # installation and DEV activation may still be running; a
                # status reader must not execute those writes concurrently.
                return current
            self._finalize_completed_session(current)
            return (
                self.get_session(
                    str(current.get("object_type") or ""),
                    str(current.get("object_id") or ""),
                )
                or current
            )
        return current

    def _recover_orphaned_task(
        self,
        session: Mapping[str, Any],
        task: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Resume one terminal local Codex run after its API supervisor died."""

        task_id = str(task.get("task_id") or "").strip()
        task_status = str(task.get("status") or "").strip()
        if (
            not task_id
            or task_status not in _ACTIVE_STATUSES
            or isinstance(session.get("completion_readiness"), Mapping)
        ):
            return None
        run_dir = Path(self.runs_root) / _safe_token(task_id)
        if not (run_dir / "input" / "assignment.json").is_file():
            # A queued or recently claimed task can legitimately have no local run yet.
            return None
        journal_completed = LocalSkillFactoryWorker._codex_journal_completed(
            run_dir / "output" / "codex-live.jsonl"
        )
        if not _WORKER_LOCK.acquire(blocking=False):
            # The original in-process worker still owns finalization.  It will
            # publish the terminal projection when it leaves the lock.
            return None
        try:
            latest = self.get_session(
                str(session.get("object_type") or ""),
                str(session.get("object_id") or ""),
            )
            if (
                not latest
                or str(latest.get("current_task_id") or "").strip() != task_id
                or isinstance(latest.get("completion_readiness"), Mapping)
            ):
                return None
            worker = (
                self.worker_factory()
                if self.worker_factory
                else LocalSkillFactoryWorker(
                    state_dir=self.state_dir,
                    repo_root=self.repo_root,
                    dev_skills_root=self.dev_skills_root,
                    dev_scenarios_root=self.dev_scenarios_root,
                    runs_root=self.runs_root,
                )
            )
            try:
                if journal_completed:
                    worker.recover_orphaned_codex_run(task_id)
                else:
                    worker.fail_orphaned_incomplete_run(task_id)
            except ValueError:
                # A terminal journal can be observed a few milliseconds before
                # the original worker persists its own local state.  In that
                # normal race the explicit local-state guards decline recovery.
                return None
            except Exception:
                _log.exception(
                    "one-shot orphaned Automation recovery failed task=%s", task_id
                )
                return None

            if not journal_completed:
                # Refresh re-reads the now-terminal factory task immediately
                # after this helper returns. A new Builder turn, never this
                # status read, owns continuation of the partial checkout.
                return None
            try:
                completed_task = self.factory.read_task(task_id)
            except KeyError:
                completed_task = None
            if (
                not isinstance(completed_task, Mapping)
                or completed_task.get("status") != "completed"
            ):
                return None
            current = dict(latest)
            current["task"] = dict(completed_task)
            if completed_task.get("result"):
                current["last_result"] = completed_task.get("result")
            current["status"] = (
                "commit_ready" if self.materialize_on_completion else "completed"
            )
            current["finalizing_task_id"] = (
                task_id if self.materialize_on_completion else None
            )
            current["progress"] = {
                "task_id": task_id,
                "status": current["status"],
                "message": (
                    "Recovered completed Codex turn; finalizing DEV activation and checkpoints"
                    if self.materialize_on_completion
                    else "Recovered completed Codex turn"
                ),
                "updated_at": _now_iso(),
            }
            current["updated_at"] = current["progress"]["updated_at"]
            self._save_session(current)
            if self.event_sink:
                self.event_sink(self.project_session(current))
            if self.materialize_on_completion:
                self._finalize_completed_session(current)
                return (
                    self.get_session(
                        str(current.get("object_type") or ""),
                        str(current.get("object_id") or ""),
                    )
                    or current
                )
            return current
        finally:
            _WORKER_LOCK.release()

    def _retained_accepted_prototype_identity(
        self,
        session: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        acceptance = (
            dict(session.get("prototype_acceptance"))
            if isinstance(session.get("prototype_acceptance"), Mapping)
            else {}
        )
        expected_revision = str(acceptance.get("revision") or "").strip()
        expected_digest = str(acceptance.get("webui_digest") or "").strip()
        if not expected_revision or not expected_digest:
            return None
        snapshot_task_id = ""
        kind = str(session.get("object_type") or "").strip().lower().rstrip("s")
        object_id = str(session.get("object_id") or "").strip()
        if kind in {"scenario", "skill"} and object_id:
            snapshot_path = (
                self.state_dir
                / "builder"
                / "workflow_snapshots"
                / kind
                / _safe_token(object_id)
                / "automation"
                / "snapshot.json"
            )
            try:
                snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                snapshot = {}
            if (
                isinstance(snapshot, Mapping)
                and snapshot.get("schema") == "adaos.builder.automation_snapshot.v2"
                and str(snapshot.get("object_type") or "").strip() == kind
                and str(snapshot.get("object_id") or "").strip() == object_id
            ):
                candidate_task_id = str(snapshot.get("task_id") or "").strip()
                if (
                    candidate_task_id
                    and Path(candidate_task_id).name == candidate_task_id
                ):
                    snapshot_task_id = candidate_task_id
        task_ids = list(
            dict.fromkeys(
                [
                    str(session.get("current_task_id") or "").strip(),
                    *reversed(
                        [
                            str(item).strip()
                            for item in session.get("task_history") or []
                            if str(item).strip()
                        ]
                    ),
                    snapshot_task_id,
                ]
            )
        )
        for task_id in task_ids:
            if not task_id:
                continue
            path = (
                Path(self.runs_root)
                / _safe_token(task_id)
                / "input"
                / "accepted-prototype-identity.json"
            )
            try:
                identity = json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                continue
            if not isinstance(identity, Mapping):
                continue
            candidate = dict(identity)
            if (
                candidate.get("schema")
                == "adaos.builder.accepted_prototype_identity.v1"
                and candidate.get("verification_owner") == "trusted_worker"
                and candidate.get("matches_acceptance") is True
                and str(candidate.get("revision") or "").strip() == expected_revision
                and str(candidate.get("expected_canonical_digest") or "").strip()
                == expected_digest
                and str(candidate.get("actual_canonical_digest") or "").strip()
                == expected_digest
            ):
                return candidate
        return None

    def _submit(
        self,
        session: Mapping[str, Any],
        *,
        iteration_instruction: str,
        canonical_brief_authority: bool = False,
        canonical_change_authority: bool = False,
        execution_brief_override: str | None = None,
    ) -> dict[str, Any]:
        clarification_receipt = session.get("clarification_continuation") or {}
        clarification_task_id = None
        if clarification_receipt:
            clarification_task_id = (
                "task.clarification."
                + hashlib.sha256(
                    str(clarification_receipt["response_id"]).encode("utf-8")
                ).hexdigest()[:32]
            )
            try:
                retained = self.factory.read_task(clarification_task_id)
            except KeyError:
                retained = None
            if retained:
                retained_links = (retained.get("realize_request") or {}).get(
                    "links", {}
                )
                if (
                    retained_links.get("clarification_continuation")
                    != clarification_receipt
                ):
                    raise ValueError("Retained clarification task binding mismatch")
                if isinstance(session, dict):
                    session["context_packet_digest"] = retained_links.get(
                        "context_packet_digest"
                    )
                return {"ok": True, "duplicate": True, "task": retained}
        kind = str(session["object_type"])
        project_id = str(session["object_id"])
        companions = self._resolve_companion_skill_ids(
            kind,
            project_id,
            project_ref=str(session.get("project_ref") or ""),
        )
        existing = [
            skill_id
            for skill_id in self._session_companion_skill_ids(session)
            if self._is_mutable_companion_skill(skill_id)
        ]
        for skill_id in existing:
            if skill_id not in companions:
                companions.append(skill_id)
        sparse_paths = [
            f"{kind}s/{project_id}/" if kind == "scenario" else f"skills/{project_id}/"
        ]
        source_artifacts: list[tuple[str, str, Path]] = [
            (
                kind,
                project_id,
                (
                    self.dev_scenarios_root
                    if kind == "scenario"
                    else self.dev_skills_root
                )
                / project_id,
            )
        ]
        application_project_ref = self._context_project_ref(
            session=session,
            component_ref=f"{kind}:{project_id}",
            fallback_project_id=project_id,
        )
        application_project_id = (
            application_project_ref.split(":", 1)[1]
            if application_project_ref.startswith("project:")
            else ""
        )
        application_project_root = (
            self.dev_scenarios_root.parent / "projects" / application_project_id
            if application_project_id
            else None
        )
        application_scenario_ids: list[str] = []
        if application_project_root is not None and application_project_root.is_dir():
            sparse_paths.append(f"projects/{application_project_id}/")
            source_artifacts.append(
                ("project", application_project_id, application_project_root)
            )
            application_scenario_ids = self._resolve_project_application_scenario_ids(
                project_id=application_project_id,
                component_ref=f"{kind}:{project_id}",
            )
            for scenario_id in application_scenario_ids:
                if kind == "scenario" and scenario_id == project_id:
                    continue
                source_artifacts.append(
                    ("scenario", scenario_id, self.dev_scenarios_root / scenario_id)
                )
            if kind == "skill":
                # Application-closure validation needs the entire owned source
                # composition, not just its scenario. Keep these inputs read-only:
                # snapshot inclusion never grants an editable sparse path.
                validation_skills = self._resolve_companion_skill_ids(
                    "scenario", application_project_id, project_ref=application_project_ref
                )
                for skill_id in validation_skills:
                    if skill_id != project_id:
                        source_artifacts.append(("skill", skill_id, self.dev_skills_root / skill_id))
                manifest_change = session.get("companion_manifest_authorization")
                if manifest_change:
                    if manifest_change.get("project_ref") != application_project_ref:
                        raise ValueError("companion manifest application identity changed")
                    for skill_id, expected_digest in manifest_change["sources"].items():
                        if skill_id not in validation_skills or skill_id == project_id:
                            raise ValueError("companion manifest is outside the owned application")
                        current_digest = "sha256:" + hashlib.sha256(
                            (self.dev_skills_root / skill_id / "skill.yaml").read_bytes()).hexdigest()
                        if current_digest != expected_digest:
                            raise ValueError("companion manifest source changed since explicit authorization")
                        sparse_paths.append(f"skills/{skill_id}/skill.yaml")
                        if skill_id not in companions:
                            companions.append(skill_id)
                ui_change = session.get("ui_change_authorization")
                if ui_change:
                    from .ui_change_authorization import authorized_ui_change
                    scenario_id = str(ui_change.get("project_id") or "")
                    if scenario_id not in application_scenario_ids:
                        raise ValueError("UI correction is outside the owned application")
                    current_digest = "sha256:" + hashlib.sha256(
                        (self.dev_scenarios_root / scenario_id / "webui.json").read_bytes()).hexdigest()
                    if not authorized_ui_change({"ui_change_authorization": ui_change},
                            project_id=scenario_id, prototype_revision=current_digest):
                        raise ValueError("UI correction source changed since explicit authorization")
                    sparse_paths.extend(ui_change["allowed_paths"])
                    sparse_paths.append(f"scenarios/{scenario_id}/tests/")
        if kind == "scenario":
            for skill_id in companions:
                sparse_paths.append(f"skills/{skill_id}/")
                source_artifacts.append(
                    ("skill", skill_id, self.dev_skills_root / skill_id)
                )
        sparse_paths.append(f"docs/requirements/{project_id}/")
        attachments: list[tuple[str, Path, str]] = []
        if kind == "scenario":
            automation_snapshot = (
                self.state_dir
                / "builder"
                / "workflow_snapshots"
                / "scenario"
                / project_id
                / "automation"
            )
            if automation_snapshot.is_dir():
                attachments.append(
                    (
                        "previous_automation",
                        automation_snapshot,
                        f"scenarios/{project_id}/.builder_previous_automation",
                    )
                )
            workspace_scenarios_root = (
                Path(self.workspace_service.scenarios_root)
                if self.workspace_service is not None
                and self.workspace_service.scenarios_root is not None
                else self.repo_root / ".adaos" / "workspace" / "scenarios"
            )
            current_publication = workspace_scenarios_root / project_id
            if current_publication.is_dir():
                attachments.append(
                    (
                        "current_publication",
                        current_publication,
                        f"scenarios/{project_id}/.builder_current_publication",
                    )
                )
            attachments.extend(
                (name, source, target)
                for name, (source, target) in self._installed_companion_contracts(project_id, companions).items()
            )
        development_context: dict[str, Any] | None = None
        development_session_id = str(
            session.get("development_session_id") or ""
        ).strip()
        if development_session_id:
            development_context, development_attachments = self._development_context(
                development_session_id,
                target_ref=f"{kind}:{project_id}",
            )
            attachments.extend(development_attachments)
        from .automation_form_contract import ARTIFACT_KEY as form_contract_artifact
        from .automation_sources import (
            accepted_automation_form_contract,
            accepted_revision_snapshot,
            capture_automation_sources,
            materialized_automation_matches_acceptance,
        )

        retained_prototype_identity = self._retained_accepted_prototype_identity(session)
        preserve_materialized_source = bool(retained_prototype_identity) and materialized_automation_matches_acceptance(
            state_dir=self.state_dir, runs_root=self.runs_root, factory=self.factory,
            object_type=kind, object_id=project_id, acceptance=session.get('prototype_acceptance'))

        from .workspace_owner_bindings import ObservationOwnerScope
        observation_profile = session.get("workspace_observation_profile")
        observation_scope = (ObservationOwnerScope(**session["workspace_observation_scope"])
                             if observation_profile is not None else None)
        form_contract = None if session.get("pending_workflow_transition") == "return_to_prototype" else accepted_automation_form_contract(
            self._workflow(), kind, project_id, session.get("prototype_acceptance"),
            self.dev_scenarios_root / project_id,
        )
        if form_contract and any(form["browser"] for form in form_contract["forms"]):
            from adaos.services.core_update_policy import current_env_type
            from .browser_feedback import browser_feedback_unavailable_reason

            if reason := browser_feedback_unavailable_reason(current_env_type()):
                raise ValueError(f"Automation needs the DEV form verifier before implementation: {reason}")
        source_snapshot = capture_automation_sources(
            workflow=self._workflow(), object_type=kind, object_id=project_id,
            acceptance=session.get("prototype_acceptance"),
            state_dir=self.state_dir,
            artifacts=source_artifacts,
            attachments=attachments,
            created_at=_now_iso(),
            preserve_materialized_source=preserve_materialized_source,
            observation_profile=observation_profile, observation_scope=observation_scope,
        )
        accepted_prototype_validation = {} if observation_profile is not None else _accepted_prototype_validation_brief(
            kind=kind,
            object_id=project_id,
            source_root=(
                self.dev_scenarios_root if kind == "scenario" else self.dev_skills_root
            )
            / project_id,
            prototype_acceptance=(
                session.get("prototype_acceptance")
                if isinstance(session.get("prototype_acceptance"), Mapping)
                else None
            ),
            implementation_brief=str(session.get("implementation_brief") or ""),
            iteration_instruction=iteration_instruction,
        )
        execution_brief = (
            str(execution_brief_override or "").strip()
            if str(execution_brief_override or "").strip()
            else json.dumps(
                accepted_prototype_validation,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if accepted_prototype_validation
            # Rebinding Development Session authority may replace the base
            # brief and its budgets, but must retain an explicit qualified
            # deterministic correction as the executable delta. Otherwise an
            # exact no-model retry silently becomes a broad model task.
            else iteration_instruction
            if _brief_deterministic_strategy(iteration_instruction)
            else str(session.get("implementation_brief") or "")
            if canonical_brief_authority
            else iteration_instruction or str(session.get("implementation_brief") or "")
        )
        workflow_service = self._workflow()
        workflow_state = workflow_service.describe(kind, project_id)
        change_set = (
            workflow_state.get("change_set")
            if isinstance(workflow_state.get("change_set"), Mapping)
            else {}
        )
        semantic_refs = ui_spatial_target_refs([
            str(ref).strip()
            for issue in change_set.get("issues") or []
            if isinstance(issue, Mapping)
            for ref in issue.get("semantic_refs") or []
            if str(ref).strip()
        ])
        required_context_facets = [
            "application_permissions",
            "data_policy",
            "execution_authority",
        ]
        if semantic_refs:
            required_context_facets = [
                "target_structure",
                "abi",
                "constraints",
                *required_context_facets,
            ]
        has_iteration_instruction = bool(str(iteration_instruction or "").strip())
        context_packet = workflow_service.build_context_packet(
            kind,
            project_id,
            execution_phase="automation",
            application_project_ref=application_project_ref,
            allowed_paths=[
                *sparse_paths,
                "prompt_state.json",
            ],
            instruction_refs=[
                str(session.get("brief_path") or "").strip(),
                str(session.get("topic_id") or "").strip(),
                *(
                    [
                        str(item.get("ref") or "")
                        for item in development_context["instruction_inputs"]
                    ]
                    if development_context
                    else []
                ),
            ],
            execution_scope={
                "source_message_ids": [
                    str(item).strip()
                    for item in dict(session.get("links") or {}).get(
                        "development_ticket_ids"
                    )
                    or []
                    if str(item).strip()
                ],
                "repair_ids": [
                    str(
                        dict(session.get("links") or {}).get("builder_repair_id")
                        or dict(session.get("links") or {}).get("repair_id")
                        or ""
                    ).strip()
                ],
                "intent": (
                    _brief_summary(execution_brief)
                    if len(_brief_summary(execution_brief)) <= 3800
                    else _workflow_request_projection(execution_brief)
                ),
                "issue_scope": (
                    "change"
                    if canonical_change_authority or not has_iteration_instruction
                    else "current_iteration"
                ),
            },
            run_purpose=str(session.get("run_purpose") or "iteration"),
            required_facets=required_context_facets,
            enforce_context_coverage=True,
            persist=True,
        )
        packet_change = (
            context_packet.get("change")
            if isinstance(context_packet.get("change"), Mapping)
            else {}
        )
        canonical_change_id = str(packet_change.get("change_id") or "").strip()
        session_change_set_id = str(session.get("change_set_id") or "").strip()
        if not canonical_change_id or canonical_change_id != session_change_set_id:
            raise ValueError(
                "Automation context packet does not match the active Builder Change"
            )
        if isinstance(session, dict):
            session["canonical_change_id"] = canonical_change_id
            session["context_packet_digest"] = context_packet.get("digest")
        context_control = self._compile_iteration_context(
            session=session,
            kind=kind,
            project_id=project_id,
            context_packet=context_packet,
            source_snapshot=source_snapshot,
            implementation_brief=execution_brief,
        )
        if isinstance(session, dict):
            session["context_control"] = {
                key: copy.deepcopy(context_control.get(key))
                for key in (
                    "run_ref",
                    "project_ref",
                    "development_session_ref",
                    "development_session_capsule_ref",
                    "capsule_refs",
                    "project_context_digest",
                    "context_packet_ref",
                    "context_packet_digest",
                    "context_packet_artifact_digest",
                    "resolution_ref",
                    "plan_id",
                    "plan_ref",
                    "compiled_context_ref",
                    "compiled_context_digest",
                    "base_compiled_context_ref",
                    "model_projection_ref",
                    "model_projection_digest",
                    "context_delta_mode",
                    "context_delta",
                    "context_margin",
                    "context_compaction",
                    "layer_usage",
                    "selected_refs",
                    "omitted",
                    "denied",
                    "unavailable",
                    "estimated_tokens",
                    "token_budget",
                    "initial_token_budget",
                    "token_budget_adapted",
                    "model_call_expected",
                    "context_budget_source",
                    "required_estimated_tokens",
                    "omitted_required_refs",
                    "context_latency_ms",
                )
            }
        execution_change = (
            dict(context_packet.get("change") or {})
            if isinstance(context_packet.get("change"), Mapping)
            else {}
        )
        acceptance_checks = (
            list(
                dict.fromkeys(
                    [
                        *(
                            _iteration_acceptance_checks(execution_brief)
                            if str(execution_brief_override or "").strip()
                            and execution_brief != iteration_instruction
                            else []
                        ),
                        *_iteration_acceptance_checks(iteration_instruction),
                    ]
                )
            )
            if has_iteration_instruction and not canonical_change_authority
            else [
                str(criterion).strip()
                for issue in execution_change.get("issues") or []
                if isinstance(issue, Mapping)
                and issue.get("status") not in {"deferred", "resolved", "superseded"}
                and (
                    issue.get("lane") != "prototype"
                    or not session.get("prototype_acceptance")
                )
                for criterion in issue.get("acceptance_criteria") or []
                if str(criterion).strip()
            ]
        )
        from adaos.services.builder.prototype_stage import automation_acceptance_checks

        acceptance_checks.extend(
            automation_acceptance_checks(
                dict(session.get("prototype_acceptance") or {})
            )
        )
        is_dev_ticket_repair = _brief_is_bounded_dev_ticket_repair(execution_brief) or (
            not has_iteration_instruction
            and bool(
                str(
                    dict(session.get("links") or {}).get("development_ticket_id") or ""
                ).strip()
            )
        )
        repair_brief = _brief_payload(execution_brief) if is_dev_ticket_repair else {}
        repair_hints = (
            dict(repair_brief.get("repair_hints"))
            if isinstance(repair_brief.get("repair_hints"), Mapping)
            else {}
        )
        if accepted_prototype_validation:
            repair_hints = dict(accepted_prototype_validation.get("repair_hints") or {})
        repair_hints = _canonical_repair_hints(
            repair_hints,
            kind=kind,
            object_id=project_id,
        )
        repair_hints = _repair_hints_with_continuation_paths(
            repair_hints,
            session.get("pending_continuation_checkpoint")
            if isinstance(session.get("pending_continuation_checkpoint"), Mapping)
            else None,
        )
        if is_dev_ticket_repair and not str(repair_hints.get("profile") or "").strip():
            repair_hints["profile"] = "project_batch"
        realization_constraints = {
            "no_external_api": True,
            "no_secrets": True,
            "must_add_tests": True,
            "must_update_manifest": not is_dev_ticket_repair
            and not accepted_prototype_validation,
            "local_process_debug": True,
        }
        if session.get('ui_change_authorization'):
            realization_constraints['ui_change_authorization'] = copy.deepcopy(session['ui_change_authorization'])
        if session.get('companion_manifest_authorization'):
            realization_constraints['companion_manifest_authorization'] = copy.deepcopy(session['companion_manifest_authorization'])
        if is_dev_ticket_repair:
            realization_constraints.update(
                {
                    "mode": "dev_ticket_repair",
                    "minimal_diff": True,
                    "preserve_declarative_manifests": True,
                }
            )
            profile = str(repair_hints.get("profile") or "").strip()
            target_files = [
                str(item).replace("\\", "/").strip("/")
                for item in repair_hints.get("target_files") or []
                if str(item).strip()
            ]
            if profile:
                realization_constraints["repair_profile"] = profile
            if target_files:
                realization_constraints["exact_changed_paths"] = target_files
            if repair_hints.get("max_changed_files"):
                if str(repair_hints.get("execution_route") or "").strip() == "prototype_first":
                    realization_constraints["target_changed_files"] = int(
                        repair_hints["max_changed_files"]
                    )
                    realization_constraints["changed_file_target_policy"] = (
                        "advisory_optimization_target"
                    )
                else:
                    realization_constraints["max_changed_files"] = int(
                        repair_hints["max_changed_files"]
                    )
        elif accepted_prototype_validation:
            realization_constraints.update(
                {
                    "mode": "accepted_prototype_validation",
                    "minimal_diff": True,
                    "preserve_declarative_manifests": True,
                    "repair_profile": "accepted_ui_prototype",
                    "exact_changed_paths": list(repair_hints.get("target_files") or []),
                    "max_changed_files": 1,
                }
            )
        request_id = (
            f"realize.{_safe_token(kind)}.{_safe_token(project_id)}."
            f"{_safe_token(session.get('change_id'), fallback='change')}."
            f"{max(0, int(session.get('iteration') or 0))}"
        )
        if accepted_prototype_validation:
            request_mcp = {"enabled": False, "requested_scope": []}
        elif is_dev_ticket_repair:
            # A Dev Ticket package is itself governed Root data.  The
            # ``requires_root_mcp`` hint describes whether the implementation
            # additionally needs subnet requirements/runtime data; it must not
            # disable access to the tickets that define the work.
            request_mcp = _sanitized_mcp_profile(session.get("mcp")) or {}
            request_mcp["enabled"] = True
            # Even a source-local ticket repair needs the exact public
            # capability contracts selected by its context compiler.  The
            # worker prefetches that bounded descriptor slice before Codex and
            # then exposes only the live read-only ticket tools to the model.
            # Without requirement_spec the packet contains digest references
            # that the isolated worker cannot resolve, causing expensive
            # rediscovery and false platform escalations.
            request_mcp["requested_scope"] = [
                "requirement_spec",
                "development_tickets",
            ]
            if repair_hints.get("requires_root_mcp") is not False:
                request_mcp["requested_scope"] = [
                    "requirement_spec",
                    "staging_validation",
                    "runtime_diagnostics",
                    "development_tickets",
                ]
        else:
            request_mcp = _sanitized_mcp_profile(session.get("mcp")) or {
                "requested_scope": [
                    "capability_snapshot",
                    "requirement_spec",
                    "mock_runtime",
                    "staging_validation",
                    "runtime_diagnostics",
                    "development_tickets",
                ]
            }
        subnet_id = _builder_subnet_id(session)
        from adaos.services.builder.retained_resource_handoff import (
            select_retained_handoff,
        )

        resource_handoff_reference = select_retained_handoff(
            Path(self.runs_root),
            session,
            target={"type": kind, "id": project_id},
            companion_skill_ids=companions,
        )
        continuation_checkpoint = (
            dict(session.get("pending_continuation_checkpoint"))
            if isinstance(session.get("pending_continuation_checkpoint"), Mapping)
            else {}
        )
        allow_large_manifest_rewrite = _continuation_allows_large_manifest_rewrite(
            continuation_checkpoint
        )
        if request_mcp.get("enabled") is not False and subnet_id:
            request_mcp.setdefault("subnet_id", subnet_id)
            request_mcp.setdefault("bound_target_id", f"hub:{subnet_id}")
        canonical_cbs_compilation = (
            dict(session.get("cbs_compilation"))
            if isinstance(session.get("cbs_compilation"), Mapping)
            else None
        )
        if canonical_cbs_compilation is not None:
            from adaos.services.builder.cbs import cbs_compiler_view

            cbs_model_view = cbs_compiler_view(canonical_cbs_compilation)
        else:
            cbs_model_view = None
        validation_scope = (
            "owned_artifacts"
            if iteration_instruction == _UNCHANGED_RETRY_INSTRUCTION
            else "changed_paths"
        )
        if isinstance(session, dict):
            # Finalization runs after the Worker result is persisted and must
            # apply the same artifact authority used to produce its evidence.
            # An unchanged retry intentionally has no Git diff, but it still
            # owns fresh release evidence for the complete application slice.
            session["validation_scope"] = validation_scope
        request = {
            "request_id": request_id,
            "user_subnet_id": subnet_id,
            "target": {"type": kind, "id": project_id},
            "source": {
                "type": (
                    "accepted_prototype_validation"
                    if accepted_prototype_validation
                    else "prompt_ide_execute"
                    if not iteration_instruction
                    else "builder_automation_chat"
                ),
                "text": execution_brief,
            },
            "source_conversation_id": session.get("conversation_id"),
            "artifacts": {
                "implementation_brief": execution_brief,
                "implementation_brief_path": (
                    session.get("brief_path")
                    if canonical_brief_authority or not has_iteration_instruction
                    else None
                ),
                "base_implementation_brief": session.get("implementation_brief"),
                "base_implementation_brief_path": session.get("brief_path"),
                "companion_skill_ids": companions,
                "application_project_ref": application_project_ref or None,
                "application_scenario_ids": application_scenario_ids,
                "iteration_instruction": iteration_instruction,
                # An unchanged retry is still a fresh release-evidence run.
                # Its Git diff is intentionally empty, so the Worker cannot
                # use changed paths alone to decide which package-owned test
                # contracts must be revalidated for Trial admission.
                "validation_scope": validation_scope,
                "workflow_transition": session.get("pending_workflow_transition"),
                "standard_prompt_version": STANDARD_PROMPT_VERSION,
                "continuation_contract": _continuation_contract(),
                "change_set": execution_change or None,
                "context_packet": context_packet,
                "context_packet_ref": context_control["context_packet_ref"],
                "context_packet_digest": context_control["context_packet_digest"],
                "context_projection": context_control["context_projection"],
                "context_plan_ref": context_control["plan_ref"],
                "compiled_context_ref": context_control["compiled_context_ref"],
                "development_context": development_context,
                "prototype_handoff": copy.deepcopy(session.get("prototype_handoff")),
                "prototype_acceptance": copy.deepcopy(
                    session.get("prototype_acceptance")
                ),
                "cbs_compiler_view": cbs_model_view,
                "cbs_compilation_ref": (
                    cbs_model_view.get("registry_ref") if cbs_model_view else None
                ),
                "accepted_prototype_identity": retained_prototype_identity,
                **({form_contract_artifact: form_contract} if form_contract else {}),
                "accepted_prototype_revision_snapshot": (
                    accepted_revision_snapshot(
                        self._workflow(),
                        project_id,
                        session.get("prototype_acceptance"),
                    ) if kind == "scenario" else None
                ),
                "continuation_checkpoint": copy.deepcopy(
                    session.get("pending_continuation_checkpoint")
                ),
                "allow_large_manifest_rewrite": (
                    True if allow_large_manifest_rewrite else None
                ),
                "browser_feedback": copy.deepcopy(
                    session.get("pending_browser_feedback")
                ),
                "repair_hints": copy.deepcopy(repair_hints) or None,
            },
            "repo": {
                "sparse_paths": sparse_paths,
                "base_branch": "dev/local",
                "base_revision": source_snapshot["digest"],
                "source_snapshot": source_snapshot,
            },
            "constraints": {
                **realization_constraints,
            },
            "mcp": request_mcp,
            "acceptance": {
                "checks": [
                    *acceptance_checks,
                    "skill manifest is valid",
                    "Python handlers compile",
                    "scenario and webui JSON are valid when present",
                    "changed files stay inside the project envelope",
                ]
            },
            "links": {
                "automation_session_id": session.get("session_id"),
                "prototype_resource_handoff_reference": resource_handoff_reference,
                "clarification_continuation": copy.deepcopy(clarification_receipt)
                or None,
                "webspace_id": session.get("webspace_id"),
                "iteration": session.get("iteration"),
                "change_set_id": session.get("change_set_id"),
                "canonical_change_id": canonical_change_id,
                "context_packet_digest": context_packet.get("digest"),
                "context_run_ref": context_control["run_ref"],
                "context_plan_id": context_control["plan_id"],
                "context_plan_ref": context_control["plan_ref"],
                "compiled_context_ref": context_control["compiled_context_ref"],
                "prototype_handoff_digest": str(
                    dict(session.get("prototype_handoff") or {}).get("digest") or ""
                )
                or None,
                "prototype_acceptance_digest": str(
                    dict(session.get("prototype_acceptance") or {}).get("digest") or ""
                )
                or None,
                "cbs_compilation_digest": str(
                    dict(session.get("cbs_compilation") or {}).get(
                        "compilation_digest"
                    )
                    or ""
                )
                or None,
                "development_session_id": development_session_id or None,
                "development_context_digest": str(
                    (development_context or {}).get("digest") or ""
                )
                or None,
                **(
                    dict(session.get("links"))
                    if isinstance(session.get("links"), Mapping)
                    else {}
                ),
                "reply_scope": {key: session[key] for key in ("webspace_id", "conversation_id", "topic_id")
                                if isinstance(session.get(key), str) and session[key]},
            },
            "snapshot_context": {
                "schema": "adaos.skill_factory.task_context.v1",
                "generated_at": _now_iso(),
                "freshness": {
                    "generated_at": _now_iso(),
                    "source_generation": source_snapshot.get("digest"),
                },
                "redaction": {
                    "level": "workspace_governed",
                    "secrets_absent": True,
                    "raw_user_data_absent": True,
                },
                "privacy": {
                    "secrets_absent": True,
                    "raw_user_data_absent": True,
                },
                "provenance": [
                    {"kind": "context_plan", "ref": context_control["plan_ref"]},
                    {
                        "kind": "compiled_context",
                        "ref": context_control["compiled_context_ref"],
                    },
                    {"kind": "source_snapshot", "ref": source_snapshot.get("digest")},
                ],
                "mock_data": {
                    "deterministic": True,
                    "fixture_ids": [],
                    "seed": request_id,
                },
                "byte_budget": 32_768,
            },
        }
        execution_budget = (
            development_context.get("execution_budget")
            if isinstance(development_context, Mapping)
            and isinstance(development_context.get("execution_budget"), Mapping)
            else None
        )
        if execution_budget is None and isinstance(
            session.get("execution_budget"), Mapping
        ):
            execution_budget = session.get("execution_budget")
        if execution_budget:
            if execution_budget.get("max_wall_seconds"):
                request["timeout_seconds"] = int(execution_budget["max_wall_seconds"])
            if execution_budget.get("max_attempts"):
                request["max_attempts"] = max(1, int(execution_budget["max_attempts"]))
            request["artifacts"]["execution_budget"] = copy.deepcopy(execution_budget)
        agent_profile = (
            development_context.get("agent_profile")
            if isinstance(development_context, Mapping)
            and isinstance(development_context.get("agent_profile"), Mapping)
            else None
        )
        if agent_profile is None and isinstance(session.get("agent_profile"), Mapping):
            agent_profile = session.get("agent_profile")
        if agent_profile:
            request["artifacts"]["agent_profile"] = copy.deepcopy(agent_profile)
        if clarification_task_id:
            request["task_id"] = clarification_task_id
        submitted = self.factory.submit_realize_request(request)
        if isinstance(session, dict):
            session["last_execution_brief"] = execution_brief
            session["last_execution_brief_path"] = request["artifacts"].get(
                "implementation_brief_path"
            )
        return submitted

    def _launch_worker(self, session_id: str, *, recovery_only: bool = False) -> None:
        if self.background:
            if self._detached_worker_is_active(session_id):
                return
            if recovery_only:
                self._launch_worker_process(session_id, recovery_only=True)
            else:
                self._launch_worker_process(session_id)
        else:
            self._run_worker(session_id)

    def _launch_worker_process(self, session_id: str, *, recovery_only: bool = False) -> dict[str, Any]:
        """Launch a durable worker outside the potentially ephemeral skill call.

        Skill tools are process-isolated and may return before a daemon thread
        has claimed its task.  A detached local worker keeps the existing
        persisted task/session identities and reports progress through the
        normal Skill Factory state watched by :meth:`refresh_session`.
        """

        from adaos.services.builder.worker_identity import worker_core_identity

        core_identity = worker_core_identity()
        token = _safe_token(session_id, fallback="automation")
        worker_root = self.state_dir / "builder" / "automation_workers" / token
        worker_root.mkdir(parents=True, exist_ok=True)
        stdout_path = worker_root / "stdout.log"
        stderr_path = worker_root / "stderr.log"
        launch_path = worker_root / "launch.json"
        ready_path = worker_root / "ready.json"
        ready_path.unlink(missing_ok=True)
        repo_python = (
            self.repo_root
            / ".venv"
            / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        executable = repo_python if repo_python.is_file() else Path(sys.executable)
        command = [
            str(executable),
            "-m",
            "adaos.builder_worker_bootstrap",
            "--session-id",
            str(session_id),
        ]
        if recovery_only:
            command.append("--recover-validated-result")
        command, priority_creationflags, resource_policy = (
            _automation_worker_resource_policy(command)
        )
        env = os.environ.copy()
        env["ADAOS_BASE_DIR"] = str(self.state_dir.parent.resolve())
        if os.name == "nt" and resource_policy.get("mode") == "background":
            env["ADAOS_BUILDER_WORKER_LOW_IO"] = "1"
        else:
            env.pop("ADAOS_BUILDER_WORKER_LOW_IO", None)
        env["ADAOS_DISABLE_ACTIVE_SLOT_PYTHON_REEXEC"] = "1"
        env["ADAOS_DISABLE_PREFERRED_PYTHON_REEXEC"] = "1"
        # repo_root is the mutable authoring/control checkout. After an A/B
        # update it can still contain an older Core. Preserve this process's
        # module owner and its capability ABI for the detached worker instead.
        source_root = core_identity['source_root']
        env['ADAOS_BUILDER_WORKER_CORE_IDENTITY'] = json.dumps(core_identity)
        inherited_pythonpath = str(env.get("PYTHONPATH") or "").strip()
        env["PYTHONPATH"] = (
            source_root + os.pathsep + inherited_pythonpath
            if inherited_pythonpath
            else source_root
        )
        popen_kwargs: dict[str, Any] = {
            "cwd": str(self.repo_root),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
                | priority_creationflags
            )
            resource_policy["job_breakaway"] = bool(
                getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True
        with stdout_path.open("ab") as stdout, stderr_path.open("ab") as stderr:
            process = subprocess.Popen(
                command,
                stdout=stdout,
                stderr=stderr,
                **popen_kwargs,
            )
        try:
            process_create_time: float | None = float(
                psutil.Process(process.pid).create_time()
            )
        except (psutil.Error, OSError):
            process_create_time = None
        launched: dict[str, Any] = {
            "schema": "adaos.builder.automation_worker_launch.v1",
            "session_id": str(session_id),
            "pid": int(process.pid),
            "create_time": process_create_time,
            "status": "starting",
            "repo_root": str(self.repo_root.resolve()),
            "executable": str(executable.resolve()),
            "core_identity": core_identity,
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "resource_policy": resource_policy,
            "launched_at": _now_iso(),
        }
        _write_json(launch_path, launched)
        try:
            ready_timeout = float(
                os.getenv("ADAOS_BUILDER_WORKER_READY_TIMEOUT_SECONDS", "60")
            )
        except (TypeError, ValueError):
            ready_timeout = 60.0
        ready_timeout = min(180.0, max(5.0, ready_timeout))
        deadline = time.monotonic() + ready_timeout
        ready: dict[str, Any] | None = None
        booting: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            try:
                value = json.loads(ready_path.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError):
                value = None
            if isinstance(value, Mapping) and str(value.get("session_id") or "") == str(
                session_id
            ):
                if value.get('core_identity') != core_identity:
                    launched.update(status='failed', error='automation worker Core identity mismatch', failed_at=_now_iso())
                    _write_json(launch_path, launched)
                    terminate = getattr(process, 'terminate', None)
                    if callable(terminate):
                        try:
                            terminate()
                        except OSError:
                            pass
                    raise RuntimeError(str(launched['error']))
                handshake_status = str(value.get("status") or "").strip()
                if handshake_status == "ready":
                    ready = dict(value)
                    break
                if handshake_status == "booting":
                    booting = dict(value)
                    break
            poll = getattr(process, "poll", None)
            return_code = poll() if callable(poll) else None
            if return_code is not None:
                launched.update(
                    {
                        "status": "failed",
                        "error": (
                            "automation worker exited before readiness handshake "
                            f"with code {return_code}"
                        ),
                        "failed_at": _now_iso(),
                    }
                )
                _write_json(launch_path, launched)
                raise RuntimeError(str(launched["error"]))
            time.sleep(0.05)
        if ready is None and booting is None:
            launched.update(
                {
                    "status": "failed",
                    "error": (
                        "automation worker did not publish a readiness handshake "
                        f"within {ready_timeout:.1f} seconds"
                    ),
                    "failed_at": _now_iso(),
                }
            )
            _write_json(launch_path, launched)
            terminate = getattr(process, "terminate", None)
            if callable(terminate):
                try:
                    terminate()
                except OSError:
                    pass
            raise RuntimeError(str(launched["error"]))
        handshake = ready or booting or {}
        handshake_status = "ready" if ready is not None else "booting"
        handshake_at = (
            handshake.get("ready_at") or handshake.get("recorded_at") or _now_iso()
        )
        launched.update(
            {
                "status": handshake_status,
                "worker_pid": handshake.get("pid"),
                "worker_create_time": handshake.get("create_time"),
                (
                    "ready_at" if handshake_status == "ready" else "booting_at"
                ): handshake_at,
            }
        )
        _write_json(launch_path, launched)
        return launched

    def _detached_worker_is_active(self, session_id: str) -> bool:
        """Return whether the durable worker still owns orchestration.

        A Skill Factory task becomes terminal before Builder finishes DEV
        activation, dependency installation, and Forge checkpoints.  API
        readers must therefore fence the whole detached Automation process,
        not only the nested Codex run.  PID creation time prevents a reused
        process id from suppressing legitimate recovery.
        """

        token = _safe_token(session_id, fallback="automation")
        launch_path = (
            self.state_dir / "builder" / "automation_workers" / token / "launch.json"
        )
        try:
            launched = json.loads(launch_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            return False
        if str(launched.get("session_id") or "") != str(session_id or ""):
            return False
        return LocalSkillFactoryWorker._process_owner_is_active(launched)

    def _run_worker(self, session_id: str) -> None:
        with _WORKER_LOCK:
            with _LOCK:
                submitted_session = self._find_session_by_id(session_id)
                expected_task_id = str(
                    (submitted_session or {}).get("current_task_id") or ""
                ).strip()
            worker = (
                self.worker_factory()
                if self.worker_factory
                else LocalSkillFactoryWorker(
                    state_dir=self.state_dir,
                    repo_root=self.repo_root,
                    dev_skills_root=self.dev_skills_root,
                    dev_scenarios_root=self.dev_scenarios_root,
                    runs_root=self.runs_root,
                    progress_callback=lambda task_id,
                    status,
                    message: self._on_worker_progress(
                        session_id,
                        task_id,
                        status,
                        message,
                    ),
                )
            )
            if (
                hasattr(worker, "progress_callback")
                and getattr(worker, "progress_callback", None) is None
            ):
                worker.progress_callback = (
                    lambda task_id, status, message: self._on_worker_progress(
                        session_id,
                        task_id,
                        status,
                        message,
                    )
                )
            try:
                worker_result = worker.run_once(task_id=expected_task_id or None)
            except Exception as exc:
                _log.exception(
                    "Builder worker crashed before returning a task result session=%s task=%s",
                    session_id,
                    expected_task_id,
                )
                if expected_task_id:
                    try:
                        self.factory.fail_task(
                            {
                                "task_id": expected_task_id,
                                "node_id": str(
                                    getattr(worker, "node_id", None)
                                    or "devnode.local-codex"
                                ),
                                "message": f"{type(exc).__name__}: {exc}",
                                "retryable": True,
                            }
                        )
                    except Exception:
                        _log.exception(
                            "Failed to persist Builder worker crash session=%s task=%s",
                            session_id,
                            expected_task_id,
                        )
                worker_result = {
                    "ok": False,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            should_finalize = False
            failed_session: dict[str, Any] | None = None
            finalizing_projection: dict[str, Any] | None = None
            with _LOCK:
                session = self._find_session_by_id(session_id)
                if session:
                    session = self.refresh_session(session)
                    if session.get("status") in {"failed", "cancelled", "expired"}:
                        pending_transition = str(
                            session.get("pending_workflow_transition") or ""
                        ).strip()
                        session.pop("pending_workflow_transition", None)
                        self._save_session(session)
                        try:
                            self._workflow().transition(
                                str(session.get("object_type") or ""),
                                str(session.get("object_id") or ""),
                                (
                                    "return_to_prototype_failed"
                                    if pending_transition == "return_to_prototype"
                                    else "automation_failed"
                                ),
                                actor="builder.automation",
                                metadata={
                                    "task_id": session.get("current_task_id"),
                                    "change_id": session.get("change_id"),
                                    "terminal_status": session.get("status"),
                                    "error": (
                                        session.get("last_failure", {}).get("message")
                                        if isinstance(
                                            session.get("last_failure"), Mapping
                                        )
                                        else "Automation worker failed"
                                    ),
                                },
                            )
                        except Exception:
                            pass
                        failed_session = dict(session)
                    should_finalize = bool(
                        isinstance(worker_result, Mapping)
                        and worker_result.get("ok")
                        and session.get("status") in {"completed", "commit_ready"}
                        and self.materialize_on_completion
                    )
                    if should_finalize:
                        session["status"] = "commit_ready"
                        session["finalizing_task_id"] = (
                            str(session.get("current_task_id") or "").strip() or None
                        )
                        session["progress"] = {
                            "task_id": session.get("current_task_id"),
                            "status": "commit_ready",
                            "message": "Finalizing DEV activation and Forge checkpoints",
                            "updated_at": _now_iso(),
                        }
                        session["updated_at"] = session["progress"]["updated_at"]
                        self._save_session(session)
                        finalizing_projection = self.project_session(session)
            if failed_session is not None:
                if failed_session.get("status") == "failed" and not failed_session.get(
                    "clarification"
                ):
                    failed_session = self._capture_worker_publication_gate_failure(
                        failed_session
                    )
                failed_session = self._sync_linked_development_ticket_tasks(
                    failed_session
                )
                if self.event_sink:
                    self.event_sink(self.project_session(failed_session))
            if should_finalize and session:
                if self.event_sink and finalizing_projection:
                    self.event_sink(finalizing_projection)
                self._finalize_completed_session(session)

    @staticmethod
    def _trial_checkpoint_from_history(
        workflow: Mapping[str, Any], *, object_type: str, object_id: str, task_id: str, change_id: str,
    ) -> dict[str, Any] | None:
        """Recover the component receipt that preceded this particular admitted Trial."""
        change = workflow.get("change") or {}
        delivery = workflow["delivery"]
        if change_id not in [change.get("change_id"), *(change.get("member_change_ids") or [])]:
            return None
        events = [row for row in workflow.get("history") or [] if isinstance(row, Mapping)
                  and row.get("action") in {"checkpoint_recorded", "candidate_prepared"}]
        if len(events) < 2 or [row["action"] for row in events[-2:]] != ["checkpoint_recorded", "candidate_prepared"]:
            return None
        checkpoint = events[-2].get("metadata") or {}
        prepared = events[-1].get("metadata") or {}
        if (prepared.get("confirmed") is not True or prepared.get("originating_change_id") != change.get("change_id")
                or not all(delivery.get(key) and prepared.get(key) == delivery[key]
                           for key in ("candidate_id", "release_digest", "package_digest"))):
            return None
        if (checkpoint.get("confirmed") is not True or checkpoint.get("task_id") != task_id
                or checkpoint.get("change_id") != change_id or checkpoint.get("checkpoint_ref") != f"{object_type}:{object_id}"
                or not checkpoint.get("package_digest") or not checkpoint.get("source_revision")):
            return None
        return {"ok": True, "kind": object_type, "name": object_id, "version": checkpoint.get("version"),
                "commit": checkpoint["source_revision"], "source_revision": checkpoint["source_revision"],
                "package_digest": checkpoint["package_digest"], "reconciled_from": "canonical_builder_history"}

    def _reconcile_completed_workflow(
        self,
        session: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Recover a session whose canonical workflow already reached checkpoint.

        DEV activation and the Forge write precede the canonical
        ``checkpoint_recorded`` transition.  Therefore an exact task/change
        match at that state is sufficient durable evidence that replaying
        finalization would be both unnecessary and unsafe.
        """

        if str(session.get("pending_workflow_transition") or "").strip():
            return None
        if session.get("complete_checkpoint_coverage") is True:
            return None
        object_type = str(session.get("object_type") or "").strip()
        object_id = str(session.get("object_id") or "").strip()
        task_id = str(session.get("current_task_id") or "").strip()
        change_id = str(session.get("change_id") or "").strip()
        if not object_type or not object_id or not task_id or not change_id:
            return None
        try:
            workflow = self._workflow().describe(object_type, object_id)
        except Exception:
            return None
        automation = (
            workflow.get("automation")
            if isinstance(workflow.get("automation"), Mapping)
            else {}
        )
        delivery = (
            workflow.get("delivery")
            if isinstance(workflow.get("delivery"), Mapping)
            else {}
        )
        current = dict(session)
        readiness = (
            dict(current.get("completion_readiness"))
            if isinstance(current.get("completion_readiness"), Mapping)
            else {}
        )
        checkpoints = [
            dict(item)
            for item in readiness.get("vcs_checkpoints") or []
            if isinstance(item, Mapping) and bool(item.get("ok"))
        ]
        confirmed_checkpoints = list(checkpoints)
        if not checkpoints:
            checkpoints = [
                {
                    "ok": True,
                    "kind": object_type,
                    "name": object_id,
                    "commit": str(delivery.get("source_revision")),
                    "source_revision": str(delivery.get("source_revision")),
                    "package_digest": str(delivery.get("package_digest")),
                    "version": str(delivery.get("version") or "").strip() or None,
                    "reconciled_from": "canonical_builder_workflow",
                }
            ]
        existing_aprobation = (
            readiness.get("aprobation")
            if isinstance(readiness.get("aprobation"), Mapping)
            else {}
        )
        automation_matches = bool(
            str(automation.get("status") or "").strip() == "completed"
            and str(automation.get("head_task_id") or "").strip() == task_id
        )
        delivery_status = str(delivery.get("status") or "").strip()
        if (not confirmed_checkpoints and automation_matches and delivery_status == "trial"
                and readiness.get("task_id") == task_id):
            recovered = self._trial_checkpoint_from_history(
                workflow, object_type=object_type, object_id=object_id, task_id=task_id, change_id=change_id,
            )
            if recovered:
                confirmed_checkpoints = checkpoints = [recovered]
        # A primary workflow receipt cannot prove the other required
        # component snapshots. Do not synthesize a terminal multi-component
        # checkpoint from an incomplete set.
        if not self.checkpoint_coverage(session, checkpoints)["ok"]:
            return None
        primary = next((item for item in confirmed_checkpoints
            if str(item.get("kind") or "").strip().lower().rstrip("s") == object_type
            and str(item.get("name") or "").strip() == object_id), None)
        # Explicit Trial reconciliation clears the uncertain external outcome,
        # not the already verified implementation. Recover only the exact stored
        # Forge receipt admitted by recover_validated_result, without replaying
        # activation/browser checks or accepting caller-supplied identities.
        if (
            current.get("rebind_confirmed_checkpoint") is True
            and current.get("reuse_confirmed_checkpoints") is True
            and readiness.get("ok") is True
            and str(readiness.get("task_id") or "").strip() == task_id
            and isinstance(current.get("task"), Mapping)
            and current["task"].get("status") == "completed"
            and isinstance(current.get("last_result"), Mapping)
            and automation_matches
            and delivery_status == "idle"
            and str(delivery.get("reconciled_at") or "").strip()
            and primary is not None
            and str(delivery.get("checkpoint_change_id") or "").strip() == change_id
            and str(delivery.get("package_digest") or "").strip()
                == str(primary.get("package_digest") or "").strip()
            and str(delivery.get("source_revision") or "").strip()
                == str(primary.get("source_revision") or primary.get("commit") or "").strip()
            and str(primary.get("package_digest") or "").strip()
            and str(primary.get("source_revision") or primary.get("commit") or "").strip()
        ):
            restored = self._workflow().transition(
                object_type, object_id, "checkpoint_recorded", actor="builder.automation",
                reason="Restore the confirmed checkpoint after explicit Trial reconciliation",
                metadata={"confirmed": True, "change_id": change_id, "task_id": task_id,
                    "package_digest": primary["package_digest"],
                    "source_revision": primary.get("source_revision") or primary["commit"],
                    "version": primary.get("version"),
                    "checkpoint_ref": f"{object_type}:{object_id}"},
                expected_generation=workflow.get("generation"),
            )
            readiness["workflow_checkpoint"] = restored
            workflow = self._workflow().describe(object_type, object_id)
            delivery = dict(workflow["delivery"]) if isinstance(workflow.get("delivery"), Mapping) else {}
            delivery_status = str(delivery.get("status") or "").strip()
        checkpoint_matches = bool(
            automation_matches
            and delivery_status == "checkpoint"
            and str(delivery.get("checkpoint_change_id") or "").strip() == change_id
            and str(delivery.get("package_digest") or "").strip()
            and str(delivery.get("source_revision") or "").strip()
        )
        existing_trial = (
            dict(existing_aprobation.get("trial"))
            if isinstance(existing_aprobation.get("trial"), Mapping)
            else {}
        )
        workflow_change = (
            dict(workflow.get("change"))
            if isinstance(workflow.get("change"), Mapping)
            else {}
        )
        canonical_trial_matches = bool(
            automation_matches
            and delivery_status == "trial"
            and str(readiness.get("task_id") or "").strip() == task_id
            and confirmed_checkpoints
            and str(workflow_change.get("status") or "").strip() == "trial"
            and str(delivery.get("candidate_id") or "").strip()
            and str(delivery.get("package_digest") or "").strip()
            and str(delivery.get("release_digest") or "").strip()
        )
        existing_trial_matches = bool(
            str(existing_trial.get("status") or "").strip() == "trial"
            and str(delivery.get("candidate_id") or "").strip()
            == str(existing_trial.get("candidate_id") or "").strip()
            and str(delivery.get("package_digest") or "").strip()
            == str(existing_trial.get("candidate_digest") or "").strip()
            and str(workflow.get("generation") or "").strip()
            == str(existing_trial.get("workflow_generation") or "").strip()
        )
        # The canonical workflow owns immutable Candidate/Trial identity.  A
        # missing local receipt is a recoverable derived-state gap; an existing
        # but conflicting receipt is not.  The governed Trial recovery below
        # still verifies the Candidate, activation, and isolated workspace
        # before it persists a replacement receipt.
        trial_matches = bool(
            canonical_trial_matches
            and (not existing_trial or existing_trial_matches)
        )
        if not checkpoint_matches and not trial_matches:
            return None

        links = (
            current.get("links") if isinstance(current.get("links"), Mapping) else {}
        )
        publication_project_ref = str(
            links.get("development_ticket_project_ref")
            or links.get("project_ref")
            or ""
        ).strip()
        if publication_project_ref.startswith("project:") and checkpoint_matches:
            readiness["project_composition_checkpoint"] = (
                self._ensure_project_composition_checkpoint(
                    current,
                    checkpoints=checkpoints,
                )
            )
            self._bind_preview_application_checkpoint(object_type, object_id, readiness)
        if self._session_requires_aprobation_trial(current):
            readiness["aprobation"] = self._ensure_governed_aprobation_trial(
                current,
                existing_aprobation,
            )
        completed_at = str(
            automation.get("completed_at")
            or delivery.get("checkpoint_at")
            or delivery.get("prepared_at")
            or _now_iso()
        )
        reconciled_at = _now_iso()
        primary_checkpoint = checkpoints[0] if checkpoints else {}
        package_digest = str(
            delivery.get("package_digest")
            or primary_checkpoint.get("package_digest")
            or ""
        ).strip()
        source_revision = str(
            delivery.get("source_revision")
            or primary_checkpoint.get("source_revision")
            or primary_checkpoint.get("commit")
            or ""
        ).strip()
        readiness.update(
            {
                "ok": True,
                "task_id": task_id,
                "iteration": int(current.get("iteration") or 0),
                "stage": "completed",
                "stage_message": "Verified the committed Builder workflow and its delivery receipt",
                "vcs_checkpoints": checkpoints,
                "completed_at": completed_at,
                "workflow_reconciliation": {
                    "status": (
                        "existing_trial_workspace_recovered"
                        if trial_matches
                        else "already_checkpointed"
                    ),
                    "generation": workflow.get("generation"),
                    "checkpoint_change_id": change_id,
                    "candidate_id": str(delivery.get("candidate_id") or "").strip()
                    or None,
                    "package_digest": package_digest,
                    "source_revision": source_revision,
                },
            }
        )
        readiness.pop("error", None)
        current["completion_readiness"] = readiness
        current["status"] = "completed"
        current["progress"] = {
            "task_id": task_id,
            "status": "completed",
            "message": "Reconciled terminal session from canonical Builder workflow",
            "updated_at": reconciled_at,
        }
        current["updated_at"] = reconciled_at
        current.pop("finalizing_task_id", None)
        current.pop("reuse_confirmed_checkpoints", None)
        current.pop("rebind_confirmed_checkpoint", None)
        current.pop("last_failure", None)
        self._save_session(current)
        return current

    def _record_finalization_progress(
        self,
        current: dict[str, Any],
        readiness: dict[str, Any],
        stage: str,
        message: str,
        *,
        heartbeat: int = 0,
    ) -> None:
        now = _now_iso()
        started_at = str(
            current.get("finalization_started_at") or readiness.get("started_at") or now
        )
        current["finalization_started_at"] = started_at
        readiness.update(
            {
                "stage": stage,
                "stage_message": message,
                "started_at": started_at,
                "heartbeat": max(0, int(heartbeat)),
                "updated_at": now,
            }
        )
        current["completion_readiness"] = copy.deepcopy(readiness)
        current["status"] = "commit_ready"
        current["progress"] = {
            "task_id": current.get("current_task_id"),
            "status": "commit_ready",
            "stage": stage,
            "message": message,
            "heartbeat": max(0, int(heartbeat)),
            "started_at": started_at,
            "updated_at": now,
        }
        current["updated_at"] = now
        self._save_session(current)

    @contextmanager
    def _finalization_stage(
        self,
        current: dict[str, Any],
        readiness: dict[str, Any],
        stage: str,
        message: str,
    ):
        """Project one durable finalization substage with a live heartbeat."""

        self._record_finalization_progress(current, readiness, stage, message)
        stopped = threading.Event()

        def heartbeat() -> None:
            sequence = 0
            while not stopped.wait(max(0.05, float(FINALIZATION_HEARTBEAT_SECONDS))):
                sequence += 1
                snapshot = copy.deepcopy(current)
                snapshot_readiness = copy.deepcopy(readiness)
                try:
                    self._record_finalization_progress(
                        snapshot,
                        snapshot_readiness,
                        stage,
                        message,
                        heartbeat=sequence,
                    )
                except Exception as exc:
                    _log.debug("Builder finalization heartbeat failed: %s", exc)

        heartbeat_thread = threading.Thread(
            target=heartbeat,
            name=f"builder-finalization-{_safe_token(stage)}",
            daemon=True,
        )
        heartbeat_thread.start()
        try:
            yield
        finally:
            stopped.set()
            heartbeat_thread.join(timeout=1.0)

    def _resolve_publication_gate_findings_for_trial(
        self,
        session: Mapping[str, Any],
        readiness: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        aprobation = (
            dict(readiness.get("aprobation") or {})
            if isinstance(readiness.get("aprobation"), Mapping)
            else {}
        )
        trial = (
            dict(aprobation.get("trial") or {})
            if isinstance(aprobation.get("trial"), Mapping)
            else {}
        )
        candidate_id = str(trial.get("candidate_id") or "").strip()
        object_type = str(session.get("object_type") or "").strip()
        object_id = str(session.get("object_id") or "").strip()
        if not bool(aprobation.get("ok")) or not candidate_id:
            return []
        primary_checkpoint = next(
            (
                dict(item)
                for item in readiness.get("vcs_checkpoints") or []
                if isinstance(item, Mapping)
                and str(item.get("kind") or "").strip().lower().rstrip("s")
                == object_type
                and str(item.get("name") or "").strip() == object_id
            ),
            {},
        )
        evidence_refs = [
            {
                "type": "test",
                "id": str(session.get("current_task_id") or ""),
                "status": "passed",
                "gate": "validation",
            },
            {
                "type": "builder_trial",
                "id": candidate_id,
                "digest": trial.get("candidate_digest"),
                "status": "trial",
            },
        ]
        commit_id = str(primary_checkpoint.get("commit") or "").strip()
        if commit_id:
            evidence_refs.append(
                {
                    "type": "commit",
                    "id": commit_id,
                    "digest": primary_checkpoint.get("package_digest"),
                    "status": "completed",
                }
            )
        from adaos.services.development_tickets import DevelopmentTicketService

        return DevelopmentTicketService(
            state_dir=self.state_dir
        ).resolve_publication_gate_failures(
            component_type=object_type,
            component_id=object_id,
            actor="builder.automation",
            evidence_refs=evidence_refs,
            resolved_by_version=str(
                trial.get("version") or primary_checkpoint.get("version") or ""
            ).strip()
            or None,
            resolved_by_overlay=candidate_id,
        )

    @staticmethod
    def _prepare_exact_preview_topology(workbench, source_webspace_id: str, scenario_id: str) -> tuple[str, dict[str, Any]]:
        # Only prepare topology here. The owner control endpoint performs
        # the exact materialization (and room prewarm) once. Running a
        # second materializer from a worker event loop consumed its deadline
        # and could leave a successfully applied revision reported as failed.
        binding = asyncio.run(workbench.ensure_dev_webspace(
            source_webspace_id, runtime_scenario_id=scenario_id,
            wait_for_rebuild=False, prepare_runtime=False,
        ))
        preview = str(binding.get("preview_webspace_id") or binding.get("dev_webspace_id") or "").strip()
        info = binding.get("dev_webspace")
        info = info if isinstance(info, Mapping) else {}
        if (
            not preview or info.get("ok") is False
            or str(info.get("id") or info.get("webspace_id") or "") != preview
            or info.get("kind") != "dev"
        ):
            raise RuntimeError(str(info.get("detail") or info.get("error") or "candidate DEV topology preparation failed"))
        return preview, {"ok": True, "webspace_id": preview, "status": "topology_only", "materialized": False}

    def _materialize_candidate_for_browser_feedback(
        self,
        current: Mapping[str, Any],
        *,
        webspace_id: str,
        application: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from adaos.services.builder.workbench import BuilderWorkbenchService

        scenario_id = str(current.get("object_id") or "").strip()
        workbench = BuilderWorkbenchService(state_dir=self.state_dir)
        requested_webspace_id = str(webspace_id or "").strip()
        resolve_source = getattr(
            workbench,
            "resolve_candidate_materialization_host",
            None,
        ) or getattr(workbench, "resolve_source_webspace_id", None)
        source_webspace_id = (
            str(resolve_source(requested_webspace_id) or "").strip()
            if callable(resolve_source)
            else requested_webspace_id
        )
        if not source_webspace_id:
            raise RuntimeError("Browser feedback requires a Builder owner Webspace")
        binding = dict(workbench.get_workspace_binding(source_webspace_id) or {})
        current_target = (
            dict(binding.get("preview_target"))
            if isinstance(binding.get("preview_target"), Mapping)
            else {}
        )
        temporary_override = bool(
            current_target
            and not self._preview_target_matches_project(
                current_target,
                object_type=str(current.get("object_type") or "scenario"),
                object_id=scenario_id,
            )
        )
        task_id = str(current.get("current_task_id") or "").strip()
        if not task_id:
            raise RuntimeError("Browser feedback requires an exact Automation task revision")
        version = str((application or {}).get("version") or "").strip()
        target = {
            "schema": "adaos.builder.preview_target.v1",
            "object_type": str(current.get("object_type") or "scenario"),
            "object_id": scenario_id,
            "scenario_id": scenario_id,
            "stage": "automation",
            "revision": task_id,
            "label": f"active: {scenario_id} · {version}" if version else f"active: {scenario_id} @ {task_id}",
            "follow_active": bool(current_target.get("follow_active", True)),
        }
        if application is not None:
            target["application"] = dict(application)
        # Align the project selection before pinning the exact revision. Otherwise
        # ensure_dev_webspace() can clear the pin while reconciling a changed
        # selection, and an already-open scenario can retain its previous payload.
        workbench.set_active_draft(
            source_webspace_id=source_webspace_id,
            active_draft_id=None,
            runtime_scenario_id=scenario_id,
            persist_projection=False,
        )
        # Runtime bootstrap resolves Automation content through the persisted
        # Preview identity. Pin the exact retained task before rebuilding so it
        # cannot read a previous task snapshot or DEV working-tree content.
        workbench.set_preview_target(source_webspace_id=source_webspace_id, target=target)
        preview_webspace_id, topology_runtime = self._prepare_exact_preview_topology(
            workbench, source_webspace_id, scenario_id,
        )
        from adaos.sdk.builder.preview import materialize_revision_via_owner

        runtime = materialize_revision_via_owner(
            preview_webspace_id,
            scenario_id=scenario_id,
            revision=task_id,
            preview_stage="automation",
            preview_label=str(target.get("label") or "").strip() or None,
            prewarm_room=True,
            event_payload={
                "source": "builder.automation.browser_feedback",
                "source_webspace_id": source_webspace_id,
                "_meta": {"cmd_id": f"browser-feedback:{task_id}"},
            },
            timeout_s=120.0,
        )
        result = {
            **runtime,
            "ok": bool(runtime.get("ok")) and bool(runtime.get("accepted", True)),
            "source": "candidate_browser_feedback",
            "webspace_id": source_webspace_id,
            "requested_webspace_id": requested_webspace_id,
            "preview_webspace_id": preview_webspace_id or None,
            "topology_runtime": topology_runtime,
            "candidate_preview_target": copy.deepcopy(target),
            "temporary_preview_override": temporary_override,
            "previous_preview_target": (
                copy.deepcopy(current_target) if temporary_override else None
            ),
        }
        if not result["ok"] or not preview_webspace_id:
            raise RuntimeError(
                str(
                    runtime.get("detail")
                    or runtime.get("error")
                    or "candidate DEV materialization failed"
                )
            )
        # The owner endpoint opens the exact materialized room on Core's Yjs
        # event loop. Automation finalization may run in a subprocess and must
        # never construct a native YDoc locally.
        room_prewarm = (
            dict(runtime.get("room_prewarm"))
            if isinstance(runtime.get("room_prewarm"), Mapping)
            else {}
        )
        if not bool(room_prewarm.get("ok")) or not bool(
            room_prewarm.get("ready")
        ):
            raise RuntimeError(
                str(
                    room_prewarm.get("error")
                    or "candidate DEV Yjs room prewarm failed"
                )
            )
        return result

    def _materialize_authorized_ui_change(
        self,
        current: Mapping[str, Any],
        *,
        webspace_id: str,
    ) -> dict[str, Any]:
        """Reload an explicitly authorized application UI in its DEV webspace.

        A skill-owned Automation session may carry a source-bound UI repair for
        its owning scenario without accepting or replacing that scenario's
        separate working Prototype. The source edit is not live merely because
        it passed validation: Core must rebuild the paired DEV projection after
        Forge has checkpointed the scenario artifact.
        """

        authorization = (
            dict(current.get("ui_change_authorization"))
            if isinstance(current.get("ui_change_authorization"), Mapping)
            else {}
        )
        scenario_id = str(authorization.get("project_id") or "").strip()
        if not scenario_id:
            raise RuntimeError("Authorized UI change has no application scenario")
        source = self.dev_scenarios_root / scenario_id / "webui.json"
        if not source.is_file():
            raise RuntimeError("Authorized UI change source is unavailable")
        source_bytes = source.read_bytes()
        try:
            source_payload = json.loads(source_bytes.decode("utf-8-sig"))
        except Exception as exc:
            raise RuntimeError("Authorized UI change source is not valid JSON") from exc
        source_ui = (
            source_payload.get("ui")
            if isinstance(source_payload, Mapping)
            and isinstance(source_payload.get("ui"), Mapping)
            else {}
        )
        source_application = (
            source_ui.get("application")
            if isinstance(source_ui.get("application"), Mapping)
            else None
        )
        if source_application is None:
            raise RuntimeError("Authorized UI change source has no application branch")
        expected_application_digest = "sha256:" + hashlib.sha256(
            json.dumps(
                source_application,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        from adaos.services.builder.workbench import BuilderWorkbenchService

        workbench = BuilderWorkbenchService(state_dir=self.state_dir)
        requested_webspace_id = str(webspace_id or "").strip()
        resolve_source = getattr(workbench, "resolve_source_webspace_id", None)
        source_webspace_id = (
            str(resolve_source(requested_webspace_id) or "").strip()
            if callable(resolve_source)
            else requested_webspace_id
        )
        if not source_webspace_id:
            raise RuntimeError("Authorized UI change requires a Builder owner Webspace")
        self_host_dev = bool(
            requested_webspace_id == source_webspace_id
            and requested_webspace_id.endswith("-dev")
        )
        from adaos.sdk.builder.preview import (
            ensure_dev_webspace_via_owner,
            reload_via_owner,
        )

        if self_host_dev:
            preview_webspace_id = requested_webspace_id
        else:
            binding = dict(workbench.get_workspace_binding(source_webspace_id))
            preview_webspace_id = str(
                binding.get("preview_webspace_id")
                or binding.get("dev_webspace_id")
                or ""
            ).strip()
            if not preview_webspace_id:
                raise RuntimeError("Authorized UI change has no paired DEV Webspace")
            ensured = ensure_dev_webspace_via_owner(
                scenario_id,
                requested_id=preview_webspace_id,
                title=f"DEV: {source_webspace_id}",
                timeout_s=120.0,
            )
            if not bool(ensured.get("ok")) or not bool(
                ensured.get("accepted", True)
            ):
                raise RuntimeError(
                    str(
                        ensured.get("detail")
                        or ensured.get("error")
                        or "Authorized UI DEV Webspace preparation failed"
                    )
                )

        runtime = reload_via_owner(
            preview_webspace_id,
            scenario_id=scenario_id,
            request_id="authorized-ui-change:"
            + str(current.get("current_task_id") or ""),
            request_source="builder.automation.authorized_ui_change",
            expected_application=source_application,
            expected_application_digest=expected_application_digest,
            timeout_s=120.0,
        )
        if not bool(runtime.get("ok")) or not preview_webspace_id:
            raise RuntimeError(
                str(
                    runtime.get("detail")
                    or runtime.get("error")
                    or "Authorized UI DEV materialization failed"
                )
            )
        return {
            **runtime,
            "ok": True,
            "schema": "adaos.builder.authorized_ui_materialization.v1",
            "source": "authorized_ui_change",
            "scenario_id": scenario_id,
            "source_webspace_id": source_webspace_id,
            "requested_webspace_id": requested_webspace_id,
            "preview_webspace_id": preview_webspace_id,
            "task_id": str(current.get("current_task_id") or "").strip() or None,
            "source_digest": "sha256:" + hashlib.sha256(source_bytes).hexdigest(),
            "source_size": len(source_bytes),
            "expected_application_digest": expected_application_digest,
            "authorization_digest": str(authorization.get("digest") or "").strip()
            or None,
        }

    def _restore_preview_after_browser_feedback(
        self,
        materialization: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Restore a user's unrelated Preview after sharing the single DEV rail."""

        if not bool(materialization.get("temporary_preview_override")):
            return {"ok": True, "skipped": "preview_target_not_overridden"}
        previous = materialization.get("previous_preview_target")
        if not isinstance(previous, Mapping) or not previous:
            raise RuntimeError("Temporary browser Preview has no previous target")
        previous = dict(previous)
        source_webspace_id = str(materialization.get("webspace_id") or "").strip()
        scenario_id = str(
            previous.get("scenario_id") or previous.get("object_id") or ""
        ).strip()
        if not source_webspace_id or not scenario_id:
            raise RuntimeError("Previous browser Preview target is incomplete")

        stage = str(previous.get("stage") or "").strip().lower()
        revision = str(previous.get("revision") or "").strip()
        if stage not in {"prototype", "automation"}:
            raise RuntimeError("Previous browser Preview has no restorable DEV revision")
        if not revision and not bool(previous.get("follow_active")):
            raise RuntimeError("Previous browser Preview has no restorable DEV revision")

        adjustment: dict[str, Any] | None = None
        if stage == "automation":
            snapshot_path = (
                self.state_dir
                / "builder"
                / "workflow_snapshots"
                / "scenario"
                / _safe_token(scenario_id)
                / "automation"
                / "snapshot.json"
            )
            try:
                snapshot = json.loads(snapshot_path.read_text(encoding="utf-8-sig"))
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                snapshot = {}
            retained_revision = (
                str(snapshot.get("task_id") or "").strip()
                if isinstance(snapshot, Mapping)
                and snapshot.get("object_type") == "scenario"
                and str(snapshot.get("object_id") or "").strip() == scenario_id
                else ""
            )
            if revision != retained_revision:
                if bool(previous.get("follow_active")) and retained_revision:
                    adjustment = {
                        "reason": "follow_active_revision_advanced",
                        "requested_revision": revision or None,
                        "retained_revision": retained_revision,
                    }
                    revision = retained_revision
                    previous["revision"] = retained_revision
                    previous["label"] = f"active: {scenario_id} @ {retained_revision}"
                else:
                    return {
                        "ok": False,
                        "restored": False,
                        "status": "unavailable",
                        "reason": "previous_preview_revision_not_retained",
                        "webspace_id": source_webspace_id,
                        "scenario_id": scenario_id,
                        "requested_revision": revision or None,
                        "retained_revision": retained_revision or None,
                        "candidate_preview_retained": True,
                    }

        from adaos.services.builder.workbench import BuilderWorkbenchService

        workbench = BuilderWorkbenchService(state_dir=self.state_dir)
        workbench.set_active_draft(
            source_webspace_id=source_webspace_id,
            active_draft_id=None,
            runtime_scenario_id=scenario_id,
            persist_projection=False,
        )
        workbench.set_preview_target(
            source_webspace_id=source_webspace_id,
            target=dict(previous),
        )
        preview_webspace_id, topology_runtime = self._prepare_exact_preview_topology(
            workbench, source_webspace_id, scenario_id,
        )
        exact_stage = stage if revision else None
        from adaos.sdk.builder.preview import materialize_revision_via_owner

        runtime = materialize_revision_via_owner(
            preview_webspace_id,
            scenario_id=scenario_id,
            revision=revision or None,
            preview_stage=exact_stage,
            preview_label=str(previous.get("label") or "").strip() or None,
            event_payload={
                "source": "builder.automation.browser_feedback.restore",
                "source_webspace_id": source_webspace_id,
                "_meta": {
                    "cmd_id": f"browser-feedback-restore:{revision or 'current'}"
                },
            },
            timeout_s=120.0,
        )
        if not bool(runtime.get("ok")) or not bool(runtime.get("accepted", True)):
            raise RuntimeError(
                str(
                    runtime.get("detail")
                    or runtime.get("error")
                    or "Previous browser Preview revision could not be restored"
                )
            )
        return {
            **runtime,
            "ok": True,
            "source": "browser_feedback_preview_restore",
            "webspace_id": source_webspace_id,
            "scenario_id": scenario_id,
            "topology_runtime": topology_runtime,
            "restored": True,
            "adjustment": adjustment,
        }

    @staticmethod
    def _browser_feedback_is_repairable(receipt: Mapping[str, Any]) -> bool:
        """Only candidate observations, never runner failures, may start Codex repair."""

        if bool(receipt.get("timed_out")) or int(receipt.get("exit_code") or 0) == 124:
            return False
        fault_attribution = (
            receipt.get("fault_attribution")
            if isinstance(receipt.get("fault_attribution"), Mapping)
            else {}
        )
        if fault_attribution.get("source_rewrite_authorized") is False:
            # The retained evidence owner explicitly withheld source-write
            # authority. Starting Codex anyway turns an inconclusive runtime
            # observation into an unauthorized candidate mutation.
            return False
        report = receipt.get('report') if isinstance(receipt.get('report'), Mapping) else {}
        from urllib.parse import urlsplit
        runtime = urlsplit(str(receipt.get('runtime_url') or ''))
        client = urlsplit(str(report.get('client_url') or ''))
        for sample in report.get('samples') or []:
            if not isinstance(sample, Mapping):
                continue
            for failure in sample.get('request_failures') or []:
                if not isinstance(failure, Mapping):
                    continue
                failed_url = urlsplit(str(failure.get('url') or ''))
                status = int(failure.get('status') or 0)
                error = str(failure.get('error') or '')
                client_navigation_refused = bool(
                    status == 0
                    and 'ERR_CONNECTION_REFUSED' in error
                    and client.netloc
                    and (failed_url.scheme, failed_url.netloc)
                    == (client.scheme, client.netloc)
                )
                transient_core_failure = bool(
                    status in {502, 503, 504}
                    and (
                        failed_url.path == '/api/node/reliability/runtime'
                        or runtime.netloc
                        and (failed_url.scheme, failed_url.netloc)
                        == (runtime.scheme, runtime.netloc)
                    )
                )
                if client_navigation_refused or transient_core_failure:
                    # A transient Core failure invalidates this observation even
                    # when other data sources or postconditions did not settle.
                    # The same is true when the independently owned Client was
                    # not listening: the resulting localStorage and performance
                    # findings belong to Chrome's error document, not the App.
                    return False
        journey = receipt.get("application_journey")
        if isinstance(journey, Mapping) and journey.get("ok") is False:
            return journey.get("repairable") is True and not journey.get("timed_out")
        report = (
            receipt.get("report")
            if isinstance(receipt.get("report"), Mapping)
            else {}
        )
        samples = [
            item for item in report.get("samples") or [] if isinstance(item, Mapping)
        ]
        hard_failures = [
            str(value or "").strip()
            for sample in samples
            for value in sample.get("hard_failures") or []
            if str(value or "").strip()
        ]
        if not hard_failures:
            return False
        # An unexpected runtime authority needs transport/Client diagnosis.
        # This observation alone provides no source-level repair instruction.
        if all(failure.startswith("Unexpected API authority ") for failure in hard_failures):
            return False
        # A Playwright wait expiring does not establish a source-level defect.
        # Preserve the candidate for runtime diagnosis instead of paying for a
        # speculative rewrite (even if the runner itself exited normally).
        if all(
            re.search(r"(?:page\.|locator\.|browserContext\.).*\bTimeout \d+ms exceeded", failure)
            for failure in hard_failures
        ):
            return False

        # A saturated node-health probe is evidence that the browser runner could
        # not assess the candidate, not evidence that the candidate is defective.
        # The browser also emits a generic console error for the same failed
        # request, so use the structured request failures for attribution.  Keep
        # this fail-closed: only the reliability endpoint is infrastructure-owned,
        # only transient gateway/service statuses qualify, and every authoritative
        # application data source must already have settled successfully.
        request_failures = [
            failure
            for sample in samples
            for failure in sample.get("request_failures") or []
            if isinstance(failure, Mapping)
            and int(failure.get("status") or 0) >= 400
        ]
        authoritative_data_settled = bool(samples) and all(
            sample.get("authoritative_data_settled") is True for sample in samples
        )
        reliability_probe_only = bool(request_failures) and all(
            int(failure.get("status") or 0) in {502, 503, 504}
            and "/api/node/reliability/runtime" in str(failure.get("url") or "")
            for failure in request_failures
        )
        if authoritative_data_settled and reliability_probe_only:
            return False

        # Initial-data timing can be dominated by Client/Core bootstrap reads
        # even though every application source settled and first-useful-data
        # stayed inside its budget. Do not ask Codex to rewrite the candidate
        # when the retained slow-read evidence contains no slow Application
        # tool call. A later observation can still fail the release gate, but
        # the owner must first diagnose the platform path.
        performance_only = bool(hard_failures) and all(
            failure == "performance.initial_data_budget_exceeded"
            for failure in hard_failures
        )
        if authoritative_data_settled and performance_only:
            violating_samples = [
                sample
                for sample in samples
                if "initial_data_budget_exceeded"
                in {
                    str(value or "").strip()
                    for value in (
                        sample.get("performance", {}).get("violations") or []
                        if isinstance(sample.get("performance"), Mapping)
                        else []
                    )
                }
            ]
            retained_slow_reads = [
                read
                for sample in violating_samples
                for read in (
                    sample.get("performance", {}).get("slowest_reads") or []
                    if isinstance(sample.get("performance"), Mapping)
                    else []
                )
                if isinstance(read, Mapping)
            ]
            slow_application_reads = [
                read
                for read in retained_slow_reads
                if int(read.get("duration_ms") or 0) >= 1000
                and (
                    bool(str(read.get("tool") or "").strip())
                    or str(read.get("path") or "").startswith("/api/tools/call")
                )
            ]
            if violating_samples and retained_slow_reads and not slow_application_reads:
                return False
        return True

    @classmethod
    def _defer_browser_feedback_until_trial(
        cls,
        session: Mapping[str, Any],
        receipt: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Recognize a gate that can only execute after Trial selection.

        Public Site control is deliberately bound to an immutable selected
        Trial. The candidate DEV overlay cannot satisfy that authority check,
        so this one exact failure must advance to Trial instead of starting a
        source-repair loop. Every other browser finding remains blocking.
        """

        if (
            not cls._session_requires_aprobation_trial(session)
            or bool(receipt.get("timed_out"))
            or int(receipt.get("exit_code") or 0) == 124
        ):
            return None
        report = receipt.get("report")
        samples = (
            [item for item in report.get("samples") or [] if isinstance(item, Mapping)]
            if isinstance(report, Mapping)
            else []
        )
        if not samples or {str(item.get("layout") or "") for item in samples} != {
            "wide",
            "compact",
        }:
            return None

        failed_request_count = 0
        failed_state_count = 0
        failed_tools: set[str] = set()
        allowed_tools = {"query_publication", "query_domains"}
        allowed_states = {"publication_plan", "publication_domains"}
        deferred_observations: set[str] = set()
        for sample in samples:
            if sample.get("page_errors") or sample.get("foreign_api_origins"):
                return None
            request_failures = [
                item
                for item in sample.get("request_failures") or []
                if isinstance(item, Mapping) and int(item.get("status") or 0) >= 400
            ]
            if not request_failures:
                return None
            for failure in request_failures:
                diagnostic = (
                    failure.get("diagnostic")
                    if isinstance(failure.get("diagnostic"), Mapping)
                    else {}
                )
                tool = str(diagnostic.get("tool") or "").strip()
                detail = str(diagnostic.get("detail") or "").strip()
                tool_name = tool.rsplit(":", 1)[-1]
                if (
                    int(failure.get("status") or 0) != 404
                    or tool_name not in allowed_tools
                    or "selected Site Studio Trial is unavailable" not in detail
                ):
                    return None
                failed_request_count += 1
                failed_tools.add(tool_name)

            failed_states = [
                state
                for check in sample.get("checks") or []
                if isinstance(check, Mapping)
                and check.get("kind") == "authoritative-data-settlement"
                for state in check.get("states") or []
                if isinstance(state, Mapping) and state.get("state") != "ready"
            ]
            if not failed_states or any(
                state.get("id") not in allowed_states
                or state.get("state") != "error"
                for state in failed_states
            ):
                return None
            failed_state_count += len(failed_states)

            for failure in sample.get("hard_failures") or []:
                message = str(failure or "").strip()
                failed_state_ids = set(
                    re.findall(r"\b([A-Za-z0-9_-]+)=error\b", message)
                )
                publication_state_failure = (
                    message.startswith("Data is not authoritative")
                    and bool(failed_state_ids)
                    and failed_state_ids.issubset(allowed_states)
                )
                publication_request_failure = (
                    message.startswith("HTTP 404 ")
                    and any(f":{tool_name}" in message for tool_name in allowed_tools)
                    and "selected Site Studio Trial is unavailable" in message
                )
                performance = (
                    sample.get("performance")
                    if isinstance(sample.get("performance"), Mapping)
                    else {}
                )
                performance_violations = {
                    str(item).strip()
                    for item in performance.get("violations") or []
                    if str(item).strip()
                }
                trial_dependent_performance = bool(
                    message == "performance.first_useful_data_budget_exceeded"
                    and performance_violations
                    == {"first_useful_data_budget_exceeded"}
                    and sample.get("authoritative_data_settled") is False
                )
                if trial_dependent_performance:
                    deferred_observations.add(message)
                if (
                    not publication_state_failure
                    and not publication_request_failure
                    and not trial_dependent_performance
                ):
                    return None

        if not failed_request_count or not failed_state_count or not failed_tools:
            return None
        ordered_tools = sorted(failed_tools)
        return {
            "schema": "adaos.builder.deferred_browser_gate.v1",
            "status": "deferred",
            "gate": "post_trial_browser_qualification",
            "reason": "selected_immutable_trial_required",
            "prerequisite": "immutable_project_trial_selected_in_addressed_webspace",
            "task_id": str(session.get("current_task_id") or "").strip() or None,
            "receipt_path": receipt.get("receipt_path"),
            "receipt_digest": receipt.get("receipt_digest"),
            "layouts": ["wide", "compact"],
            "failed_tool": (
                "query_publication"
                if "query_publication" in failed_tools
                else ordered_tools[0]
            ),
            "failed_tools": ordered_tools,
            "failed_request_count": failed_request_count,
            "deferred_observations": sorted(deferred_observations),
        }

    @staticmethod
    def _browser_feedback_repair_instruction(receipt: Mapping[str, Any]) -> str:
        from adaos.services.builder.browser_feedback import browser_feedback_failures

        def portable_evidence_ref(value: Any) -> str:
            normalized = str(value or "").strip().replace("\\", "/")
            for marker in ("/.adaos/", "/e2e/artifacts/"):
                if marker in normalized:
                    return marker.strip("/") + "/" + normalized.split(marker, 1)[1]
            return normalized

        failures = browser_feedback_failures(receipt)
        rendered = "\n".join(f"- {item}" for item in failures[:16])
        if not rendered:
            rendered = "- The independently executed browser gate did not pass."
        evidence_items = [item for item in receipt.get("evidence") or [] if isinstance(item, Mapping)]
        evidence_items.sort(key=lambda item: item.get("name") != "application-journey-receipt.json")
        evidence = [
            portable_evidence_ref(item.get("path"))
            for item in evidence_items
            if str(item.get("path") or "").strip()
        ][:8]
        evidence_text = "\n".join(f"- {item}" for item in evidence)
        return (
            "Repair only the independently observed browser failures below. Preserve the "
            "accepted prototype, working behavior, data contracts, and unrelated layout. "
            "Do not weaken validation or suppress runtime errors. Re-run focused checks before "
            "returning. A loading/error MCP source can be a Core, transport, or source-binding "
            "failure: inspect the admitted MCP contract and runtime diagnostics before editing "
            "Application source. Never add or restore prototypeFixture/prototypeFixtures in an "
            "Automation repair. If the authoritative tool succeeds and the declared binding is "
            "exact, report a Core/Client development escalation instead of fabricating data."
            "\n\nObserved failures:\n"
            + rendered
            + (
                "\n\nRead-only evidence paths:\n" + evidence_text
                if evidence_text
                else ""
            )
        )

    def _queue_browser_feedback_repair(
        self,
        current: dict[str, Any],
        readiness: dict[str, Any],
        receipt: Mapping[str, Any],
    ) -> bool:
        try:
            max_attempts = max(
                0,
                min(
                    5,
                    int(os.getenv("ADAOS_BUILDER_BROWSER_REPAIR_ATTEMPTS") or "2"),
                ),
            )
        except ValueError:
            max_attempts = 2
        repair_count = max(0, int(current.get("browser_feedback_repair_count") or 0))
        if repair_count >= max_attempts:
            return False

        now = _now_iso()
        current["browser_feedback_repair_count"] = repair_count + 1
        current["pending_browser_feedback"] = copy.deepcopy(dict(receipt))
        readiness["browser_feedback_repair"] = {
            "status": "queued",
            "attempt": repair_count + 1,
            "max_attempts": max_attempts,
            "receipt_path": receipt.get("receipt_path"),
            "receipt_digest": receipt.get("receipt_digest"),
        }
        current["completion_readiness"] = copy.deepcopy(readiness)
        current["status"] = "failed"
        current["progress"] = {
            "task_id": current.get("current_task_id"),
            "status": "failed",
            "stage": "browser_feedback",
            "message": "Browser feedback found an independently reproducible candidate defect",
            "updated_at": now,
        }
        current["last_failure"] = {
            "stage": "browser_feedback",
            "failure_class": "automatic_repair_required",
            "message": "Candidate browser feedback failed",
            "updated_at": now,
        }
        current["updated_at"] = now
        current.pop("finalizing_task_id", None)
        self._save_session(current)
        try:
            self._workflow().transition(
                str(current.get("object_type") or ""),
                str(current.get("object_id") or ""),
                "automation_failed",
                actor="builder.browser_feedback",
                metadata={
                    "task_id": current.get("current_task_id"),
                    "change_id": current.get("change_id"),
                    "error": "candidate_browser_feedback_failed",
                    "receipt_digest": receipt.get("receipt_digest"),
                },
            )
        except Exception:
            pass
        self.submit_turn(
            text=self._browser_feedback_repair_instruction(receipt),
            object_type=str(current.get("object_type") or ""),
            object_id=str(current.get("object_id") or ""),
            expected_session_id=str(current.get("session_id") or ""),
            expected_iteration=int(current.get("iteration") or 0),
        )
        return True

    def _finalize_completed_session(self, session: Mapping[str, Any]) -> None:
        """Prepare the DEV runtime, refresh the paired UI, then notify chat."""
        reconciled = None
        reconciliation_error: Exception | None = None
        try:
            reconciled = self._reconcile_completed_workflow(session)
        except Exception as exc:
            # Reconciliation can include governed Trial preparation.  It is
            # part of finalization and must therefore produce the same durable
            # failed projection/ticket as the non-recovery path instead of
            # escaping with the session indefinitely left at commit_ready.
            reconciliation_error = exc
        if reconciled is not None:
            self._notify_completed_session(reconciled)
            return
        current = dict(session)
        object_type = str(session.get("object_type") or "").strip()
        object_id = str(session.get("object_id") or "").strip()
        webspace_id = str(session.get("webspace_id") or "desktop").strip() or "desktop"
        readiness: dict[str, Any] = {
            "ok": False,
            "task_id": str(session.get("current_task_id") or "").strip() or None,
            "iteration": int(session.get("iteration") or 0),
            "skill": None,
            "skills": [],
            "candidate_skills": [],
            "materialization": None,
            "aprobation": None,
            "vcs_checkpoints": [],
            "completed_at": None,
        }
        previous_readiness = session.get("completion_readiness") or {}
        if previous_readiness.get("task_id") == readiness["task_id"]:
            # A later activation/browser/transport failure cannot erase an
            # earlier component receipt. Coverage is rechecked before use.
            readiness["vcs_checkpoints"] = copy.deepcopy(previous_readiness.get("vcs_checkpoints") or [])
        failed_checkpoints: list[Mapping[str, Any]] = []
        existing_binding: dict[str, Any] = {}
        preview_target: Mapping[str, Any] | None = None
        preview_host_active = True
        preview_host_inactive_reason: str | None = None
        workbench: Any | None = None
        pending_transition = str(
            current.get("pending_workflow_transition") or ""
        ).strip()
        companion_skill_ids = self._session_changed_companion_skill_ids(session)
        session_links = (
            dict(current.get("links"))
            if isinstance(current.get("links"), Mapping)
            else {}
        )
        snapshot_project_ref = str(
            session_links.get("development_ticket_project_ref")
            or session_links.get("project_ref")
            or ""
        ).strip()
        if not snapshot_project_ref.startswith("project:"):
            snapshot_project_ref = ""
        try:
            if reconciliation_error is not None:
                previous = current.get("completion_readiness") or {}
                if previous.get("task_id") == readiness["task_id"]:
                    for key in ("vcs_checkpoints", "project_composition_checkpoint", "workflow_checkpoint",
                                "acceptance", "browser_feedback", "aprobation"):
                        if key in previous:
                            readiness[key] = copy.deepcopy(previous[key])
                raise reconciliation_error
            if object_type == "scenario" and object_id:
                from adaos.services.builder.workbench import BuilderWorkbenchService

                workbench = BuilderWorkbenchService(state_dir=self.state_dir)
                get_binding = getattr(workbench, "get_workspace_binding", None)
                existing_binding = (
                    dict(get_binding(webspace_id) or {})
                    if callable(get_binding)
                    else {}
                )
                resolve_builder_context = getattr(
                    workbench, "resolve_builder_context", None
                )
                if callable(resolve_builder_context):
                    try:
                        resolve_builder_context(webspace_id)
                    except ValueError as exc:
                        preview_host_active = False
                        preview_host_inactive_reason = str(exc)
                preview_target = (
                    existing_binding.get("preview_target")
                    if isinstance(existing_binding.get("preview_target"), Mapping)
                    else None
                )
            with self._finalization_stage(
                current,
                readiness,
                "snapshot",
                "Recording the validated Automation source snapshot",
            ):
                if pending_transition == "return_to_prototype":
                    readiness["workflow_transition"] = (
                        self._workflow().snapshot_current_prototype(
                            object_type,
                            object_id,
                            source_task_id=str(
                                current.get("current_task_id") or ""
                            ).strip()
                            or None,
                            request_text="Safe prototype derived by the built-in LLM from the Automation result",
                        )
                    )
                else:
                    readiness["automation_snapshot"] = (
                        self._workflow().snapshot_current_automation(
                            object_type,
                            object_id,
                            task_id=str(current.get("current_task_id") or "").strip()
                            or None,
                            project_ref=snapshot_project_ref or None,
                            component_refs=[
                                f"skill:{skill_id}" for skill_id in companion_skill_ids
                            ],
                        )
                    )
            if companion_skill_ids:
                readiness["candidate_skills"] = []
                skill_count = len(companion_skill_ids)
                for skill_index, skill_id in enumerate(companion_skill_ids, start=1):
                    with self._finalization_stage(
                        current,
                        readiness,
                        "activation",
                        (
                            "Packaging, validating and activating DEV skill "
                            f"{skill_index}/{skill_count}: {skill_id}"
                        ),
                    ):
                        activated_skill = self._prepare_and_activate_dev_skill(
                            skill_id,
                            webspace_id=webspace_id,
                            request_id=str(current.get("current_task_id") or "").strip()
                            or None,
                        )
                    readiness["candidate_skills"].append(activated_skill)
                readiness["skills"] = list(readiness["candidate_skills"])
                readiness["skill"] = readiness["skills"][0]

            if pending_transition != "return_to_prototype":
                from adaos.services.core_update_policy import current_env_type
                from .automation_form_contract import assigned_form_contract, form_browser_checks
                from .browser_feedback import browser_feedback_unavailable_reason

                browser_feedback_enabled = browser_feedback_unavailable_reason(current_env_type()) is None
                form_checks = []
                form_contract = None
                if object_type == "scenario" and object_id and current.get("prototype_acceptance") and readiness["task_id"]:
                    task = self.factory.read_task(readiness["task_id"])
                    form_contract = assigned_form_contract(task.get("realize_request"), scenario_id=object_id)
                    if form_contract:
                        candidate_webui = self.dev_scenarios_root / object_id / "webui.json"
                        form_checks = form_browser_checks(form_contract, json.loads(candidate_webui.read_bytes()))
                if form_checks and not browser_feedback_enabled:
                    raise RuntimeError("Required Automation form browser checks are unavailable in this environment")
                if object_type == "scenario" and object_id and browser_feedback_enabled:
                    with self._finalization_stage(
                        current,
                        readiness,
                        "candidate_materialization",
                        "Materializing the candidate in the paired DEV webspace",
                    ):
                        readiness["materialization"] = (
                            self._materialize_candidate_for_browser_feedback(
                                current,
                                webspace_id=webspace_id,
                                application=(readiness.get("automation_snapshot") or {}).get("application"),
                            )
                        )
                    try:
                        with self._finalization_stage(
                            current,
                            readiness,
                            "browser_feedback",
                            "Observing the candidate in wide and compact browser layouts",
                        ):
                            readiness["browser_feedback"] = (
                                self._browser_feedback().evaluate(
                                    scenario_id=object_id,
                                    webspace_id=str(
                                        readiness["materialization"].get(
                                            "preview_webspace_id"
                                        )
                                        or ""
                                    ),
                                    subnet_id=str(_builder_subnet_id(current) or ""),
                                    task_id=str(
                                        current.get("current_task_id")
                                        or current.get("change_id")
                                        or ""
                                    ),
                                    source_path=self.dev_scenarios_root / object_id,
                                    require_materialization_identity=True,
                                    expected_materialization_identity=readiness["materialization"].get("materialization_identity"),
                                    implementation_paths=[self.dev_skills_root / skill_id for skill_id in self._session_companion_skill_ids(current)],
                                    change=(self._workflow().describe("scenario", object_id).get("change") or {}) if object_id == "natural_retouch" else None,
                                    source_message_ids=dict(current.get("ui_change_authorization") or {}).get("source_message_ids") or (),
                                    context_packet_digest=str(
                                        current.get("context_packet_digest") or ""
                                    )
                                    or None,
                                    **({"form_contract": form_contract, "form_checks": form_checks}
                                       if form_contract else {}),
                                )
                            )
                    finally:
                        if bool(
                            readiness["materialization"].get(
                                "temporary_preview_override"
                            )
                        ):
                            with self._finalization_stage(
                                current,
                                readiness,
                                "preview_restoration",
                                "Restoring the user's previous Preview selection",
                            ):
                                readiness["preview_restoration"] = (
                                    self._restore_preview_after_browser_feedback(
                                        readiness["materialization"]
                                    )
                                )
                            # Restoration is a separate successful operation;
                            # a failed observation must not be attributed to it.
                            readiness["stage"] = "browser_feedback"
                    feedback = readiness["browser_feedback"]
                    history = [
                        copy.deepcopy(dict(item))
                        for item in current.get("browser_feedback_history") or []
                        if isinstance(item, Mapping)
                    ]
                    history.append(copy.deepcopy(dict(feedback)))
                    current["browser_feedback_history"] = history[-10:]
                    if not bool(feedback.get("ok")):
                        if interruption := browser_environment_interruption(feedback):
                            raise BrowserEnvironmentInterruption(interruption)
                        deferred_gate = None if form_checks else self._defer_browser_feedback_until_trial(
                            current, feedback
                        )
                        if deferred_gate is not None:
                            readiness["deferred_browser_gate"] = deferred_gate
                        else:
                            repairable = self._browser_feedback_is_repairable(feedback)
                            if repairable and self._queue_browser_feedback_repair(
                                current, readiness, feedback
                            ):
                                return
                            raise RuntimeError(
                                "Browser feedback failed after the bounded repair attempts"
                                if repairable
                                else "Browser feedback infrastructure failed; no UI repair was queued"
                            )
                    if bool(feedback.get("ok")) or readiness.get(
                        "deferred_browser_gate"
                    ):
                        current.pop("pending_browser_feedback", None)

                with self._finalization_stage(
                    current,
                    readiness,
                    "consumer_acceptance",
                    "Running admitted consumer-owned acceptance checks",
                ):
                    readiness["acceptance"] = self._run_development_acceptance(
                        session,
                        activations=list(readiness.get("skills") or []),
                    )
                if not bool(readiness["acceptance"].get("ok")):
                    raise RuntimeError(
                        "Consumer acceptance failed: "
                        + "; ".join(
                            str(item)
                            for item in readiness["acceptance"].get("errors") or []
                        )
                    )

            # Forge checkpoints are durable release inputs.  Create them only
            # after activation and every required consumer-owned acceptance
            # receipt have passed, never merely after candidate-owned tests.
            previous_readiness = (
                session.get("completion_readiness")
                if isinstance(session.get("completion_readiness"), Mapping)
                else {}
            )
            confirmed_checkpoints = [
                dict(item)
                for item in previous_readiness.get("vcs_checkpoints") or []
                if isinstance(item, Mapping) and bool(item.get("ok"))
            ]
            if (
                bool(current.get("reuse_confirmed_checkpoints"))
                and confirmed_checkpoints
                and self.checkpoint_coverage(session, confirmed_checkpoints)["ok"]
            ):
                readiness["vcs_checkpoints"] = confirmed_checkpoints
            else:
                with self._finalization_stage(
                    current,
                    readiness,
                    "forge_checkpoint",
                    "Creating transactional Forge checkpoints; transient Root reads are retried",
                ):
                    if current.get("complete_checkpoint_coverage") is True:
                        missing = self.checkpoint_coverage(session)["missing_refs"]
                        if missing:
                            self._verify_coverage_recovery_sources(session, missing)
                    readiness["vcs_checkpoints"] = self._checkpoint_completed_artifacts(
                        session
                    )
            failed_checkpoints = [
                item
                for item in readiness["vcs_checkpoints"]
                if not bool(item.get("ok"))
            ]
            coverage = self.checkpoint_coverage(session, readiness["vcs_checkpoints"])
            reported = {f"{item.get('kind')}:{item.get('name')}" for item in failed_checkpoints}
            for ref in coverage["missing_refs"]:
                if ref not in reported:
                    kind, _, name = ref.partition(":")
                    missing = {"ok": False, "kind": kind, "name": name,
                               "error": "Required checkpoint receipt is missing"}
                    readiness["vcs_checkpoints"].append(missing)
                    failed_checkpoints.append(missing)
            for ref in coverage["unexpected_refs"]:
                kind, _, name = ref.partition(":")
                failed_checkpoints.append({"ok": False, "kind": kind, "name": name,
                                           "error": "Checkpoint is outside the required artifact set"})
            if failed_checkpoints:
                failed_refs = ", ".join(
                    f"{item.get('kind') or 'artifact'}:{item.get('name') or '?'}"
                    for item in failed_checkpoints
                )
                raise RuntimeError(f"Forge checkpoint failed for {failed_refs}")

            checkpointed_skill_versions = self._checkpointed_skill_versions(
                readiness["vcs_checkpoints"],
                companion_skill_ids=companion_skill_ids,
            )
            if checkpointed_skill_versions:
                # Forge owns the semantic-version bump. Candidate activation
                # above proves behavior before a durable write; this second
                # A/B switch makes Preview execute the exact checkpointed
                # source identity instead of the now-stale candidate version.
                checkpoint_activations = []
                checkpoint_count = len(checkpointed_skill_versions)
                for checkpoint_index, (skill_id, version) in enumerate(
                    checkpointed_skill_versions.items(), start=1
                ):
                    with self._finalization_stage(
                        current,
                        readiness,
                        "checkpoint_activation",
                        (
                            "Activating checkpointed DEV skill "
                            f"{checkpoint_index}/{checkpoint_count}: {skill_id} {version}"
                        ),
                    ):
                        checkpoint_activation = self._prepare_and_activate_dev_skill(
                            skill_id,
                            webspace_id=webspace_id,
                            expected_version=version,
                            run_tests=False,
                            request_id=str(current.get("current_task_id") or "").strip()
                            or None,
                        )
                    checkpoint_activations.append(checkpoint_activation)
                readiness["checkpoint_skills"] = checkpoint_activations
                by_id = {
                    str(item.get("id") or ""): dict(item)
                    for item in readiness["skills"]
                    if isinstance(item, Mapping)
                }
                by_id.update(
                    {
                        str(item.get("id") or ""): dict(item)
                        for item in checkpoint_activations
                        if isinstance(item, Mapping)
                    }
                )
                readiness["skills"] = [
                    by_id[skill_id]
                    for skill_id in companion_skill_ids
                    if skill_id in by_id
                ]
                readiness["skill"] = (
                    readiness["skills"][0] if readiness["skills"] else None
                )

            if snapshot_project_ref and readiness["vcs_checkpoints"]:
                with self._finalization_stage(
                    current,
                    readiness,
                    "project_checkpoint",
                    "Checkpointing the owning Project composition",
                ):
                    readiness["project_composition_checkpoint"] = (
                        self._ensure_project_composition_checkpoint(
                            session,
                            checkpoints=readiness["vcs_checkpoints"],
                        )
                    )
                    self._bind_preview_application_checkpoint(object_type, object_id, readiness)

            if (
                object_type == "skill"
                and isinstance(current.get("ui_change_authorization"), Mapping)
            ):
                with self._finalization_stage(
                    current,
                    readiness,
                    "ui_materialization",
                    "Materializing the authorized UI correction in DEV",
                ):
                    readiness["ui_materialization"] = (
                        self._materialize_authorized_ui_change(
                            current,
                            webspace_id=webspace_id,
                        )
                    )

            if object_type == "scenario" and object_id:
                if workbench is None:
                    from adaos.services.builder.workbench import BuilderWorkbenchService

                    workbench = BuilderWorkbenchService(state_dir=self.state_dir)
                aprobation_trial = (
                    readiness.get("aprobation")
                    if isinstance(readiness.get("aprobation"), Mapping)
                    else {}
                )
                if (
                    isinstance(readiness.get("materialization"), Mapping)
                    and bool(readiness["materialization"].get("ok"))
                    and readiness["materialization"].get("source")
                    == "candidate_browser_feedback"
                ):
                    # Independent browser feedback owns its paired DEV
                    # materialization even when the Builder UI moved away.
                    # Host activity only controls the user's Preview
                    # selection below, not candidate validation.
                    pass
                elif not preview_host_active:
                    readiness["materialization"] = {
                        "ok": True,
                        "skipped": "builder_host_inactive",
                        "webspace_id": webspace_id,
                        "preview_webspace_id": str(
                            existing_binding.get("preview_webspace_id")
                            or existing_binding.get("dev_webspace_id")
                            or ""
                        ).strip()
                        or None,
                        "reason": preview_host_inactive_reason,
                    }
                elif self._aprobation_trial_ready(aprobation_trial):
                    readiness["materialization"] = {
                        "ok": True,
                        "skipped": "isolated_trial_workspace_active",
                        "webspace_id": webspace_id,
                        "preview_webspace_id": None,
                    }
                elif self._session_requires_aprobation_trial(current):
                    readiness["materialization"] = {
                        "ok": True,
                        "skipped": "awaiting_governed_trial",
                        "webspace_id": webspace_id,
                        "preview_webspace_id": None,
                    }
                elif preview_target:
                    readiness["materialization"] = {
                        "ok": True,
                        "skipped": "explicit_preview_target_preserved",
                        "preview_webspace_id": str(
                            existing_binding.get("preview_webspace_id")
                            or existing_binding.get("dev_webspace_id")
                            or ""
                        ).strip(),
                    }
                else:
                    binding = asyncio.run(
                        workbench.ensure_dev_webspace(
                            webspace_id,
                            runtime_scenario_id=object_id,
                            wait_for_rebuild=True,
                        )
                    )
                    runtime = (
                        binding.get("runtime")
                        if isinstance(binding.get("runtime"), Mapping)
                        else {}
                    )
                    readiness["materialization"] = {
                        **dict(runtime),
                        "preview_webspace_id": str(
                            binding.get("preview_webspace_id")
                            or binding.get("dev_webspace_id")
                            or ""
                        ).strip(),
                    }
                    if not bool(readiness["materialization"].get("ok", False)):
                        raise RuntimeError(
                            str(
                                readiness["materialization"].get("error")
                                or "dev webspace reload failed"
                            )
                        )

            if pending_transition == "return_to_prototype":
                transition_snapshot = (
                    readiness.get("workflow_transition")
                    if isinstance(readiness.get("workflow_transition"), Mapping)
                    else {}
                )
                transition_result = self._workflow().transition(
                    object_type,
                    object_id,
                    "return_to_prototype",
                    actor="builder.automation",
                    reason="safe prototype adaptation completed",
                    metadata={
                        "revision": transition_snapshot.get("revision"),
                        "task_id": current.get("current_task_id"),
                        "change_id": current.get("change_id"),
                    },
                )
                readiness["workflow_transition"] = {
                    **dict(transition_snapshot),
                    "transition": transition_result,
                }
                current.pop("pending_workflow_transition", None)
            else:
                workflow_projection = self._workflow().describe(object_type, object_id)
                if (
                    str(workflow_projection.get("active_phase") or "prototype")
                    == "prototype"
                ):
                    self._workflow().transition(
                        object_type,
                        object_id,
                        "automation_started",
                        actor="builder.automation.recovery",
                        reason="reconciled a completed legacy Automation session",
                        metadata={
                            "confirmed": True,
                            "source_prototype_revision": current.get(
                                "source_prototype_version"
                            ),
                            "task_id": current.get("current_task_id"),
                            "change_id": current.get("change_id"),
                        },
                    )
                    workflow_projection = self._workflow().describe(
                        object_type, object_id
                    )
                workflow_automation = (
                    workflow_projection.get("automation")
                    if isinstance(workflow_projection.get("automation"), Mapping)
                    else {}
                )
                if str(workflow_automation.get("status") or "") == "failed":
                    self._workflow().transition(
                        object_type,
                        object_id,
                        "automation_iteration_started",
                        actor="builder.automation.recovery",
                        reason="re-enter Automation after a validated checkpoint reconciliation",
                        metadata={
                            "confirmed": True,
                            "reconciliation": True,
                            "task_id": current.get("current_task_id"),
                            "change_id": current.get("change_id"),
                            "run_id": current.get("change_id"),
                            "context_packet_digest": current.get(
                                "context_packet_digest"
                            ),
                        },
                    )
                    workflow_projection = self._workflow().describe(
                        object_type, object_id
                    )
                    workflow_automation = (
                        workflow_projection.get("automation")
                        if isinstance(workflow_projection.get("automation"), Mapping)
                        else {}
                    )
                exact_completed_task = bool(
                    str(workflow_automation.get("status") or "") == "completed"
                    and str(workflow_automation.get("head_task_id") or "").strip()
                    == str(current.get("current_task_id") or "").strip()
                )
                if exact_completed_task:
                    readiness["workflow_automation"] = {
                        "status": "reused_completed_task",
                        "task_id": str(current.get("current_task_id") or "").strip(),
                    }
                else:
                    self._workflow().transition(
                        object_type,
                        object_id,
                        "automation_completed",
                        actor="builder.automation",
                        metadata={
                            "task_id": current.get("current_task_id"),
                            "change_id": current.get("change_id"),
                            "version": self._project_version(object_type, object_id),
                            "snapshot_path": (
                                readiness.get("automation_snapshot", {}).get("path")
                                if isinstance(
                                    readiness.get("automation_snapshot"), Mapping
                                )
                                else None
                            ),
                        },
                    )
            preview_matches_project = self._preview_target_matches_project(
                preview_target,
                object_type=object_type,
                object_id=object_id,
            )
            if (
                preview_target
                and bool(preview_target.get("follow_active"))
                and not str(preview_target.get("object_type") or "").strip()
                and not str(preview_target.get("object_id") or "").strip()
            ):
                # Compatibility with bindings created before Preview targets
                # carried explicit project identity.
                preview_matches_project = True
            preview_binding_unchanged = self._preview_binding_unchanged(
                current, existing_binding
            )
            preview_should_follow = bool(
                preview_host_active
                and preview_matches_project
                and (
                    bool(preview_target.get("follow_active"))
                    or preview_binding_unchanged
                )
            )
            if object_type == "scenario" and object_id and preview_should_follow:
                from adaos.sdk.builder import preview

                target_stage = (
                    "prototype"
                    if pending_transition == "return_to_prototype"
                    else "automation"
                )
                readiness["materialization"] = preview.select_target(
                    str(preview_target.get("object_type") or object_type),
                    str(preview_target.get("object_id") or object_id),
                    stage=target_stage,
                    source_webspace_id=webspace_id,
                    follow_active=True,
                )
                if not bool(readiness["materialization"].get("ok", False)):
                    raise RuntimeError(
                        str(
                            readiness["materialization"].get("error_detail")
                            or readiness["materialization"].get("error")
                            or "selected preview target materialization failed"
                        )
                    )
                readiness["preview_transition"] = {
                    "status": "followed_completed_work",
                    "stage": target_stage,
                    "reason": (
                        "follow_active"
                        if bool(preview_target.get("follow_active"))
                        else "unchanged_since_submit"
                    ),
                }
            elif (
                object_type == "scenario"
                and object_id
                and preview_target
                and not preview_host_active
            ):
                readiness["preview_transition"] = {
                    "status": "preserved_user_selection",
                    "stage": str(preview_target.get("stage") or "").strip() or None,
                    "reason": "builder_host_inactive",
                }
            elif object_type == "scenario" and object_id and preview_target:
                readiness["preview_transition"] = {
                    "status": "preserved_user_selection",
                    "stage": str(preview_target.get("stage") or "").strip() or None,
                    "reason": (
                        "project_mismatch"
                        if not preview_matches_project
                        else "changed_since_submit"
                    ),
                }
            if pending_transition != "return_to_prototype":
                primary_checkpoint = next(
                    (
                        item
                        for item in readiness["vcs_checkpoints"]
                        if str(item.get("kind") or "").strip().lower().rstrip("s")
                        == object_type
                        and str(item.get("name") or "").strip() == object_id
                    ),
                    None,
                )
                if readiness["vcs_checkpoints"] and not primary_checkpoint:
                    raise RuntimeError(
                        f"Forge checkpoints do not include the primary {object_type}:{object_id} artifact"
                    )
                if primary_checkpoint:
                    change_id = str(current.get("change_id") or "").strip()
                    package_digest = str(
                        primary_checkpoint.get("package_digest") or ""
                    ).strip()
                    source_revision = str(
                        primary_checkpoint.get("source_revision")
                        or primary_checkpoint.get("commit")
                        or ""
                    ).strip()
                    if not change_id or not package_digest or not source_revision:
                        raise RuntimeError(
                            "Primary Forge checkpoint is missing change, package, or source identity"
                        )
                    workflow = self._workflow().describe(object_type, object_id)
                    delivery = (
                        dict(workflow.get("delivery"))
                        if isinstance(workflow.get("delivery"), Mapping)
                        else {}
                    )
                    delivery_status = str(delivery.get("status") or "").strip()
                    existing_package_digest = str(
                        delivery.get("package_digest") or ""
                    ).strip()
                    existing_source_revision = str(
                        delivery.get("source_revision") or ""
                    ).strip()
                    existing_change_id = str(
                        delivery.get("checkpoint_change_id") or ""
                    ).strip()
                    exact_checkpoint_in_progress = bool(
                        delivery_status in {"checkpoint", "activating"}
                        and existing_package_digest == package_digest
                        and existing_source_revision == source_revision
                        and existing_change_id == change_id
                    )
                    exact_candidate_in_progress = bool(
                        delivery_status in {"trial", "accepted", "published"}
                        and existing_package_digest == package_digest
                    )
                    if exact_checkpoint_in_progress or exact_candidate_in_progress:
                        readiness["workflow_checkpoint"] = {
                            "ok": True,
                            "duplicate": True,
                            "reconciled_from": "canonical_builder_workflow",
                            "delivery_status": delivery_status,
                            "workflow": workflow,
                        }
                    else:
                        readiness["workflow_checkpoint"] = self._workflow().transition(
                            object_type,
                            object_id,
                            "checkpoint_recorded",
                            actor="builder.automation",
                            reason="Automation result checkpointed in Forge",
                            metadata={
                                # This acknowledges exact Forge identities, not
                                # human Trial approval. Publication still needs
                                # an explicit accept_trial command.
                                "confirmed": True,
                                "change_id": change_id,
                                "package_digest": package_digest,
                                "source_revision": source_revision,
                                "version": self._project_version(
                                    object_type, object_id
                                ),
                                "checkpoint_ref": f"{object_type}:{object_id}",
                                "task_id": current.get("current_task_id"),
                            },
                        )
                if self._session_requires_aprobation_trial(current):
                    with self._finalization_stage(
                        current,
                        readiness,
                        "trial_projection",
                        "Validating the immutable Project Trial candidate",
                    ):
                        readiness["aprobation"] = (
                            self._ensure_governed_aprobation_trial(
                                current,
                                readiness.get("aprobation")
                                if isinstance(readiness.get("aprobation"), Mapping)
                                else {},
                            )
                        )
                    readiness["resolved_publication_gate_failures"] = (
                        self._resolve_publication_gate_findings_for_trial(
                            current,
                            readiness,
                        )
                    )
                    trial_projection = (
                        readiness["aprobation"].get("component_update_projection")
                        if isinstance(readiness["aprobation"], Mapping)
                        and isinstance(
                            readiness["aprobation"].get("component_update_projection"),
                            Mapping,
                        )
                        else {}
                    )
                    if object_type == "scenario" and trial_projection:
                        readiness["materialization"] = {
                            **dict(trial_projection),
                            "webspace_id": webspace_id,
                        }
            readiness["ok"] = True
            readiness["completed_at"] = _now_iso()
            current["completion_readiness"] = readiness
            current["status"] = "completed"
            current["progress"] = {
                "task_id": current.get("current_task_id"),
                "status": "completed",
                "message": "Automation result activated and checkpointed",
                "updated_at": readiness["completed_at"],
            }
            current.pop("finalizing_task_id", None)
            current.pop("reuse_confirmed_checkpoints", None)
            current.pop("complete_checkpoint_coverage", None)
            current.pop("rebind_confirmed_checkpoint", None)
            current.pop("last_failure", None)
            current["updated_at"] = readiness["completed_at"]
            self._save_session(current)
        except Exception as exc:
            readiness["error"] = f"{type(exc).__name__}: {exc}"
            readiness["completed_at"] = _now_iso()
            failed_gate = str(readiness.get("stage") or "live_readiness").strip()
            lowered_error = readiness["error"].lower()
            if "validation failed" in lowered_error:
                failed_gate = "validation"
            elif "tests failed" in lowered_error or "pytest failed" in lowered_error:
                failed_gate = "tests"
            current["completion_readiness"] = readiness
            current["status"] = "failed"
            current["progress"] = {
                "task_id": current.get("current_task_id"),
                "status": "failed",
                "message": readiness["error"],
                "updated_at": readiness["completed_at"],
            }
            current.pop("finalizing_task_id", None)
            current.pop("pending_workflow_transition", None)
            current.pop("rebind_confirmed_checkpoint", None)
            current["last_failure"] = {
                "task_id": current.get("current_task_id"),
                "stage": failed_gate,
                "message": readiness["error"],
                "updated_at": readiness["completed_at"],
            }
            from adaos.services.capability_binding_state.catalog import PortableContractConflict

            if isinstance(exc, PortableContractConflict):
                current["last_failure"].update(
                    failure_class="portable_contract_conflict",
                    details=exc.to_dict(),
                )
            if failed_gate == "forge_checkpoint":
                current["last_failure"]["details"] = {
                    "preserved_task_id": current.get("current_task_id"),
                    "recovery_command": "reconcile_checkpoint", "model_rerun_required": False,
                    "checkpoints": copy.deepcopy(readiness.get("vcs_checkpoints") or []),
                }
            from adaos.services.artifact_pipeline.source_validation import SourceValidationEnvironmentChanged

            if failed_gate == "trial_projection" and isinstance(exc, SourceValidationEnvironmentChanged):
                current["last_failure"].update(
                    failure_class="validation_environment_changed",
                    retryable=True,
                    details={
                        "reason": exc.code,
                        "requires_user_action": False,
                        "preserved_task_id": current.get("current_task_id"),
                        "recovery_command": "recover_validated_result",
                        "model_rerun_required": False,
                    },
                )
                current["progress"]["message"] = (
                    "Core or the test environment changed. Repeat independent checks "
                    "for the saved implementation; no model work is required."
                )
            environment_reason = environment_interruption(exc)
            if environment_reason:
                reason, instruction = environment_reason["reason"], environment_reason["instruction"]
                message = (f"{instruction} Проверенный результат сохранён. "
                    "Затем продолжите Automation: восстановление этого результата не требует нового вызова модели.")
                current["progress"]["message"] = message
                current["last_failure"].update(failure_class="environment_interruption", retryable=True,
                    message=message, details={"reason": reason, "errno": environment_reason["errno"],
                        **({"targets": environment_reason["targets"]} if environment_reason.get("targets") else {}),
                        "requires_user_action": True, "preserved_task_id": current.get("current_task_id"),
                        "recovery_command": "recover_validated_result", "model_rerun_required": False})
            current["updated_at"] = readiness["completed_at"]
            self._save_session(current)
            if pending_transition != "return_to_prototype":
                try:
                    from adaos.services.artifact_pipeline.publication import TrialPermissionReviewRequired

                    gate_result = self._report_publication_gate_failure(
                        current,
                        gate=failed_gate,
                        error=readiness["error"],
                        introduced_trial_permissions=(
                            exc.requirements if isinstance(exc, TrialPermissionReviewRequired) else None
                        ),
                        trial_permission_purposes=(
                            (exc.review or {}).get("permission_purposes") if isinstance(exc, TrialPermissionReviewRequired) else None
                        ),
                        evidence_refs=[
                            {
                                "type": "trace",
                                "source": "builder.finalization",
                                "status": "failed",
                                "stage": failed_gate,
                                "task_id": current.get("current_task_id"),
                            }
                        ],
                    )
                    if gate_result:
                        failure_ticket = (
                            dict(gate_result.get("ticket"))
                            if isinstance(gate_result.get("ticket"), Mapping)
                            else {}
                        )
                        pending_action = (
                            dict(gate_result.get("pending_action"))
                            if isinstance(gate_result.get("pending_action"), Mapping)
                            else {}
                        )
                        requires_user_decision = bool(
                            (failure_ticket.get("metadata") or {}).get(
                                "requires_user_decision"
                            )
                        )
                        readiness["publication_gate_failure"] = {
                            "ticket_id": failure_ticket.get("ticket_id"),
                            "duplicate": bool(gate_result.get("ticket_duplicate")),
                            "gate": failed_gate,
                            "requires_user_decision": requires_user_decision,
                            "pending_action_id": pending_action.get("id"),
                        }
                        if requires_user_decision:
                            current["last_failure"] = {
                                **dict(current.get("last_failure") or {}),
                                "failure_class": "user_input_required",
                                "retryable": True,
                                "details": {
                                    "ticket_id": failure_ticket.get("ticket_id"),
                                    "pending_action_id": pending_action.get("id"),
                                    "recovery_command": "recover_validated_result",
                                    "model_rerun_required": False,
                                },
                            }
                        current["completion_readiness"] = readiness
                        current["updated_at"] = _now_iso()
                        self._save_session(current)
                except Exception:
                    _log.exception(
                        "failed to capture Builder finalization gate project=%s:%s stage=%s",
                        object_type,
                        object_id,
                        failed_gate,
                    )
            try:
                self._workflow().transition(
                    object_type,
                    object_id,
                    (
                        "return_to_prototype_failed"
                        if pending_transition == "return_to_prototype"
                        else "automation_failed"
                    ),
                    actor="builder.automation",
                    metadata={
                        "task_id": current.get("current_task_id"),
                        "change_id": current.get("change_id"),
                        "error": readiness["error"],
                    },
                )
            except Exception:
                pass
            current = self._sync_linked_development_ticket_tasks(current)
            if self.event_sink:
                payload = self._with_trial_permission_review(self._compact_status_payload(current))
                self.event_sink(payload["automation"])
            return

        self._notify_completed_session(current)

    @staticmethod
    def _project_manifest_payload(project: Mapping[str, Any]) -> dict[str, Any]:
        return {
            key: copy.deepcopy(value)
            for key, value in project.items()
            if key not in {"ref", "manifest_digest", "source_path"}
        }

    @staticmethod
    def _project_manifest_digest(project: Mapping[str, Any]) -> str:
        payload = BuilderAutomationService._project_manifest_payload(project)
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(encoded).hexdigest()

    def _bind_preview_application_checkpoint(
        self, object_type: str, object_id: str, readiness: dict[str, Any],
    ) -> None:
        snapshot = readiness.get("automation_snapshot") or {}
        checkpoint = readiness.get("project_composition_checkpoint") or {}
        if object_type != "scenario" or not snapshot.get("application") or checkpoint.get("status") != "applied":
            return
        from .automation_snapshot import bind_application_checkpoint

        snapshot["application"] = bind_application_checkpoint(
            self._workflow().automation_snapshot_root(object_type, object_id),
            object_id, str(readiness["task_id"]), checkpoint,
        )

    def _ensure_project_composition_checkpoint(
        self,
        session: Mapping[str, Any],
        *,
        checkpoints: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Reserve one immutable Project version for an exact Builder Change."""

        from adaos.sdk.developer import compositions
        from adaos.services.root.service import RootDeveloperService

        links = (
            session.get("links") if isinstance(session.get("links"), Mapping) else {}
        )
        project_ref = str(
            links.get("development_ticket_project_ref")
            or links.get("project_ref")
            or ""
        ).strip()
        if not project_ref.startswith("project:"):
            raise RuntimeError(
                "Project composition checkpoint requires an explicit Project ref"
            )
        project_id = project_ref.split(":", 1)[1].strip()
        change_id = str(session.get("change_id") or "").strip()
        if not project_id or not change_id:
            raise RuntimeError(
                "Project composition checkpoint requires Project and Change identities"
            )

        changed_refs = sorted(
            {
                f"{str(item.get('kind') or '').strip().lower().rstrip('s')}:{str(item.get('name') or '').strip()}"
                for item in checkpoints
                if bool(item.get("ok"))
                and str(item.get("kind") or "").strip().lower().rstrip("s")
                in {"skill", "scenario"}
                and str(item.get("name") or "").strip()
            }
        )
        if not changed_refs:
            raise RuntimeError(
                "Project composition checkpoint has no confirmed component changes"
            )

        journal_root = (
            self.state_dir
            / "builder"
            / "project_composition_checkpoints"
            / _safe_token(project_id)
        )
        journal_path = journal_root / (
            hashlib.sha256(change_id.encode("utf-8")).hexdigest() + ".json"
        )
        lock_path = journal_root / ".mutation.lock"
        with mutation_lock(lock_path):
            project = compositions.get(project_id)
            owned_refs = {
                str(item.get("ref") or "").strip()
                for item in (project.get("components") or {}).get("owned") or []
                if isinstance(item, Mapping)
            }
            foreign_refs = sorted(set(changed_refs).difference(owned_refs))
            if foreign_refs:
                raise RuntimeError(
                    f"Project {project_ref} does not own checkpointed components: "
                    + ", ".join(foreign_refs)
                )

            journal: dict[str, Any] = {}
            if journal_path.is_file():
                try:
                    loaded = json.loads(journal_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                    raise RuntimeError(
                        "Project composition checkpoint journal is unreadable"
                    ) from exc
                if not isinstance(loaded, Mapping):
                    raise RuntimeError(
                        "Project composition checkpoint journal is invalid"
                    )
                journal = dict(loaded)
                if (
                    str(journal.get("project_ref") or "") != project_ref
                    or str(journal.get("change_id") or "") != change_id
                ):
                    raise RuntimeError(
                        "Project composition checkpoint journal identity mismatch"
                    )

            current_digest = str(project.get("manifest_digest") or "").strip()
            if not current_digest:
                current_digest = self._project_manifest_digest(project)
            if journal:
                target_version = str(journal.get("version") or "").strip()
                target_digest = str(journal.get("manifest_digest") or "").strip()
                before_digest = str(
                    journal.get("previous_manifest_digest") or ""
                ).strip()
                if current_digest == target_digest and target_version:
                    previous_refs = set(journal.get("checkpointed_component_refs") or [])
                    if previous_refs != set(changed_refs):
                        if (journal.get("task_id") != session.get("current_task_id")
                                or not previous_refs.issubset(changed_refs)
                                or not self.checkpoint_coverage(session, checkpoints)["ok"]):
                            raise RuntimeError("Project composition checkpoint coverage changed")
                        journal["previous_checkpointed_component_refs"] = sorted(previous_refs)
                        journal["checkpointed_component_refs"] = changed_refs
                        journal["coverage_reconciled_at"] = _now_iso()
                        journal["updated_at"] = _now_iso()
                        atomic_write_json(journal_path, journal)
                    if journal.get("status") != "applied":
                        journal["status"] = "applied"
                        journal["recovered"] = True
                        journal["updated_at"] = _now_iso()
                        atomic_write_json(journal_path, journal)
                    return {**journal, "ok": True, "duplicate": True}
                if current_digest != before_digest:
                    try:
                        advanced = Version(
                            str(project.get("version") or "0.0.0")
                        ) > Version(target_version)
                    except InvalidVersion:
                        advanced = False
                    if advanced:
                        return {
                            **journal,
                            "ok": True,
                            "duplicate": True,
                            "status": "superseded",
                            "current_version": project.get("version"),
                            "current_manifest_digest": current_digest,
                        }
                    raise RuntimeError(
                        "Project composition changed after the Builder version reservation"
                    )
                target_payload = self._project_manifest_payload(project)
                target_payload["version"] = target_version
            else:
                reservation = RootDeveloperService().reserve_project_release_version(
                    project_id,
                    operation_id=change_id, basis_digest=current_digest,
                    baseline=str(project.get("version") or "0.0.0"))
                target_version = reservation["version"]
                target_payload = self._project_manifest_payload(project)
                target_payload["version"] = target_version
                target_payload = compositions.validate(target_payload)
                target_digest = self._project_manifest_digest(target_payload)
                journal = {
                    "schema": "adaos.builder.project_composition_checkpoint.v1",
                    "status": "prepared",
                    "project_ref": project_ref,
                    "change_id": change_id,
                    "task_id": str(session.get("current_task_id") or "").strip()
                    or None,
                    "checkpointed_component_refs": changed_refs,
                    "previous_version": str(project.get("version") or ""),
                    "previous_manifest_digest": current_digest,
                    "version": target_version,
                    "manifest_digest": target_digest,
                    "created_at": _now_iso(),
                    "updated_at": _now_iso(),
                }
                atomic_write_json(journal_path, journal)

            replaced = compositions.replace(
                project_id,
                target_payload,
                expected_manifest_digest=current_digest,
            )
            replaced_digest = str(replaced.get("manifest_digest") or "").strip()
            expected_digest = str(journal.get("manifest_digest") or "").strip()
            if replaced_digest != expected_digest:
                raise RuntimeError("Project composition checkpoint digest mismatch")
            journal["status"] = "applied"
            journal["updated_at"] = _now_iso()
            atomic_write_json(journal_path, journal)
            return {**journal, "ok": True, "duplicate": False}

    @classmethod
    def _required_checkpoint_artifacts(cls, session: Mapping[str, Any]) -> list[tuple[str, str]]:
        """One source of truth for the artifacts this result must checkpoint."""
        result = (
            session.get("last_result")
            if isinstance(session.get("last_result"), Mapping)
            else {}
        )
        object_type = str(session.get("object_type") or "").strip().lower().rstrip("s")
        object_id = str(session.get("object_id") or "").strip()
        primary_artifact = (object_type, object_id)
        artifacts: list[tuple[str, str]] = [
            ("skill", skill_id)
            for skill_id in cls._session_companion_skill_ids(session)
        ]
        if (
            object_type in {"skill", "scenario"}
            and object_id
            and (object_type, object_id) not in artifacts
        ):
            artifacts.append((object_type, object_id))
        ui_change = (
            session.get("ui_change_authorization")
            if isinstance(session.get("ui_change_authorization"), Mapping)
            else {}
        )
        ui_scenario_id = str(ui_change.get("project_id") or "").strip()
        if ui_scenario_id and ("scenario", ui_scenario_id) not in artifacts:
            artifacts.append(("scenario", ui_scenario_id))

        changed_paths_value = result.get("changed_paths")
        validation_scope = str(session.get("validation_scope") or "changed_paths")
        if validation_scope != "owned_artifacts" and isinstance(
            changed_paths_value, list
        ):
            changed_paths = {
                str(path or "").replace("\\", "/").lstrip("./")
                for path in changed_paths_value
                if str(path or "").strip()
            }
            provenance = (
                dict(result.get("provenance"))
                if isinstance(result.get("provenance"), Mapping)
                else {}
            )
            validation_only = (
                dict(provenance.get("validation_only"))
                if isinstance(provenance.get("validation_only"), Mapping)
                else {}
            )
            if str(result.get("execution_strategy") or "").strip() == "validation_only":
                changed_paths.update(
                    str(path or "").replace("\\", "/").lstrip("./")
                    for path in validation_only.get("guarded_paths") or []
                    if str(path or "").strip()
                )
            created_artifacts = {
                (
                    str(item.get("kind") or "").strip().lower().rstrip("s"),
                    str(item.get("name") or item.get("id") or "").strip(),
                )
                for item in session.get("created_artifacts") or []
                if isinstance(item, Mapping)
            }
            changed_artifacts = {
                (kind, artifact_id)
                for kind, artifact_id in artifacts
                if any(
                    path == f"{kind}s/{artifact_id}"
                    or path.startswith(f"{kind}s/{artifact_id}/")
                    for path in changed_paths
                )
            }
            artifact_content_changed = changed_artifacts | created_artifacts
            links = (
                session.get("links")
                if isinstance(session.get("links"), Mapping)
                else {}
            )
            project_ref = str(
                links.get("development_ticket_project_ref")
                or links.get("project_ref")
                or ""
            ).strip()
            project_id = (
                project_ref.split(":", 1)[1].strip()
                if project_ref.startswith("project:")
                else ""
            )
            project_content_changed = bool(
                project_id
                and any(
                    path == f"projects/{project_id}"
                    or path.startswith(f"projects/{project_id}/")
                    for path in changed_paths
                )
            )
            artifacts = [
                (kind, artifact_id)
                for kind, artifact_id in artifacts
                if (kind, artifact_id) in artifact_content_changed
                or (
                    (kind, artifact_id) == primary_artifact
                    and bool(artifact_content_changed or project_content_changed)
                )
            ]

        return artifacts

    @classmethod
    def checkpoint_coverage(cls, session: Mapping[str, Any], checkpoints=None) -> dict[str, Any]:
        required = set(cls._required_checkpoint_artifacts(session))
        rows = checkpoints if checkpoints is not None else (session.get("completion_readiness") or {}).get("vcs_checkpoints") or []
        confirmed = {(str(row.get("kind") or "").strip().lower().rstrip("s"), str(row.get("name") or "").strip())
                     for row in rows if isinstance(row, Mapping) and row.get("ok") is True}
        missing = sorted(required - confirmed)
        unexpected = sorted(confirmed - required)
        return {"ok": not missing and not unexpected,
                "missing_refs": [f"{kind}:{name}" for kind, name in missing],
                "unexpected_refs": [f"{kind}:{name}" for kind, name in unexpected]}

    def _checkpoint_completed_artifacts(
        self, session: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        from adaos.services.builder.workspace import BuilderWorkspaceService

        result = session.get("last_result") or {}
        message = " ".join(str(result.get("summary") or result.get("message") or
                               session.get("implementation_brief") or "Builder automation completed").split())[:240]
        artifacts = self._required_checkpoint_artifacts(session)
        service = BuilderWorkspaceService.from_context()
        checkpoints: list[dict[str, Any]] = []
        change_id = str(session.get("change_id") or "").strip()
        conversation_id = str(session.get("conversation_id") or "").strip()
        topic_id = str(session.get("topic_id") or "").strip()
        metadata = {
            "change_id": change_id,
            "change_set_id": str(session.get("change_set_id") or "").strip(),
            "conversation_id": conversation_id,
            "topic_id": topic_id,
            "thread_id": topic_id,
            "request_id": str(session.get("current_task_id") or "").strip(),
        }
        metadata = {key: value for key, value in metadata.items() if value}
        for kind, artifact_id in artifacts:
            try:
                checkpoint_kwargs: dict[str, Any] = {
                    "kind": kind,
                    "artifact_id": artifact_id,
                    "message": message,
                }
                if metadata:
                    checkpoint_kwargs["metadata"] = metadata
                checkpoints.append(dict(self._checkpoint_with_read_recovery(
                    session, service, checkpoint_kwargs) or {}))
            except Exception as exc:
                from adaos.services.root.service import CheckpointPreflightUnavailable
                checkpoints.append(
                    {
                        "ok": False,
                        "kind": kind,
                        "name": artifact_id,
                        "message": message,
                        "error": f"{type(exc).__name__}: {exc}",
                        **({"recovery": dict(exc.recovery_context)}
                           if isinstance(exc, CheckpointPreflightUnavailable) else {}),
                    }
                )
        if change_id and conversation_id:
            try:
                from adaos.services import conversation_store

                conversation_store.upsert_development_change(
                    change_id=change_id,
                    conversation_id=conversation_id,
                    thread_id=topic_id or None,
                    topic_id=topic_id or None,
                    status="pushed"
                    if checkpoints and all(item.get("ok") for item in checkpoints)
                    else "checkpoint_failed",
                    artifact_refs=[
                        {"kind": kind, "id": artifact_id}
                        for kind, artifact_id in artifacts
                    ],
                    commit_refs=[
                        {
                            "kind": item.get("kind"),
                            "id": item.get("name"),
                            "commit": item.get("commit"),
                        }
                        for item in checkpoints
                        if item.get("commit")
                    ],
                    request_id=str(session.get("current_task_id") or "").strip()
                    or None,
                    summary=message,
                    meta={
                        "automation_session_id": session.get("session_id"),
                        "change_set_id": session.get("change_set_id"),
                    },
                )
            except Exception:
                pass
        return checkpoints

    def _checkpoint_with_read_recovery(self, session: Mapping[str, Any], service: Any,
                                       checkpoint_kwargs: Mapping[str, Any]) -> Mapping[str, Any]:
        """Keep a bounded dependency wait inside the retained background task.

        Each failed Root preflight releases the owner's writer lease before
        waiting. Never retry an unresolved write or a definitive rejection.
        The existing finalization heartbeat keeps this stage observable.
        """
        from adaos.services.root.service import CheckpointPreflightUnavailable

        result, task = session.get("last_result") or {}, session.get("task") or {}
        task_id = session.get("current_task_id")
        retained = bool(task_id and task.get("task_id") == task_id and task.get("status") == "completed"
                        and result.get("task_id") == task_id and result.get("commit_hash")
                        and (task.get("result") or {}).get("commit_hash") == result["commit_hash"]
                        and session.get("change_id"))
        deadline = time.monotonic() + 180.0
        for attempt in range(7):
            try:
                return service.checkpoint_artifact(**checkpoint_kwargs)
            except CheckpointPreflightUnavailable as exc:
                recovery = exc.recovery_context
                remaining = deadline - time.monotonic()
                if (not retained or recovery.get("write_outcome") != "not_started"
                        or recovery.get("status_code") not in {0, 502, 503, 504}
                        or attempt >= 6 or remaining <= 0):
                    raise
                delay = min(5.0 * 2 ** attempt, 20.0, remaining)
                if delay >= remaining:
                    raise
                _log.info("Builder retained checkpoint waiting for Forge read task=%s artifact=%s:%s attempt=%s retry_after_s=%.1f",
                          task_id, checkpoint_kwargs.get("kind"), checkpoint_kwargs.get("artifact_id"), attempt + 1, delay)
                time.sleep(delay)
                if time.monotonic() >= deadline:
                    raise
                # A wait does not authorize newly edited DEV contents.
                self._verify_coverage_recovery_sources(session, [
                    f"{checkpoint_kwargs['kind']}:{checkpoint_kwargs['artifact_id']}"])
        raise RuntimeError("Forge read recovery exhausted")

    @staticmethod
    def _checkpointed_skill_versions(
        checkpoints: Sequence[Mapping[str, Any]],
        *,
        companion_skill_ids: Sequence[str],
    ) -> dict[str, str]:
        companion_ids = {
            str(skill_id or "").strip()
            for skill_id in companion_skill_ids
            if str(skill_id or "").strip()
        }
        versions: dict[str, str] = {}
        for checkpoint in checkpoints:
            if not bool(checkpoint.get("ok")):
                continue
            if str(checkpoint.get("kind") or "").strip().lower().rstrip("s") != "skill":
                continue
            skill_id = str(checkpoint.get("name") or "").strip()
            if skill_id not in companion_ids:
                continue
            version = str(checkpoint.get("version") or "").strip()
            if not version:
                raise RuntimeError(
                    f"Forge checkpoint for skill {skill_id!r} is missing its exact version"
                )
            versions[skill_id] = version
        return versions

    def _prepare_and_activate_dev_skill(
        self,
        skill_id: str,
        *,
        webspace_id: str,
        expected_version: str | None = None,
        run_tests: bool = True,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Run package-external DEV lifecycle steps owned by the orchestrator."""
        from adaos.adapters.db import SqliteSkillRegistry
        from adaos.services.agent_context import get_ctx
        from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
        from adaos.services.applications.dev_data_lifecycle import (
            LocalDevSkillDataLifecycle,
        )
        from adaos.services.builder.workbench import BuilderWorkbenchService
        from adaos.services.skill.manager import SkillManager

        ctx = get_ctx()
        manager = SkillManager(
            repo=ctx.skills_repo,
            registry=SqliteSkillRegistry(ctx.sql),
            git=ctx.git,
            paths=ctx.paths,
            bus=getattr(ctx, "bus", None),
            caps=ctx.caps,
            settings=ctx.settings,
        )
        skill_root = Path(ctx.paths.dev_skills_dir()) / skill_id
        NativeApplicationCBSAdmissionService(self.state_dir).preflight_portable_skill_source(skill_root)
        target_manifest = manager._load_manifest(skill_root)
        target_version = str(
            expected_version or target_manifest.get("version") or ""
        ).strip()
        if not target_version:
            raise RuntimeError(f"DEV skill {skill_id!r} has no target version")
        data_lifecycle = LocalDevSkillDataLifecycle(
            private_root=Path(ctx.paths.base_dir()),
            skills_root=Path(ctx.paths.dev_skills_dir()),
            skill_id=skill_id,
            target_version=target_version,
            target_manifest=target_manifest,
            request_id=request_id,
        )
        # Repeat packaged tests in the exact prepared-slot environment before
        # activation. Worker-side source tests are an early repair rail, but
        # they cannot prove that owner-scoped paths, dependency resolution,
        # and slot metadata behave identically after ProjectRelease.  A native
        # cross-bucket transition is fenced by the Core data coordinator before
        # SkillManager is allowed to stage that slot.
        prepared, data_preparation = data_lifecycle.prepare(
            lambda: manager.prepare_dev_runtime(
                skill_id,
                version_override=target_version,
                run_tests=bool(run_tests),
            )
        )
        if expected_version and str(prepared.version) != str(expected_version):
            raise RuntimeError(
                f"DEV skill {skill_id!r} prepared version {prepared.version!r}; "
                f"expected checkpoint version {expected_version!r}"
            )
        binding = BuilderWorkbenchService(
            state_dir=self.state_dir
        ).get_workspace_binding(webspace_id)
        preview_webspace_id = str(
            binding.get("preview_webspace_id") or binding.get("dev_webspace_id") or ""
        ).strip()
        if not preview_webspace_id:
            raise RuntimeError("Builder preview relation is missing")
        slot = manager.activate_for_space(
            skill_id,
            version=prepared.version,
            slot=prepared.slot,
            space="dev",
            webspace_id=preview_webspace_id,
            defer_webspace_rebuild=True,
        )
        status = manager.dev_runtime_status(skill_id)
        if not bool(status.get("ready")) or not bool(status.get("active")):
            raise RuntimeError(f"DEV skill {skill_id!r} did not become active")
        active_version = str(status.get("version") or "").strip()
        if active_version != str(prepared.version):
            raise RuntimeError(
                f"DEV skill {skill_id!r} activated version {active_version!r}; "
                f"expected {prepared.version!r}"
            )
        data_activation = data_lifecycle.complete(
            prepared=prepared,
            active_slot=slot,
            runtime_status=status,
        )
        return {
            "ok": True,
            "id": skill_id,
            "version": prepared.version,
            "slot": slot,
            "resolved_manifest": str(prepared.resolved_manifest),
            "tests_rerun": bool(run_tests),
            "data_lifecycle": {
                "preparation": data_preparation.to_dict(),
                "activation": data_activation,
            },
        }

    @staticmethod
    def _session_repair_brief(session: Mapping[str, Any]) -> dict[str, Any]:
        raw = session.get("implementation_brief")
        if isinstance(raw, Mapping):
            return dict(raw)
        try:
            payload = json.loads(str(raw or ""))
        except (TypeError, ValueError):
            return {}
        return dict(payload) if isinstance(payload, Mapping) else {}

    @classmethod
    def _session_requires_aprobation_trial(cls, session: Mapping[str, Any]) -> bool:
        links = (
            session.get("links") if isinstance(session.get("links"), Mapping) else {}
        )
        ticket_id = str(links.get("development_ticket_id") or "").strip()
        brief = cls._session_repair_brief(session)
        policy = brief.get("policy") if isinstance(brief.get("policy"), Mapping) else {}
        is_autonomous_ticket_repair = (
            str(brief.get("execution_mode") or "").strip()
            == "surgical_dev_ticket_repair"
        )
        if not ticket_id or policy.get("publication_required") is False:
            return False
        return bool(
            policy.get("publication_required") is True or is_autonomous_ticket_repair
        )

    def _record_trial_permission_decision(
        self,
        session: Mapping[str, Any],
        raw_decision: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Bind an attended permission decision to one exact checkpoint."""

        decision = dict(raw_decision)
        if not isinstance(decision.get("approved"), bool):
            raise ValueError("permission_decision.approved must be a boolean")
        actor = str(decision.get("actor") or "").strip()
        actor_type = str(decision.get("actor_type") or "").strip().lower()
        approval_id = str(decision.get("approval_id") or "").strip()
        if not actor or actor_type not in {"user", "operator"} or not approval_id:
            raise ValueError(
                "permission_decision requires actor, actor_type=user|operator, and approval_id"
            )
        object_type = str(session.get("object_type") or "").strip()
        object_id = str(session.get("object_id") or "").strip()
        task_id = str(session.get("current_task_id") or "").strip()
        workflow = self._workflow().describe(object_type, object_id)
        delivery = (
            dict(workflow.get("delivery"))
            if isinstance(workflow.get("delivery"), Mapping)
            else {}
        )
        package_digest = str(delivery.get("package_digest") or "").strip()
        supplied_task_id = str(decision.get("task_id") or "").strip()
        supplied_digest = str(decision.get("package_digest") or "").strip()
        if supplied_task_id and supplied_task_id != task_id:
            raise ValueError("permission_decision task_id does not match the validated task")
        if supplied_digest and supplied_digest != package_digest:
            raise ValueError(
                "permission_decision package_digest does not match the exact checkpoint"
            )
        if str(delivery.get("status") or "").strip() not in {"checkpoint", "activating"}:
            raise ValueError("permission_decision requires an exact Trial checkpoint")
        return {
            **decision,
            "actor": actor,
            "actor_type": actor_type,
            "approval_id": approval_id,
            "task_id": task_id,
            "change_id": str(session.get("change_id") or "").strip() or None,
            "package_digest": package_digest,
            "source_revision": str(delivery.get("source_revision") or "").strip()
            or None,
            "recorded_at": _now_iso(),
        }

    @staticmethod
    def _bound_trial_permission_decision(
        session: Mapping[str, Any],
        delivery: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        decision = (
            dict(session.get("trial_permission_decision"))
            if isinstance(session.get("trial_permission_decision"), Mapping)
            else {}
        )
        if not decision:
            return None
        if str(decision.get("task_id") or "").strip() != str(
            session.get("current_task_id") or ""
        ).strip():
            return None
        if str(decision.get("package_digest") or "").strip() != str(
            delivery.get("package_digest") or ""
        ).strip():
            return None
        return decision

    def _declared_trial_permission_ids(
        self, session: Mapping[str, Any]
    ) -> list[str]:
        """Return bounded, non-secret permission context for the operator prompt."""

        skill_ids = self._session_changed_companion_skill_ids(session)
        if str(session.get("object_type") or "").strip() == "skill":
            skill_ids.append(str(session.get("object_id") or "").strip())
        permissions: set[str] = set()
        for skill_id in dict.fromkeys(item for item in skill_ids if item):
            manifest_path = self.dev_skills_root / skill_id / "skill.yaml"
            try:
                manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, yaml.YAMLError):
                continue
            if not isinstance(manifest, Mapping):
                continue
            for tool in manifest.get("tools") or []:
                if not isinstance(tool, Mapping):
                    continue
                permissions.update(
                    str(item).strip()
                    for item in tool.get("permissions") or []
                    if str(item).strip()
                )
        return sorted(permissions)

    def _ensure_governed_aprobation_trial(
        self,
        session: Mapping[str, Any],
        current_receipt: Mapping[str, Any],
        *,
        record_update: bool = True,
    ) -> dict[str, Any]:
        """Bind Builder review to one immutable, isolated Trial Workspace."""

        object_type = str(session.get("object_type") or "").strip()
        object_id = str(session.get("object_id") or "").strip()
        if not object_type or not object_id:
            raise RuntimeError("Builder Trial requires project identity")
        workflow = self._workflow().describe(object_type, object_id)
        delivery = (
            dict(workflow.get("delivery"))
            if isinstance(workflow.get("delivery"), Mapping)
            else {}
        )
        delivery_status = str(delivery.get("status") or "").strip()
        result: dict[str, Any] = {}
        if delivery_status in {"checkpoint", "activating"}:
            from adaos.sdk.builder import automation as automation_sdk
            from adaos.sdk.builder import lifecycle

            task_id = str(session.get("current_task_id") or "").strip()
            package_digest = str(delivery.get("package_digest") or "").strip()
            verification_evidence = (
                automation_sdk._sealed_trial_verification_evidence_for_task(
                    self,
                    task_id=task_id,
                    object_id=object_id,
                )
            )
            if verification_evidence.get("ok") is not True:
                raise ValueError(
                    "Builder Trial verification evidence is unavailable: "
                    + str(
                        verification_evidence.get("reason")
                        or verification_evidence.get("status")
                        or "unknown"
                    )
                )
            permission_decision = self._bound_trial_permission_decision(
                session, delivery
            )
            links = (
                session.get("links")
                if isinstance(session.get("links"), Mapping)
                else {}
            )
            publication_project_ref = str(
                links.get("development_ticket_project_ref")
                or links.get("project_ref")
                or ""
            ).strip()
            result = lifecycle.prepare_trial(
                object_type,
                object_id,
                actor="builder.automation",
                idempotency_key=self._aprobation_trial_idempotency_key(
                    task_id=task_id or object_id,
                    package_digest=package_digest,
                    publication_project_ref=publication_project_ref or None,
                    checkpoint_epoch=str(
                        delivery.get("checkpoint_at")
                        or delivery.get("source_revision")
                        or ""
                    ),
                    permission_decision=permission_decision,
                    verification_evidence=verification_evidence,
                ),
                source_webspace_id=str(session.get("webspace_id") or "desktop").strip()
                or "desktop",
                target_webspace_id=None,
                publication_project_ref=publication_project_ref or None,
                permission_decision=permission_decision,
                verification_evidence=verification_evidence,
            )
            workflow = (
                dict(result.get("workflow"))
                if isinstance(result.get("workflow"), Mapping)
                else self._workflow().describe(object_type, object_id)
            )
            delivery = (
                dict(workflow.get("delivery"))
                if isinstance(workflow.get("delivery"), Mapping)
                else {}
            )
            delivery_status = str(delivery.get("status") or "").strip()
        if delivery_status not in {"trial", "accepted", "published"}:
            raise RuntimeError(
                "Builder Trial did not reach a reviewable state: "
                f"{delivery_status or 'missing'}"
            )

        candidate_id = str(
            delivery.get("candidate_id")
            or (
                result.get("candidate", {}).get("candidate_id")
                if isinstance(result.get("candidate"), Mapping)
                else ""
            )
        ).strip()
        if not candidate_id:
            raise RuntimeError("Builder Trial has no immutable Candidate identity")
        resumed_existing = not result
        if resumed_existing:
            from adaos.sdk.developer import projects

            result = projects.get_candidate(candidate_id)
        candidate = (
            dict(result.get("candidate"))
            if isinstance(result.get("candidate"), Mapping)
            else {}
        )
        release = (
            dict(result.get("release"))
            if isinstance(result.get("release"), Mapping)
            else {}
        )
        activation = (
            dict(result.get("trial_activation"))
            if isinstance(result.get("trial_activation"), Mapping)
            else dict(current_receipt.get("activation"))
            if isinstance(current_receipt.get("activation"), Mapping)
            else {}
        )
        runtime_binding = (
            dict(activation.get("runtime_binding"))
            if isinstance(activation.get("runtime_binding"), Mapping)
            else {}
        )
        activation_candidate = (
            dict(activation.get("candidate_ref"))
            if isinstance(activation.get("candidate_ref"), Mapping)
            else {}
        )
        trial_workspace = str(
            runtime_binding.get("path")
            or result.get("trial_workspace")
            or delivery.get("trial_workspace")
            or ""
        ).strip()
        trial_workspace_path = Path(trial_workspace)
        if (
            resumed_existing
            and str(activation.get("status") or "").strip() == "active"
            and trial_workspace_path.is_absolute()
            and not (trial_workspace_path / ".adaos" / "workspace.lock.json").is_file()
        ):
            reconciled = projects.reconcile_candidate_trial(candidate_id)
            activation = (
                dict(reconciled.get("trial_activation"))
                if isinstance(reconciled.get("trial_activation"), Mapping)
                else {}
            )
            runtime_binding = (
                dict(activation.get("runtime_binding"))
                if isinstance(activation.get("runtime_binding"), Mapping)
                else {}
            )
            activation_candidate = (
                dict(activation.get("candidate_ref"))
                if isinstance(activation.get("candidate_ref"), Mapping)
                else {}
            )
            trial_workspace = str(runtime_binding.get("path") or "").strip()
            trial_workspace_path = Path(trial_workspace)
        if (
            str(activation.get("status") or "").strip() not in {"active", "completed"}
            or (
                str(activation_candidate.get("candidate_id") or "").strip()
                and str(activation_candidate.get("candidate_id") or "").strip()
                != candidate_id
            )
            or str(runtime_binding.get("kind") or "").strip()
            != "isolated_trial_workspace"
            or str(runtime_binding.get("authority") or "").strip()
            != "immutable_candidate"
            or not trial_workspace
            or trial_workspace_path.name != candidate_id
            or trial_workspace_path.parent.name != "trials"
        ):
            raise RuntimeError(
                "Builder Trial has no exact isolated Workspace activation"
            )

        brief = self._session_repair_brief(session)
        issues = [
            dict(item)
            for item in brief.get("issues") or []
            if isinstance(item, Mapping)
        ]
        if not issues and str(brief.get("summary") or "").strip():
            issues = [{"summary": str(brief.get("summary") or "").strip()}]
        repair_hints = (
            dict(brief.get("repair_hints"))
            if isinstance(brief.get("repair_hints"), Mapping)
            else {}
        )
        change_summary = str(
            brief.get("summary") or repair_hints.get("change_summary") or ""
        ).strip()
        links = (
            dict(session.get("links"))
            if isinstance(session.get("links"), Mapping)
            else {}
        )
        ticket_ids = list(
            dict.fromkeys(
                [
                    str(links.get("development_ticket_id") or "").strip(),
                    *[
                        str(item).strip()
                        for item in links.get("development_ticket_ids") or []
                        if str(item).strip()
                    ],
                ]
            )
        )
        ticket_ids = [item for item in ticket_ids if item]
        receipt = {
            "schema": "adaos.builder.aprobation_trial_workspace.v1",
            "ok": True,
            "mode": "immutable_candidate_trial_workspace",
            "audience": "beta",
            "source_kind": "candidate_package",
            "source_policy": "stable_workspace_preserved",
            "runtime_space": "trial",
            "webspace_id": str(session.get("webspace_id") or "desktop").strip()
            or "desktop",
            "activation": activation,
            "trial": {
                "schema": "adaos.builder.component_trial.v1",
                "status": delivery_status,
                "candidate_id": candidate_id,
                "candidate_digest": str(
                    delivery.get("package_digest")
                    or candidate.get("package_digest")
                    or ""
                ).strip()
                or None,
                "release_digest": str(
                    delivery.get("release_digest")
                    or candidate.get("release_digest")
                    or ""
                ).strip()
                or None,
                "version": str(
                    candidate.get("version")
                    or release.get("version")
                    or delivery.get("version")
                    or self._project_version(object_type, object_id)
                    or ""
                ).strip()
                or None,
                "workflow_generation": workflow.get("generation"),
                "trial_workspace": trial_workspace,
                "runtime_binding": runtime_binding,
                "started_at": delivery.get("prepared_at") or _now_iso(),
            },
            "changelog": {
                "schema": "adaos.component_changelog.v1",
                "title": f"{object_id} beta update",
                "summary": change_summary or "Builder prepared an update for review.",
                "changes": [
                    str(item.get("summary") or item.get("title") or "").strip()
                    for item in issues
                    if str(item.get("summary") or item.get("title") or "").strip()
                ][:12],
                "ticket_ids": ticket_ids,
            },
        }
        if object_type == "scenario":
            from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService

            admission = NativeApplicationCBSAdmissionService(self.state_dir).admit_builder_trial(
                workflow=workflow, object_id=object_id,
                project_id=str(release.get("project_id") or candidate.get("project_id") or object_id),
                candidate_id=candidate_id, release_digest=str(receipt["trial"].get("release_digest") or ""),
                task_id=str(session.get("current_task_id") or ""), source="builder.aprobation_trial",
            )
            if admission is not None:
                receipt["cbs_admission"] = {
                    "status": admission["status"], "admission_digest": admission["admission_digest"],
                    "compilation_digest": admission["compilation_digest"],
                    "project_release_digest": admission["project_release_digest"],
                    "requirements_total": admission["requirements_total"],
                    "requirements_resolved": admission["requirements_resolved"],
                    "plan_digests": [item["plan_digest"] for item in admission["plans"]],
                }
        if not record_update:
            return receipt
        component_update = self._record_component_update(session, receipt)
        if component_update is None:
            raise RuntimeError(
                "Builder Trial component update notice was not persisted"
            )
        receipt["component_update"] = component_update
        projection = self._refresh_component_update_projection(session, receipt)
        if projection is not None:
            receipt["component_update_projection"] = projection
        return receipt

    @staticmethod
    def _aprobation_trial_idempotency_key(
        *,
        task_id: str,
        package_digest: str,
        publication_project_ref: str | None,
        checkpoint_epoch: str | None = None,
        permission_decision: Mapping[str, Any] | None = None,
        verification_evidence: Mapping[str, Any] | None = None,
    ) -> str:
        key = (
            f"dev-ticket-trial:{str(task_id or '').strip() or 'task'}:"
            f"{str(package_digest or '').strip()[-24:] or 'checkpoint'}"
        )
        epoch = str(checkpoint_epoch or "").strip()
        if epoch:
            epoch_digest = hashlib.sha256(epoch.encode("utf-8")).hexdigest()[:16]
            key = f"{key}:epoch:{epoch_digest}"
        if permission_decision or verification_evidence:
            trial_context_identity = {
                "permission_decision": {
                    key: permission_decision.get(key)
                    for key in (
                        "approved",
                        "actor",
                        "actor_type",
                        "approval_id",
                        "task_id",
                        "package_digest",
                    )
                }
                if permission_decision
                else None,
                "verification_evidence": dict(verification_evidence or {}),
            }
            context_digest = hashlib.sha256(
                json.dumps(
                    trial_context_identity,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()[:12]
            # Lifecycle appends ``:start``/``:failure``.  Keep the semantic
            # discriminator compact so the canonical 160-character run-id
            # ceiling remains available to long generated task identities.
            discriminator = "p" if permission_decision else "v"
            key = f"{key}:{discriminator}:{context_digest}"
        project_ref = str(publication_project_ref or "").strip()
        if not project_ref:
            return key
        if not project_ref.startswith("project:"):
            raise RuntimeError("Builder Trial Project ref must use project:<id>")
        from adaos.sdk.developer import compositions

        project = compositions.get(project_ref.split(":", 1)[1])
        manifest_identity = str(
            project.get("manifest_digest") or project.get("version") or ""
        ).strip()
        if not manifest_identity:
            raise RuntimeError("Builder Trial Project manifest identity is unavailable")
        return f"{key}:project:{manifest_identity[-24:]}"

    def _persist_aprobation_trial_state(
        self,
        session: Mapping[str, Any],
        aprobation: Mapping[str, Any],
        trial: Mapping[str, Any],
        *,
        status: str,
        decision: str,
        actor: str,
        failure: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        now = _now_iso()
        kind = str(session.get("object_type") or "").strip()
        project_id = str(session.get("object_id") or "").strip()
        with _LOCK:
            persisted = self.get_session(kind, project_id) or dict(session)
            readiness = (
                dict(persisted.get("completion_readiness"))
                if isinstance(persisted.get("completion_readiness"), Mapping)
                else {}
            )
            persisted_aprobation = (
                dict(readiness.get("aprobation"))
                if isinstance(readiness.get("aprobation"), Mapping)
                else dict(aprobation)
            )
            persisted_trial = (
                dict(persisted_aprobation.get("trial"))
                if isinstance(persisted_aprobation.get("trial"), Mapping)
                else dict(trial)
            )
            if (persisted_trial.get("candidate_id"), persisted_trial.get("candidate_digest")) != (
                    trial.get("candidate_id"), trial.get("candidate_digest")):
                raise ValueError("The Builder Trial changed while recording the decision")
            persisted_trial.update(
                {
                    "status": status,
                    "decision": decision,
                    "decided_by": actor,
                    "decided_at": now,
                }
            )
            if failure:
                failure_payload = dict(failure)
                persisted_trial["failure"] = failure_payload
                persisted_aprobation["failure"] = failure_payload
            else:
                persisted_trial.pop("failure", None)
                persisted_aprobation.pop("failure", None)
            persisted_aprobation["trial"] = persisted_trial
            readiness["aprobation"] = persisted_aprobation
            persisted["completion_readiness"] = readiness
            persisted["updated_at"] = now
            self._save_session(persisted)
        return persisted, persisted_aprobation

    def _project_aprobation_state(
        self,
        session: dict[str, Any],
        aprobation: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        component_update = self._record_component_update(session, aprobation)
        if component_update is None:
            raise RuntimeError(
                "Builder Trial component update notice was not persisted"
            )
        projection = self._refresh_component_update_projection(session, aprobation)
        aprobation["component_update"] = component_update
        if projection is not None:
            aprobation["component_update_projection"] = projection
        readiness = (
            dict(session.get("completion_readiness"))
            if isinstance(session.get("completion_readiness"), Mapping)
            else {}
        )
        readiness["aprobation"] = aprobation
        session["completion_readiness"] = readiness
        session["updated_at"] = _now_iso()
        with _LOCK:
            self._save_session(session)
        return session, aprobation, projection

    def _report_publication_gate_failure(
        self,
        session: Mapping[str, Any],
        *,
        gate: str,
        error: str,
        candidate_id: str | None = None,
        evidence_refs: Sequence[Mapping[str, Any]] = (),
        introduced_trial_permissions: Sequence[str] | None = None,
        trial_permission_purposes: Mapping[str, str] | None = None,
    ) -> dict[str, Any] | None:
        object_type = str(session.get("object_type") or "").strip().lower().rstrip("s")
        object_id = str(session.get("object_id") or "").strip()
        if object_type not in {"skill", "scenario"} or not object_id:
            return None
        links = (
            session.get("links") if isinstance(session.get("links"), Mapping) else {}
        )
        ticket_ids = list(
            dict.fromkeys(
                [
                    str(links.get("development_ticket_id") or "").strip(),
                    *[
                        str(item).strip()
                        for item in links.get("development_ticket_ids") or []
                        if str(item).strip()
                    ],
                ]
            )
        )
        from adaos.services.development_tickets import DevelopmentTicketService
        permission_decision_required = (
            introduced_trial_permissions is not None
            or "activation introduces permissions but has no explicit permission decision"
            in str(error or "").lower()
        )
        environment_wait = dict(session.get("last_failure") or {}).get("failure_class") == "environment_interruption"
        validation_retry = _trial_validation_environment_changed(session)
        permission_ids = list(introduced_trial_permissions or ())
        if permission_decision_required and introduced_trial_permissions is None:
            permission_ids = self._declared_trial_permission_ids(session)
        permission_purposes = {permission: trial_permission_purposes[permission] for permission in permission_ids
                               if trial_permission_purposes and permission in trial_permission_purposes}
        package_digest = ""
        package_version = None
        try:
            workflow = self._workflow().describe(object_type, object_id)
            delivery = (
                workflow.get("delivery")
                if isinstance(workflow.get("delivery"), Mapping)
                else {}
            )
            package_digest = str(delivery.get("package_digest") or "").strip()
            package_version = delivery.get("version")
        except Exception:
            pass
        from adaos.services.trial_permission_actions import reviewed_trial_project

        trial_project = reviewed_trial_project(
            session, object_type, object_id, str(session.get("current_task_id") or ""), package_digest,
        ) if permission_decision_required else None
        service = DevelopmentTicketService(state_dir=self.state_dir)
        result = service.report_publication_gate_failure(
            component_type=object_type,
            component_id=object_id,
            gate=gate,
            error=error,
            actor="builder.automation",
            related_ticket_ids=tuple(item for item in ticket_ids if item),
            evidence_refs=evidence_refs,
            candidate_id=candidate_id,
            task_id=str(session.get("current_task_id") or "").strip() or None,
            session_id=str(session.get("session_id") or "").strip() or None,
            webspace_id=str(session.get("webspace_id") or "desktop").strip()
            or "desktop",
            autonomous_repair_eligible=not (permission_decision_required or environment_wait or validation_retry),
            design_time_fixable=not (permission_decision_required or environment_wait or validation_retry),
            run_policy=(
                "await_user_permission_decision"
                if permission_decision_required
                else "await_environment_recovery" if environment_wait
                else "retry_validation" if validation_retry
                else "block_publication"
            ),
            metadata={
                "requires_user_decision": permission_decision_required,
                "requires_user_action": permission_decision_required or environment_wait,
                "validation_recovery": {
                    "command": "recover_validated_result",
                    "task_id": session.get("current_task_id"),
                    "model_rerun_required": False,
                } if validation_retry else None,
                "environment_interruption": copy.deepcopy(dict(session.get("last_failure") or {}).get("details")) if environment_wait else None,
                "decision_kind": (
                    "trial_permission"
                    if permission_decision_required
                    else None
                ),
                "declared_permissions": permission_ids,
                **({"permission_purposes": permission_purposes} if permission_purposes else {}),
                "package_digest": package_digest or None,
                "package_version": package_version,
                "trial_project": trial_project,
                "notify_trial_owner": permission_decision_required,
            },
        )
        if permission_decision_required:
            ticket = (
                dict(result.get("ticket"))
                if isinstance(result.get("ticket"), Mapping)
                else {}
            )
            ticket_id = str(ticket.get("ticket_id") or "")
            if os.getenv("ADAOS_BUILDER_WORKER_CORE_IDENTITY"):
                from urllib.parse import urlsplit

                import requests

                from adaos.apps.cli.active_control import resolve_control_base_url, resolve_control_token

                base = resolve_control_base_url(prefer_local=True).rstrip("/")
                if urlsplit(base).hostname not in {"127.0.0.1", "localhost", "::1"}:
                    raise RuntimeError("Trial permission projection requires the local Core owner")
                with requests.Session() as control:
                    control.trust_env = False
                    reply = control.post(
                        f"{base}/api/development-tickets/{ticket_id}/publication-permission/reconcile",
                        headers={"X-AdaOS-Token": resolve_control_token(base_url=base)},
                        timeout=35,
                    )
                    reply.raise_for_status()
                    pending = reply.json()
            else:
                pending = service.reconcile_publication_permission_projection(ticket_id)
            result["pending_action"] = pending.get("pending_action")
            result["pending_action_published"] = bool(pending.get("published"))
            result["ticket"] = pending.get("ticket") or ticket
        return result

    def _capture_worker_publication_gate_failure(
        self,
        session: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Project deterministic worker gates into the project ticket stream."""

        current = dict(session)
        failure = (
            dict(current.get("last_failure"))
            if isinstance(current.get("last_failure"), Mapping)
            else {}
        )
        error = str(failure.get("message") or "").strip()
        lowered = error.lower()
        if "generated project validation failed:" in lowered:
            gate = "validation"
        elif "tests failed" in lowered or "pytest" in lowered:
            gate = "tests"
        else:
            return current
        task_id = str(current.get("current_task_id") or "").strip()
        report_path = (
            Path(self.runs_root) / _safe_token(task_id) / "output" / "test_report.json"
            if task_id
            else None
        )
        evidence_refs: list[dict[str, Any]] = [
            {
                "type": "test",
                "id": task_id or str(current.get("session_id") or "builder.worker"),
                "status": "failed",
                "gate": gate,
                "task_id": task_id or None,
                "error": error,
            }
        ]
        if report_path is not None and report_path.is_file():
            evidence_refs.append(
                {
                    "type": "file",
                    "id": str(report_path),
                    "path": str(report_path),
                    "status": "failed",
                    "source": "builder.worker",
                }
            )
        try:
            result = self._report_publication_gate_failure(
                current,
                gate=gate,
                error=error,
                evidence_refs=evidence_refs,
            )
        except Exception:
            _log.exception(
                "failed to capture Builder worker gate project=%s:%s stage=%s",
                current.get("object_type"),
                current.get("object_id"),
                gate,
            )
            return current
        if not result:
            return current
        ticket = (
            dict(result.get("ticket"))
            if isinstance(result.get("ticket"), Mapping)
            else {}
        )
        readiness = (
            dict(current.get("completion_readiness"))
            if isinstance(current.get("completion_readiness"), Mapping)
            else {}
        )
        readiness["publication_gate_failure"] = {
            "ticket_id": ticket.get("ticket_id"),
            "duplicate": bool(result.get("ticket_duplicate")),
            "gate": gate,
        }
        current["completion_readiness"] = readiness
        current["updated_at"] = _now_iso()
        with _LOCK:
            self._save_session(current)
        return current

    def _record_component_update(
        self,
        session: Mapping[str, Any],
        aprobation: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        try:
            from adaos.services.component_updates import ComponentUpdateService

            links = (
                session.get("links")
                if isinstance(session.get("links"), Mapping)
                else {}
            )
            ticket_ids = list(
                dict.fromkeys(
                    [
                        str(links.get("development_ticket_id") or "").strip(),
                        *[
                            str(item).strip()
                            for item in links.get("development_ticket_ids") or []
                            if str(item).strip()
                        ],
                    ]
                )
            )
            notice = ComponentUpdateService(state_dir=self.state_dir).record_aprobation(
                component_type=str(session.get("object_type") or "").strip(),
                component_id=str(session.get("object_id") or "").strip(),
                aprobation=aprobation,
                webspace_id=str(session.get("webspace_id") or "desktop").strip()
                or "desktop",
                ticket_ids=tuple(item for item in ticket_ids if item),
                builder_session=session,
            )
            return dict(notice) if isinstance(notice, Mapping) else None
        except Exception:
            _log.exception(
                "failed to persist component update notice session=%s",
                session.get("session_id"),
            )
            raise

    def _refresh_component_update_projection(
        self,
        session: Mapping[str, Any],
        aprobation: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Make a persisted review notice visible in the same runtime transition."""

        mode = str(aprobation.get("mode") or "").strip()
        if mode == "devspace_to_workspace_runtime_overlay":
            # Legacy receipts remain readable but can no longer mutate the
            # stable runtime. Reconciliation replaces them with a Trial.
            return None
        if mode != "immutable_candidate_trial_workspace":
            return None

        webspace_id = (
            str(
                aprobation.get("webspace_id") or session.get("webspace_id") or "desktop"
            ).strip()
            or "desktop"
        )
        trial = (
            dict(aprobation.get("trial"))
            if isinstance(aprobation.get("trial"), Mapping)
            else {}
        )
        trial_status = str(trial.get("status") or "").strip().lower()
        trial_pending = (
            trial_status == "trial" and not str(trial.get("decision") or "").strip()
        )
        object_type = str(session.get("object_type") or "").strip().lower()
        object_id = str(session.get("object_id") or "").strip()
        if object_type != "scenario" or not object_id:
            return None
        from adaos.sdk.builder import applications

        transient_errors = {
            "stale_rebuild_superseded",
            "sync_get_ydoc_live_room_requires_owner_handoff",
            "webspace_rebuild_failed",
            "webspace_rebuild_timeout",
        }
        attempt_receipts: list[dict[str, Any]] = []
        projection: dict[str, Any] = {}
        materialization: dict[str, Any] = {}
        for attempt in range(1, COMPONENT_UPDATE_PROJECTION_MAX_ATTEMPTS + 1):
            # Finalization can run in a one-shot Builder process while the API
            # owns Yjs/runtime state.  Refresh through that owner instead of
            # opening the production document locally.  The selected
            # RuntimeSelection decides between immutable Beta and Stable.
            try:
                projection = applications.refresh_placement(webspace_id)
            except RuntimeError as exc:
                error = str(exc).strip()
                if error not in transient_errors:
                    raise
                projection = {
                    "ok": False,
                    "error": error,
                }
            materialization = (
                dict(projection.get("materialization"))
                if isinstance(projection.get("materialization"), Mapping)
                else {}
            )
            ready = bool(projection.get("ok")) and materialization.get("ready") is True
            error = str(projection.get("error") or "").strip()
            attempt_receipts.append(
                {
                    "attempt": attempt,
                    "ok": ready,
                    "error": error or None,
                    "request_id": projection.get("request_id"),
                }
            )
            if ready:
                break
            if error not in transient_errors:
                raise RuntimeError(
                    error
                    or "Component update notice webspace materialization is not ready"
                )
            if attempt >= COMPONENT_UPDATE_PROJECTION_MAX_ATTEMPTS:
                break
            time.sleep(COMPONENT_UPDATE_PROJECTION_RETRY_SECONDS)
        projection_ready = (
            bool(projection.get("ok")) and materialization.get("ready") is True
        )
        return {
            "ok": projection_ready,
            "webspace_id": webspace_id,
            "stage": "beta" if trial_pending else "stable",
            "candidate_id": trial.get("candidate_id") if trial_pending else None,
            "materialization": materialization,
            "attempts": attempt_receipts,
            "recovered": projection_ready and len(attempt_receipts) > 1,
            "retryable": not projection_ready,
            "error": (
                None
                if projection_ready
                else str(projection.get("error") or "").strip() or None
            ),
        }

    def _run_development_acceptance(
        self,
        session: Mapping[str, Any],
        *,
        activations: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Run consumer-owned, digest-bound checks after DEV activation.

        Builder deliberately knows nothing about research, media, home control,
        or any other consumer domain.  A Development Session may instead name
        an admitted read-only context skill and one of its public operations.
        The provider receives the exact immutable instructions plus the active
        DEV candidate identity and returns a typed receipt.  Required failures
        stop checkpointing and publication.
        """

        development_session_id = str(
            session.get("development_session_id") or ""
        ).strip()
        if not development_session_id:
            return {
                "schema": "adaos.builder.acceptance_summary.v1",
                "ok": True,
                "profiles": [],
                "requirements": [],
                "receipts": [],
                "errors": [],
            }
        from adaos.sdk.builder import development_sessions

        policy = development_sessions.get(development_session_id)
        requirements = [
            dict(item)
            for item in policy.get("acceptance_requirements") or []
            if isinstance(item, Mapping)
        ]
        profiles = [str(item) for item in policy.get("acceptance_profiles") or []]
        if not requirements:
            return {
                "schema": "adaos.builder.acceptance_summary.v1",
                "ok": True,
                "profiles": profiles,
                "requirements": [],
                "receipts": [],
                "errors": [],
            }
        admitted_context = {
            str(item.get("ref") or ""): dict(item)
            for item in policy.get("context_members") or []
            if isinstance(item, Mapping)
        }
        instructions: dict[str, Any] = {}
        instruction_identities: list[dict[str, Any]] = []
        for descriptor in policy.get("instruction_inputs") or []:
            if not isinstance(descriptor, Mapping):
                continue
            kind = str(descriptor.get("kind") or "").strip()
            loaded = development_sessions.get_instruction(development_session_id, kind)
            instruction_identities.append(
                {
                    "kind": kind,
                    "content_digest": descriptor.get("content_digest"),
                    "media_type": descriptor.get("media_type"),
                }
            )
            if isinstance(loaded.get("value"), Mapping):
                instructions[kind] = dict(loaded["value"])

        candidate_ref = f"{str(session.get('object_type') or '').strip()}:{str(session.get('object_id') or '').strip()}"
        candidate = next(
            (
                dict(item)
                for item in activations
                if f"skill:{str(item.get('id') or '').strip()}" == candidate_ref
            ),
            dict(activations[0]) if activations else {},
        )
        request = {
            "schema": "adaos.builder.acceptance_candidate.v1",
            "development_session_id": development_session_id,
            "project_ref": policy["project_ref"],
            "candidate_ref": candidate_ref,
            "candidate": candidate,
            "subject_refs": copy.deepcopy(list(policy.get("subject_refs") or [])),
            "contract_inputs": copy.deepcopy(list(policy.get("contract_inputs") or [])),
            "instruction_inputs": instruction_identities,
            "instructions": instructions,
        }

        from adaos.adapters.db import SqliteSkillRegistry
        from adaos.services.agent_context import get_ctx
        from adaos.services.skill.manager import SkillManager

        ctx = get_ctx()
        manager = SkillManager(
            repo=ctx.skills_repo,
            registry=SqliteSkillRegistry(ctx.sql),
            git=ctx.git,
            paths=ctx.paths,
            bus=getattr(ctx, "bus", None),
            caps=ctx.caps,
            settings=ctx.settings,
        )
        receipts: list[dict[str, Any]] = []
        failures: list[str] = []
        for requirement in requirements:
            requirement_id = str(requirement["id"])
            profile = str(requirement["profile"])
            provider_ref = str(requirement["provider_ref"])
            provider = admitted_context.get(provider_ref)
            if (
                not provider
                or str(provider.get("relation") or "") != "contract-consumer"
            ):
                failures.append(
                    f"{requirement_id}: provider is not an admitted contract-consumer"
                )
                continue
            provider_id = provider_ref.partition(":")[2]
            operation = str(requirement["operation"])
            required = bool(requirement["required"])
            try:
                parameters = requirement.get("parameters") or {}
                if not isinstance(parameters, Mapping):
                    raise ValueError(
                        "acceptance requirement parameters must be an object"
                    )
                protected = set(request) | {"profile"}
                collisions = sorted(
                    protected.intersection(str(key) for key in parameters)
                )
                if collisions:
                    raise ValueError(
                        "acceptance requirement parameters cannot override the "
                        "digest-bound candidate envelope: " + ", ".join(collisions)
                    )
                raw = manager.run_tool(
                    provider_id,
                    operation,
                    {
                        "request": {
                            **request,
                            "profile": profile,
                            **{str(key): value for key, value in parameters.items()},
                        }
                    },
                    timeout=float(requirement.get("timeout_seconds") or 300),
                )
                if not isinstance(raw, Mapping):
                    raise ValueError(
                        "acceptance provider returned a non-object receipt"
                    )
                value = dict(raw)
                if value.get("schema") != "adaos.builder.acceptance_receipt.v1":
                    raise ValueError(
                        "acceptance provider returned an incompatible receipt schema"
                    )
                if str(value.get("profile") or "") != profile:
                    raise ValueError(
                        "acceptance receipt profile differs from the requirement"
                    )
                provider_ok = bool(value.get("ok"))
                receipt_identity = {
                    **value,
                    "requirement_id": requirement_id,
                    "provider_ref": provider_ref,
                    "operation": operation,
                    "required": required,
                    "candidate_ref": candidate_ref,
                    "development_session_id": development_session_id,
                }
                receipt = {
                    **receipt_identity,
                    "digest": _canonical_digest(receipt_identity),
                }
                receipts.append(receipt)
                if required and not provider_ok:
                    details = "; ".join(str(item) for item in value.get("errors") or [])
                    failures.append(
                        f"{requirement_id}: {details or 'consumer acceptance failed'}"
                    )
            except Exception as exc:
                receipt_identity = {
                    "schema": "adaos.builder.acceptance_receipt.v1",
                    "profile": profile,
                    "ok": False,
                    "checks": [],
                    "errors": [f"{type(exc).__name__}: {exc}"],
                    "requirement_id": requirement_id,
                    "provider_ref": provider_ref,
                    "operation": operation,
                    "required": required,
                    "candidate_ref": candidate_ref,
                    "development_session_id": development_session_id,
                }
                receipts.append(
                    {**receipt_identity, "digest": _canonical_digest(receipt_identity)}
                )
                if required:
                    failures.append(f"{requirement_id}: {type(exc).__name__}: {exc}")
        identity = {
            "schema": "adaos.builder.acceptance_summary.v1",
            "ok": not failures,
            "profiles": profiles,
            "requirements": requirements,
            "receipts": receipts,
            "errors": failures,
        }
        return {**identity, "digest": _canonical_digest(identity)}

    def _publish_lifecycle_notification(
        self,
        session: Mapping[str, Any],
        *,
        status: str,
        message: str,
    ) -> bool:
        """Commit one semantic output. External delivery belongs to Core's outbox."""
        from adaos.services import conversation_publication, conversation_store
        from adaos.services.agent_context import get_ctx

        ctx = get_ctx()
        task_id = str(session.get("current_task_id") or "").strip()
        conversation_id = str(session.get("conversation_id") or "").strip()
        if not conversation_id or not task_id:
            return False
        record = conversation_store.get_conversation(conversation_id)
        if record is not None and record.get("owner") != "skill:builder_skill":
            from adaos.services.conversation_links import (
                BUILDER_CONVERSATION_ID, ensure_builder_conversation,
            )
            if conversation_id == BUILDER_CONVERSATION_ID:
                # Recover only the known legacy namespace collision; arbitrary
                # foreign conversation identities remain denied by publish.
                owned = ensure_builder_conversation(str(session.get("webspace_id") or "desktop"))
                conversation_id = str(owned["conversation_id"])
                record = conversation_store.get_conversation(conversation_id)
        if record is None:
            conversation_store.upsert_conversation(conversation_id=conversation_id,
                owner="skill:builder_skill", webspace_id=str(session.get("webspace_id") or "desktop"),
                meta={"channel_id": "builder"})
            record = conversation_store.get_conversation(conversation_id)
        receipt = conversation_publication.publish(
            publication_key=f"automation:{task_id}:{status}:{hashlib.sha256(message.encode('utf-8')).hexdigest()}", conversation_id=conversation_id,
            owner="skill:builder_skill", webspace_id=record["webspace_id"], channel_id="builder",
            text=message, category="terminal" if status in {"completed", "failed", "cancelled"} else "progress",
            thread_id=str(session.get("topic_id") or "").strip() or (
                f"prompt-project:{session['object_type']}:{session['object_id']}"
                if session.get("object_type") and session.get("object_id") else None),
            route_ids=record["policy"].get("output_route_ids", []),
            task_ref={"kind": "task", "id": task_id},
            meta={"automation_status": status, "automation_session_id": session.get("session_id")}, bus=ctx.bus)
        return receipt["status"] == "committed"

    @staticmethod
    def _codex_execution_label() -> str:
        try:
            from adaos.services.core_update_policy import current_env_type

            return "локального" if current_env_type() == "dev" else "удалённого"
        except Exception:
            env_type = str(
                os.getenv("ENV_TYPE") or os.getenv("ADAOS_ENV_TYPE") or "prod"
            ).strip().lower()
            return "локального" if env_type == "dev" else "удалённого"

    @staticmethod
    def _task_input_transcript_text(session: Mapping[str, Any]) -> str:
        """Return the user-authored instruction that created the current task."""

        iteration = int(session.get("iteration") or 0)
        turns = [
            item
            for item in session.get("turns") or []
            if isinstance(item, Mapping)
            and int(item.get("iteration") or -1) == iteration
        ]
        if turns:
            return str(turns[-1].get("text") or "").strip()
        return str(session.get("implementation_brief") or "").strip()

    def _notify_task_input_transcript(
        self, session: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Persist and route the exact Automation brief as a Builder user turn."""

        current = dict(session)
        task_id = str(current.get("current_task_id") or "").strip()
        text = self._task_input_transcript_text(current)
        if (
            not task_id
            or not text
            or str(current.get("input_transcript_task_id") or "").strip()
            == task_id
        ):
            return current
        object_type = str(current.get("object_type") or "").strip()
        object_id = str(current.get("object_id") or "").strip()
        webspace_id = (
            str(current.get("webspace_id") or "desktop").strip() or "desktop"
        )
        topic_id = str(current.get("topic_id") or "").strip() or (
            f"prompt-project:{object_type}:{object_id}"
        )
        conversation_id = str(current.get("conversation_id") or "").strip()
        try:
            if not conversation_id:
                from adaos.services.conversation_links import ensure_builder_topic

                topic = ensure_builder_topic(
                    webspace_id,
                    scenario_id=object_id if object_type == "scenario" else None,
                    project_id=object_id,
                    title=f"Builder: {object_id}",
                    meta={
                        "artifact_kind": object_type,
                        "artifact_id": object_id,
                        "context_ref": f"{object_type}:{object_id}",
                    },
                )
                conversation_id = str(topic.get("conversation_id") or "").strip()
                current["conversation_binding_source"] = "generated_builder_topic"
            if not conversation_id:
                return current
            current["conversation_id"] = conversation_id
            current["topic_id"] = topic_id
            message_id = "builder-automation-input-" + hashlib.sha256(
                task_id.encode("utf-8")
            ).hexdigest()[:24]
            from adaos.sdk.io.out import chat_append

            result = chat_append(
                text,
                from_="user",
                msg_id=message_id,
                persist=True,
                _meta={
                    "schema": "adaos.builder.automation_input.v1",
                    "automation_session_id": current.get("session_id"),
                    "task_id": task_id,
                    "conversation_id": conversation_id,
                    "conversation_owner": "skill:builder_skill",
                    "dialog_channel_id": "builder",
                    "webspace_id": webspace_id,
                    "thread_id": topic_id,
                    "topic_id": topic_id,
                    "conversation_topic_id": topic_id,
                    "source_message_id": message_id,
                    # The durable ledger already contains this turn. Router
                    # still mirrors it to Telegram before honoring this flag.
                    "skip_voice_chat": True,
                },
            )
            if not result.get("ok"):
                return current
            current["input_transcript_task_id"] = task_id
            current["input_transcript_notified_at"] = _now_iso()
            self._save_session(current, emit_projection=False)
        except Exception:
            _log.debug(
                "failed to publish Builder Automation input task=%s", task_id,
                exc_info=True,
            )
        return current

    def _notify_started_session(self, session: Mapping[str, Any]) -> dict[str, Any]:
        """Publish one conversational and subnet-wide start message per task."""
        current = self._notify_task_input_transcript(session)
        task_id = str(current.get("current_task_id") or "").strip()
        if (
            not task_id
            or str(current.get("started_notified_task_id") or "").strip() == task_id
        ):
            return current
        object_id = str(current.get("object_id") or "").strip()
        iteration = int(current.get("iteration") or 0)
        iteration_suffix = f" Итерация {iteration}." if iteration else ""
        message = (
            f"Builder начал доработку {object_id} с помощью "
            f"{self._codex_execution_label()} Codex."
            f"{iteration_suffix}"
        )
        try:
            delivered = self._publish_lifecycle_notification(
                current,
                status="started",
                message=message,
            )
        except Exception:
            delivered = False
        if delivered:
            current["started_notified_task_id"] = task_id
            current["started_notified_at"] = _now_iso()
            self._save_session(current, emit_projection=False)
        return current

    def _notify_completed_session(self, session: Mapping[str, Any]) -> dict[str, Any]:
        """Publish one conversational and subnet-wide terminal message per task."""
        current = self._sync_linked_development_ticket_tasks(dict(session))
        task_id = str(current.get("current_task_id") or "").strip()
        if (
            task_id
            and str(current.get("completion_notified_task_id") or "").strip() == task_id
        ):
            return current

        try:
            result = (
                current.get("last_result")
                if isinstance(current.get("last_result"), Mapping)
                else {}
            )
            object_id = str(current.get("object_id") or "").strip()
            summary = str(result.get("summary") or "").strip()
            message = (
                f"Builder завершил доработку {object_id} с помощью "
                f"{self._codex_execution_label()} Codex. "
                "Проверки пройдены, результат готов к пользовательской апробации."
            )
            if summary:
                message += f" {summary}"
            delivered = self._publish_lifecycle_notification(
                current,
                status="completed",
                message=message,
            )
            if delivered:
                current["completion_notified_task_id"] = task_id or None
                current["completion_notified_at"] = _now_iso()
                self._save_session(current, emit_projection=False)
        except Exception:
            _log.debug(
                "failed to publish Builder completion task=%s", task_id, exc_info=True
            )
        return current

    def _wait_for_core_capability(
        self,
        session: Mapping[str, Any],
        *,
        development_escalations: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Finish one project-owned turn without treating a core blocker as a repair."""

        current = dict(session)
        task_id = str(current.get("current_task_id") or "").strip()
        current = self._sync_linked_development_ticket_tasks(current)
        sync = (
            dict(current.get("development_ticket_sync"))
            if isinstance(current.get("development_ticket_sync"), Mapping)
            else {}
        )
        core_ticket_ids = list(
            dict.fromkeys(
                str(ticket_id).strip()
                for item in sync.get("tickets") or []
                if isinstance(item, Mapping)
                for ticket_id in item.get("core_ticket_ids") or []
                if str(ticket_id).strip()
            )
        )
        now = _now_iso()
        current["completion_readiness"] = {
            "schema": "adaos.builder.completion_readiness.v1",
            "ok": False,
            "task_id": task_id or None,
            "outcome": "waiting_for_core",
            "publishable": False,
            "development_escalation_count": len(development_escalations),
            "core_ticket_ids": core_ticket_ids,
            "completed_at": now,
        }
        current["status"] = "waiting_for_core"
        current["progress"] = {
            "task_id": task_id or None,
            "status": "waiting_for_core",
            "message": "Project repair is waiting for a governed AdaOS core capability",
            "updated_at": now,
        }
        current.pop("finalizing_task_id", None)
        current.pop("last_failure", None)
        current["updated_at"] = now
        current = self._save_session(current)
        if self.event_sink:
            self.event_sink(self.project_session(current))
        return current

    def _sync_linked_development_ticket_tasks(
        self,
        session: Mapping[str, Any],
    ) -> dict[str, Any]:
        current = dict(session)
        links = (
            current.get("links") if isinstance(current.get("links"), Mapping) else {}
        )
        ticket_ids = list(
            dict.fromkeys(
                [
                    str(links.get("development_ticket_id") or "").strip(),
                    *[
                        str(item).strip()
                        for item in links.get("development_ticket_ids") or []
                        if str(item).strip()
                    ],
                ]
            )
        )
        ticket_ids = [item for item in ticket_ids if item]
        repair_id = str(links.get("builder_repair_id") or "").strip()
        task_id = str(current.get("current_task_id") or "").strip()
        if not ticket_ids or not repair_id or not task_id:
            return current
        legacy_synced_task_ids = {
            str(item).strip()
            for item in current.get("development_ticket_synced_task_ids") or []
            if str(item).strip()
        }
        synced_refs = {
            str(item).strip()
            for item in current.get("development_ticket_synced_refs") or []
            if str(item).strip()
        }
        if (
            not synced_refs
            and len(ticket_ids) == 1
            and current.get("development_ticket_sync_schema")
            == "adaos.builder.dev_ticket_task_sync.v3"
            and current.get("development_ticket_sync_revision") == 2
        ):
            synced_refs = {
                f"{ticket_ids[0]}:{linked_task_id}"
                for linked_task_id in legacy_synced_task_ids
            }
        historical_task_ids = {
            str(item).strip()
            for item in current.get("task_history") or []
            if str(item).strip()
        }
        expected_task_ids = historical_task_ids | {task_id}
        expected_refs = {
            f"{ticket_id}:{linked_task_id}"
            for ticket_id in ticket_ids
            for linked_task_id in expected_task_ids
        }
        # Recovery can replace a task's original failure with a completed Core
        # escalation under the same ID. The old sync receipt covers the failure.
        task = current.get("task") or {}
        result = task.get("result") if isinstance(task, Mapping) else None
        previous_sync = current.get("development_ticket_sync") or {}
        previous_results = {
            item.get("ticket_id"): item for item in previous_sync.get("tickets") or []
            if isinstance(item, Mapping) and previous_sync.get("task_id") == task_id
        }
        if (
            isinstance(result, Mapping) and task.get("status") == "completed"
            and result.get("development_escalations")
        ):
            for ticket_id in ticket_ids:
                if not previous_results.get(ticket_id, {}).get("core_ticket_ids"):
                    synced_refs.discard(f"{ticket_id}:{task_id}")
        if expected_refs and expected_refs.issubset(synced_refs):
            return current
        try:
            from adaos.services.builder.repair import BuilderRepairService
            from adaos.services.development_tickets import DevelopmentTicketService

            ticket_service = DevelopmentTicketService(state_dir=self.state_dir)
            repair_service = BuilderRepairService(state_dir=self.state_dir)
            ordered_task_ids = list(
                dict.fromkeys(
                    [
                        str(item).strip()
                        for item in current.get("task_history") or []
                        if str(item).strip()
                    ]
                    + [task_id]
                )
            )
            latest_by_ticket: dict[str, Mapping[str, Any]] = {}
            for linked_task_id in ordered_task_ids:
                task_session = self._session_for_linked_task(current, linked_task_id)
                if task_session is None:
                    continue
                task_receipt = task_session.get("codex_usage_accounting")
                if isinstance(task_receipt, Mapping):
                    self._retain_codex_usage_receipt(current, task_receipt)
                status_result = {
                    "ok": True,
                    "session": task_session,
                    "automation": self.project_session(task_session),
                }
                for ticket_id in ticket_ids:
                    ref = f"{ticket_id}:{linked_task_id}"
                    if ref in synced_refs:
                        continue
                    latest_sync = ticket_service.sync_builder_repair(
                        ticket_id,
                        actor="builder.automation",
                        repair_id=repair_id,
                        repair_service=repair_service,
                        automation_result=status_result,
                    )
                    latest_by_ticket[ticket_id] = latest_sync
                    if bool(latest_sync.get("synchronized")):
                        synced_refs.add(ref)
            if synced_refs:
                now = _now_iso()
                current["development_ticket_synced_task_id"] = task_id
                current["development_ticket_synced_task_ids"] = [
                    item
                    for item in ordered_task_ids
                    if all(
                        f"{ticket_id}:{item}" in synced_refs for ticket_id in ticket_ids
                    )
                ]
                current["development_ticket_synced_refs"] = sorted(synced_refs)
                current["development_ticket_sync_schema"] = (
                    "adaos.builder.dev_ticket_task_sync.v4"
                )
                current["development_ticket_sync_revision"] = 3
                current["development_ticket_synced_at"] = now
                ticket_results: list[dict[str, Any]] = []
                for ticket_id in ticket_ids:
                    if ticket_id not in latest_by_ticket and ticket_id in previous_results:
                        ticket_results.append(dict(previous_results[ticket_id]))
                        continue
                    latest_sync = latest_by_ticket.get(ticket_id) or {}
                    synced_ticket = (
                        latest_sync.get("ticket")
                        if isinstance(latest_sync.get("ticket"), Mapping)
                        else {}
                    )
                    core_ticket_ids = [
                        str(request.get("ticket", {}).get("ticket_id") or "").strip()
                        for request in latest_sync.get("core_requests") or []
                        if isinstance(request, Mapping)
                        and isinstance(request.get("ticket"), Mapping)
                        and str(request["ticket"].get("ticket_id") or "").strip()
                    ]
                    ticket_results.append(
                        {
                            "ticket_id": ticket_id,
                            "status": str(synced_ticket.get("status") or "").strip()
                            or None,
                            "escalated": bool(latest_sync.get("escalated")),
                            "core_ticket_ids": core_ticket_ids,
                            "resolved": bool(
                                latest_sync.get("resolved")
                                or str(synced_ticket.get("status") or "").strip()
                                in {"resolved", "verified", "closed"}
                            ),
                        }
                    )
                current["development_ticket_sync"] = {
                    "ticket_id": ticket_ids[0],
                    "task_id": task_id,
                    "ticket_ids": ticket_ids,
                    "repair_id": repair_id,
                    "resolved": bool(ticket_results)
                    and all(item["resolved"] for item in ticket_results),
                    "task_count": len(ordered_task_ids),
                    "ticket_count": len(ticket_ids),
                    "tickets": ticket_results,
                    "updated_at": now,
                }
                current["updated_at"] = now
                self._save_session(current)
        except Exception:
            _log.exception(
                "completed Builder automation failed to synchronize Dev Ticket "
                "tickets=%s repair=%s task=%s",
                ticket_ids,
                repair_id,
                task_id,
            )
        return current

    def _session_for_linked_task(
        self,
        session: Mapping[str, Any],
        task_id: str,
    ) -> dict[str, Any] | None:
        current_task_id = str(session.get("current_task_id") or "").strip()
        if task_id == current_task_id:
            return copy.deepcopy(dict(session))
        try:
            task = self.factory.read_task(task_id)
        except KeyError:
            return None
        snapshot = copy.deepcopy(dict(session))
        snapshot["current_task_id"] = task_id
        snapshot["task"] = task
        snapshot["status"] = str(task.get("status") or "").strip() or "failed"
        snapshot["updated_at"] = task.get("updated_at") or snapshot.get("updated_at")
        run_dir = Path(self.runs_root) / _safe_token(task_id)
        snapshot["local_run"] = {
            "path": str(run_dir),
            "events_path": str(run_dir / "output" / "codex-live.jsonl"),
            "stderr_path": str(run_dir / "output" / "codex-live.stderr.log"),
            "result_path": str(run_dir / "output" / "result.json"),
        }
        snapshot.pop("completion_readiness", None)
        snapshot.pop("codex_usage_accounting", None)
        if isinstance(task.get("result"), Mapping):
            snapshot["last_result"] = copy.deepcopy(task["result"])
            snapshot.pop("last_failure", None)
        else:
            snapshot.pop("last_result", None)
            failures = [
                dict(item)
                for item in task.get("failure_history") or []
                if isinstance(item, Mapping)
            ]
            if failures:
                snapshot["last_failure"] = failures[-1]
        historical_receipt = next(
            (
                dict(item)
                for item in reversed(snapshot.get("codex_usage_history") or [])
                if isinstance(item, Mapping)
                and str(item.get("task_id") or "").strip() == task_id
            ),
            None,
        )
        if historical_receipt:
            snapshot["codex_usage_accounting"] = historical_receipt
        snapshot = self._report_terminal_codex_usage(
            snapshot,
            task_status=str(task.get("status") or ""),
        )
        return snapshot

    def _on_worker_progress(
        self, session_id: str, task_id: str, status: str, message: str
    ) -> None:
        with _LOCK:
            session = self._find_session_by_id(session_id)
            if not session or str(session.get("current_task_id") or "") != str(
                task_id or ""
            ):
                return
            session["status"] = str(status or session.get("status") or "in_progress")
            session["progress"] = {
                "task_id": str(task_id or ""),
                "status": session["status"],
                "message": str(message or ""),
                "updated_at": _now_iso(),
            }
            session["updated_at"] = session["progress"]["updated_at"]
            self._save_session(session)

    def _find_session_by_id(self, session_id: str) -> dict[str, Any] | None:
        token = str(session_id or "").strip()
        if not token:
            return None
        prefix, _, address = token.partition(".")
        kind, _, identity = address.partition(".")
        if (
            prefix == "automation"
            and kind in {"skill", "scenario"}
            and identity
            and identity == _safe_token(identity, fallback="")
        ):
            # Session identities and storage addresses are established together
            # at creation. Poll only this worker's current record, not every
            # historical Automation session on each resource-admission wait.
            try:
                raw = read_atomic_json(self._session_path(kind, identity))
            except (OSError, json.JSONDecodeError):
                return None
            if isinstance(raw, Mapping) and raw.get("session_id") == token:
                return self._hydrate_session_compatibility(raw)
            return None
        # Retain lookup compatibility for pre-canonical session identities.
        for path in self.root.glob("*.json"):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, Mapping) and str(raw.get("session_id") or "") == token:
                return self._hydrate_session_compatibility(raw)
        return None

    def _project_ref(self, object_type: str, object_id: str) -> tuple[str, str]:
        kind = str(object_type or "").strip().lower()
        project_id = _safe_token(object_id, fallback="")
        if not project_id:
            raise ValueError("object_id is required")
        if kind == "project":
            from adaos.sdk.developer import compositions

            project = compositions.get(project_id)
            owned = (
                project.get("components", {}).get("owned", [])
                if isinstance(project.get("components"), Mapping)
                else []
            )
            primary = next(
                (
                    item
                    for item in owned
                    if isinstance(item, Mapping)
                    and str(item.get("role") or "") == "primary"
                ),
                None,
            )
            primary_ref = str((primary or {}).get("ref") or "").strip()
            primary_kind, separator, primary_id = primary_ref.partition(":")
            if (
                separator != ":"
                or primary_kind not in {"skill", "scenario"}
                or not primary_id
            ):
                raise ValueError(
                    f"project:{project_id} has no usable primary component"
                )
            return primary_kind, _safe_token(primary_id, fallback="")
        if kind not in {"skill", "scenario"}:
            raise ValueError("object_type must be project, skill or scenario")
        return kind, project_id

    def _project_version(self, object_type: str, object_id: str) -> str | None:
        parent = (
            self.dev_scenarios_root
            if object_type == "scenario"
            else self.dev_skills_root
        )
        manifest_name = "scenario.yaml" if object_type == "scenario" else "skill.yaml"
        path = parent / object_id / manifest_name
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
        except (OSError, ValueError, yaml.YAMLError):
            return None
        if not isinstance(payload, Mapping):
            return None
        return str(payload.get("version") or "").strip() or None

    def _project_prototype_ref(self, object_type: str, object_id: str) -> str | None:
        try:
            revision = self._workflow().current_prototype_revision(
                object_type, object_id
            )
        except Exception:
            revision = None
        if revision and object_type == "scenario" and str(revision).isdigit():
            return f"UI {int(str(revision)):03d}"
        return (
            str(revision or self._project_version(object_type, object_id) or "").strip()
            or None
        )

    def _session_path(self, object_type: str, object_id: str) -> Path:
        return _automation_session_path(self.state_dir, object_type, object_id)

    def _compact_status_path(self, object_type: str, object_id: str) -> Path:
        return _compact_automation_path(self.state_dir, object_type, object_id)

    def _read_compact_status(
        self,
        object_type: str,
        object_id: str,
    ) -> dict[str, Any] | None:
        try:
            kind, project_id = self._project_ref(object_type, object_id)
        except ValueError:
            return None
        return observe_saved_automation_status(self.state_dir, kind, project_id, review_permission=True).payload

    def _with_trial_permission_review(self, payload: dict[str, Any]) -> dict[str, Any]:
        return _with_saved_trial_permission_review(self.state_dir, payload)

    @staticmethod
    def _compact_status_payload(session: Mapping[str, Any]) -> dict[str, Any]:
        worker = BuilderAutomationService.project_session(session)
        task = worker.get("task_id")
        sources = []
        for checkpoint in reversed(session.get("continuation_history") or []):
            if (task and checkpoint.get("resumed_by_task_id") == task
                    and checkpoint.get("mode") == "validate_preserved_candidate" and checkpoint.get("model_policy") == "forbid"):
                task = checkpoint.get("source_task_id")
                replaced = checkpoint.get("replaced_task_id")
                if (replaced and replaced != task and checkpoint.get("builder_package_id")
                        and checkpoint["builder_package_id"] == (worker.get("links") or {}).get("builder_package_id")):
                    sources.append(replaced)
                if task:
                    sources.append(task)
        if sources:
            worker["revalidation_source_tasks"] = sources
        return {
            "ok": True,
            "session": BuilderAutomationService.compact_session(session),
            "automation": worker,
            "detail_available": True,
        }

    @staticmethod
    def _workflow_checkpoint_summary(workflow: Mapping[str, Any]) -> dict[str, Any]:
        delivery = (
            dict(workflow.get("delivery"))
            if isinstance(workflow.get("delivery"), Mapping)
            else {}
        )
        change_set = (
            dict(workflow.get("change_set"))
            if isinstance(workflow.get("change_set"), Mapping)
            else {}
        )
        governed = (
            dict(workflow.get("governed"))
            if isinstance(workflow.get("governed"), Mapping)
            else {}
        )
        return {
            "schema": "adaos.builder.workflow_checkpoint_summary.v1",
            "active_phase": str(workflow.get("active_phase") or "").strip() or None,
            "workflow_state": str(workflow.get("workflow_state") or "").strip() or None,
            "generation": governed.get("generation"),
            "change_set_id": str(change_set.get("change_set_id") or "").strip() or None,
            "change_set_status": str(change_set.get("status") or "").strip() or None,
            "delivery": {
                key: delivery.get(key)
                for key in (
                    "status",
                    "package_digest",
                    "source_revision",
                    "checkpoint_change_id",
                    "candidate_id",
                    "release_digest",
                )
                if delivery.get(key) not in (None, "")
            },
        }

    def _compact_readiness_checkpoint(self, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return copy.deepcopy(value)
        readiness = copy.deepcopy(dict(value))
        checkpoint = (
            dict(readiness.get("workflow_checkpoint"))
            if isinstance(readiness.get("workflow_checkpoint"), Mapping)
            else {}
        )
        workflow = (
            dict(checkpoint.get("workflow"))
            if isinstance(checkpoint.get("workflow"), Mapping)
            else {}
        )
        if workflow:
            artifact = self._contexts().put_artifact(workflow)
            checkpoint.pop("workflow", None)
            checkpoint.update(
                {
                    "workflow_ref": artifact["ref"],
                    "workflow_digest": artifact["digest"],
                    "workflow_summary": self._workflow_checkpoint_summary(workflow),
                }
            )
            readiness["workflow_checkpoint"] = checkpoint
        return readiness

    @staticmethod
    def _result_checkpoint_summary(result: Mapping[str, Any]) -> dict[str, Any]:
        tests = result.get("tests") if isinstance(result.get("tests"), Mapping) else {}
        return {
            "schema": result.get("schema"),
            "status": result.get("status"),
            "branch": result.get("branch"),
            "commit_hash": result.get("commit_hash"),
            "tests": tests.get("status"),
            "changed_path_count": len(
                [
                    item
                    for item in result.get("changed_paths") or []
                    if str(item).strip()
                ]
            ),
            "development_escalation_count": len(
                [
                    item
                    for item in result.get("development_escalations") or []
                    if isinstance(item, Mapping)
                ]
            ),
            "reported_at": result.get("reported_at"),
        }

    def _store_result_checkpoint(self, result: Mapping[str, Any]) -> dict[str, Any]:
        stored_result = copy.deepcopy(dict(result))
        provenance = (
            dict(stored_result.pop("provenance"))
            if isinstance(stored_result.get("provenance"), Mapping)
            else {}
        )
        receipt: dict[str, Any] = {}
        if provenance:
            provenance_artifact = self._contexts().put_artifact(provenance)
            stored_result["provenance_ref"] = provenance_artifact["ref"]
            stored_result["provenance_digest"] = provenance_artifact["digest"]
            receipt.update(
                {
                    "provenance_ref": provenance_artifact["ref"],
                    "provenance_digest": provenance_artifact["digest"],
                }
            )
        result_artifact = self._contexts().put_artifact(stored_result)
        return {
            **receipt,
            "result_ref": result_artifact["ref"],
            "result_digest": result_artifact["digest"],
            "result_summary": self._result_checkpoint_summary(result),
        }

    def _compact_task_checkpoint(self, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return copy.deepcopy(value)
        task = copy.deepcopy(dict(value))
        request = (
            dict(task.get("realize_request"))
            if isinstance(task.get("realize_request"), Mapping)
            else {}
        )
        if request:
            request_artifact = self._contexts().put_artifact(request)
            task["realize_request_ref"] = request_artifact["ref"]
            task["realize_request_digest"] = request_artifact["digest"]
            task.setdefault(
                "realize_request_summary",
                {
                    "schema": request.get("schema"),
                    "request_id": request.get("request_id"),
                    "status": request.get("status"),
                    "target": copy.deepcopy(request.get("target")),
                    "links": copy.deepcopy(request.get("links")),
                },
            )
        if str(task.get("realize_request_ref") or "").strip():
            task.pop("realize_request", None)

        snapshot_context = (
            dict(task.get("snapshot_context"))
            if isinstance(task.get("snapshot_context"), Mapping)
            else {}
        )
        if snapshot_context:
            snapshot_artifact = self._contexts().put_artifact(snapshot_context)
            task["snapshot_context_ref"] = snapshot_artifact["ref"]
            task["snapshot_context_digest"] = snapshot_artifact["digest"]
            task["snapshot_context_summary"] = {
                "schema": snapshot_context.get("schema"),
                "generated_at": snapshot_context.get("generated_at"),
                "provenance_count": len(snapshot_context.get("provenance") or []),
                "byte_budget": snapshot_context.get("byte_budget"),
            }
        if str(task.get("snapshot_context_ref") or "").strip():
            task.pop("snapshot_context", None)

        result = (
            dict(task.get("result")) if isinstance(task.get("result"), Mapping) else {}
        )
        if result:
            if not isinstance(result.get("provenance"), Mapping) and isinstance(
                task.get("provenance"), Mapping
            ):
                result["provenance"] = copy.deepcopy(dict(task["provenance"]))
            task.update(self._store_result_checkpoint(result))
        elif isinstance(task.get("provenance"), Mapping):
            provenance_artifact = self._contexts().put_artifact(
                dict(task["provenance"])
            )
            task["provenance_ref"] = provenance_artifact["ref"]
            task["provenance_digest"] = provenance_artifact["digest"]
        if str(task.get("result_ref") or "").strip():
            task.pop("result", None)
        if str(task.get("provenance_ref") or "").strip():
            task.pop("provenance", None)
        return task

    def _load_checkpoint_artifact(self, ref: Any) -> dict[str, Any]:
        token = str(ref or "").strip()
        if not token:
            return {}
        try:
            value = self._contexts().get_artifact(token)
        except KeyError:
            return {}
        return dict(value) if isinstance(value, Mapping) else {}

    def _hydrate_result_checkpoint(
        self,
        *,
        result_ref: Any,
        provenance_ref: Any = None,
    ) -> dict[str, Any]:
        result = self._load_checkpoint_artifact(result_ref)
        if not result:
            return {}
        nested_provenance_ref = result.pop("provenance_ref", None)
        result.pop("provenance_digest", None)
        provenance = self._load_checkpoint_artifact(
            provenance_ref or nested_provenance_ref
        )
        if provenance:
            result["provenance"] = provenance
        return result

    def _hydrate_task_checkpoint(self, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return copy.deepcopy(value)
        task = copy.deepcopy(dict(value))
        if not isinstance(task.get("realize_request"), Mapping):
            request = self._load_checkpoint_artifact(task.get("realize_request_ref"))
            if request:
                task["realize_request"] = request
        if not isinstance(task.get("snapshot_context"), Mapping):
            snapshot_context = self._load_checkpoint_artifact(
                task.get("snapshot_context_ref")
            )
            if snapshot_context:
                task["snapshot_context"] = snapshot_context
        if not isinstance(task.get("result"), Mapping):
            result = self._hydrate_result_checkpoint(
                result_ref=task.get("result_ref"),
                provenance_ref=task.get("provenance_ref"),
            )
            if result:
                task["result"] = result
        if not isinstance(task.get("provenance"), Mapping):
            provenance = self._load_checkpoint_artifact(task.get("provenance_ref"))
            if provenance:
                task["provenance"] = provenance
        return task

    def _persistence_projection(self, session: Mapping[str, Any]) -> dict[str, Any]:
        payload = copy.deepcopy(dict(session))
        payload.pop("companion_skill_id", None)
        if isinstance(payload.get("task"), Mapping):
            payload["task"] = self._compact_task_checkpoint(payload["task"])
        last_result = (
            dict(payload.get("last_result"))
            if isinstance(payload.get("last_result"), Mapping)
            else {}
        )
        if last_result:
            result_checkpoint = self._store_result_checkpoint(last_result)
            payload.update(
                {f"last_{key}": value for key, value in result_checkpoint.items()}
            )
        if str(payload.get("last_result_ref") or "").strip():
            payload.pop("last_result", None)
        if isinstance(payload.get("completion_readiness"), Mapping):
            payload["completion_readiness"] = self._compact_readiness_checkpoint(
                payload["completion_readiness"]
            )
        payload["completion_history"] = [
            self._compact_readiness_checkpoint(item)
            for item in payload.get("completion_history") or []
            if isinstance(item, Mapping)
        ][-20:]
        if not payload["completion_history"]:
            payload.pop("completion_history", None)
        return payload

    def _hydrate_readiness_compatibility(self, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return copy.deepcopy(value)
        readiness = copy.deepcopy(dict(value))
        checkpoint = (
            dict(readiness.get("workflow_checkpoint"))
            if isinstance(readiness.get("workflow_checkpoint"), Mapping)
            else {}
        )
        workflow_ref = str(checkpoint.get("workflow_ref") or "").strip()
        if workflow_ref and not isinstance(checkpoint.get("workflow"), Mapping):
            try:
                workflow = self._contexts().get_artifact(workflow_ref)
            except KeyError:
                workflow = None
            if isinstance(workflow, Mapping):
                checkpoint["workflow"] = dict(workflow)
                readiness["workflow_checkpoint"] = checkpoint
        return readiness

    def _hydrate_session_compatibility(
        self, session: Mapping[str, Any]
    ) -> dict[str, Any]:
        payload = copy.deepcopy(dict(session))
        payload.pop("companion_skill_id", None)
        if isinstance(payload.get("task"), Mapping):
            payload["task"] = self._hydrate_task_checkpoint(payload["task"])
        if not isinstance(payload.get("last_result"), Mapping):
            last_result = self._hydrate_result_checkpoint(
                result_ref=payload.get("last_result_ref"),
                provenance_ref=payload.get("last_provenance_ref"),
            )
            if last_result:
                payload["last_result"] = last_result
        if isinstance(payload.get("completion_readiness"), Mapping):
            payload["completion_readiness"] = self._hydrate_readiness_compatibility(
                payload["completion_readiness"]
            )
        # Historical workflow archives remain immutable references. Expanding
        # every archive here makes each progress save copy and reseal the whole
        # implementation history. Recovery hydrates only its selected entry.
        return payload

    def _save_session(
        self,
        session: Mapping[str, Any],
        *,
        emit_projection: bool = True,
        allow_lineage_rewind: bool = False,
    ) -> dict[str, Any]:
        payload = self._persistence_projection(session)
        path = self._session_path(
            str(payload["object_type"]), str(payload["object_id"])
        )
        compact_path = self._compact_status_path(
            str(payload["object_type"]),
            str(payload["object_id"]),
        )
        lock_path = self.root / ".mutation.lock"
        with mutation_lock(lock_path, timeout_s=30.0):
            try:
                previous = json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                previous = None
            if (
                not allow_lineage_rewind
                and isinstance(previous, Mapping)
                and _prefer_persisted_session(
                self._hydrate_session_compatibility(previous),
                self._hydrate_session_compatibility(payload),
                )
            ):
                persisted = dict(previous)
                _write_current_automation_summary(path, compact_path, persisted)
                compatible = self._hydrate_session_compatibility(persisted)
                if isinstance(session, dict):
                    session.clear()
                    session.update(copy.deepcopy(compatible))
                return compatible
            if previous == payload:
                _write_current_automation_summary(path, compact_path, payload)
                return self._hydrate_session_compatibility(payload)
            _write_json(path, payload)
            _write_current_automation_summary(path, compact_path, payload)
        if emit_projection and self.event_sink is not None:
            self.event_sink(self.project_session(payload))
        if emit_projection:
            self._notify_execution_state_change(payload, previous)
        return self._hydrate_session_compatibility(payload)

    def _notify_execution_state_change(self, session: Mapping[str, Any], previous: Mapping[str, Any] | None) -> None:
        """Publish actual worker phase changes and failures alongside start/end."""
        status = str(session.get('status') or '')
        if (session.get('links') or {}).get('builder_package_id') and (
            previous is None or any(session.get(k) != previous.get(k) for k in ('current_task_id', 'status'))
            or _planned_result_stage(session, session.get('current_task_id'))
            != _planned_result_stage(previous, previous.get('current_task_id'))
        ):
            from .work_plan_events import notify_work_plan_changed
            notify_work_plan_changed(self.state_dir)
        labels = {'workspace_preparing': 'подготавливает рабочую копию',
                  'in_progress': 'реализует приложение', 'tests_running': 'выполняет проверки',
                  'commit_ready': 'подготовил проверенный кандидат',
                  'failed': 'остановил работу с ошибкой', 'cancelled': 'отменил работу',
                  'expired': 'остановил работу по истечении времени',
                  'waiting_for_core': 'ожидает доработку Core'}
        task_id = str(session.get('current_task_id') or '')
        if status not in labels or not task_id:
            return
        progress = session.get('progress') if isinstance(session.get('progress'), Mapping) else {}
        failure = session.get('last_failure') if isinstance(session.get('last_failure'), Mapping) else {}
        detail = str(progress.get('message') or failure.get('message') or '').strip()
        previous_progress = (previous or {}).get('progress') or {}
        previous_failure = (previous or {}).get('last_failure') or {}
        previous_detail = str(previous_progress.get('message') or previous_failure.get('message') or '').strip()
        if (previous and previous.get('status') == status and previous.get('current_task_id') == task_id
                and previous_detail == detail):
            return
        message = f"Builder {labels[status]}: {session.get('object_id')}."
        if detail:
            message += f"\n{detail[:2500]}"
        try:
            event_status = f'phase.{status}'
            if detail:
                event_status += '.' + hashlib.sha256(detail.encode('utf-8')).hexdigest()[:16]
            self._publish_lifecycle_notification(session, status=event_status, message=message)
        except Exception:
            _log.debug('failed to publish Builder phase task=%s status=%s', task_id, status, exc_info=True)


__all__ = [
    "AUTOMATION_PROJECTION_SCHEMA",
    "AUTOMATION_SESSION_SCHEMA",
    "BuilderAutomationService",
    "STANDARD_PROMPT_VERSION",
]
