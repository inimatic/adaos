# src\adaos\services\skill\manager.py
from __future__ import annotations

import importlib
from importlib import metadata as importlib_metadata
import asyncio
import hashlib
from inspect import isawaitable
import json
import logging
import os
import re
import shlex
import shutil
import ssl
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, Mapping, Optional

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version
from adaos.adapters.git.workspace import wait_for_materialized
from adaos.build_info import BUILD_INFO
from adaos.services.workspace_registry import upsert_workspace_registry_entry

from adaos.domain import SkillMeta, SkillRecord
from adaos.ports import EventBus, GitClient, SkillRepository, SkillRegistry
from adaos.ports.paths import PathProvider
from adaos.services.eventbus import emit
from adaos.services.browser_assets import publish_skill_assets_from_webui
from adaos.ports import Capabilities
from adaos.services.fs.safe_io import remove_tree
from adaos.services.git.safe_commit import sanitize_message, check_no_denied
from adaos.services.git.workspace_guard import ensure_clean
from adaos.services.settings import Settings
from adaos.services.agent_context import AgentContext, get_ctx, use_ctx
from adaos.services.policy.lifecycle import verified_lifecycle_authority
from adaos.services.skill.dependency_requirements import resolve_skill_dependency_args
from adaos.services.skill.dependency_disk_guard import ensure_dependency_disk_budget, heavy_dependency_names
from adaos.services.skill.declarations import (
    load_runtime_skill_declarations,
    runtime_skill_declarations_snapshot,
)
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment, SkillSlotPaths, runtime_mutation_lock_path
from adaos.services.skill.runtime_slot_observation import observe_runtime, observe_slot, runtime_activation_blocker
from adaos.services.runtime_activation_observations import emit_runtime_activation_failure
from adaos.services.skill.tests_runner import TestResult, run_tests as run_skill_tests
from adaos.services.models.artifacts import (
    declared_model_artifacts,
    install_downloaded_artifact,
    install_local_artifact,
    local_artifact_state,
)
from adaos.services.mutation_lock import mutation_lock
from adaos.services.root.client import RootHttpClient, RootHttpError
from adaos.skills.runtime_runner import execute_tool, isolated_skill_import_state
from adaos.services.execution.python_runtime import bind_python_runtime
from adaos.services.scenario.projection_registry import bind_skill_projection_manifest
from adaos.services.skill.validation import SkillValidationService, ValidationReport
from adaos.services.crypto.secrets_service import SecretsService
from adaos.services.skill.secrets_backend import SkillSecretsBackend
from adaos.services.skill.resolver import SkillPathResolver
from adaos.services.capacity import install_skill_in_capacity, uninstall_skill_from_capacity
from adaos.services.semver import bump_version
from adaos.services.skill.version_policy import RESERVED_DATA_MIGRATION_FILE, bump_index, effective_skill_bump
from adaos.services.skill_factory_sources import source_tree_digest
from adaos.services.component_manifest_versioning import write_component_version_atomically
from adaos.services.workspace_release_guard import (
    assert_workspace_component_maintenance_owned,
    assert_workspace_component_mutable,
)
import ast

if TYPE_CHECKING:
    from adaos.services.applications.invocation_execution import PreparedComponentRuntime
    from adaos.services.artifact_pipeline.packages import VerifiedArtifactPackage

_name_re = re.compile(r"^[a-zA-Z0-9_\-\/]+$")
_log = logging.getLogger("adaos.skill.manager")
_SKILL_MANIFEST_NAMES = ("skill.yaml",)
_DEV_TOOL_SKILL: ContextVar[str | None] = ContextVar("adaos_dev_tool_skill", default=None)


def executing_dev_tool(skill_name: str) -> bool:
    """Observe the Core-selected executor for this call, independent of tool metadata."""
    return _DEV_TOOL_SKILL.get() == skill_name


@contextmanager
def _tool_execution_origin(dev_skill: str | None):
    token = _DEV_TOOL_SKILL.set(dev_skill)
    try:
        yield
    finally:
        _DEV_TOOL_SKILL.reset(token)


def _skill_owner_identity(ctx: AgentContext) -> dict[str, str]:
    config = getattr(ctx, "config", None)
    if config is None:
        try:
            from adaos.services.node_config import load_config

            config = load_config(ctx=ctx)
        except Exception:
            config = None
    return {
        "ADAOS_NODE_ID": str(
            getattr(config, "node_id_value", "")
            or getattr(config, "node_id", "")
            or os.environ.get("ADAOS_NODE_ID")
            or ""
        ).strip(),
        "ADAOS_SUBNET_ID": str(
            getattr(config, "subnet_id_value", "")
            or getattr(config, "subnet_id", "")
            or os.environ.get("ADAOS_SUBNET_ID")
            or ""
        ).strip(),
        "ADAOS_NODE_ROLE": str(
            getattr(config, "role", "")
            or os.environ.get("ADAOS_NODE_ROLE")
            or ""
        ).strip().lower(),
    }


@contextmanager
def _bound_skill_owner_identity(ctx: AgentContext):
    bindings = {
        key: value
        for key, value in _skill_owner_identity(ctx).items()
        if value
    }
    previous = {key: os.environ.get(key) for key in bindings}
    try:
        os.environ.update(bindings)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _runtime_preparation_identity(*, dev: bool = False) -> dict[str, str]:
    # DEV slots contain skill source and third-party dependencies, while Core is
    # imported from the active checkout. Rebuilding every DEV slot for every
    # local Core commit adds no compatibility evidence and makes cold Preview
    # startup proportional to the number of skills. Immutable Workspace slots
    # keep the exact Core revision fence used by release activation.
    core_identity = str(
        (BUILD_INFO.version if dev else BUILD_INFO.git_commit)
        or BUILD_INFO.version
        or BUILD_INFO.git_commit
        or ""
    ).strip()
    return {
        "schema": "adaos.skill_runtime.preparation_identity.v1",
        "core_identity": core_identity,
        "python_implementation": str(sys.implementation.name),
        "python_cache_tag": str(getattr(sys.implementation, "cache_tag", "") or ""),
    }


def _serialize_runtime_mutation(*, dev: bool = False):
    """Fence one skill lifecycle across API and migration-worker processes.

    Prepare and activate share this re-entrant lock.  Keeping it outside the
    version/slot tree prevents candidate cleanup from deleting the lock while
    another process is waiting.
    """

    def decorate(function):
        @wraps(function)
        def guarded(self, name: str, *args, **kwargs):
            skills_root = Path(
                self.ctx.paths.dev_skills_dir() if dev else self.ctx.paths.skills_dir()
            )
            lock_path = runtime_mutation_lock_path(skills_root, name)
            with mutation_lock(lock_path, timeout_s=300.0):
                return function(self, name, *args, **kwargs)

        return guarded

    return decorate


def _archive_failed_candidate_test_log(
    *,
    env: SkillRuntimeEnvironment,
    version: str,
    slot: str,
    log_path: Path,
) -> Path | None:
    if not log_path.is_file():
        return None
    archive_dir = env.runtime_root / "diagnostics" / "candidate-tests"
    safe_version = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(version or "unknown"))
    destination = archive_dir / f"{safe_version}.{slot}.{time.time_ns()}.log"
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(log_path, destination)
    except OSError as exc:
        _log.warning(
            "failed to preserve candidate test log skill=%s version=%s slot=%s error=%s",
            env.skill_name,
            version,
            slot,
            exc,
        )
        return None
    return destination


def _resolve_sync_tool_result(result: Any) -> Any:
    if not isawaitable(result):
        return result
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(result)
    close = getattr(result, "close", None)
    if callable(close):
        close()
    raise RuntimeError("async skill tool returned awaitable inside an active event loop")


def _env_type() -> str:
    return str(os.getenv("ENV_TYPE", "prod") or "prod").strip().lower()


def _default_webspace_id() -> str:
    from adaos.services.yjs.webspace import default_webspace_id

    return default_webspace_id()


def _payload_webspace_id(payload: Mapping[str, Any] | None) -> str:
    if isinstance(payload, Mapping):
        token = str(payload.get("webspace_id") or "").strip()
        if token:
            return token
    return _default_webspace_id()


def _payload_scenario_id(payload: Mapping[str, Any] | None) -> str:
    if not isinstance(payload, Mapping):
        return ""
    meta = payload.get("_meta")
    meta_map = meta if isinstance(meta, Mapping) else {}
    for source in (payload, meta_map):
        for key in ("scenario_id", "current_scenario", "home_scenario"):
            token = str(source.get(key) or "").strip()
            if token:
                return token
    return ""


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in {"1", "true", "yes", "on", "write", "mutate"}


def _distributions_satisfy_requirements(
    distributions: Iterable[importlib_metadata.Distribution],
    args: Iterable[str],
) -> bool:
    """Return true only when a distribution set satisfies the requested graph."""

    installed: dict[str, tuple[Version, importlib_metadata.Distribution]] = {}
    try:
        for distribution in distributions:
            name = str(distribution.metadata.get("Name") or "").strip()
            if not name:
                continue
            try:
                installed[canonicalize_name(name)] = (Version(str(distribution.version or "0")), distribution)
            except InvalidVersion:
                return False
    except Exception:
        return False

    verified: set[tuple[str, tuple[str, ...]]] = set()

    def _marker_applies(requirement: Requirement, extras: set[str] | None = None) -> bool:
        if requirement.marker is None:
            return True
        values = extras or {""}
        try:
            return any(requirement.marker.evaluate({"extra": extra}) for extra in values)
        except Exception:
            return False

    def _satisfied(requirement: Requirement, *, parent_extras: set[str] | None = None) -> bool:
        if not _marker_applies(requirement, parent_extras):
            return True
        if requirement.url:
            return False
        name = canonicalize_name(requirement.name)
        installed_entry = installed.get(name)
        if installed_entry is None:
            return False
        version, distribution = installed_entry
        if requirement.specifier and version not in requirement.specifier:
            return False
        extras = {str(extra).strip() for extra in requirement.extras if str(extra).strip()}
        key = (name, tuple(sorted(extras)))
        if key in verified:
            return True
        verified.add(key)
        for raw_dependency in distribution.requires or []:
            try:
                dependency = Requirement(raw_dependency)
            except InvalidRequirement:
                return False
            if not _satisfied(dependency, parent_extras=extras):
                return False
        return True

    checked = 0
    for raw in args:
        token = str(raw or "").strip()
        if not token or token.startswith("-"):
            return False
        try:
            requirement = Requirement(token)
        except InvalidRequirement:
            return False
        if not _marker_applies(requirement):
            continue
        checked += 1
        if not _satisfied(requirement):
            return False
    return checked > 0


def _vendor_satisfies_requirements(vendor_dir: Path, args: Iterable[str]) -> bool:
    """Return true only when the requested dependency graph is present in the vendor."""

    if not vendor_dir.is_dir():
        return False
    try:
        distributions = importlib_metadata.distributions(path=[str(vendor_dir)])
    except Exception:
        return False
    return _distributions_satisfy_requirements(distributions, args)


def _plain_requirements_file_specs(path: Path) -> list[str] | None:
    """Return a bounded list of plain PEP 508 requirements when possible.

    Requirements files with includes or installer options intentionally fall
    back to pip.  The common generated lock used by service skills contains
    only exact/bounded requirements and can therefore be verified against an
    existing digest bucket without downloading the full closure again.
    """

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    specs: list[str] = []
    for raw in lines:
        token = raw.strip()
        if not token or token.startswith("#"):
            continue
        if token.startswith("-") or token.endswith("\\"):
            return None
        try:
            Requirement(token)
        except InvalidRequirement:
            return None
        specs.append(token)
    return specs or None


def _environment_satisfies_requirements(args: Iterable[str]) -> bool:
    """Check the active shared interpreter without invoking an installer."""

    try:
        distributions = importlib_metadata.distributions()
    except Exception:
        return False
    return _distributions_satisfy_requirements(distributions, args)


def _dev_tool_requires_caller_thread(tool_spec: Mapping[str, Any] | None) -> bool:
    """Keep thread-affine UI/Yjs state on the CLI one-shot caller thread."""

    if str(os.getenv("ADAOS_DEV_TOOL_EXECUTION_MODE") or "").strip().lower() != "oneshot":
        return False
    spec = _mapping_or_empty(tool_spec)
    side_effects = str(
        spec.get("side_effects")
        or spec.get("sideEffects")
        or _mapping_or_empty(spec.get("yjs_governance") or spec.get("yjs")).get("side_effects")
        or ""
    ).strip().lower()
    return side_effects == "ui_navigation"


def _mapping_or_empty(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _is_runtime_migration_transient_deactivation(value: Mapping[str, Any] | None) -> bool:
    payload = _mapping_or_empty(value)
    reason = str(payload.get("reason") or "").strip()
    return bool(payload.get("deactivated")) and bool(payload.get("transient")) and reason == "runtime_migration_in_progress"


def _is_explicit_reinstall_deactivation(value: Mapping[str, Any] | None) -> bool:
    """Return whether an explicit deployment install may replace the stopped runtime.

    Project removal deliberately leaves a deactivation marker so discovery and
    boot cannot resurrect the skill.  A later governed project deployment is
    the authority that may prepare the same semantic version again (including
    a different immutable package digest) and clear that marker on commit.
    Quarantine/failure markers remain fail-closed.
    """

    payload = _mapping_or_empty(value)
    return (
        bool(payload.get("deactivated"))
        and not bool(payload.get("transient"))
        and str(payload.get("reason") or "").strip() == "project_deployment_removed"
        and str(payload.get("source") or "").strip() == "project_deployment"
        and str(payload.get("status") or "").strip() == "removed"
    )


def _is_newer_quarantine_recovery(
    value: Mapping[str, Any] | None,
    target_version: str,
) -> bool:
    """Admit preparation of a strictly newer version without clearing quarantine."""

    payload = _mapping_or_empty(value)
    if not bool(payload.get("deactivated")) or bool(payload.get("transient")):
        return False
    failed_version = str(payload.get("version") or "").strip()
    candidate = str(target_version or "").strip()
    if not failed_version or not candidate:
        return False
    try:
        return Version(candidate) > Version(failed_version)
    except InvalidVersion:
        return False


def _deactivation_applies_to_runtime(
    value: Mapping[str, Any] | None,
    *,
    version: str,
    slot: str | None = None,
) -> bool:
    """Return whether a blocking marker targets this runtime selection."""

    payload = _mapping_or_empty(value)
    if not bool(payload.get("deactivated")):
        return False
    marker_version = str(payload.get("version") or "").strip()
    marker_slot = str(payload.get("slot") or "").strip().upper()
    selected_version = str(version or "").strip()
    selected_slot = str(slot or "").strip().upper()
    if marker_version and marker_version != selected_version:
        return False
    if marker_slot and selected_slot and marker_slot != selected_slot:
        return False
    return True


def _skill_tool_yjs_governance(tool_spec: Mapping[str, Any] | None) -> dict[str, Any]:
    spec = _mapping_or_empty(tool_spec)
    governance = dict(_mapping_or_empty(spec.get("yjs_governance") or spec.get("yjs")))
    side_effects = (
        governance.get("side_effects")
        or spec.get("side_effects")
        or spec.get("sideEffects")
        or spec.get("effects")
        or spec.get("effect")
        or ""
    )
    if side_effects:
        governance["side_effects"] = str(side_effects).strip().lower()
    if "read_only" not in governance:
        governance["read_only"] = bool(spec.get("read_only") or spec.get("readonly"))
    return governance


def _skill_tool_yjs_root_names(tool_spec: Mapping[str, Any] | None) -> list[str]:
    governance = _skill_tool_yjs_governance(tool_spec)
    raw = governance.get("root_names") or governance.get("roots") or []
    if not isinstance(raw, (list, tuple)):
        return []
    roots: list[str] = []
    for item in raw:
        token = str(item or "").strip()
        if token and token not in roots:
            roots.append(token)
    return roots


def _skill_tool_yjs_read_only(tool: str, payload: Mapping[str, Any] | None, tool_spec: Mapping[str, Any] | None) -> bool:
    body = payload if isinstance(payload, Mapping) else {}
    governance = _skill_tool_yjs_governance(tool_spec)
    side_effects = str(governance.get("side_effects") or "").strip().lower()
    declared_read_only = bool(governance.get("read_only")) or side_effects in {
        "none",
        "read",
        "read-only",
        "read_only",
        "readonly",
    }
    mutating_keys = governance.get("mutating_payload_keys")
    if not isinstance(mutating_keys, (list, tuple)):
        mutating_keys = ("project", "write", "mutate", "apply")
    if declared_read_only:
        return not any(_truthy(body.get(str(key))) for key in mutating_keys)

    # Backward-compatible diagnostic convention for existing resolved manifests
    # that predate explicit side_effects metadata.
    token = str(tool or "").strip().lower()
    if token in {"get_snapshot", "snapshot", "status", "diagnostics"} or token.startswith(("get_", "list_", "read_", "inspect_")):
        return not any(_truthy(body.get(key)) for key in ("project", "write", "mutate", "apply"))
    return False


def _admit_skill_tool_yjs_work(
    name: str,
    tool: str,
    payload: Mapping[str, Any] | None,
    tool_spec: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        from adaos.services.yjs.owner_guard import admit_skill_tool

        return admit_skill_tool(
            skill_name=name,
            tool=tool,
            payload=payload,
            read_only=_skill_tool_yjs_read_only(tool, payload, tool_spec),
            root_names=_skill_tool_yjs_root_names(tool_spec),
        )
    except Exception:
        _log.debug("failed to apply YJS owner guard for skill=%s tool=%s", name, tool, exc_info=True)
        return {"allowed": True, "governed": False, "reason": "owner_guard_unavailable"}


def _resolve_runtime_tool_name(requested_tool: str | tuple[str, ...] | None, default_tool: str | None,
                               tools: Mapping[str, Any], *, snapshot_alias: bool = True) -> str:
    if isinstance(requested_tool, tuple):
        if not requested_tool or any(not isinstance(item, str) or not item for item in requested_tool):
            raise ValueError("Provide at least one named package entry point")
        # Select once from this exact slot. An execution error never invokes the next entry.
        return next((item for item in requested_tool if item in tools), requested_tool[0])
    target_tool = str(requested_tool or default_tool or "").strip()
    if target_tool in tools:
        return target_tool
    fallback_tool = str(default_tool or "").strip()
    if snapshot_alias and target_tool == "get_snapshot" and fallback_tool and fallback_tool in tools:
        return fallback_tool
    return target_tool


def _skill_tool_yjs_denied_result(
    *,
    name: str,
    tool: str,
    payload: Mapping[str, Any] | None,
    admission: Mapping[str, Any],
) -> dict[str, Any]:
    retry_after_s = max(0.0, float(admission.get("retry_after_s") or 0.0))
    reason = str(admission.get("reason") or "owner_quarantined").strip() or "owner_quarantined"
    webspace_id = str(admission.get("webspace_id") or _payload_webspace_id(payload)).strip() or "default"
    scenario_id = str(admission.get("scenario_id") or _payload_scenario_id(payload)).strip()
    owner = str(admission.get("owner") or f"skill:{name}").strip()
    target_node_id = ""
    if isinstance(payload, Mapping):
        target_node_id = str(payload.get("target_node_id") or "").strip()
    return {
        "ok": False,
        "degraded": True,
        "unavailable": True,
        "source": "yjs_owner_guard",
        "error": "skill_owner_quarantined",
        "reason": reason,
        "retryable": True,
        "retry_after_s": retry_after_s,
        "webspace_id": webspace_id,
        "scenario_id": scenario_id or None,
        "owner": owner,
        "tool": f"{name}:{tool}",
        "target_node_id": target_node_id or None,
        "quarantine": admission.get("quarantine") if isinstance(admission.get("quarantine"), Mapping) else None,
        "summary": {
            "value": "quarantined",
            "status": "degraded",
            "label": "Skill owner quarantined",
            "description": reason,
            "selected_node_id": target_node_id or None,
        },
    }


def _skill_quarantine_event(
    *,
    name: str,
    tool: str,
    payload: Mapping[str, Any] | None,
    admission: Mapping[str, Any],
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    webspace_id = str(admission.get("webspace_id") or _payload_webspace_id(payload)).strip() or "default"
    scenario_id = str(admission.get("scenario_id") or _payload_scenario_id(payload)).strip()
    owner = str(admission.get("owner") or f"skill:{name}").strip()
    reason = str(admission.get("reason") or "owner_quarantined").strip() or "owner_quarantined"
    retry_after_s = max(0.0, float(admission.get("retry_after_s") or 0.0))
    quarantine = admission.get("quarantine") if isinstance(admission.get("quarantine"), Mapping) else {}
    target_node_id = ""
    if isinstance(payload, Mapping):
        target_node_id = str(payload.get("target_node_id") or "").strip()
    return {
        "event": "skill.quarantine",
        "schema": "adaos.skill_quarantine.v1",
        "ts": now,
        "updated_at": time.time(),
        "skill": name,
        "owner": owner,
        "blocked_tool": tool,
        "webspace_id": webspace_id,
        "scenario_id": scenario_id or None,
        "target_node_id": target_node_id or None,
        "reason": reason,
        "retry_after_s": retry_after_s,
        "ttl_s": retry_after_s,
        "policy_state": str(admission.get("policy_state") or quarantine.get("policy_state") or "block").strip() or "block",
        "trigger": str(quarantine.get("trigger") or "").strip() or None,
        "path": str(quarantine.get("path") or "").strip() or None,
        "source": str(quarantine.get("source") or "").strip() or None,
        "channel": str(quarantine.get("channel") or "").strip() or None,
        "quarantine_until": float(quarantine.get("quarantine_until") or 0.0) or None,
    }


def _append_skill_quarantine_log(skill_memory_path: Path, event: Mapping[str, Any]) -> None:
    try:
        base = Path(skill_memory_path)
        if base.name == "skill_env.json" and base.parent.name == "db":
            base = base.parent.parent
        elif base.suffix:
            base = base.parent
        log_dir = base / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / "quarantine.jsonl"
        payload = dict(event)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)[:32768] + "\n")
        try:
            from adaos.services.builder.repair import BuilderRepairService

            BuilderRepairService(state_dir=base).report(
                project_id=str(event.get("scenario_id") or event.get("skill") or "unknown"),
                signal_type="quarantine",
                summary=(
                    f"Skill {event.get('skill')} tool {event.get('blocked_tool')} was quarantined: "
                    f"{event.get('reason')}"
                ),
                source_refs=[{"type": "skill_quarantine", **dict(event)}],
                context={
                    "artifact_id": event.get("skill"),
                    "component": event.get("blocked_tool"),
                    "route": event.get("channel"),
                },
                design_time_fixable=True,
            )
        except Exception:
            _log.debug("failed to route skill quarantine to Builder repair", exc_info=True)
    except Exception:
        _log.debug("failed to append skill quarantine log skill_memory=%s", skill_memory_path, exc_info=True)


def _quarantine_hook_tool_name(tools: Mapping[str, Any], blocked_tool: str) -> str | None:
    if str(blocked_tool or "").strip() in {"onQuarantine", "on_quarantine"}:
        return None
    for candidate in ("onQuarantine", "on_quarantine"):
        if candidate in tools:
            return candidate
    return None


def _quarantine_hook_timeout(tool_spec: Mapping[str, Any]) -> float:
    raw = tool_spec.get("timeout_seconds")
    try:
        if raw is not None:
            return max(0.5, min(10.0, float(raw)))
    except Exception:
        pass
    try:
        return max(0.5, min(10.0, float(os.getenv("ADAOS_YJS_OWNER_QUARANTINE_HOOK_TIMEOUT_S") or "5")))
    except Exception:
        return 5.0


def _invoke_skill_quarantine_hook(
    *,
    ctx: AgentContext,
    name: str,
    tools: Mapping[str, Any],
    blocked_tool: str,
    skill_dir: Path,
    skill_env_path: Path,
    skill_memory_path: Path,
    secrets_path: Path,
    extra_paths: list[Path],
    event: Mapping[str, Any],
    admission: Mapping[str, Any],
) -> dict[str, Any]:
    hook_name = _quarantine_hook_tool_name(tools, blocked_tool)
    if not hook_name:
        return {"called": False, "reason": "hook_not_declared"}
    hook_spec = tools.get(hook_name)
    if not isinstance(hook_spec, Mapping):
        return {"called": False, "reason": "hook_spec_invalid"}
    module = hook_spec.get("module")
    attr = hook_spec.get("callable") or hook_name
    hook_payload = {
        "event": dict(event),
        "ttl_s": event.get("ttl_s"),
        "retry_after_s": event.get("retry_after_s"),
        "reason": event.get("reason"),
        "blocked_tool": blocked_tool,
        "skill": name,
        "webspace_id": event.get("webspace_id"),
        "owner": event.get("owner"),
        "quarantine": admission.get("quarantine") if isinstance(admission.get("quarantine"), Mapping) else None,
    }
    previous = ctx.skill_ctx.get()
    prev_env = os.environ.get("ADAOS_SKILL_ENV_PATH")
    prev_memory = os.environ.get("ADAOS_SKILL_MEMORY_PATH")
    prev_state = os.environ.get("ADAOS_SKILL_STATE_DIR")
    prev_secrets = ctx.secrets
    timeout_s = _quarantine_hook_timeout(hook_spec)

    def _call_hook() -> Any:
        with use_ctx(ctx):
            return execute_tool(
                skill_dir,
                module=module,
                attr=attr,
                payload=hook_payload,
                extra_paths=extra_paths,
            )

    try:
        if not ctx.skill_ctx.set(name, skill_dir):
            return {"called": False, "reason": "skill_context_unavailable"}
        ctx.secrets = SecretsService(SkillSecretsBackend(secrets_path), ctx.caps)
        os.environ["ADAOS_SKILL_ENV_PATH"] = str(skill_env_path)
        os.environ["ADAOS_SKILL_MEMORY_PATH"] = str(skill_memory_path)
        os.environ["ADAOS_SKILL_STATE_DIR"] = str(skill_env_path.parent.parent / "state")

        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
        from contextvars import copy_context

        pool = ThreadPoolExecutor(max_workers=1)
        try:
            ctxvars = copy_context()
            future = pool.submit(lambda: ctxvars.run(_call_hook))
            try:
                result = future.result(timeout=timeout_s)
            except FuturesTimeoutError as exc:
                future.cancel()
                pool.shutdown(wait=False, cancel_futures=True)
                pool = None
                raise TimeoutError(f"quarantine hook '{hook_name}' timed out after {timeout_s} seconds") from exc
        finally:
            if pool is not None:
                pool.shutdown(wait=True)
        return {"called": True, "ok": True, "hook": hook_name, "result": result}
    except Exception as exc:
        _log.warning("skill quarantine hook failed skill=%s hook=%s: %s", name, hook_name, exc)
        return {"called": True, "ok": False, "hook": hook_name, "error": str(exc)}
    finally:
        ctx.secrets = prev_secrets
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, Path(previous.path))
        if prev_env is None:
            os.environ.pop("ADAOS_SKILL_ENV_PATH", None)
        else:
            os.environ["ADAOS_SKILL_ENV_PATH"] = prev_env
        if prev_memory is None:
            os.environ.pop("ADAOS_SKILL_MEMORY_PATH", None)
        else:
            os.environ["ADAOS_SKILL_MEMORY_PATH"] = prev_memory
        if prev_state is None:
            os.environ.pop("ADAOS_SKILL_STATE_DIR", None)
        else:
            os.environ["ADAOS_SKILL_STATE_DIR"] = prev_state


@dataclass(slots=True)
class RuntimeInstallResult:
    name: str
    version: str
    slot: str
    resolved_manifest: Path
    tests: Dict[str, TestResult]
    data_migration: Dict[str, Any] | None = None
    lifecycle: Dict[str, Any] | None = None


class SkillCoreCompatibilityError(RuntimeError):
    """Raised when a skill manifest requires a newer AdaOS core runtime."""


class SkillDependencyIsolationError(RuntimeError):
    """Raised when a skill dependency declaration violates runtime isolation policy."""


@dataclass(slots=True, frozen=True)
class PolicyDefaults:
    timeout_seconds: float
    retry_count: int
    telemetry_enabled: bool
    sandbox_memory_mb: int | None = None
    sandbox_cpu_seconds: float | None = None


class SkillManager:
    def __init__(
        self,
        *,
        git: GitClient,  # Deprecated. TODO Move to ctx
        paths: PathProvider,  # Deprecated. TODO Move to ctx
        caps: Capabilities,
        settings: Settings | None = None,
        registry: SkillRegistry = None,
        repo: SkillRepository | None = None,  # Deprecated. TODO Move to ctx
        bus: EventBus | None = None,
    ):
        self.reg = registry
        self.bus = bus
        self.caps = caps
        self.settings = settings
        self.ctx: AgentContext = get_ctx()

    def list_installed(self) -> list[SkillRecord]:
        self.caps.require("core", "skills.manage")
        return self.ctx.skills_repo.list()

    def list_present(self) -> list[SkillMeta]:
        self.caps.require("core", "skills.manage")
        self.ctx.skills_repo.ensure()
        return self.ctx.skills_repo.list()

    def get(self, skill_id: str) -> Optional[SkillMeta]:
        return self.ctx.skills_repo.get(skill_id)

    def ensure_standalone_mutation_allowed(self, name: str, *, operation: str) -> None:
        from adaos.services.project_deployment.materialization import (
            ensure_standalone_component_mutation_allowed,
        )

        ensure_standalone_component_mutation_allowed(
            self.ctx,
            f"skill:{str(name or '').strip()}",
            operation=operation,
        )

    def sync(self, *, force: bool | None = None) -> None:
        self.caps.require("core", "skills.manage", "net.git")
        self.ctx.skills_repo.ensure()
        root = self.ctx.paths.workspace_dir()
        effective_force = (_env_type() != "dev") if force is None else bool(force)
        if effective_force:
            stash_ref = self.ctx.git.stash_push(
                str(root),
                "adaos:auto-stash forced skill sync",
                include_untracked=True,
            )
            _log.warning(
                "forced skill sync requested env_type=%s repo=%s stash=%s",
                _env_type(),
                str(root),
                str(stash_ref or "-"),
            )

        from adaos.services.workspace_sync import sync_workspace_sparse_to_registry

        result = sync_workspace_sparse_to_registry(self.ctx)
        if not bool(result.get("ok")):
            errors = "; ".join(str(item) for item in (result.get("errors") or []) if str(item).strip())
            detail = str(result.get("error") or errors or "workspace synchronization failed")
            raise RuntimeError(detail)
        names = [str(name) for name in (result.get("skills") or []) if str(name).strip()]
        for name in names:
            skill_dir = self.ctx.paths.skills_dir() / name
            if not skill_dir.exists():
                continue
            try:
                publish_skill_assets_from_webui(name, skill_dir=skill_dir, ctx=self.ctx)
            except Exception:
                _log.debug("failed to publish browser assets after skill sync skill=%s", name, exc_info=True)
        emit(
            self.bus,
            "skill.sync",
            {"count": len(names), "workspace_sync": result},
            "skill.mgr",
        )

    def install(
        self,
        name: str,
        pin: str | None = None,
        validate: bool = True,
        strict: bool = True,
        probe_tools: bool = False,
        safe: bool = False,
    ) -> tuple[SkillMeta, Optional[object]]:
        """
        Возвращает (meta, report|None). При strict и ошибках валидации можно выбрасывать исключение.
        """
        self.caps.require("core", "skills.manage")
        name = name.strip()
        if not _name_re.match(name):
            raise ValueError("invalid skill name")
        self.ensure_standalone_mutation_allowed(name, operation="skill install")
        test_mode = os.getenv("ADAOS_TESTING") == "1"
        if not test_mode:
            resolver = getattr(self.ctx.skills_repo, "resolve_install_name", None)
            if callable(resolver):
                name = str(resolver(name)).strip() or name

        # 1) регистрируем (идемпотентно)
        self.reg.register(name, pin=pin)
        # 2) в тестах/без .git — только реестр
        if test_mode:
            return f"installed: {name} (registry-only{' test-mode' if test_mode else ''})"
        # 3) при безопасной установке проверяем, что рабочее дерево чисто под skills/*
        root = self.ctx.paths.workspace_dir()
        if safe and (root / ".git").exists():
            ensure_clean(self.ctx.git, str(root), ["skills"])
        # 4) mono-only установка через репозиторий (sparse-add + pull)
        meta = self.ctx.skills_repo.install(name, branch=None)
        if not validate:
            return meta, None
        report = SkillValidationService(self.ctx).validate(meta.id.value, strict=strict, probe_tools=probe_tools)
        if strict and not report.ok:
            # опционально можно откатывать установку:
            # self.ctx.skills_repo.uninstall(meta.id.value)
            # и/или пробрасывать исключение
            return meta, report

        return meta, report  # return f"installed: {name}"

    def validate_skill(
        self,
        name: str,
        *,
        strict: bool = True,
        probe_tools: bool = False,
        source: str = "workspace",  # "dev" | "workspace" | "installed" (строка для простоты)
        path: Path | None = None,  # явный путь имеет приоритет
    ) -> ValidationReport:
        """Run validation for a skill via the service layer."""

        self.caps.require("core", "skills.manage")
        ctx: AgentContext = self.ctx
        previous = ctx.skill_ctx.get()
        try:
            svc = SkillValidationService(ctx)

            if path is None:
                # собираем резолвер из путей контекста
                resolver = SkillPathResolver(
                    dev_root=ctx.paths.dev_skills_dir(),
                    workspace_root=ctx.paths.skills_workspace_dir(),
                )
                root_path = resolver.resolve(name, space=source)  # FileNotFoundError bubbling up -> handled by caller
            else:
                root_path = Path(path).resolve()

            report = svc.validate_path(
                root_path,
                name=name,
                strict=strict,
                probe_tools=probe_tools,
            )
        finally:
            if previous is None:
                ctx.skill_ctx.clear()
            else:
                ctx.skill_ctx.set(previous.name, Path(previous.path))
        return report

    def run_skill_tests(
        self,
        name: str,
        *,
        source: str = "workspace",  # "dev" | "workspace" | "installed"
        path: Path | None = None,  # явный путь имеет приоритет
    ) -> Dict[str, TestResult]:
        """Execute runtime tests without preparing a new slot.
        Location-agnostic via resolver: dev/workspace/installed or explicit path.
        NOTE: semantics unchanged — tests rely on installed versions/slots.
        """

        # 1) resolve skill_dir via explicit path or resolver (space)
        if path is not None:
            skill_dir = Path(path).resolve()
            if not skill_dir.exists() or not skill_dir.is_dir():
                raise FileNotFoundError(f"skill path not found or not a directory: {skill_dir}")
        else:
            from .resolver import SkillPathResolver

            resolver = SkillPathResolver(
                dev_root=self.ctx.paths.dev_skills_dir(),
                workspace_root=self.ctx.paths.skills_workspace_dir(),
            )
            skill_dir = resolver.resolve(name, space=source if source in ("dev", "workspace") else "workspace")

        # 2) Runtime store lives under `<skills_root>/.runtime/<skill>/v<major>.<minor>/data/...`,
        # i.e. next to the sources but not inside the git-tracked skill folder.
        env = SkillRuntimeEnvironment(skills_root=skill_dir.parent, skill_name=name)
        version = env.resolve_active_version()
        package_dir = getattr(self.ctx.paths, "package_dir", None)
        if callable(package_dir):
            package_dir = package_dir()
        package_root = Path(package_dir).resolve().parent if package_dir else None

        interpreter: Path | None = None
        python_paths: list[str] = []
        skill_source = skill_dir
        skill_env_path: Path | None = None

        if not version:
            raise RuntimeError("no versions installed")

        env.prepare_version(version)
        current_link = env.ensure_current_link(version)
        metadata = env.read_version_metadata(version)
        active_slot = env.read_active_slot(version)
        slot_paths = env.build_slot_paths(version, active_slot)
        slot_meta = metadata.get("slots", {}).get(active_slot, {})
        manifest_override = slot_meta.get("resolved_manifest") if isinstance(slot_meta, dict) else None
        manifest_path = Path(manifest_override or slot_paths.resolved_manifest)
        if not manifest_path.exists():
            for candidate in env.iter_slot_paths(version):
                candidate_meta = metadata.get("slots", {}).get(candidate.slot, {})
                override = candidate_meta.get("resolved_manifest") if isinstance(candidate_meta, dict) else None
                candidate_manifest = Path(override or candidate.resolved_manifest)
                if candidate_manifest.exists():
                    slot_paths = candidate
                    manifest_path = candidate_manifest
                    break

        if not manifest_path.exists():
            raise RuntimeError("no prepared slot with resolved manifest; install the skill first")

        log_path = slot_paths.logs_dir / "tests.manual.log"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            manifest = {}

        runtime_info = manifest.get("runtime", {}) if isinstance(manifest, dict) else {}
        if not isinstance(runtime_info, Mapping):
            runtime_info = {}
        interpreter_value = runtime_info.get("interpreter")
        if isinstance(interpreter_value, str) and interpreter_value.strip():
            interpreter = Path(interpreter_value)
        python_paths.extend([str(p) for p in runtime_info.get("python_paths", []) if p])

        source_override = manifest.get("source") if isinstance(manifest, dict) else None
        if isinstance(source_override, str) and source_override.strip():
            skill_source = Path(source_override)
        else:
            candidate_source = slot_paths.src_dir / "skills" / name
            skill_source = candidate_source if candidate_source.exists() else slot_paths.src_dir

        skill_env_raw = runtime_info.get("skill_env")
        if isinstance(skill_env_raw, str) and skill_env_raw.strip():
            skill_env_path = Path(skill_env_raw)
        if not skill_env_path:
            skill_env_path = slot_paths.skill_env_path

        if package_root:
            python_paths.append(str(package_root))

        python_paths.insert(0, str(skill_dir))
        try:
            dev_dir = self.ctx.paths.dev_dir()
            python_paths.insert(0, str(dev_dir))
        except Exception:
            pass

        results = run_skill_tests(
            skill_source,
            log_path=log_path,
            interpreter=interpreter,
            python_paths=python_paths,
            skill_env_path=skill_env_path,
            skill_name=name,
            skill_version=version,
            slot_current_dir=current_link,
        )
        for test_name, result in list(results.items()):
            if result and result.status in ("error", "failed"):
                detail = f"{result.detail} (log: {log_path})" if result.detail else f"log: {log_path}"
                results[test_name] = replace(result, detail=detail)
        return results

    # ------------------------------------------------------------------
    # Runtime update helpers (workspace/dev, used by DEBUG flows and LLM-assisted workflows)
    # ------------------------------------------------------------------

    def runtime_update(
        self,
        name: str,
        *,
        space: str = "workspace",
        path: Path | None = None,
        notify_unchanged: bool = True,
    ) -> Dict[str, Any]:
        """
        Synchronise an existing runtime slot with latest sources and tool
        declarations from the corresponding workspace or DEV skill folder.

        This is intentionally lightweight: it does not change versions,
        slots or install dependencies – it only propagates changed source
        files and extends ``resolved.manifest.json`` with tools defined in
        ``skill.yaml`` that are missing from the active slot manifest.
        """
        space_normalized = (space or "workspace").strip().lower()
        if space_normalized not in ("workspace", "dev"):
            raise ValueError("space must be 'workspace' or 'dev'")

        # Resolve skill directory and runtime environment depending on space.
        if space_normalized == "dev":
            skill_dir, source_kind = self._resolve_runtime_update_source(
                name,
                space=space_normalized,
                path=path,
            )
            status = self.dev_runtime_status(name)
            env = self._runtime_env_dev(name)
        else:
            skill_dir, source_kind = self._resolve_runtime_update_source(
                name,
                space=space_normalized,
                path=path,
            )
            status = self.runtime_status(name)
            env = self._runtime_env(name)

        if not skill_dir.exists():
            return {
                "ok": False,
                "reason": "skill_dir_missing",
                "skill": name,
                "space": space_normalized,
                "source": source_kind,
                "source_path": str(skill_dir),
            }

        version = status.get("version")
        active_slot = status.get("active_slot")
        resolved_manifest = status.get("resolved_manifest")
        if not version or not resolved_manifest:
            return {"ok": False, "reason": "no_active_runtime", "skill": name, "space": space_normalized}

        try:
            current_link = env.ensure_current_link(version)
        except Exception as exc:
            return {
                "ok": False,
                "reason": "ensure_current_failed",
                "skill": name,
                "space": space_normalized,
                "error": str(exc),
            }

        runtime_skill_root = current_link / "src" / "skills" / name
        if not runtime_skill_root.exists():
            return {
                "ok": False,
                "reason": "runtime_src_missing",
                "skill": name,
                "space": space_normalized,
                "path": str(runtime_skill_root),
            }

        # 1) Sync source files (py/json/yaml/md) from workspace/DEV into runtime slot.
        changed_files = self._runtime_sync_sources(
            skill_dir,
            runtime_skill_root,
            force=(source_kind == "repo_workspace"),
        )

        # 2) Sync tool declarations into resolved.manifest.json from skill.yaml.
        manifest_path = Path(resolved_manifest)
        tools_added: list[str] = []
        if manifest_path.exists():
            try:
                tools_added = self._runtime_sync_manifest_tools(name, manifest_path, skill_dir)
                tools_added.extend(
                    self._runtime_sync_manifest_tools_from_handlers(
                        manifest_path=manifest_path,
                        handlers_main=skill_dir / "handlers" / "main.py",
                    )
                )
            except Exception as exc:
                # Do not treat manifest sync as fatal for runtime_update; report in payload.
                return {
                    "ok": False,
                    "reason": "manifest_sync_failed",
                    "skill": name,
                    "space": space_normalized,
                    "error": str(exc),
                }

        payload = {
            "ok": True,
            "skill": name,
            "space": space_normalized,
            "version": version,
            "slot": active_slot,
            "source": source_kind,
            "source_path": str(skill_dir),
            "files": changed_files,
            "tools_added": tools_added,
        }

        payload["changed"] = bool(changed_files or tools_added)
        if not payload["changed"] and not notify_unchanged:
            return payload

        # Keep local node capacity in sync so UI layers (e.g. web desktop)
        # can discover skills/apps from node.yaml even when only runtime_update
        # is used (e.g. `adaos setup update`).
        try:
            install_skill_in_capacity(name, str(version), active=True, dev=(space_normalized == "dev"))
            try:
                from adaos.services.node_config import load_config
                from adaos.services.capacity import get_local_capacity
                from adaos.services.registry.subnet_directory import get_directory

                conf = load_config()
                if conf.role == "hub":
                    cap = get_local_capacity()
                    get_directory().repo.replace_skill_capacity(conf.node_id, cap.get("skills") or [])
            except Exception:
                pass
        except Exception:
            pass

        try:
            emit(
                self.bus,
                "dev.skill.runtime.updated",
                payload,
                actor="skill.manager",
            )
        except Exception:
            # Best-effort: event emission must not break update.
            pass

        return payload

    def _resolve_runtime_update_source(
        self,
        name: str,
        *,
        space: str,
        path: Path | None = None,
    ) -> tuple[Path, str]:
        if path is not None:
            return Path(path).resolve(), "explicit"

        if space == "dev":
            root = self.ctx.paths.dev_skills_dir()
            root = root() if callable(root) else root
            return (Path(root) / name).resolve(), "dev"

        root = self.ctx.paths.skills_workspace_dir()
        root = root() if callable(root) else root
        workspace_skill = (Path(root) / name).resolve()
        if workspace_skill.exists():
            return workspace_skill, "workspace"

        repo_skill = self._repo_workspace_skill_dir(name)
        if repo_skill is not None:
            return repo_skill, "repo_workspace"
        return workspace_skill, "workspace"

    def _repo_workspace_skill_dir(self, name: str) -> Path | None:
        try:
            repo_root_attr = getattr(self.ctx.paths, "repo_root", None)
            repo_root = repo_root_attr() if callable(repo_root_attr) else repo_root_attr
            if not repo_root:
                return None
            candidate = Path(repo_root).expanduser().resolve() / ".adaos" / "workspace" / "skills" / name
            if candidate.exists():
                return candidate
        except Exception:
            return None
        return None

    def _runtime_sync_sources(self, source_root: Path, runtime_root: Path, *, force: bool = False) -> list[str]:
        """
        Copy changed source files from ``source_root`` into ``runtime_root``.

        Only *.py, *.json, *.yml, *.yaml, *.md are considered; auxiliary
        folders such as .git, __pycache__, .runtime are skipped.
        """
        exts = {".py", ".json", ".yml", ".yaml", ".md"}
        changed: list[str] = []
        if not source_root.exists() or not runtime_root.exists():
            return changed

        skip_dirs = {".git", "__pycache__", ".runtime"}

        for src in source_root.rglob("*"):
            if not src.is_file():
                continue
            if src.suffix.lower() not in exts:
                continue
            if any(part in skip_dirs for part in src.parts):
                continue
            rel = src.relative_to(source_root)
            dst = runtime_root / rel
            try:
                if dst.exists() and not force:
                    src_stat = src.stat()
                    dst_stat = dst.stat()
                    same_size = int(src_stat.st_size) == int(dst_stat.st_size)
                    newer_source = float(src_stat.st_mtime) > float(dst_stat.st_mtime)
                    if same_size and not newer_source:
                        try:
                            if src.read_bytes() == dst.read_bytes():
                                continue
                        except OSError:
                            pass
                    elif not newer_source:
                        continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                changed.append(rel.as_posix())
            except OSError:
                continue
        return changed

    def _runtime_sync_manifest_tools(
        self,
        name: str,
        manifest_path: Path,
        skill_dir: Path,
    ) -> list[str]:
        """
        Extend the active slot manifest's ``tools`` section with any tools
        defined in ``skill.yaml`` that are not yet present.
        """
        if not manifest_path.exists():
            return []

        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        tools = data.get("tools") or {}
        if not isinstance(tools, dict):
            tools = {}
        policy = data.get("policy") or {}
        default_timeout = float(policy.get("timeout_seconds") or 30.0)
        default_retries = int(policy.get("retry_count") or 1)

        # Use the first existing tool (if any) as template for permissions/secrets.
        template = next(iter(tools.values()), None)
        base_permissions = template.get("permissions") if isinstance(template, dict) else None
        base_secrets = template.get("secrets") if isinstance(template, dict) else []

        skill_yaml = skill_dir / "skill.yaml"
        if not skill_yaml.exists():
            return []
        manifest = yaml.safe_load(skill_yaml.read_text(encoding="utf-8")) or {}
        skill_tools = manifest.get("tools") or []
        if not isinstance(skill_tools, list):
            return []
        fallback_permissions = (
            manifest.get("permissions")
            or manifest.get("capabilities")
            or base_permissions
        )

        added: list[str] = []
        for entry in skill_tools:
            if not isinstance(entry, dict):
                continue
            tool_name = entry.get("name")
            if not tool_name:
                continue
            if tool_name in tools:
                existing = tools.get(tool_name)
                if isinstance(existing, dict):
                    changed = False
                    timeout_seconds = self._tool_timeout_seconds(entry, default_timeout)
                    if float(existing.get("timeout_seconds") or default_timeout) != timeout_seconds:
                        existing["timeout_seconds"] = timeout_seconds
                        changed = True
                    retries = entry.get("retries")
                    if retries is not None and existing.get("retries") != retries:
                        existing["retries"] = retries
                        changed = True
                    if "permissions" in entry and existing.get("permissions") != entry.get("permissions"):
                        existing["permissions"] = entry.get("permissions")
                        changed = True
                    elif not existing.get("permissions") and fallback_permissions:
                        existing["permissions"] = fallback_permissions
                        changed = True
                    for meta_key in (
                        "side_effects",
                        "durable_replay",
                        "continuation_max_ttl_seconds",
                        "read_only",
                        "yjs_governance",
                        "approval_scope",
                        "application_access",
                    ):
                        if meta_key in entry and existing.get(meta_key) != entry.get(meta_key):
                            existing[meta_key] = entry.get(meta_key)
                            changed = True
                        elif meta_key == 'continuation_max_ttl_seconds' and meta_key not in entry and meta_key in existing:
                            del existing[meta_key]
                            changed = True
                    if changed:
                        added.append(tool_name)
                continue
            raw_entry = entry.get("entry") or ""
            if ":" not in raw_entry:
                continue
            module, attr = raw_entry.split(":", 1)
            input_schema = entry.get("input_schema") or {}
            output_schema = entry.get("output_schema") or {}
            tools[tool_name] = {
                "name": tool_name,
                "module": module,
                "callable": attr,
                "timeout_seconds": self._tool_timeout_seconds(entry, default_timeout),
                "retries": default_retries,
                "schema": {
                    "input": input_schema,
                    "output": output_schema,
                },
                "permissions": entry.get("permissions") or fallback_permissions,
                "secrets": base_secrets,
            }
            for meta_key in (
                "side_effects",
                "durable_replay",
                "continuation_max_ttl_seconds",
                "read_only",
                "yjs_governance",
                "approval_scope",
                "application_access",
            ):
                if meta_key in entry:
                    tools[tool_name][meta_key] = entry.get(meta_key)
            added.append(tool_name)

        if added:
            data["tools"] = tools
            tmp = manifest_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, manifest_path)

        return added

    @staticmethod
    def _discover_tools_from_handlers(handlers_main: Path) -> list[tuple[str, str]]:
        """
        Discover ``@tool``-decorated handlers in ``handlers/main.py``.

        Returns list of (tool_name, func_name). Best-effort: parse/read errors yield empty list.
        """
        try:
            source = handlers_main.read_text(encoding="utf-8")
        except OSError:
            return []
        try:
            tree = ast.parse(source, filename=str(handlers_main))
        except SyntaxError:
            return []

        discovered: list[tuple[str, str]] = []
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            func_name = node.name
            for dec in node.decorator_list:
                # Match @tool("name") or @tool(name="..."), and bare @tool.
                tool_name: str | None = None
                if isinstance(dec, ast.Call):
                    target = dec.func
                    is_tool = False
                    if isinstance(target, ast.Name) and target.id == "tool":
                        is_tool = True
                    elif isinstance(target, ast.Attribute) and target.attr == "tool":
                        is_tool = True
                    if not is_tool:
                        continue
                    if dec.args:
                        arg = dec.args[0]
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            tool_name = arg.value
                    if not tool_name:
                        for kw in dec.keywords or []:
                            if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                                tool_name = kw.value.value
                                break
                elif isinstance(dec, ast.Name) and dec.id == "tool":
                    tool_name = func_name
                if tool_name:
                    discovered.append((tool_name, func_name))
        return discovered

    def _runtime_sync_manifest_tools_from_handlers(
        self,
        *,
        manifest_path: Path,
        handlers_main: Path,
    ) -> list[str]:
        """
        Extend ``resolved.manifest.json`` tools using ``@tool`` decorators from handlers.

        Keeps runtime manifests up-to-date during local DEBUG sync without writing back
        into the git-tracked workspace skill sources.
        """
        if not manifest_path.exists():
            return []

        discovered = self._discover_tools_from_handlers(handlers_main)
        if not discovered:
            return []

        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        tools = data.get("tools") or {}
        if not isinstance(tools, dict):
            tools = {}
        policy = data.get("policy") or {}
        default_timeout = float(policy.get("timeout_seconds") or 30.0)
        default_retries = int(policy.get("retry_count") or 1)

        template = next(iter(tools.values()), None)
        base_permissions = template.get("permissions") if isinstance(template, dict) else None
        base_secrets = template.get("secrets") if isinstance(template, dict) else []

        added: list[str] = []
        for tool_name, func_name in discovered:
            if not tool_name or tool_name in tools:
                continue
            tools[tool_name] = {
                "name": tool_name,
                "module": "handlers.main",
                "callable": func_name,
                "timeout_seconds": default_timeout,
                "retries": default_retries,
                "schema": {
                    "input": {"type": "object", "properties": {}},
                    "output": {"type": "object", "properties": {}},
                },
                "permissions": base_permissions,
                "secrets": base_secrets,
            }
            added.append(tool_name)

        if added:
            data["tools"] = tools
            tmp = manifest_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, manifest_path)

        return added

    # ------------------------------------------------------------------
    # Workspace helpers for dev/runtime sync
    # ------------------------------------------------------------------
    def sync_skill_yaml_tools_from_handlers(self, name: str, *, space: str = "workspace") -> dict[str, Any]:
        """
        Ensure that ``skill.yaml.tools`` contains entries for all ``@tool``
        decorators defined in the skill handlers.

        This is a best-effort helper used during DEBUG runtime sync to keep
        manifests and runtime slots aligned while iterating on workspace
        skills. It only appends missing tools with generic schemas and never
        removes or rewrites existing entries.
        """
        space_normalized = (space or "workspace").strip().lower()
        if space_normalized not in ("workspace", "dev"):
            raise ValueError("space must be 'workspace' or 'dev'")

        ctx = self.ctx
        if space_normalized == "dev":
            root = ctx.paths.dev_skills_dir()
        else:
            root = ctx.paths.skills_workspace_dir()
        root = root() if callable(root) else root
        skill_dir = Path(root) / name
        skill_yaml = skill_dir / "skill.yaml"
        handlers_main = skill_dir / "handlers" / "main.py"
        if not handlers_main.exists():
            return {"ok": False, "reason": "handlers_missing", "skill": name, "space": space_normalized}
        try:
            source = handlers_main.read_text(encoding="utf-8")
        except OSError as exc:
            return {
                "ok": False,
                "reason": "read_handlers_failed",
                "skill": name,
                "space": space_normalized,
                "error": str(exc),
            }

        try:
            tree = ast.parse(source, filename=str(handlers_main))
        except SyntaxError as exc:
            return {
                "ok": False,
                "reason": "parse_failed",
                "skill": name,
                "space": space_normalized,
                "error": str(exc),
            }

        discovered: list[tuple[str, str]] = []

        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            func_name = node.name
            for dec in node.decorator_list:
                # Match @tool("name") or @tool(name="...").
                tool_name: str | None = None
                if isinstance(dec, ast.Call):
                    target = dec.func
                    is_tool = False
                    if isinstance(target, ast.Name) and target.id == "tool":
                        is_tool = True
                    elif isinstance(target, ast.Attribute) and target.attr == "tool":
                        is_tool = True
                    if not is_tool:
                        continue
                    if dec.args:
                        arg = dec.args[0]
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            tool_name = arg.value
                    if not tool_name:
                        for kw in dec.keywords or []:
                            if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                                tool_name = kw.value.value
                                break
                elif isinstance(dec, ast.Name) and dec.id == "tool":
                    tool_name = func_name
                if tool_name:
                    discovered.append((tool_name, func_name))

        if not discovered:
            return {"ok": True, "skill": name, "space": space_normalized, "tools_added": []}

        manifest: dict[str, Any] = {}
        if skill_yaml.exists():
            try:
                raw = yaml.safe_load(skill_yaml.read_text(encoding="utf-8")) or {}
                if isinstance(raw, dict):
                    manifest = raw
            except Exception:
                manifest = {}

        tools = manifest.get("tools") or []
        if not isinstance(tools, list):
            tools = []
        existing = {entry.get("name") for entry in tools if isinstance(entry, dict)}

        added_entries: list[dict[str, Any]] = []
        for tool_name, func_name in discovered:
            if tool_name in existing:
                continue
            entry = {
                "name": tool_name,
                "description": f"Auto-generated from handlers.main:{func_name}",
                "entry": f"handlers.main:{func_name}",
                "input_schema": {"type": "object", "properties": {}},
                "output_schema": {"type": "object", "properties": {}},
            }
            tools.append(entry)
            existing.add(tool_name)
            added_entries.append(entry)

        if added_entries:
            manifest["tools"] = tools
            try:
                skill_yaml.write_text(yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True), encoding="utf-8")
            except Exception:
                return {
                    "ok": False,
                    "reason": "write_skill_yaml_failed",
                    "skill": name,
                    "space": space_normalized,
                    "tools_added": [e["name"] for e in added_entries],
                }

        return {
            "ok": True,
            "skill": name,
            "space": space_normalized,
            "tools_added": [e["name"] for e in added_entries],
        }

    def uninstall(self, name: str, *, safe: bool = False, force: bool = False) -> None:
        self.caps.require("core", "skills.manage", "net.git")
        name = name.strip()
        if not _name_re.match(name):
            raise ValueError("invalid skill name")
        self.ensure_standalone_mutation_allowed(name, operation="skill uninstall")
        # если записи нет — считаем idempotent
        rec = self.reg.get(name)
        if not rec:
            return f"uninstalled: {name} (not found)"
        self.reg.unregister(name)
        root = self.ctx.paths.workspace_dir()
        # в тестах/без .git — только реестр, без git операций
        test_mode = os.getenv("ADAOS_TESTING") == "1"
        if test_mode or not (root / ".git").exists():
            suffix = " test-mode" if test_mode else ""
            return f"uninstalled: {name} (registry-only{suffix})"
        names = [r.name for r in self.reg.list()]
        prefixed = [f"skills/{n}" for n in names]
        if force:
            stash_ref = self.ctx.git.stash_push(
                str(root),
                f"adaos:auto-stash forced skill uninstall {name}",
                include_untracked=True,
            )
            _log.warning(
                "forced skill uninstall requested skill=%s repo=%s stash=%s",
                name,
                str(root),
                str(stash_ref or "-"),
            )
        elif safe:
            # Безопасный режим: проверяем отсутствие незакоммиченных изменений под управляемыми путями.
            ensure_clean(self.ctx.git, str(root), prefixed)
        self.ctx.git.sparse_init(str(root), cone=False)
        if prefixed:
            self.ctx.git.sparse_set(str(root), prefixed, no_cone=True)
        if safe and not force:
            # В безопасном режиме обновляем workspace, чтобы поддерево навыков соответствовало удалённому репо.
            self.ctx.git.pull(str(root))
        remove_error: Exception | None = None
        try:
            remove_tree(
                str(root / "skills" / name),
                fs=self.ctx.paths.ctx.fs if hasattr(self.ctx.paths, "ctx") else get_ctx().fs,
            )
        except PermissionError as exc:
            remove_error = exc
        self.cleanup_runtime(name, purge_data=True)
        if remove_error is not None:
            raise RuntimeError(f"не удалось удалить рабочую копию навыка '{name}'. Закройте файлы под " f"путем {(root / 'skills' / name)} и повторите попытку.") from remove_error
        emit(self.bus, "skill.uninstalled", {"id": name}, "skill.mgr")
        try:
            uninstall_skill_from_capacity(name)
            try:
                from adaos.services.node_config import load_config
                from adaos.services.capacity import get_local_capacity
                from adaos.services.registry.subnet_directory import get_directory
                conf = load_config()
                if conf.role == "hub":
                    cap = get_local_capacity()
                    get_directory().repo.replace_skill_capacity(conf.node_id, cap.get("skills") or [])
            except Exception:
                pass
        except Exception:
            pass

    def push(
        self,
        name: str,
        message: str,
        *,
        signoff: bool = False,
        bump: bool = True,
        publish_private_models: bool = False,
        maintenance_project: str | None = None,
    ) -> str:
        self.caps.require("core", "skills.manage", "git.write", "net.git")
        root = self.ctx.paths.workspace_dir()
        try:
            from adaos.services.git.availability import get_git_availability

            av = get_git_availability(base_dir=self.ctx.settings.base_dir)
            if not av.enabled:
                raise RuntimeError("Git is disabled/unavailable on this node. Run `adaos git enable` when git is installed.")
        except ImportError:
            pass
        if not (root / ".git").exists():
            raise RuntimeError("Skills repo is not initialized. Run `adaos skill sync` once.")

        sub = name.strip()
        if maintenance_project:
            assert_workspace_component_maintenance_owned(
                root,
                kind="skill",
                artifact_id=sub,
                project_id=maintenance_project,
            )
        else:
            assert_workspace_component_mutable(root, kind="skill", artifact_id=sub)
        subpath = f"skills/{sub}"
        self._ensure_skill_subpath_materialized(root, sub)
        try:
            from adaos.services.skill.validation import validate_webui_file_contract

            webui_issues = validate_webui_file_contract(root / "skills" / sub, skill_name=sub)
        except Exception as exc:
            raise RuntimeError(f"skill webui contract validation failed: {exc}") from exc
        webui_errors = [issue for issue in webui_issues if issue.level == "error"]
        if webui_errors:
            preview = "; ".join(
                f"{issue.code}: {issue.message} ({issue.where})"
                for issue in webui_errors[:5]
            )
            suffix = f"; +{len(webui_errors) - 5} more" if len(webui_errors) > 5 else ""
            raise ValueError(f"skill webui contract invalid: {preview}{suffix}")
        version = self._bump_skill_manifest_for_push(root / "skills" / sub) if bump else None
        upsert_workspace_registry_entry(root, "skills", root / "skills" / sub)
        self._push_declared_model_artifacts(
            root / "skills" / sub,
            skill_name=sub,
            publish_private=publish_private_models,
        )
        if version and getattr(self, "reg", None) is not None:
            try:
                self.reg.register(sub, active_version=version)
            except Exception:
                pass
        changed = sorted(
            {
                *self.ctx.git.changed_files(str(root), subpath=subpath),
                *self.ctx.git.changed_files(str(root), subpath="registry.json"),
            }
        )
        if not changed:
            return "nothing-to-push"
        bad = check_no_denied(changed)
        if bad:
            raise PermissionError(f"push denied: sensitive files matched: {', '.join(bad)}")
        # безопасно получаем автора
        if self.settings:
            author_name = self.settings.git_author_name
            author_email = self.settings.git_author_email
        else:
            # fallback, если кто-то создаст менеджер без settings
            try:
                ctx = get_ctx()
                author_name = ctx.settings.git_author_name
                author_email = ctx.settings.git_author_email
            except Exception:
                author_name, author_email = "AdaOS Bot", "bot@adaos.local"
        msg = sanitize_message(message)
        sha = self.ctx.git.commit_subpath(
            str(root),
            subpath=[subpath, "registry.json"],
            message=msg,
            author_name=author_name,
            author_email=author_email,
            signoff=signoff,
        )
        if sha != "nothing-to-commit":
            self.ctx.git.push(str(root))
        return sha

    def _root_client(self) -> RootHttpClient:
        settings = self.ctx.settings if getattr(self, "ctx", None) is not None else self.settings
        if settings is None:
            settings = get_ctx().settings
        client = RootHttpClient.from_settings(settings)
        try:
            from adaos.services.node_config import load_config

            cfg = load_config()
            base_url = str(getattr(cfg.root_settings, "base_url", "") or "").strip()
            if base_url:
                client.base_url = base_url
            ca_path = cfg.ca_cert_path()
            cert_path = cfg.hub_cert_path()
            key_path = cfg.hub_key_path()
            if ca_path.exists():
                verify_ctx = ssl.create_default_context()
                verify_ctx.load_verify_locations(cafile=str(ca_path))
                client.verify = verify_ctx
            if cert_path.exists() and key_path.exists():
                client.cert = (str(cert_path), str(key_path))
        except Exception:
            pass
        return client

    def _push_declared_model_artifacts(
        self,
        skill_dir: Path,
        *,
        skill_name: str,
        publish_private: bool = False,
    ) -> list[dict[str, Any]]:
        try:
            manifest = self._load_manifest(skill_dir)
        except FileNotFoundError:
            return []
        artifacts = declared_model_artifacts(manifest, skill_dir=skill_dir)
        if not artifacts:
            return []
        client: RootHttpClient | None = None
        pushed: list[dict[str, Any]] = []
        for artifact in artifacts:
            if artifact.private and not publish_private:
                pushed.append(
                    {
                        "key": artifact.key,
                        "artifact": artifact.artifact_name,
                        "private": True,
                        "skipped": True,
                        "reason": "private_model",
                    }
                )
                continue
            state = local_artifact_state(artifact)
            if state is None:
                raise FileNotFoundError(
                    f"model artifact '{artifact.key}' for skill '{skill_name}' is declared but source file is missing: "
                    f"{artifact.source_path or artifact.uri or artifact.artifact_name}"
                )
            if client is None:
                client = self._root_client()
            try:
                current = client.get_skill_model_manifest(name=skill_name, label="current")
            except RootHttpError as exc:
                if exc.status_code != 404:
                    raise
                current = {}
            manifest_payload = current.get("manifest") if isinstance(current.get("manifest"), Mapping) else current
            if (
                isinstance(manifest_payload, Mapping)
                and manifest_payload.get("sha256") == state.sha256
                and manifest_payload.get("artifact") == artifact.artifact_name
            ):
                pushed.append(
                    {
                        "key": artifact.key,
                        "artifact": artifact.artifact_name,
                        "sha256": state.sha256,
                        "size_bytes": state.size_bytes,
                        "skipped": True,
                    }
                )
                continue
            result = client.upload_skill_model_artifact(
                name=skill_name,
                artifact=artifact.artifact_name,
                file_path=state.path,
                sha256=state.sha256,
                size_bytes=state.size_bytes,
                metadata={
                    "key": artifact.key,
                    "capability": artifact.capability,
                    "dependency_profile": artifact.dependency_profile,
                    "install_path": str(artifact.install_path).replace("\\", "/"),
                },
            )
            pushed.append(
                {
                    "key": artifact.key,
                    "artifact": artifact.artifact_name,
                    "sha256": state.sha256,
                    "size_bytes": state.size_bytes,
                    "skipped": bool(result.get("skipped")),
                    "version_id": (result.get("manifest") or {}).get("version_id") if isinstance(result.get("manifest"), Mapping) else None,
                }
            )
        return pushed

    def _install_declared_model_artifacts(
        self,
        *,
        name: str,
        manifest: Mapping[str, Any],
        skill_dir: Path,
        slot: SkillSlotPaths,
    ) -> list[dict[str, Any]]:
        artifacts = declared_model_artifacts(manifest, skill_dir=skill_dir)
        if not artifacts:
            return []
        slot.data_root.mkdir(parents=True, exist_ok=True)
        client: RootHttpClient | None = None
        installed: list[dict[str, Any]] = []
        for artifact in artifacts:
            state = local_artifact_state(artifact)
            if state is not None:
                installed.append(
                    install_local_artifact(
                        state,
                        data_root=slot.data_root,
                        provenance={"source_path": str(state.path)},
                    )
                )
                continue
            if client is None:
                client = self._root_client()
            remote = client.get_skill_model_manifest(name=name, label="current")
            manifest_payload = remote.get("manifest") if isinstance(remote.get("manifest"), Mapping) else remote
            if not isinstance(manifest_payload, Mapping):
                raise RuntimeError(f"root did not return model manifest for skill '{name}'")
            expected_sha = str(manifest_payload.get("sha256") or artifact.expected_sha256 or "").strip()
            if not expected_sha:
                raise RuntimeError(f"model artifact '{artifact.key}' has no checksum in root manifest")
            expected_size_raw = manifest_payload.get("size_bytes") or artifact.expected_size_bytes
            expected_size = int(expected_size_raw) if expected_size_raw not in (None, "") else None
            tmp = slot.tmp_dir / "models" / f"{artifact.artifact_name}.download"
            tmp.parent.mkdir(parents=True, exist_ok=True)
            try:
                client.download_skill_model_artifact(
                    name=name,
                    artifact=artifact.artifact_name,
                    dest_path=tmp,
                    label="current",
                )
                installed.append(
                    install_downloaded_artifact(
                        artifact,
                        data_root=slot.data_root,
                        downloaded_path=tmp,
                        expected_sha256=expected_sha,
                        expected_size_bytes=expected_size,
                        provenance={
                            "root_version_id": manifest_payload.get("version_id"),
                            "label": "current",
                        },
                    )
                )
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass
        return installed

    def _ensure_skill_subpath_materialized(self, root: Path, name: str) -> None:
        skill_dir = root / "skills" / name
        has_manifest = any((skill_dir / item).exists() for item in _SKILL_MANIFEST_NAMES)
        try:
            self.ctx.git.sparse_add(str(root), f"skills/{name}")
        except Exception:
            return
        if has_manifest:
            return
        try:
            self.ctx.git.pull(str(root))
        except Exception:
            pass
        try:
            wait_for_materialized(skill_dir, files=_SKILL_MANIFEST_NAMES, attempts=5, delay=0.1)
        except FileNotFoundError:
            _log.error(
                "skill rejected: required declaration is missing path=%s required=skill.yaml",
                str(skill_dir),
            )
            if not skill_dir.exists():
                raise FileNotFoundError(
                    f"skill '{name}' is not materialized in workspace sparse checkout"
                ) from None
            raise FileNotFoundError(f"skill '{name}' has no skill.yaml declaration") from None

    def _bump_skill_manifest_for_push(self, skill_dir: Path) -> str | None:
        skill_yaml = skill_dir / "skill.yaml"
        if not skill_yaml.exists():
            return None
        try:
            payload = yaml.safe_load(skill_yaml.read_text(encoding="utf-8")) or {}
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        existing = payload.get("version")
        existing_version = existing if isinstance(existing, str) and existing.strip() else None
        effective_bump = effective_skill_bump(
            payload,
            "patch",
            has_data_migration_file=(skill_dir / RESERVED_DATA_MIGRATION_FILE).is_file(),
        )
        payload["version"] = bump_version(existing_version, bump_index(effective_bump))
        payload["updated_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        self._stamp_core_compatibility_for_push(payload)
        write_component_version_atomically(
            skill_yaml,
            payload,
            previous_version=existing_version,
            next_version=str(payload["version"]),
        )
        return str(payload.get("version") or "")

    def _stamp_core_compatibility_for_push(self, manifest: dict[str, Any]) -> None:
        compatibility = manifest.get("compatibility")
        compat_payload = dict(compatibility) if isinstance(compatibility, Mapping) else {}
        core = compat_payload.get("adaos_core")
        core_payload = dict(core) if isinstance(core, Mapping) else {}
        snapshot = self._current_core_compatibility_snapshot()
        core_payload.update(
            {
                "min_version": snapshot.get("version") or "",
                "recorded_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                "source": "skill_push",
            }
        )
        if snapshot.get("commit"):
            core_payload["min_commit"] = snapshot["commit"]
        if snapshot.get("short_commit"):
            core_payload["min_short_commit"] = snapshot["short_commit"]
        if snapshot.get("build_date"):
            core_payload["build_date"] = snapshot["build_date"]
        compat_payload["adaos_core"] = core_payload
        manifest["compatibility"] = compat_payload

    def _current_core_compatibility_snapshot(self) -> dict[str, str]:
        repo_root = self._current_core_repo_root()
        commit = str(BUILD_INFO.git_commit or "").strip()
        if not commit and repo_root is not None:
            commit = self._git_text(repo_root, "rev-parse", "HEAD")
        short_commit = commit[:8]
        if not short_commit and repo_root is not None:
            short_commit = self._git_text(repo_root, "rev-parse", "--short", "HEAD")
        return {
            "version": str(BUILD_INFO.version or "").strip(),
            "build_date": str(BUILD_INFO.build_date or "").strip(),
            "commit": commit,
            "short_commit": short_commit,
        }

    def _current_core_repo_root(self) -> Path | None:
        candidates: list[Path] = []
        slot_repo = str(os.getenv("ADAOS_SLOT_REPO_ROOT") or "").strip()
        if slot_repo:
            candidates.append(Path(slot_repo).expanduser())
        base_dir = str(os.getenv("ADAOS_BASE_DIR") or "").strip()
        active_slot = str(os.getenv("ADAOS_ACTIVE_CORE_SLOT") or "").strip().upper()
        if base_dir and active_slot in {"A", "B"}:
            candidates.append(
                Path(base_dir).expanduser()
                / "state"
                / "core_slots"
                / "slots"
                / active_slot
                / "repo"
            )
        repo_root = str(os.getenv("ADAOS_REPO_ROOT") or "").strip()
        if repo_root:
            candidates.append(Path(repo_root).expanduser())
        try:
            candidates.append(Path(__file__).resolve().parents[4])
        except Exception:
            pass
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except Exception:
                resolved = candidate
            if (resolved / ".git").exists():
                return resolved
        return candidates[0].resolve() if candidates else None

    def _git_text(self, repo_root: Path | None, *args: str) -> str:
        if repo_root is None:
            return ""
        try:
            completed = subprocess.run(
                ["git", "-C", str(repo_root), *args],
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
        except Exception:
            return ""
        return (completed.stdout or "").strip()

    def _ensure_core_compatible(self, manifest: Mapping[str, Any], *, skill_name: str, stage: str) -> None:
        requirement = self._core_compatibility_requirement(manifest)
        if not requirement:
            return
        required_version = str(requirement.get("min_version") or "").strip()
        required_commit = str(requirement.get("min_commit") or "").strip()
        if not required_version and not required_commit:
            return
        current = self._current_core_compatibility_snapshot()
        if self._core_requirement_satisfied(
            required_version=required_version,
            required_commit=required_commit,
            current_version=current.get("version") or "",
            current_commit=current.get("commit") or "",
        ):
            return
        required_label = required_version or "unknown"
        current_label = current.get("version") or "unknown"
        required_short = str(requirement.get("min_short_commit") or required_commit[:12] or "").strip()
        current_short = str(current.get("short_commit") or current.get("commit", "")[:12] or "").strip()
        required_suffix = f" commit={required_short}" if required_short else ""
        current_suffix = f" commit={current_short}" if current_short else ""
        raise SkillCoreCompatibilityError(
            f"skill '{skill_name}' requires AdaOS core >= {required_label}{required_suffix}; "
            f"current core is {current_label}{current_suffix}. Update AdaOS core before skill {stage}."
        )

    def _core_compatibility_requirement(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        compatibility = manifest.get("compatibility")
        if not isinstance(compatibility, Mapping):
            return {}
        core = compatibility.get("adaos_core") or compatibility.get("core")
        return dict(core) if isinstance(core, Mapping) else {}

    def _core_requirement_satisfied(
        self,
        *,
        required_version: str,
        required_commit: str,
        current_version: str,
        current_commit: str,
    ) -> bool:
        if required_commit and current_commit:
            ancestry = self._current_core_contains_commit(required_commit, current_commit=current_commit)
            if ancestry is True:
                return True
            if ancestry is False and not required_version:
                return False
        if required_version:
            return self._version_at_least(current_version, required_version)
        return True

    def _current_core_contains_commit(self, required_commit: str, *, current_commit: str) -> bool | None:
        if required_commit == current_commit or current_commit.startswith(required_commit) or required_commit.startswith(current_commit):
            return True
        repo_root = self._current_core_repo_root()
        if repo_root is None:
            return None
        try:
            completed = subprocess.run(
                ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", required_commit, current_commit],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except Exception:
            return None
        if completed.returncode == 0:
            return True
        if completed.returncode == 1:
            return False
        return None

    def _version_at_least(self, current_version: str, required_version: str) -> bool:
        current = str(current_version or "").strip()
        required = str(required_version or "").strip()
        if not required:
            return True
        if not current:
            return False
        try:
            current_parsed = Version(current)
            required_parsed = Version(required)
        except InvalidVersion:
            return current == required
        if current_parsed.public == required_parsed.public and not (current_parsed.local and required_parsed.local):
            return True
        return current_parsed >= required_parsed

    # ------------------------------------------------------------------
    # Runtime lifecycle helpers
    # ------------------------------------------------------------------
    @_serialize_runtime_mutation()
    def prepare_runtime(
        self,
        name: str,
        *,
        path: Path | None = None,
        version_override: str | None = None,
        run_tests: bool = False,
        preferred_slot: str | None = None,
        allow_deactivated: bool = False,
        source_manifest_digest: str | None = None,
        package_digest: str | None = None,
        package_manifest_digest: str | None = None,
    ) -> RuntimeInstallResult:
        skills_root = self.ctx.paths.skills_dir()
        skill_dir = Path(path).resolve() if path is not None else (skills_root / name)
        if not skill_dir.exists():
            raise FileNotFoundError(f"skill '{name}' not found at {skill_dir}")

        manifest = self._load_manifest(skill_dir)
        self._ensure_core_compatible(manifest, skill_name=name, stage="prepare")
        version = version_override or str(manifest.get("version") or "0.0.0")

        env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name=name)
        deactivation = env.read_deactivation()
        newer_recovery = _is_newer_quarantine_recovery(deactivation, version)
        if (
            _deactivation_applies_to_runtime(deactivation, version=version)
            and not allow_deactivated
            and not newer_recovery
        ):
            reason = str(deactivation.get("reason") or "deactivated").strip() or "deactivated"
            raise RuntimeError(f"skill '{name}' is deactivated; runtime prepare skipped ({reason})")
        env.prepare_version(version)

        slot_name = preferred_slot or env.select_inactive_slot(version)
        slot = env.build_slot_paths(version, slot_name)

        # Ensure clean slot state before preparing runtime
        env.cleanup_slot(version, slot_name)
        env.prepare_version(version)
        slot = env.build_slot_paths(version, slot_name)

        try:
            staged_dir = self._stage_skill_sources(skill_dir, slot, **({'sealed_source': True} if package_digest else {}))
        except Exception:
            env.cleanup_slot(version, slot_name)
            raise

        try:
            interpreter, python_paths = self._prepare_runtime_environment(
                env=env,
                slot=slot,
                manifest=manifest,
                skill_dir=staged_dir,
            )
        except Exception:
            env.cleanup_slot(version, slot_name)
            raise
        defaults = self._policy_defaults()
        policy_overrides = self._policy_overrides()

        resolved = self._enrich_manifest(
            manifest=manifest,
            slot=slot,
            interpreter=interpreter,
            python_paths=python_paths,
            defaults=defaults,
            policy_overrides=policy_overrides,
            skill_dir=staged_dir,
        )
        self._write_resolved_manifest(slot, resolved)
        lifecycle = self._prepared_lifecycle_state()
        data_migration = self._prepare_bucket_data(
            env=env,
            slot=slot,
            resolved_manifest=resolved,
            skill_dir=staged_dir,
            python_paths=python_paths,
        )
        lifecycle["migrate"] = {"ok": True, "mode": str(data_migration.get("mode") or "shared")}
        model_artifacts = self._install_declared_model_artifacts(
            name=name,
            manifest=resolved,
            skill_dir=skill_dir,
            slot=slot,
        )
        if model_artifacts:
            lifecycle["models"] = {"ok": True, "artifacts": model_artifacts}

        tests: Dict[str, TestResult] = {}
        package_dir = getattr(self.ctx.paths, "package_dir", None)
        if callable(package_dir):
            package_dir = package_dir()
        package_root = None
        if package_dir:
            package_root = Path(package_dir).resolve().parent
        if run_tests:
            log_file = slot.logs_dir / "tests.log"
            extra_paths = list(python_paths)
            if package_root:
                extra_paths.append(str(package_root))
            tests = run_skill_tests(
                staged_dir,
                log_path=log_file,
                interpreter=interpreter,
                python_paths=extra_paths,
                skill_env_path=slot.skill_env_path,
                skill_name=name,
                skill_version=version,
                slot_current_dir=slot.root,
            )
            failed_tests = {
                test_name: {
                    "status": str(result.status or ""),
                    "detail": str(result.detail or ""),
                }
                for test_name, result in tests.items()
                if result.status != "passed"
            }
            if failed_tests:
                archived_log = _archive_failed_candidate_test_log(
                    env=env,
                    version=version,
                    slot=slot_name,
                    log_path=log_file,
                )
                if archived_log is not None:
                    for failure in failed_tests.values():
                        failure["log"] = str(archived_log)
                env.cleanup_slot(version, slot_name)
                raise RuntimeError(f"skill tests failed: {failed_tests}")
        lifecycle["healthcheck"] = {
            "ok": True,
            "stage": "prepare",
            "tests": {name: result.status for name, result in tests.items()},
        }

        if source_manifest_digest is None:
            source_manifest_digest = source_tree_digest(
                skill_dir,
                excluded_dirs=frozenset({".runtime"}),
            )
        metadata = env.read_version_metadata(version)
        slots_meta = metadata.setdefault("slots", {})
        slots_meta[slot_name] = {
            "version": version,
            "runtime_bucket": env.runtime_bucket(version),
            "resolved_manifest": str(slot.resolved_manifest),
            "source_manifest_digest": source_manifest_digest,
            "package_digest": package_digest,
            "package_manifest_digest": package_manifest_digest,
            "preparation_identity": _runtime_preparation_identity(),
            "installed_at": datetime.now(timezone.utc).isoformat(),
            "tests": {name: result.status for name, result in tests.items()},
            "data_migration": dict(data_migration),
            "lifecycle": dict(lifecycle),
        }
        metadata["version"] = version
        metadata["runtime_bucket"] = env.runtime_bucket(version)
        if data_migration.get("bucket_migration"):
            metadata["bucket_data_migration"] = dict(data_migration)
        history = metadata.setdefault("history", {})
        history["last_install_slot"] = slot_name
        history["last_install_version"] = version
        history["last_install_at"] = datetime.now(timezone.utc).isoformat()
        history["last_default_tool"] = resolved.get("default_tool")
        env.write_version_metadata(version, metadata)

        return RuntimeInstallResult(
            name=name,
            version=version,
            slot=slot_name,
            resolved_manifest=slot.resolved_manifest,
            tests=tests,
            data_migration=dict(data_migration),
            lifecycle=dict(lifecycle),
        )

    def active_runtime_source_manifest_digest(self, name: str) -> str | None:
        env = self._runtime_env(name)
        version = env.resolve_active_version()
        if not version:
            return None
        slot = env.read_active_slot(version)
        if not slot:
            return None
        metadata = env.read_version_metadata(version)
        slot_meta = metadata.get("slots", {}).get(slot, {})
        digest = str(slot_meta.get("source_manifest_digest") or "").strip()
        return digest or None

    def active_runtime_package_identity(self, name: str) -> dict[str, str | None]:
        env = self._runtime_env(name)
        version = str(env.resolve_active_version() or "").strip()
        slot = str(env.read_active_slot(version) or "").strip().upper() if version else ""
        metadata = env.read_version_metadata(version) if version else {}
        slot_meta = dict(metadata.get("slots", {}).get(slot, {}) or {})
        return {
            "version": version or None,
            "slot": slot or None,
            "package_digest": str(slot_meta.get("package_digest") or "").strip() or None,
            "package_manifest_digest": (
                str(slot_meta.get("package_manifest_digest") or "").strip() or None
            ),
            "source_manifest_digest": (
                str(slot_meta.get("source_manifest_digest") or "").strip() or None
            ),
        }

    def adopt_active_runtime_package_identity(
        self,
        name: str,
        *,
        package: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Adopt missing legacy slot provenance only after exact package rebuild.

        Older prepared slots did not persist PackageRef identity.  Copying the
        current Workspace lock into those records would turn mutable desired
        state into false installed evidence.  Rebuild the immutable package from
        the active slot instead. A newer builder policy may change archive
        digests; in that case verify the original archive and every payload
        manifest field, allowing only the policy digest to differ.
        """

        from adaos.domain.artifact_release import ArtifactPackageRef
        from adaos.services.artifact_pipeline.packages import build_artifact_package

        expected = ArtifactPackageRef.from_mapping(package)
        if expected.kind != "skill" or expected.artifact_id != name:
            raise ValueError("active runtime package identity does not match skill")
        env = self._runtime_env(name)
        version = str(env.resolve_active_version() or "").strip()
        slot = str(env.read_active_slot(version) or "").strip().upper() if version else ""
        if version != expected.version or slot not in {"A", "B"}:
            raise ValueError("active runtime version or slot does not match admitted package")

        metadata = env.read_version_metadata(version)
        slot_meta = dict(metadata.get("slots", {}).get(slot, {}) or {})
        existing = {
            "package_digest": str(slot_meta.get("package_digest") or "").strip(),
            "package_manifest_digest": str(
                slot_meta.get("package_manifest_digest") or ""
            ).strip(),
        }
        expected_identity = {
            "package_digest": expected.digest,
            "package_manifest_digest": expected.manifest_digest,
        }
        for field, value in existing.items():
            if value and value != expected_identity[field]:
                raise ValueError(f"active runtime {field} conflicts with admitted package")
        if existing == expected_identity and str(
            slot_meta.get("source_manifest_digest") or ""
        ).strip():
            return {
                "schema": "adaos.skill_runtime.provenance_adoption.v1",
                "ok": True,
                "adopted": False,
                "reason": "already_exact",
                "skill_id": name,
                "version": version,
                "slot": slot,
                **expected_identity,
                "source_manifest_digest": str(
                    slot_meta.get("source_manifest_digest") or ""
                ).strip(),
            }

        slot_paths = env.build_slot_paths(version, slot)
        source_root = slot_paths.src_dir / "skills" / name
        if not source_root.is_dir():
            raise ValueError("active runtime source is unavailable")
        rebuilt = build_artifact_package(
            source_root,
            kind="skill",
            source_ref=expected.source_ref,
        )
        policy_compatible_payload = False
        if (
            rebuilt.ref.digest != expected.digest
            or rebuilt.ref.manifest_digest != expected.manifest_digest
        ):
            if rebuilt.ref.build_policy_digest == expected.build_policy_digest:
                raise ValueError("active runtime bytes do not match admitted package")
            from adaos.services.artifact_pipeline.packages import (
                ContentAddressedPackageStore, package_manifests_content_equivalent,
            )
            original = ContentAddressedPackageStore(
                Path(self.ctx.paths.state_dir()) / "artifact_pipeline/packages"
            ).verify(expected.digest)
            policy_compatible_payload = (
                original.ref == expected
                and rebuilt.ref.build_policy_digest != expected.build_policy_digest
                and package_manifests_content_equivalent(original.package_manifest, rebuilt.package_manifest)
            )
            if not policy_compatible_payload:
                raise ValueError("active runtime bytes do not match admitted package")
        source_manifest_digest = source_tree_digest(
            source_root,
            excluded_dirs=frozenset({".runtime"}),
        )

        # Re-read after the potentially expensive rebuild so a concurrent slot
        # switch cannot receive provenance for the previous active bytes.
        if (
            str(env.resolve_active_version() or "").strip() != version
            or str(env.read_active_slot(version) or "").strip().upper() != slot
        ):
            raise ValueError("active runtime changed during provenance verification")
        metadata = env.read_version_metadata(version)
        slots_meta = metadata.setdefault("slots", {})
        current = dict(slots_meta.get(slot, {}) or {})
        for field, expected_value in expected_identity.items():
            current_value = str(current.get(field) or "").strip()
            if current_value and current_value != expected_value:
                raise ValueError(f"active runtime {field} changed during provenance verification")
            current[field] = expected_value
        # Legacy source digests describe the pre-staging source tree, while the
        # package is rebuilt from the normalized active slot. Preserve that
        # independently useful evidence when present; verified complete
        # payload identity above authorizes the provenance adoption.
        current_source_digest = str(current.get("source_manifest_digest") or "").strip()
        adopted_source_digest = current_source_digest or source_manifest_digest
        current["source_manifest_digest"] = adopted_source_digest
        current["provenance_adopted_at"] = datetime.now(timezone.utc).isoformat()
        slots_meta[slot] = current
        env.write_version_metadata(version, metadata)
        return {
            "schema": "adaos.skill_runtime.provenance_adoption.v1",
            "ok": True,
            "adopted": True,
            "reason": "verified_payload_across_build_policy" if policy_compatible_payload else "exact_package_rebuilt",
            "skill_id": name,
            "version": version,
            "slot": slot,
            **expected_identity,
            "source_manifest_digest": adopted_source_digest,
        }

    @_serialize_runtime_mutation()
    def activate_runtime(
        self,
        name: str,
        *,
        version: str | None = None,
        slot: str | None = None,
        source_manifest_digest: str | None = None,
        package_digest: str | None = None,
        package_manifest_digest: str | None = None,
        allow_prepare: bool = True,
    ) -> str:
        env = self._runtime_env(name)
        source_path: Path | None = None
        previous_active_version = env.resolve_active_version()
        previous_active_slot = env.read_active_slot(previous_active_version) if previous_active_version else None
        previous_deactivation = env.read_deactivation()
        source_version = ""
        try:
            candidate, _source_kind = self._resolve_runtime_update_source(name, space="workspace")
            if candidate.exists():
                source_path = candidate
                try:
                    source_manifest = self._load_manifest(source_path)
                except FileNotFoundError:
                    source_manifest = {}
                source_version = str(source_manifest.get("version") or "").strip()
        except Exception:
            source_path = None
            source_version = ""
        prepared_version = self._latest_prepared_version(env)
        if version:
            target_version = version
        elif source_version:
            target_version = source_version
        else:
            target_version = prepared_version or previous_active_version
        if not target_version:
            if source_path is None:
                raise RuntimeError("no installed versions")
            try:
                manifest = self._load_manifest(source_path)
            except FileNotFoundError:
                manifest = {}
            target_version = str(manifest.get("version") or "0.0.0")
        env.prepare_version(target_version)
        metadata = env.read_version_metadata(target_version)
        target_slot = slot or self._preferred_activation_slot(env, target_version, metadata)
        slot_paths = env.build_slot_paths(target_version, target_slot)
        slot_meta = metadata.get("slots", {}).get(target_slot, {})
        from adaos.services.applications.runtime_integrity import assert_managed_skill_activation

        assert_managed_skill_activation(self.ctx, name, package_digest or slot_meta.get("package_digest"))
        manifest_path = Path(slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest)
        target_manifest: dict[str, Any] = {}
        slot_version = self._prepared_slot_version(slot_meta=slot_meta, manifest_path=manifest_path)
        slot_source_root = slot_paths.src_dir / "skills" / name
        needs_prepare = not manifest_path.exists() or not slot_source_root.exists() or not any(slot_source_root.iterdir())
        if slot_version != str(target_version).strip():
            needs_prepare = True
        prepared_source_digest = str(slot_meta.get("source_manifest_digest") or "").strip()
        if source_manifest_digest is not None and source_manifest_digest != prepared_source_digest:
            needs_prepare = True
        prepared_package_digest = str(slot_meta.get("package_digest") or "").strip()
        if package_digest is not None and package_digest != prepared_package_digest:
            needs_prepare = True
        prepared_package_manifest_digest = str(
            slot_meta.get("package_manifest_digest") or ""
        ).strip()
        if (
            package_manifest_digest is not None
            and package_manifest_digest != prepared_package_manifest_digest
        ):
            needs_prepare = True
        if slot_meta.get("preparation_identity") != _runtime_preparation_identity():
            needs_prepare = True
        if (
            not needs_prepare
            and source_path is not None
            and source_version
            and source_version == str(target_version or "").strip()
            and slot_version != str(target_version or "").strip()
        ):
            needs_prepare = True
        if needs_prepare:
            if not allow_prepare or package_digest is not None or package_manifest_digest is not None:
                raise RuntimeError('exact_runtime_candidate_not_prepared; mutable Workspace fallback is forbidden')
            if slot is None:
                active_slot = env.read_active_slot(target_version)
                if target_slot == active_slot:
                    target_slot = env.select_inactive_slot(target_version)
                    slot_paths = env.build_slot_paths(target_version, target_slot)
                    slot_meta = metadata.get("slots", {}).get(target_slot, {})
                    manifest_path = Path(slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest)
            if source_path is None:
                raise RuntimeError(
                    f"slot {target_slot} of version {target_version} is not prepared; "
                    f"run 'adaos skill install {name} --slot={target_slot}' first"
                )
            try:
                self.prepare_runtime(
                    name,
                    path=source_path,
                    version_override=target_version,
                    run_tests=False,
                    preferred_slot=target_slot,
                    allow_deactivated=(
                        _is_runtime_migration_transient_deactivation(previous_deactivation)
                        or _is_explicit_reinstall_deactivation(previous_deactivation)
                    ),
                    source_manifest_digest=source_manifest_digest,
                    package_digest=package_digest,
                    package_manifest_digest=package_manifest_digest,
                )
            except SkillCoreCompatibilityError as exc:
                raise RuntimeError("skill_runtime_core_incompatible") from exc
            except SkillDependencyIsolationError as exc:
                raise RuntimeError("skill_runtime_dependency_isolation_failed") from exc
            except FileNotFoundError as exc:
                raise RuntimeError("skill_runtime_source_missing") from exc
            except TimeoutError as exc:
                raise RuntimeError("skill_runtime_prepare_timeout") from exc
            except RuntimeError as exc:
                message = str(exc).lower()
                if "not enough free disk space" in message:
                    code = "skill_runtime_dependency_disk_budget_failed"
                elif "failed to install" in message and "dependenc" in message:
                    code = "skill_runtime_dependency_install_failed"
                elif "deactivated" in message:
                    code = "skill_runtime_deactivated"
                else:
                    code = "skill_runtime_prepare_failed"
                raise RuntimeError(code) from exc
            except Exception as exc:
                raise RuntimeError("skill_runtime_prepare_failed") from exc
            metadata = env.read_version_metadata(target_version)
            slot_meta = metadata.get("slots", {}).get(target_slot, {})
            manifest_path = Path(slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest)
            if not manifest_path.exists():
                raise RuntimeError(f"slot {target_slot} of version {target_version} is not prepared")
        slot_source_root = slot_paths.src_dir / 'skills' / name
        if not allow_prepare or package_digest is not None:
            actual_version = str(self._load_manifest(slot_source_root).get('version') or '')
            if actual_version != str(target_version):
                raise RuntimeError('exact_runtime_source_version_incompatible')
        selected_package = str(slot_meta.get('package_digest') or '')
        prepared_package_manifest_digest = str(slot_meta.get("package_manifest_digest") or "").strip()
        verified_resource_package = None
        if selected_package:
            from adaos.services.artifact_pipeline.packages import (
                ContentAddressedPackageStore,
                build_artifact_package,
                package_manifests_content_equivalent,
            )
            packages = ContentAddressedPackageStore(Path(self.ctx.paths.state_dir()) / 'artifact_pipeline/packages')
            if not allow_prepare or packages.has(selected_package):
                verified = packages.verify(selected_package)
                rebuilt = build_artifact_package(slot_source_root, kind='skill', source_ref=verified.ref.source_ref)
                policy_changed = (
                    verified.ref.build_policy_digest != rebuilt.ref.build_policy_digest
                )
                payload_matches = package_manifests_content_equivalent(
                    verified.package_manifest,
                    rebuilt.package_manifest,
                )
                if (
                    verified.ref.artifact_id != name
                    or verified.ref.version != str(target_version)
                    or (prepared_package_manifest_digest
                        and verified.ref.manifest_digest != prepared_package_manifest_digest)
                    or (
                        rebuilt.ref.digest != selected_package
                        and not (policy_changed and payload_matches)
                    )
                ):
                    raise RuntimeError('exact_runtime_package_source_incompatible')
                # Only this already verified immutable package may prepare
                # the resolved local resource declaration binding.
                if prepared_package_manifest_digest == verified.ref.manifest_digest:
                    if manifest_path.resolve() != slot_paths.resolved_manifest.resolve():
                        raise RuntimeError('exact_runtime_resolved_manifest_incompatible')
                    verified_resource_package = verified
        assert_managed_skill_activation(self.ctx, name, selected_package or None)
        target_manifest = self._read_json_dict(manifest_path)
        self._ensure_core_compatible(target_manifest, skill_name=name, stage="activate")
        lifecycle = self._slot_lifecycle_state(metadata=metadata, slot=target_slot)
        persist_state = self._invoke_persist_before_switch(
            env=env,
            name=name,
            target_version=target_version,
            metadata=metadata,
        )
        lifecycle["persist"] = persist_state
        loaded_declarations = self._load_runtime_declarations(
            name,
            target_manifest,
            artifact_root=slot_source_root,
            **({"verified_package": verified_resource_package} if verified_resource_package is not None else {}),
        ) or {}
        resource_binding = loaded_declarations.get("resource_declaration_binding")
        if (resource_binding != target_manifest.get("resource_declaration_binding")
                or resource_binding is None and "resource_declaration_binding" in target_manifest):
            if resource_binding is not None:
                target_manifest["resource_declaration_binding"] = resource_binding
            else:
                target_manifest.pop("resource_declaration_binding", None)
            self._write_resolved_manifest(slot_paths, target_manifest)
        self._smoke_import(env=env, name=name, version=target_version, slot=target_slot)
        lifecycle["previous_dispose"] = self._invoke_dispose_before_switch(
            env=env,
            name=name,
            target_version=target_version,
            target_slot=target_slot,
            previous_active_version=previous_active_version,
            previous_active_slot=previous_active_slot,
        )
        lifecycle["legacy_state"] = self._adopt_legacy_skill_state(
            skill_name=name,
            target_state_dir=slot_paths.state_dir,
            marker_path=slot_paths.legacy_state_adoption_marker,
            refresh=True,
        )
        previous_healthcheck = lifecycle.get("healthcheck", {})
        self._mark_slot_activation_pending(env, target_version, target_slot, metadata, lifecycle)
        env.set_active_slot(target_version, target_slot)
        env.active_version_marker().write_text(target_version, encoding="utf-8")
        env.record_active_selection(
            target_version,
            target_slot,
            previous_version=previous_active_version,
            previous_slot=previous_active_slot,
        )
        if previous_deactivation and (
            str(previous_deactivation.get("version") or "").strip(),
            str(previous_deactivation.get("slot") or "").strip().upper(),
        ) != (target_version, target_slot):
            self._record_slot_quarantine(env=env, payload=previous_deactivation)
        env.clear_deactivation()
        try:
            after_activate = self._invoke_slot_lifecycle_hook(
                env=env,
                slot=slot_paths,
                resolved_manifest=target_manifest,
                hook_key="after_activate",
                payload={
                    "skill": name,
                    "version": target_version,
                    "slot": target_slot,
                    "state": "active",
                },
            )
            lifecycle["after_activate"] = after_activate
            rehydrate = self._invoke_slot_lifecycle_hook(
                env=env,
                slot=slot_paths,
                resolved_manifest=target_manifest,
                hook_key="rehydrate",
                payload={
                    "skill": name,
                    "version": target_version,
                    "slot": target_slot,
                    "state": "active",
                },
            )
            lifecycle["rehydrate"] = rehydrate
            lifecycle["healthcheck"] = {"ok": True, "stage": "activate"}
        except Exception as exc:
            lifecycle["healthcheck"] = {
                "ok": False,
                "stage": "activate",
                "error": str(exc),
            }
            shutdown_results = self._invoke_shutdown_hooks(
                env=env,
                slot=slot_paths,
                resolved_manifest=target_manifest,
                payload={
                    "skill": name,
                    "version": target_version,
                    "slot": target_slot,
                    "reason": "activation_rehydrate_failed",
                    "state": "deactivating",
                },
            )
            lifecycle.update(shutdown_results)
            lifecycle["rollback"] = self._restore_and_rehydrate_runtime_selection(
                env=env,
                previous_active_version=previous_active_version,
                previous_active_slot=previous_active_slot,
                previous_deactivation=previous_deactivation,
                reason="activation_rehydrate_failed",
            )
            self._retain_restored_slot_healthcheck(lifecycle, previous_healthcheck, target_version, target_slot)
            metadata.setdefault("slots", {}).setdefault(target_slot, {})["lifecycle"] = dict(lifecycle)
            history = metadata.setdefault("history", {})
            history["last_activation_error"] = str(exc)
            history["last_activation_error_at"] = datetime.now(timezone.utc).isoformat()
            env.write_version_metadata(target_version, metadata)
            raise RuntimeError(f"activation rehydrate failed: {exc}") from exc
        try:
            lifecycle["legacy_state_archive"] = self._archive_adopted_legacy_skill_state(
                skill_name=name,
                target_state_dir=slot_paths.state_dir,
                marker_path=slot_paths.legacy_state_adoption_marker,
            )
        except Exception as exc:
            _log.warning(
                "legacy skill state archive deferred skill=%s target=%s error=%s",
                name,
                slot_paths.state_dir,
                exc,
            )
            lifecycle["legacy_state_archive"] = {
                "ok": False,
                "skipped": True,
                "reason": "archive_deferred",
                "error": str(exc),
            }
        history = metadata.setdefault("history", {})
        history["last_active_slot"] = target_slot
        history["last_active_version"] = target_version
        history["last_active_at"] = datetime.now(timezone.utc).isoformat()
        history["last_activation_error"] = ""
        history["last_activation_error_at"] = ""
        target_slot_meta = metadata.setdefault("slots", {}).setdefault(target_slot, {})
        target_slot_meta.setdefault("version", target_version)
        target_slot_meta.setdefault("runtime_bucket", env.runtime_bucket(target_version))
        target_slot_meta.pop("quarantine", None)
        target_slot_meta["lifecycle"] = dict(lifecycle)
        env.write_version_metadata(target_version, metadata)
        self._prune_runtime_history(env=env, current_version=target_version, previous_version=previous_active_version)
        if getattr(self.ctx, "authority_state_dir", None) is not None:
            # A candidate-local runtime is not an installed node capability.
            return target_slot
        try:
            install_skill_in_capacity(name, target_version, active=True)
            try:
                from adaos.services.node_config import load_config
                from adaos.services.capacity import get_local_capacity
                from adaos.services.registry.subnet_directory import get_directory
                conf = load_config()
                if conf.role == "hub":
                    cap = get_local_capacity()
                    get_directory().repo.replace_skill_capacity(conf.node_id, cap.get("skills") or [])
            except Exception:
                pass
        except Exception:
            pass
        return target_slot

    @_serialize_runtime_mutation()
    def rollback_runtime(self, name: str) -> str:
        env = self._runtime_env(name)
        version = env.resolve_active_version()
        if not version:
            raise RuntimeError("no active version")
        env.prepare_version(version)
        current_slot = env.read_active_slot(version)
        metadata = env.read_version_metadata(version)
        restored_version, restored_slot = self._select_valid_rollback_runtime(
            env=env,
            name=name,
            current_version=version,
            current_slot=current_slot,
        )
        current_paths = env.build_slot_paths(version, current_slot)
        current_manifest = self._read_json_dict(current_paths.resolved_manifest)
        lifecycle = self._slot_lifecycle_state(metadata=metadata, slot=current_slot)
        lifecycle.update(
            self._invoke_shutdown_hooks(
                env=env,
                slot=current_paths,
                resolved_manifest=current_manifest,
                payload={
                    "skill": name,
                    "version": version,
                    "slot": current_slot,
                    "reason": "rollback",
                    "state": "deactivating",
                },
            )
        )
        metadata.setdefault("slots", {}).setdefault(current_slot, {})["lifecycle"] = dict(lifecycle)
        env.write_version_metadata(version, metadata)
        env.set_active_slot(restored_version, restored_slot)
        env.active_version_marker().write_text(restored_version, encoding="utf-8")
        env.record_active_selection(
            restored_version,
            restored_slot,
            previous_version=version,
            previous_slot=current_slot,
        )
        lifecycle["rollback"] = {
            "ok": True,
            "skipped": False,
            "restored_active_version": restored_version,
            "restored_active_slot": restored_slot,
        }
        restored_metadata = metadata if restored_version == version else env.read_version_metadata(restored_version)
        history = restored_metadata.setdefault("history", {})
        history["last_active_slot"] = restored_slot
        history["last_active_version"] = restored_version
        history["last_rollback_at"] = datetime.now(timezone.utc).isoformat()
        metadata.setdefault("slots", {}).setdefault(current_slot, {})["lifecycle"] = dict(lifecycle)
        if restored_version != version:
            env.write_version_metadata(version, metadata)
        env.write_version_metadata(restored_version, restored_metadata)
        try:
            install_skill_in_capacity(name, restored_version, active=True)
        except Exception:
            pass
        return restored_slot

    def restore_runtime_selection_exact(
        self,
        name: str,
        *,
        version: str,
        slot: str,
        previous_deactivation: Mapping[str, Any] | None = None,
        webspace_id: str | None = None,
        emit_activation: bool = False,
    ) -> dict[str, Any]:
        """Restore one known-good runtime selection after a failed candidate switch."""

        target_version = str(version or "").strip()
        target_slot = str(slot or "").strip().upper()
        if not target_version or target_slot not in {"A", "B"}:
            raise ValueError("exact runtime restore requires version and slot")
        env = self._runtime_env(name)
        selection = self._runtime_selection_evidence(
            env=env,
            name=name,
            version=target_version,
            slot=target_slot,
        )
        if not selection["valid"]:
            raise RuntimeError(
                "cannot restore invalid runtime selection "
                f"skill={name} version={target_version} slot={target_slot} reason={selection['reason']}"
            )
        result = self._restore_runtime_selection(
            env=env,
            previous_active_version=target_version,
            previous_active_slot=target_slot,
            previous_deactivation=previous_deactivation,
        )
        if not bool(result.get("ok")):
            raise RuntimeError(str(result.get("error") or "exact runtime restore failed"))
        restored_version = str(env.resolve_active_version() or "").strip()
        restored_slot = str(env.read_active_slot(restored_version) if restored_version else "").strip().upper()
        if (restored_version, restored_slot) != (target_version, target_slot):
            raise RuntimeError(
                "exact runtime restore did not converge: "
                f"expected={target_version}/{target_slot} actual={restored_version or '-'}/{restored_slot or '-'}"
            )
        try:
            install_skill_in_capacity(name, target_version, active=True)
        except Exception:
            pass
        restored_deactivated = bool(previous_deactivation and previous_deactivation.get("deactivated"))
        activation_emitted = False
        if emit_activation and not restored_deactivated and self.bus:
            emit(
                self.bus,
                "skills.activated",
                {
                    "skill_name": name,
                    "space": "default",
                    "webspace_id": webspace_id or _default_webspace_id(),
                    "defer_webspace_rebuild": False,
                    "reason": "runtime_candidate_rejected_fallback_restored",
                },
                "skill.mgr",
            )
            activation_emitted = True
        return {
            "ok": True,
            "restored_active_version": restored_version,
            "restored_active_slot": restored_slot,
            "restored_deactivated": restored_deactivated,
            "activation_emitted": activation_emitted,
        }

    @_serialize_runtime_mutation(dev=True)
    def dev_rollback_runtime(self, name: str) -> str:
        env = self._runtime_env_dev(name)
        version = env.resolve_active_version()
        if not version:
            raise RuntimeError("no active version")
        env.prepare_version(version)
        current_slot = env.read_active_slot(version)
        restored_version, restored_slot = self._select_valid_rollback_runtime(
            env=env,
            name=name,
            current_version=version,
            current_slot=current_slot,
        )
        env.set_active_slot(restored_version, restored_slot)
        env.active_version_marker().write_text(restored_version, encoding="utf-8")
        env.record_active_selection(
            restored_version,
            restored_slot,
            previous_version=version,
            previous_slot=current_slot,
        )
        restored_metadata = env.read_version_metadata(restored_version)
        history = restored_metadata.setdefault("history", {})
        history["last_active_slot"] = restored_slot
        history["last_active_version"] = restored_version
        history["last_rollback_at"] = datetime.now(timezone.utc).isoformat()
        env.write_version_metadata(restored_version, restored_metadata)
        return restored_slot

    def activate_for_space(
        self,
        name: str,
        *,
        space: str = "default",
        webspace_id: str | None = None,
        version: str | None = None,
        slot: str | None = None,
        allow_prepare: bool = True,
        source_manifest_digest: str | None = None,
        package_digest: str | None = None,
        package_manifest_digest: str | None = None,
        defer_webspace_rebuild: bool = False,
        emit_activation: bool = True,
        observation_source: str = "skill.manager",
        observation_policy: str | None = None,
        operation_id: str | None = None,
    ) -> str:
        """
        Convenience helper that routes activation to the appropriate runtime
        (default vs dev) and emits a unified skills.activated event.
        """
        bus_webspace = webspace_id or _default_webspace_id()
        policy = str(observation_policy or "").strip().lower() or (
            "project_inbox" if emit_activation else "diagnostic_only"
        )
        try:
            if space == "dev":
                target = self.activate_dev_runtime(name, version=version, slot=slot)
            else:
                pins = {key: value for key, value in dict(source_manifest_digest=source_manifest_digest,
                    package_digest=package_digest, package_manifest_digest=package_manifest_digest).items() if value is not None}
                target = self.activate_runtime(name, version=version, slot=slot,
                    **({'allow_prepare': False} if not allow_prepare else {}), **pins)
        except Exception as exc:
            try:
                emit_runtime_activation_failure(
                    self.bus,
                    component_type="skill",
                    component_id=name,
                    stage="activation",
                    error=f"{type(exc).__name__}: {exc}",
                    source=observation_source,
                    report_policy=policy,
                    space=space,
                    webspace_id=bus_webspace,
                    version=version,
                    slot=slot,
                    operation_id=operation_id,
                )
            except Exception:
                _log.debug(
                    "skill activation failure observation failed skill=%s space=%s",
                    name,
                    space,
                    exc_info=True,
                )
            raise
        if emit_activation and self.bus:
            payload: Dict[str, Any] = {
                "skill_name": name,
                "component_type": "skill",
                "component_id": name,
                "space": space,
                "webspace_id": bus_webspace,
                "defer_webspace_rebuild": bool(defer_webspace_rebuild),
                "version": str(version or "").strip() or None,
                "slot": str(target or "").strip() or None,
            }
            emit(self.bus, "skills.activated", payload, "skill.mgr")
        return target

    def rollback_for_space(self, name: str, *, space: str = "default", webspace_id: str | None = None) -> str:
        """
        Roll back the active runtime slot for the requested space and emit
        a skills.rolledback event for observers.
        """
        if space == "dev":
            target = self.dev_rollback_runtime(name)
        else:
            target = self.rollback_runtime(name)
        bus_webspace = webspace_id or _default_webspace_id()
        if self.bus:
            payload: Dict[str, Any] = {"skill_name": name, "space": space, "webspace_id": bus_webspace}
            emit(self.bus, "skills.rolledback", payload, "skill.mgr")
        return target

    @_serialize_runtime_mutation()
    def deactivate_runtime(
        self,
        name: str,
        *,
        reason: str = "post_commit_checks_failed",
        failure_kind: str = "",
        failed_stage: str = "",
        source: str = "",
        committed_core_switch: bool | None = None,
        status: str = "",
        comment: str = "",
        operation_id: str = "",
        transient: bool | None = None,
        attempted_version: str = "",
        attempted_core_identity: str = "",
    ) -> dict[str, Any]:
        env = self._runtime_env(name)
        version = env.resolve_active_version()
        if not version:
            raise RuntimeError("no active version")
        env.prepare_version(version)
        active_slot = env.read_active_slot(version)
        metadata = env.read_version_metadata(version)
        active_paths = env.build_slot_paths(version, active_slot)
        active_manifest = self._read_json_dict(active_paths.resolved_manifest)
        lifecycle = self._slot_lifecycle_state(metadata=metadata, slot=active_slot)
        lifecycle.update(
            self._invoke_shutdown_hooks(
                env=env,
                slot=active_paths,
                resolved_manifest=active_manifest,
                payload={
                    "skill": name,
                    "version": version,
                    "slot": active_slot,
                    "reason": str(reason or "post_commit_checks_failed"),
                    "failure_kind": str(failure_kind or "").strip(),
                    "failed_stage": str(failed_stage or "").strip(),
                    "source": str(source or "").strip(),
                    "committed_core_switch": bool(committed_core_switch),
                    "state": "deactivating",
                },
            )
        )
        metadata.setdefault("slots", {}).setdefault(active_slot, {})["lifecycle"] = dict(lifecycle)
        env.write_version_metadata(version, metadata)
        deactivation_reason = str(reason or "post_commit_checks_failed")
        deactivation_failure_kind = str(failure_kind or "").strip()
        deactivation_failed_stage = str(failed_stage or "").strip()
        deactivation_source = str(source or "").strip()
        payload = {
            "name": name,
            "version": version,
            "slot": active_slot,
            "reason": deactivation_reason,
            "deactivated": True,
            "status": str(status or "").strip() or "quarantined",
            "comment": str(comment or "").strip(),
            "operation_id": str(operation_id or "").strip(),
            "transient": bool(transient),
            "failure_kind": deactivation_failure_kind,
            "failed_stage": deactivation_failed_stage,
            "source": deactivation_source,
            "committed_core_switch": bool(committed_core_switch),
        }
        if str(attempted_version or "").strip():
            payload["attempted_version"] = str(attempted_version).strip()
        if str(attempted_core_identity or "").strip():
            payload["attempted_core_identity"] = str(attempted_core_identity).strip()
        self._record_slot_quarantine(env=env, payload=payload)
        env.write_deactivation(payload)
        try:
            install_skill_in_capacity(name, version, active=False)
        except Exception:
            pass
        if self.bus:
            emit(self.bus, "skills.deactivated", dict(payload), "skill.mgr")
        return payload

    def record_runtime_migration_failure(
        self,
        name: str,
        *,
        attempted_version: str,
        failed_stage: str,
        comment: str,
        operation_id: str = "",
        active_version_before: str = "",
        active_slot_before: str = "",
        rollback_performed: bool = False,
        source: str = "skill_runtime_migration_worker",
        attempted_core_identity: str = "",
    ) -> dict[str, Any]:
        """Quarantine a candidate while keeping the selected runtime active."""

        env = self._runtime_env(name)
        version = env.resolve_active_version()
        if not version:
            raise RuntimeError("no active version")
        slot = env.read_active_slot(version)
        payload = {
            "name": name,
            "version": version,
            "slot": slot,
            "reason": "runtime_migration_failed",
            "deactivated": False,
            "status": "candidate_quarantined",
            "comment": str(comment or "").strip(),
            "operation_id": str(operation_id or "").strip(),
            "transient": False,
            "failure_kind": "migration",
            "failed_stage": str(failed_stage or "unknown").strip() or "unknown",
            "source": str(source or "skill_runtime_migration_worker").strip(),
            "committed_core_switch": False,
            "attempted_version": str(attempted_version or "").strip(),
            "active_version_before": str(active_version_before or "").strip(),
            "active_slot_before": str(active_slot_before or "").strip(),
            "fallback_version": version,
            "fallback_slot": slot,
            "fallback_preserved": True,
            "rollback_performed": bool(rollback_performed),
        }
        if str(attempted_core_identity or "").strip():
            payload["attempted_core_identity"] = str(attempted_core_identity).strip()
        env.write_deactivation(payload)
        try:
            install_skill_in_capacity(name, version, active=True)
        except Exception:
            pass
        if self.bus:
            emit(self.bus, "skills.runtime_migration.failed", dict(payload), "skill.mgr")
        return payload

    def deactivate_for_space(
        self,
        name: str,
        *,
        space: str = "default",
        webspace_id: str | None = None,
        reason: str = "post_commit_checks_failed",
        failure_kind: str = "",
        failed_stage: str = "",
        source: str = "",
        committed_core_switch: bool | None = None,
        status: str = "",
        comment: str = "",
        operation_id: str = "",
        transient: bool | None = None,
    ) -> dict[str, Any]:
        if space == "dev":
            return self.deactivate_dev_runtime(
                name,
                reason=reason,
                failure_kind=failure_kind,
                failed_stage=failed_stage,
                source=source,
                committed_core_switch=committed_core_switch,
                status=status,
                comment=comment,
                operation_id=operation_id,
                transient=transient,
            )
        else:
            return self.deactivate_runtime(
                name,
                reason=reason,
                failure_kind=failure_kind,
                failed_stage=failed_stage,
                source=source,
                committed_core_switch=committed_core_switch,
                status=status,
                comment=comment,
                operation_id=operation_id,
                transient=transient,
            )

    def _runtime_status_and_manifest(
        self, name: str, env: SkillRuntimeEnvironment, *, current_only: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        native = observe_runtime(env, name, current_only=current_only)
        version, active_slot = native.version, native.active_slot
        slot_meta = native.metadata.get("slots", {}).get(active_slot, {})
        history = native.metadata.get("history", {})
        deactivation = native.deactivation
        deactivation_applies = _deactivation_applies_to_runtime(
            deactivation, version=version, slot=active_slot,
        )
        deactivated = bool(deactivation.get("deactivated")) and deactivation_applies
        alternate_slot = "B" if active_slot == "A" else "A"
        recoverable_slot = (
            alternate_slot if native.alternate is not None and native.alternate.evidence["valid"]
            and not _deactivation_applies_to_runtime(deactivation, version=version, slot=alternate_slot)
            else None
        )
        state: dict[str, Any] = {
            "name": name, "version": version, "runtime_bucket": env.runtime_bucket(version),
            "active_slot": active_slot, "resolved_manifest": native.active.evidence["resolved_manifest"],
            "source_manifest_digest": slot_meta.get("source_manifest_digest"),
            "package_digest": slot_meta.get("package_digest"),
            "package_manifest_digest": slot_meta.get("package_manifest_digest"),
            "ready": native.active.ready,
            "active_selection_valid": native.active.evidence["valid"],
            "active_selection_reason": native.active.evidence["reason"],
            "recoverable_slot": recoverable_slot,
            "active": not deactivated, "deactivated": deactivated,
            "deactivation_applies_to_active": deactivation_applies,
            "deactivation": deactivation, "tests": slot_meta.get("tests", {}),
            "history": history, "data_migration": slot_meta.get("data_migration", {}),
            "lifecycle": slot_meta.get("lifecycle", {}),
        }
        if not native.active.ready:
            state["pending_slot"] = history.get("last_install_slot")
            state["pending_version"] = history.get("last_install_version")
            state["default_tool"] = history.get("last_default_tool")
        else:
            state["default_tool"] = native.active.manifest.get("default_tool")
        return state, native.active.manifest

    def runtime_status(self, name: str) -> Dict[str, Any]:
        return self._runtime_status_and_manifest(name, self._runtime_env(name))[0]

    def dev_runtime_status(self, name: str) -> Dict[str, Any]:
        return self._runtime_status_and_manifest(name, self._runtime_env_dev(name))[0]

    def observe_active_runtime(self, name: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Core-private fresh execution cut; no alternate/history fallback."""
        return self._runtime_status_and_manifest(name, self._runtime_env(name), current_only=True)

    @_serialize_runtime_mutation(dev=True)
    def deactivate_dev_runtime(
        self,
        name: str,
        *,
        reason: str = "post_commit_checks_failed",
        failure_kind: str = "",
        failed_stage: str = "",
        source: str = "",
        committed_core_switch: bool | None = None,
        status: str = "",
        comment: str = "",
        operation_id: str = "",
        transient: bool | None = None,
    ) -> dict[str, Any]:
        env = self._runtime_env_dev(name)
        version = env.resolve_active_version()
        if not version:
            raise RuntimeError("no active version")
        env.prepare_version(version)
        active_slot = env.read_active_slot(version)
        payload = {
            "name": name,
            "version": version,
            "slot": active_slot,
            "reason": str(reason or "post_commit_checks_failed"),
            "deactivated": True,
            "status": str(status or "").strip() or "quarantined",
            "comment": str(comment or "").strip(),
            "operation_id": str(operation_id or "").strip(),
            "transient": bool(transient),
            "failure_kind": str(failure_kind or "").strip(),
            "failed_stage": str(failed_stage or "").strip(),
            "source": str(source or "").strip(),
            "committed_core_switch": bool(committed_core_switch),
            "dev": True,
        }
        self._record_slot_quarantine(env=env, payload=payload)
        env.write_deactivation(payload)
        try:
            install_skill_in_capacity(name, version, active=False, dev=True)
        except Exception:
            pass
        if self.bus:
            emit(self.bus, "skills.deactivated", dict(payload), "skill.mgr")
        return payload

    def cleanup_runtime(self, name: str, *, purge_data: bool = False) -> None:
        env = self._runtime_env(name)
        if env.runtime_root.exists():
            for child in list(env.runtime_root.iterdir()):
                if not child.is_dir() or not env.is_runtime_bucket_name(child.name):
                    continue
                if purge_data:
                    self._remove_tree(child)
                    continue
                for entry in list(child.iterdir()):
                    if entry.name == "data":
                        continue
                    if entry.is_dir():
                        self._remove_tree(entry)
                    else:
                        try:
                            entry.unlink()
                        except FileNotFoundError:
                            pass
        marker = env.active_version_marker()
        if marker.exists():
            marker.unlink()
        env.clear_runtime_selection()
        runtime_root = env.runtime_root
        if runtime_root.exists():
            try:
                runtime_root.rmdir()
            except OSError:
                pass

    def cleanup_dev_runtime(self, name: str, *, purge_data: bool = False) -> Dict[str, Any]:
        """Release only the prepared DEV runtime for a skill.

        Builder candidates keep their governed source tree and durable session
        evidence under the DEV workspace.  Their prepared runtime, virtual
        environment, vendored dependencies, and runtime-owned data are a
        separate lifecycle concern and may be discarded after a terminal
        consumer has captured its result.
        """

        env = self._runtime_env_dev(name)
        runtime_root = env.runtime_root
        existed = runtime_root.exists()
        version = env.resolve_active_version() if existed else None
        # Remove routing authority before touching files. A native extension
        # already imported by this process can keep its DLL mapped on Windows;
        # that must not leave the terminal DEV candidate invokable while its
        # physical cleanup is deferred until process restart.
        try:
            uninstall_skill_from_capacity(name)
        except Exception:
            pass
        if existed and purge_data:
            self._remove_tree(runtime_root)
        elif existed:
            for child in list(runtime_root.iterdir()):
                if not child.is_dir() or not env.is_runtime_bucket_name(child.name):
                    continue
                for entry in list(child.iterdir()):
                    if entry.name == "data":
                        continue
                    if entry.is_dir():
                        self._remove_tree(entry)
                    else:
                        try:
                            entry.unlink()
                        except FileNotFoundError:
                            pass
            marker = env.active_version_marker()
            if marker.exists():
                marker.unlink()
            env.clear_runtime_selection()
            try:
                runtime_root.rmdir()
            except OSError:
                pass
        payload = {
            "name": name,
            "version": version,
            "runtime_existed": existed,
            "runtime_removed": not runtime_root.exists(),
            "purged_data": bool(purge_data),
            "dev": True,
        }
        if self.bus:
            emit(self.bus, "skills.dev_runtime_released", dict(payload), "skill.mgr")
        return payload

    def gc_runtime(self, name: str | None = None) -> Dict[str, Iterable[str]]:
        skills_root = self.ctx.paths.skills_dir()
        targets = [name] if name else [p.name for p in (skills_root / ".runtime").glob("*") if p.is_dir()]
        cleaned: Dict[str, Iterable[str]] = {}
        for skill in targets:
            env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name=skill)
            active_version = env.resolve_active_version()
            active_bucket = env.runtime_bucket(active_version) if active_version else None
            removed: list[str] = []
            if not env.runtime_root.exists():
                cleaned[skill] = removed
                continue
            for child in list(env.runtime_root.iterdir()):
                if not child.is_dir() or not env.is_runtime_bucket_name(child.name):
                    continue
                if active_bucket and child.name == active_bucket:
                    continue
                self._remove_tree(child)
                removed.append(child.name)
            cleaned[skill] = removed
        return cleaned

    def doctor_runtime(self, name: str) -> Dict[str, Any]:
        status = self.runtime_status(name)
        ctx = self.ctx
        base = ctx.paths.skills_dir()
        return {
            "skill_root": str((base / name).resolve()),
            "runtime_root": str((base / ".runtime" / name).resolve()),
            "active_slot": status["active_slot"],
            "resolved_manifest": status["resolved_manifest"],
        }

    def setup_skill(self, name: str) -> Any:
        """Run the optional setup tool for a skill."""

        status = self.runtime_status(name)
        if not status.get("ready", True):
            pending_version = status.get("pending_version") or status.get("version")
            raise RuntimeError(f"skill '{name}' version {pending_version or '<unknown>'} is not activated. " "Run 'adaos skill activate' before setup.")

        manifest_path = Path(status["resolved_manifest"])
        if not manifest_path.exists():
            raise RuntimeError("skill runtime is not prepared; install and activate the skill first")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        tools = manifest.get("tools") or {}
        if "setup" not in tools:
            raise RuntimeError("setup not supported for this skill")

        return self.run_tool(
            name,
            "setup",
            {},
            allow_inactive=False,
        )

    def dev_setup_skill(self, name: str) -> Any:
        """Run the optional setup tool for a DEV skill."""

        status = self.dev_runtime_status(name)
        if not status.get("ready", True):
            pending_version = status.get("pending_version") or status.get("version")
            raise RuntimeError(f"skill '{name}' version {pending_version or '<unknown>'} is not activated. Run 'adaos dev skill activate' before setup.")

        manifest_path = Path(status["resolved_manifest"])
        if not manifest_path.exists():
            raise RuntimeError("skill runtime is not prepared; install and activate the skill first")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        tools = manifest.get("tools") or {}
        if "setup" not in tools:
            raise RuntimeError("setup not supported for this skill")

        return self.run_dev_tool(
            name,
            "setup",
            {},
            allow_inactive=False,
        )

    def run_tool(
        self,
        name: str,
        tool: str | tuple[str, ...] | None,
        payload: Mapping[str, Any],
        *,
        timeout: float | None = None,
        allow_inactive: bool = False,
        slot: str | None = None,
        bypass_yjs_guard: bool = False,
        on_read_execution_deadline: Callable[[float], None] | None = None,
        prepared_runtime: PreparedComponentRuntime | None = None,
    ) -> Any:
        from adaos.services.applications.read_observation import read_phase
        from adaos.services.policy.invocation import (
            bind_accepted_executor_facts, current_envelope, invocation_execution_scope,
            invocation_is_executing, mark_invocation_accepted,
        )

        envelope = current_envelope()
        if prepared_runtime is not None and (
            envelope is None or on_read_execution_deadline is None or prepared_runtime.binding != envelope.binding
        ):
            raise ValueError("a prepared runtime requires the same admitted read binding")
        if on_read_execution_deadline is not None:
            from adaos.services.skill.tool_contract import side_effects_are_read_only

            if envelope is None or not side_effects_are_read_only(envelope.effect):
                raise ValueError("a caller-owned execution deadline requires an admitted read")
        if envelope is not None:
            from adaos.domain.artifact_release import canonical_payload_digest
            from adaos.domain.invocation import InvocationAdmissionError

            if invocation_is_executing():
                raise InvocationAdmissionError("authority_invalid", "nested_admission_required")
            if (
                envelope.binding.component_ref != f"skill:{name}"
                or envelope.binding.entry_point != f"{name}.{tool}"
                or allow_inactive or slot is not None or bypass_yjs_guard
                or canonical_payload_digest(dict(payload)) != envelope.input_digest
            ):
                raise InvocationAdmissionError("binding_mismatch", "executor_request_mismatch")
        run_started = time.perf_counter()
        phase_started = run_started
        run_timings: dict[str, float] = {}

        def _mark_phase(name: str) -> None:
            nonlocal phase_started
            now = time.perf_counter()
            run_timings[name] = (now - phase_started) * 1000.0
            phase_started = now

        immutable_authority = getattr(self, "_adaos_immutable_trial_authority", None)
        immutable_cache = getattr(self, "_adaos_immutable_tool_runtime_cache", None)
        if not isinstance(immutable_cache, dict):
            immutable_cache = {}
            if immutable_authority:
                setattr(self, "_adaos_immutable_tool_runtime_cache", immutable_cache)
        immutable_cache_key = (
            tuple(immutable_authority)
            if isinstance(immutable_authority, (tuple, list))
            else immutable_authority,
            name,
        )
        cached_runtime = (
            immutable_cache.get(immutable_cache_key)
            if envelope is None and immutable_authority and slot is None and not allow_inactive
            else None
        )
        observed_manifest = None
        if prepared_runtime is not None:
            # The request already verified this exact declaration. Use it for
            # dispatch preparation, then read the live slot under the actual
            # worker's lease before accepting or invoking the operation.
            status, observed_manifest = prepared_runtime.status, prepared_runtime.manifest
        elif envelope is not None:
            from adaos.services.applications.invocation_execution import _active_manifest

            status, observed_manifest = _active_manifest(self, name)
        elif isinstance(cached_runtime, tuple) and len(cached_runtime) == 2:
            status = cached_runtime[0]
        else:
            status = self.runtime_status(name)
        _mark_phase("runtime_status_ms")
        env = self._runtime_env(name)
        version = status.get("version")
        active_slot = status.get("active_slot")
        manifest_path = Path(status["resolved_manifest"])
        slot_name = active_slot
        source_revision = str(status.get("source_manifest_digest") or "").strip() or None

        if not status.get("ready", True):
            target_slot = slot or status.get("pending_slot")
            target_version = status.get("pending_version") or version
            if not allow_inactive or not target_slot or not target_version:
                raise RuntimeError(
                    f"skill '{name}' version {status.get('pending_version') or status.get('version')} is not activated. "
                    f"Activate slot {target_slot or status.get('active_slot')} and retry."
                )
            env.prepare_version(target_version)
            metadata = env.read_version_metadata(target_version)
            slot_paths = env.build_slot_paths(target_version, target_slot)
            slot_meta = metadata.get("slots", {}).get(target_slot, {})
            source_revision = str(slot_meta.get("source_manifest_digest") or "").strip() or None
            manifest_path = Path(slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest)
            if not manifest_path.exists():
                raise RuntimeError(f"slot {target_slot} for version {target_version} is not prepared")
            version = target_version
            slot_name = target_slot
        elif slot and slot != active_slot:
            env.prepare_version(version)
            metadata = env.read_version_metadata(version)
            slot_paths = env.build_slot_paths(version, slot)
            slot_meta = metadata.get("slots", {}).get(slot, {})
            source_revision = str(slot_meta.get("source_manifest_digest") or "").strip() or None
            candidate = Path(slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest)
            if not candidate.exists():
                raise RuntimeError(f"slot {slot} for version {version} is not prepared")
            manifest_path = candidate
            slot_name = slot
        if bool(status.get("deactivated")):
            reason = str((status.get("deactivation") or {}).get("reason") or "deactivated").strip()
            raise RuntimeError(f"skill '{name}' is deactivated: {reason}")

        if observed_manifest is not None:
            data = observed_manifest
        elif isinstance(cached_runtime, tuple) and len(cached_runtime) == 2:
            data = cached_runtime[1]
        else:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if envelope is None and immutable_authority and slot is None and not allow_inactive:
                # ready_manager() verified the content-addressed Trial tree and
                # records the exact root/release/package authority on this
                # manager.  Re-reading runtime status and the same manifest for
                # every declarative datasource only adds filesystem/YAML/GIL
                # contention; a different publication digest receives a
                # different manager/cache key and is verified again.
                immutable_cache[immutable_cache_key] = (status, data)
        _mark_phase("manifest_ms")
        if envelope is None:
            self._load_runtime_data_projections(data, skill_name=name)
        else:
            from adaos.services.applications.invocation_execution import (
                validate_component_input, verify_component_binding, verify_current_invocation_access,
            )

            verify_component_binding(
                self, envelope.binding, status=status, manifest=data,
                executor_runtime_root_ref=envelope.executor_runtime_root_ref,
            )
        _mark_phase("projections_ms")
        tools = data.get("tools") or {}
        target_tool = _resolve_runtime_tool_name(tool, data.get("default_tool"), tools)
        if not target_tool:
            raise KeyError("tool name not provided and no default tool defined")
        tool_spec = tools.get(target_tool)
        if not tool_spec:
            available = ", ".join(sorted(tools)) or "<none>"
            raise KeyError(f"tool '{target_tool}' not found (available: {available})")

        if envelope is not None:
            # Validate the actual argument mapping against the same sealed
            # manifest used for admission. Invalid inputs must never cross
            # the durable acceptance/effect boundary.
            validate_component_input(data, target_tool, payload)

        module = tool_spec.get("module")
        attr = tool_spec.get("callable") or target_tool
        skill_dir = Path(data.get("source") or (self.ctx.paths.skills_dir() / name))
        slot_name = data.get("slot") or slot_name
        slot = env.build_slot_paths(version or data.get("version"), slot_name)
        runtime_info = data.get("runtime", {})
        extra_paths = [Path(p) for p in runtime_info.get("python_paths", []) if p]
        skill_env_path = Path(runtime_info.get("skill_env") or slot.skill_env_path)
        skill_memory_path = Path(runtime_info.get("skill_memory") or skill_env_path)
        slot_data_root = slot.data_root

        ctx = self.ctx
        previous = ctx.skill_ctx.get()
        prev_env = os.environ.get("ADAOS_SKILL_ENV_PATH")
        prev_memory = os.environ.get("ADAOS_SKILL_MEMORY_PATH")
        prev_state = os.environ.get("ADAOS_SKILL_STATE_DIR")
        prev_secrets = ctx.secrets
        execution_timeout = timeout or tool_spec.get("timeout_seconds")
        if envelope is not None and execution_timeout and tool_spec.get("timeout_seconds"):
            execution_timeout = min(float(execution_timeout), float(tool_spec["timeout_seconds"]))
        admission = (
            {"allowed": True, "governed": False, "reason": "bypassed_by_trusted_runtime"}
            if bypass_yjs_guard
            else _admit_skill_tool_yjs_work(name, target_tool, payload, tool_spec)
        )
        if not bool(admission.get("allowed", True)):
            if envelope is not None:
                # A blocked operation cannot run a different quarantine tool
                # under this admitted operation's identity. Its system hook
                # needs separate admission.
                raise InvocationAdmissionError("not_authorized", "runtime_work_quarantined")
            from adaos.services.applications.runtime_selection import application_execution

            event = _skill_quarantine_event(name=name, tool=target_tool, payload=payload, admission=admission)
            with application_execution(ctx, name):
                _append_skill_quarantine_log(skill_memory_path, event)
                hook_status = _invoke_skill_quarantine_hook(
                    ctx=ctx,
                    name=name,
                    tools=tools,
                    blocked_tool=target_tool,
                    skill_dir=skill_dir,
                    skill_env_path=skill_env_path,
                    skill_memory_path=skill_memory_path,
                    secrets_path=slot_data_root / "files" / "secrets.json",
                    extra_paths=extra_paths,
                    event=event,
                    admission=admission,
                )
            if bool(hook_status.get("called")):
                _append_skill_quarantine_log(
                    skill_memory_path,
                    {
                        "event": "skill.quarantine_hook",
                        "schema": "adaos.skill_quarantine_hook.v1",
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "updated_at": time.time(),
                        "skill": name,
                        "blocked_tool": target_tool,
                        "hook": hook_status.get("hook"),
                        "ok": bool(hook_status.get("ok")),
                        "error": hook_status.get("error"),
                    },
                )
            denied = _skill_tool_yjs_denied_result(
                name=name,
                tool=target_tool,
                payload=payload,
                admission=admission,
            )
            denied["quarantine_hook"] = {
                key: hook_status.get(key)
                for key in ("called", "ok", "hook", "reason", "error")
                if key in hook_status
            }
            return denied
        ctx.secrets = SecretsService(SkillSecretsBackend(slot_data_root / "files" / "secrets.json"), ctx.caps)
        _mark_phase("prepare_ms")
        call_timings: dict[str, float] = {}
        call_meta = payload.get("_meta") if isinstance(payload.get("_meta"), Mapping) else {}
        execution_submitted_at = 0.0
        read_execution_deadline = None

        def check_read_execution_deadline() -> None:
            if read_execution_deadline is not None and time.monotonic() >= read_execution_deadline:
                raise TimeoutError(f"tool '{target_tool}' timed out after {execution_timeout} seconds")

        def _call_tool() -> Any:
            from adaos.services.applications.runtime_selection import application_execution
            from adaos.skills.runtime_runner import capture_skill_call_timings

            call_timings["worker_start_ms"] = max(
                0.0,
                (time.perf_counter() - execution_submitted_at) * 1000.0,
            )
            entry_started = time.perf_counter()
            entry_cpu_started = time.thread_time()
            with (
                use_ctx(ctx), _tool_execution_origin(None), application_execution(ctx, name, timings=call_timings),
                invocation_execution_scope(), capture_skill_call_timings(call_timings),
            ):
                call_timings["application_entry_ms"] = (time.perf_counter() - entry_started) * 1000.0
                call_timings["application_entry_cpu_ms"] = (time.thread_time() - entry_cpu_started) * 1000.0
                # Includes I/O, locks, GIL scheduling and OS preemption; not pure
                # disk latency or an inferred provider/model compute duration.
                call_timings["application_entry_off_cpu_ms"] = max(
                    0.0, call_timings["application_entry_ms"] - call_timings["application_entry_cpu_ms"]
                )
                if envelope is not None:
                    # This runs in the actual executing worker under both
                    # Application leases (also after an HTTP timeout).
                    resource_binding_sink = []
                    with read_phase("slot_verification"):
                        execution_contract = verify_component_binding(
                            self, envelope.binding, resource_binding_sink=resource_binding_sink,
                            executor_runtime_root_ref=envelope.executor_runtime_root_ref,
                        )
                    with read_phase("access_verification"):
                        execution_grant = verify_current_invocation_access(ctx, envelope)
                    check_read_execution_deadline()
                    with read_phase("acceptance"):
                        durable_acceptance = mark_invocation_accepted()
                    if durable_acceptance:
                        # The journal's fsync may have waited behind another
                        # writer. Recheck current policy at the actual effect
                        # boundary rather than treat durable acceptance as
                        # a reusable allow decision.
                        with read_phase("access_verification"):
                            execution_grant = verify_current_invocation_access(ctx, envelope)
                    if envelope.control.deadline_at is not None and time.time() >= envelope.control.deadline_at:
                        raise InvocationAdmissionError("deadline_exceeded", "deadline_before_handler")
                    check_read_execution_deadline()
                    bind_accepted_executor_facts(
                        execution_contract, execution_grant,
                        resource_declaration_binding=resource_binding_sink[0],
                    )
                step_started = time.perf_counter()
                with (
                    bind_skill_projection_manifest(name, data),
                    bind_python_runtime(skill_dir, runtime_info.get("interpreter"), extra_paths, source_revision=source_revision),
                ):
                    with read_phase("provider_call"):
                        result = execute_tool(
                            skill_dir,
                            module=module,
                            attr=attr,
                            payload=payload,
                            extra_paths=extra_paths,
                            source_revision=source_revision,
                        )
                    call_timings["execute_tool_ms"] = (time.perf_counter() - step_started) * 1000.0
                    step_started = time.perf_counter()
                    with read_phase("result_resolution"):
                        result = _resolve_sync_tool_result(result)
                call_timings["resolve_result_ms"] = (time.perf_counter() - step_started) * 1000.0
                step_started = time.perf_counter()
                self._persist_skill_env(env, slot)
                call_timings["persist_env_ms"] = (time.perf_counter() - step_started) * 1000.0
                if envelope is not None and envelope.executor_node_ref != envelope.admitted_by:
                    from adaos.services.applications.invocation_execution import validate_member_worker_output

                    result = validate_member_worker_output(data, target_tool, result)
                release_started = time.perf_counter()
            call_timings["application_exit_ms"] = (time.perf_counter() - release_started) * 1000.0
            return result

        try:
            bind_started = time.perf_counter()
            if not ctx.skill_ctx.set(name, skill_dir):
                raise RuntimeError(f"failed to establish context for skill '{name}'")
            call_timings["context_bind_ms"] = (time.perf_counter() - bind_started) * 1000.0
            os.environ["ADAOS_SKILL_ENV_PATH"] = str(skill_env_path)
            os.environ["ADAOS_SKILL_MEMORY_PATH"] = str(skill_memory_path)
            os.environ["ADAOS_SKILL_STATE_DIR"] = str(
                Path(getattr(slot, "state_dir", slot_data_root / "state"))
            )
            execution_submitted_at = time.perf_counter()

            if on_read_execution_deadline is not None:
                if execution_timeout:
                    read_execution_deadline = time.monotonic() + execution_timeout
                    on_read_execution_deadline(read_execution_deadline)
                result = _call_tool()
                check_read_execution_deadline()
            elif execution_timeout:
                from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
                from contextvars import copy_context

                pool = ThreadPoolExecutor(max_workers=1)
                try:
                    ctxvars = copy_context()
                    future = pool.submit(lambda: ctxvars.run(_call_tool))
                    try:
                        result = future.result(timeout=execution_timeout)
                    except FuturesTimeoutError as exc:
                        future.cancel()
                        pool.shutdown(wait=False, cancel_futures=True)
                        pool = None
                        raise TimeoutError(f"tool '{target_tool}' timed out after {execution_timeout} seconds") from exc
                finally:
                    if pool is not None:
                        pool.shutdown(wait=True)
            else:
                result = _call_tool()
        finally:
            run_timings["execute_ms"] = (time.perf_counter() - phase_started) * 1000.0
            ctx.secrets = prev_secrets
            if previous is None:
                ctx.skill_ctx.clear()
            else:
                ctx.skill_ctx.set(previous.name, Path(previous.path))
            if prev_env is None:
                os.environ.pop("ADAOS_SKILL_ENV_PATH", None)
            else:
                os.environ["ADAOS_SKILL_ENV_PATH"] = prev_env
            if prev_memory is None:
                os.environ.pop("ADAOS_SKILL_MEMORY_PATH", None)
            else:
                os.environ["ADAOS_SKILL_MEMORY_PATH"] = prev_memory
            if prev_state is None:
                os.environ.pop("ADAOS_SKILL_STATE_DIR", None)
            else:
                os.environ["ADAOS_SKILL_STATE_DIR"] = prev_state

            total_ms = (time.perf_counter() - run_started) * 1000.0
            if total_ms >= 250.0:
                _log.warning(
                    "skill run_tool slow skill=%s tool=%s total_ms=%.1f "
                    "runtime_status_ms=%.1f manifest_ms=%.1f projections_ms=%.1f "
                    "prepare_ms=%.1f execute_ms=%.1f worker_start_ms=%.1f "
                    "execute_tool_ms=%.1f resolve_result_ms=%.1f persist_env_ms=%.1f "
                    "context_bind_ms=%.1f application_entry_ms=%.1f application_exit_ms=%.1f "
                    "application_entry_cpu_ms=%.1f application_entry_off_cpu_ms=%.1f "
                    "application_selections_ms=%.1f application_pending_selections_ms=%.1f "
                    "application_component_membership_ms=%.1f application_channel_fence_ms=%.1f "
                    "application_channel_lease_ms=%.1f application_release_authority_ms=%.1f "
                    "runner_admission_ms=%.1f module_lock_ms=%.1f module_load_ms=%.1f "
                    "handler_setup_ms=%.1f handler_invoke_ms=%.1f handler_invoke_cpu_ms=%.1f "
                    "handler_invoke_off_cpu_ms=%.1f invocation_id=%s trace_id=%s source_message_id=%s",
                    name,
                    target_tool,
                    total_ms,
                    float(run_timings.get("runtime_status_ms") or 0.0),
                    float(run_timings.get("manifest_ms") or 0.0),
                    float(run_timings.get("projections_ms") or 0.0),
                    float(run_timings.get("prepare_ms") or 0.0),
                    float(run_timings.get("execute_ms") or 0.0),
                    float(call_timings.get("worker_start_ms") or 0.0),
                    float(call_timings.get("execute_tool_ms") or 0.0),
                    float(call_timings.get("resolve_result_ms") or 0.0),
                    float(call_timings.get("persist_env_ms") or 0.0),
                    float(call_timings.get("context_bind_ms") or 0.0),
                    float(call_timings.get("application_entry_ms") or 0.0),
                    float(call_timings.get("application_exit_ms") or 0.0),
                    float(call_timings.get("application_entry_cpu_ms") or 0.0),
                    float(call_timings.get("application_entry_off_cpu_ms") or 0.0),
                    float(call_timings.get("application_selections_ms") or 0.0),
                    float(call_timings.get("application_pending_selections_ms") or 0.0),
                    float(call_timings.get("application_component_membership_ms") or 0.0),
                    float(call_timings.get("application_channel_fence_ms") or 0.0),
                    float(call_timings.get("application_channel_lease_ms") or 0.0),
                    float(call_timings.get("application_release_authority_ms") or 0.0),
                    float(call_timings.get("runner_admission_ms") or 0.0),
                    float(call_timings.get("module_lock_ms") or 0.0),
                    float(call_timings.get("module_load_ms") or 0.0),
                    float(call_timings.get("handler_setup_ms") or 0.0),
                    float(call_timings.get("handler_invoke_ms") or 0.0),
                    float(call_timings.get("handler_invoke_cpu_ms") or 0.0),
                    float(call_timings.get("handler_invoke_off_cpu_ms") or 0.0),
                    envelope.invocation_id if envelope is not None else "",
                    str(call_meta.get("turn_trace_id") or "")[:240],
                    str(call_meta.get("source_message_id") or "")[:240],
                )

        return result

    def run_dev_tool(
        self,
        name: str,
        tool: str | tuple[str, ...] | None,
        payload: Mapping[str, Any],
        *,
        timeout: float | None = None,
        allow_inactive: bool = False,
        slot: str | None = None,
    ) -> Any:
        from adaos.services.policy.invocation import current_envelope

        if current_envelope() is not None:
            from adaos.domain.invocation import InvocationAdmissionError
            raise InvocationAdmissionError("authority_invalid", "admitted_runtime_cannot_execute_dev")
        status = self.dev_runtime_status(name)
        env = self._runtime_env_dev(name)
        version = status.get("version")
        active_slot = status.get("active_slot")
        manifest_path = Path(status["resolved_manifest"])
        slot_name = active_slot
        source_revision = str(status.get("source_manifest_digest") or "").strip() or None

        if not status.get("ready", True):
            target_slot = slot or status.get("pending_slot")
            target_version = status.get("pending_version") or version
            if not allow_inactive or not target_slot or not target_version:
                raise RuntimeError(
                    f"skill '{name}' version {status.get('pending_version') or status.get('version')} is not activated. "
                    f"Activate slot {target_slot or status.get('active_slot')} and retry."
                )
            env.prepare_version(target_version)
            metadata = env.read_version_metadata(target_version)
            slot_paths = env.build_slot_paths(target_version, target_slot)
            slot_meta = metadata.get("slots", {}).get(target_slot, {})
            source_revision = str(slot_meta.get("source_manifest_digest") or "").strip() or None
            manifest_path = Path(slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest)
            if not manifest_path.exists():
                raise RuntimeError(f"slot {target_slot} for version {target_version} is not prepared")
            version = target_version
            slot_name = target_slot
        elif slot and slot != active_slot:
            env.prepare_version(version)
            metadata = env.read_version_metadata(version)
            slot_paths = env.build_slot_paths(version, slot)
            slot_meta = metadata.get("slots", {}).get(slot, {})
            source_revision = str(slot_meta.get("source_manifest_digest") or "").strip() or None
            candidate = Path(slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest)
            if not candidate.exists():
                raise RuntimeError(f"slot {slot} for version {version} is not prepared")
            manifest_path = candidate
            slot_name = slot
        if bool(status.get("deactivated")):
            reason = str((status.get("deactivation") or {}).get("reason") or "deactivated").strip()
            raise RuntimeError(f"skill '{name}' is deactivated: {reason}")

        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        tools = data.get("tools") or {}
        target_tool = _resolve_runtime_tool_name(tool, data.get("default_tool"), tools, snapshot_alias=False)
        if not target_tool:
            raise KeyError("tool name not provided and no default tool defined")
        tool_spec = tools.get(target_tool)
        if not tool_spec:
            available = ", ".join(sorted(tools)) or "<none>"
            raise KeyError(f"tool '{target_tool}' not found (available: {available})")

        module = tool_spec.get("module")
        attr = tool_spec.get("callable") or target_tool
        skill_dir = Path(data.get("source") or (self.ctx.paths.dev_skills_dir() / name))
        slot_name = data.get("slot") or slot_name
        slot = env.build_slot_paths(version or data.get("version"), slot_name)
        runtime_info = data.get("runtime", {})
        extra_paths = [Path(p) for p in runtime_info.get("python_paths", []) if p]
        skill_env_path = Path(runtime_info.get("skill_env") or slot.skill_env_path)
        skill_memory_path = Path(runtime_info.get("skill_memory") or skill_env_path)
        slot_data_root = slot.data_root

        ctx = self.ctx
        previous = ctx.skill_ctx.get()
        prev_env = os.environ.get("ADAOS_SKILL_ENV_PATH")
        prev_memory = os.environ.get("ADAOS_SKILL_MEMORY_PATH")
        prev_state = os.environ.get("ADAOS_SKILL_STATE_DIR")
        prev_secrets = ctx.secrets
        execution_timeout = timeout or tool_spec.get("timeout_seconds")
        admission = _admit_skill_tool_yjs_work(name, target_tool, payload, tool_spec)
        if not bool(admission.get("allowed", True)):
            event = _skill_quarantine_event(name=name, tool=target_tool, payload=payload, admission=admission)
            _append_skill_quarantine_log(skill_memory_path, event)
            hook_status = _invoke_skill_quarantine_hook(
                ctx=ctx,
                name=name,
                tools=tools,
                blocked_tool=target_tool,
                skill_dir=skill_dir,
                skill_env_path=skill_env_path,
                skill_memory_path=skill_memory_path,
                secrets_path=slot_data_root / "files" / "secrets.json",
                extra_paths=extra_paths,
                event=event,
                admission=admission,
            )
            if bool(hook_status.get("called")):
                _append_skill_quarantine_log(
                    skill_memory_path,
                    {
                        "event": "skill.quarantine_hook",
                        "schema": "adaos.skill_quarantine_hook.v1",
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "updated_at": time.time(),
                        "skill": name,
                        "blocked_tool": target_tool,
                        "hook": hook_status.get("hook"),
                        "ok": bool(hook_status.get("ok")),
                        "error": hook_status.get("error"),
                    },
                )
            denied = _skill_tool_yjs_denied_result(
                name=name,
                tool=target_tool,
                payload=payload,
                admission=admission,
            )
            denied["quarantine_hook"] = {
                key: hook_status.get(key)
                for key in ("called", "ok", "hook", "reason", "error")
                if key in hook_status
            }
            return denied
        ctx.secrets = SecretsService(SkillSecretsBackend(slot_data_root / "files" / "secrets.json"), ctx.caps)

        def _call_tool() -> Any:
            with use_ctx(ctx), _tool_execution_origin(name):
                with (
                    bind_skill_projection_manifest(name, data),
                    bind_python_runtime(skill_dir, runtime_info.get("interpreter"), extra_paths, source_revision=source_revision),
                ):
                    result = execute_tool(
                        skill_dir,
                        module=module,
                        attr=attr,
                        payload=payload,
                        extra_paths=extra_paths,
                        source_revision=source_revision,
                    )
                    return _resolve_sync_tool_result(result)

        try:
            if not ctx.skill_ctx.set(name, skill_dir):
                raise RuntimeError(f"failed to establish context for skill '{name}'")
        except Exception:
            pass
        try:
            os.environ["ADAOS_SKILL_ENV_PATH"] = str(skill_env_path)
            os.environ["ADAOS_SKILL_MEMORY_PATH"] = str(skill_memory_path)
            os.environ["ADAOS_SKILL_STATE_DIR"] = str(
                Path(getattr(slot, "state_dir", slot_data_root / "state"))
            )
            if execution_timeout and not _dev_tool_requires_caller_thread(tool_spec):
                from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
                from contextvars import copy_context

                pool = ThreadPoolExecutor(max_workers=1)
                try:
                    ctxvars = copy_context()
                    future = pool.submit(lambda: ctxvars.run(_call_tool))
                    try:
                        result = future.result(timeout=execution_timeout)
                    except FuturesTimeoutError as exc:
                        future.cancel()
                        pool.shutdown(wait=False, cancel_futures=True)
                        pool = None
                        raise TimeoutError(f"tool '{target_tool}' timed out after {execution_timeout} seconds") from exc
                finally:
                    if pool is not None:
                        pool.shutdown(wait=True)
            else:
                result = _call_tool()
        finally:
            ctx.secrets = prev_secrets
            if previous is None:
                ctx.skill_ctx.clear()
            else:
                ctx.skill_ctx.set(previous.name, Path(previous.path))
            if prev_env is None:
                os.environ.pop("ADAOS_SKILL_ENV_PATH", None)
            else:
                os.environ["ADAOS_SKILL_ENV_PATH"] = prev_env
            if prev_memory is None:
                os.environ.pop("ADAOS_SKILL_MEMORY_PATH", None)
            else:
                os.environ["ADAOS_SKILL_MEMORY_PATH"] = prev_memory
            if prev_state is None:
                os.environ.pop("ADAOS_SKILL_STATE_DIR", None)
            else:
                os.environ["ADAOS_SKILL_STATE_DIR"] = prev_state

        self._persist_skill_env(env, slot)
        return result

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _runtime_env(self, name: str) -> SkillRuntimeEnvironment:
        return SkillRuntimeEnvironment(
            skills_root=self.ctx.paths.skills_dir(),
            skill_name=name,
        )

    def _runtime_env_dev(self, name: str) -> SkillRuntimeEnvironment:
        return SkillRuntimeEnvironment(
            skills_root=self.ctx.paths.dev_skills_dir(),
            skill_name=name,
        )

    def _load_manifest(self, skill_dir: Path) -> Dict[str, Any]:
        path = skill_dir / "skill.yaml"
        if not path.exists():
            _log.error("skill rejected: required declaration is missing path=%s required=skill.yaml", str(skill_dir))
            raise FileNotFoundError("skill.yaml declaration not found")
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(payload, dict):
            _log.error("skill rejected: required declaration must contain an object manifest=%s", str(path))
            raise ValueError("skill.yaml declaration must contain an object")
        return payload

    def _load_runtime_data_projections(
        self,
        manifest: Mapping[str, Any],
        *,
        skill_name: str | None = None,
    ) -> int:
        entries = manifest.get("data_projections") if isinstance(manifest, Mapping) else []
        projections = getattr(self.ctx, "projections", None)
        if projections is None:
            return 0
        try:
            replace_skill_manifest = getattr(projections, "replace_skill_manifest", None)
            if skill_name and callable(replace_skill_manifest):
                return int(replace_skill_manifest(skill_name, dict(manifest)))
            if not isinstance(entries, list) or not entries:
                return 0
            load_manifest = getattr(projections, "load_manifest", None)
            if callable(load_manifest):
                return int(load_manifest(dict(manifest)))
            load_entries = getattr(projections, "load_entries", None)
            if callable(load_entries):
                return int(load_entries(entries))
        except Exception:
            _log.debug("failed to load runtime data_projections", exc_info=True)
        return 0

    def _load_runtime_declarations(
        self,
        name: str,
        manifest: Mapping[str, Any],
        *,
        artifact_root: Path,
        verified_package: VerifiedArtifactPackage | None = None,
        dev: bool = False,
    ) -> dict[str, Any]:
        if dev:
            replace_manifest = getattr(getattr(self.ctx, "projections", None), "replace_skill_manifest", None)
            projection_total = replace_manifest(name, dict(manifest), source_path=artifact_root) if callable(replace_manifest) else 0
        else:
            projection_total = self._load_runtime_data_projections(manifest, skill_name=name)
        loaded = load_runtime_skill_declarations(
            name,
            manifest,
            artifact_root=artifact_root,
            source_scoped=dev,
        )
        from adaos.services.resources.local import LocalCrudResourceService

        resource_runtime = LocalCrudResourceService().load_manifest(
            name,
            manifest,
            artifact_root=artifact_root,
            **({"verified_package": verified_package} if verified_package is not None else {}),
        )
        loaded.update(resource_runtime)
        loaded["loaded_projection_total"] = projection_total
        return loaded

    def _prepare_runtime_environment(
        self,
        *,
        env: SkillRuntimeEnvironment,
        slot: SkillSlotPaths,
        manifest: Mapping[str, Any],
        skill_dir: Path,
    ) -> tuple[Path, list[str]]:
        runtime_cfg = manifest.get("runtime") or {}
        runtime_type = (runtime_cfg.get("type") or ("python" if "python" in runtime_cfg else "python")).lower()
        if runtime_type == "python":
            return self._prepare_python_runtime(
                env=env,
                slot=slot,
                manifest=manifest,
                runtime_cfg=runtime_cfg,
                skill_dir=skill_dir,
            )
        raise NotImplementedError(f"runtime type '{runtime_type}' is not supported")

    def _stage_skill_sources(self, source: Path, slot: SkillSlotPaths, *, sealed_source: bool = False) -> Path:
        if (source / "contracts/provider.cbs.yaml").is_file():
            # Source installs must obey the same compiler-owned CBS parity as
            # immutable packages before replacing a prepared slot's bytes.
            from adaos.services.artifact_pipeline.packages import artifact_source_snapshot
            artifact_source_snapshot(source)
        destination_root = slot.src_dir
        namespace_root = destination_root / "skills"
        # A materialized content-addressed package need not live in a directory
        # named after the skill. Runtime identity comes from its declaration.
        artifact_id = str(self._load_manifest(source).get('name') or '').strip()
        if not artifact_id or Path(artifact_id).name != artifact_id or artifact_id in {'.', '..'}:
            raise ValueError('invalid staged skill identity')
        target = namespace_root / artifact_id
        if destination_root.exists():
            self._remove_tree(destination_root)
        if destination_root.exists():
            remaining_files = [
                path
                for path in destination_root.rglob("*")
                if path.is_file() or path.is_symlink()
            ]
            if remaining_files:
                raise RuntimeError(
                    f"runtime slot source cleanup incomplete; retained file: {remaining_files[0]}"
                )
        namespace_root.mkdir(parents=True, exist_ok=True)
        ignore = shutil.ignore_patterns(
            ".git",
            "__pycache__",
            "*.pyc",
            "*.pyo",
            ".runtime",
            "*.pt",
            "*.bin",
            "*.safetensors",
        )
        shutil.copytree(source, target, ignore=ignore, dirs_exist_ok=True)
        self._verify_staged_declaration_artifacts(source, target)
        sealed_package = sealed_source
        package_init = target / "__init__.py"
        if not package_init.exists() and not sealed_package:
            package_init.write_text("", encoding="utf-8")
        handlers_dir = target / "handlers"
        handler_main = handlers_dir / "main.py"
        if not handler_main.exists():
            raise FileNotFoundError(f"handler entrypoint missing: {handler_main}")
        handlers_init = handlers_dir / "__init__.py"
        if not handlers_init.exists() and not sealed_package:
            handlers_init.write_text(
                "try:\n"
                "    from .main import handle  # noqa: F401\n"
                "except ImportError:\n"
                "    handle = None  # type: ignore[assignment]\n",
                encoding="utf-8",
            )
        return target

    @staticmethod
    def _verify_staged_declaration_artifacts(source: Path, target: Path) -> None:
        names = ["skill.yaml", "webui.json"]
        manifest_path = source / "skill.yaml"
        if manifest_path.is_file():
            try:
                manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
                from adaos.services.resources.local import declaration_paths

                names.extend(declaration_paths(manifest))
            except (OSError, ValueError, yaml.YAMLError) as exc:
                raise RuntimeError(f"cannot verify skill declaration artifacts: {exc}") from exc
        for name in names:
            source_path = source / name
            if not source_path.is_file():
                continue
            target_path = target / name
            if not target_path.is_file():
                raise RuntimeError(f"staged skill artifact is missing {name}: {target_path}")
            if source_path.read_bytes() != target_path.read_bytes():
                raise RuntimeError(f"staged skill artifact changed during packaging: {name}")

    def _smoke_import(self, *, env: SkillRuntimeEnvironment, name: str, version: str, slot: str | None = None) -> None:
        module_name = f"skills.{name}.handlers.main"
        slot_name = str(slot or "").strip().upper() or env.read_active_slot(version)
        try:
            slot_paths = env.build_slot_paths(version, slot_name)
        except Exception as exc:  # pragma: no cover - defensive guard
            raise RuntimeError(f"failed to resolve slot {slot_name} for {name}: {exc}") from exc

        src_path = slot_paths.src_dir
        if not src_path.exists():
            raise RuntimeError(f"active slot for {name} lacks src directory: {src_path}")

        vendor_path = slot_paths.vendor_dir
        skill_package_root = (src_path / "skills" / name).resolve()
        private_roots: set[str] = set()
        if skill_package_root.is_dir():
            private_roots.update(
                child.name
                for child in skill_package_root.iterdir()
                if child.is_dir() and any(child.glob("*.py"))
            )
            private_roots.update(
                child.stem
                for child in skill_package_root.glob("*.py")
                if child.name != "__init__.py"
            )

        def isolated_module(module_key: str) -> bool:
            return (
                module_key == f"skills.{name}"
                or module_key.startswith(f"skills.{name}.")
                or any(
                    module_key == root or module_key.startswith(f"{root}.")
                    for root in private_roots
                )
            )

        displaced_modules = {
            module_key: module
            for module_key, module in list(sys.modules.items())
            if isolated_module(module_key)
        }

        original_sys_path = list(sys.path)
        sdk_decorators = None
        registry_snapshot = None
        try:
            from adaos.sdk.core import decorators as sdk_decorators

            registry_snapshot = sdk_decorators._registry_snapshot()
        except Exception:
            _log.debug("failed to snapshot SDK decorator registries before smoke import", exc_info=True)
        try:
            runtime_vendor_fragment = f"/.runtime/{name}/"
            sys.path[:] = [
                entry
                for entry in sys.path
                if not (
                    runtime_vendor_fragment in entry.replace("\\", "/")
                    and (
                        entry.replace("\\", "/").endswith("/vendor")
                        or entry.replace("\\", "/").endswith("/slots/current/src")
                        or entry.replace("\\", "/").endswith("/slots/A/src")
                        or entry.replace("\\", "/").endswith("/slots/B/src")
                    )
                )
            ]
            paths_to_add = [str(skill_package_root)]
            if vendor_path.is_dir():
                paths_to_add.append(str(vendor_path))
            paths_to_add.append(str(src_path))
            for candidate in reversed(paths_to_add):
                if candidate not in sys.path:
                    sys.path.insert(0, candidate)
            for mod in displaced_modules:
                sys.modules.pop(mod, None)
            importlib.invalidate_caches()
            with isolated_skill_import_state(skill_package_root, extra_paths=[src_path, vendor_path]):
                importlib.import_module(module_name)
        except Exception as exc:
            raise RuntimeError(f"failed to import handler module for {name}: {exc}") from exc
        finally:
            sys.path[:] = original_sys_path
            for mod, module in list(sys.modules.items()):
                module_file = str(getattr(module, "__file__", "") or "")
                belongs_to_skill = False
                if module_file:
                    try:
                        Path(module_file).resolve().relative_to(skill_package_root)
                        belongs_to_skill = True
                    except (OSError, ValueError):
                        pass
                if isolated_module(mod) or belongs_to_skill:
                    sys.modules.pop(mod, None)
            sys.modules.update(displaced_modules)
            if sdk_decorators is not None and registry_snapshot is not None:
                try:
                    sdk_decorators._restore_registry_snapshot(registry_snapshot)
                except Exception:
                    _log.warning("failed to restore SDK decorator registries after smoke import", exc_info=True)

    def _prepare_python_runtime(
        self,
        *,
        env: SkillRuntimeEnvironment,
        slot: SkillSlotPaths,
        manifest: Mapping[str, Any],
        runtime_cfg: Mapping[str, Any],
        skill_dir: Path,
    ) -> tuple[Path, list[str]]:
        interpreter = Path(sys.executable)
        python_paths = self._install_python_dependencies(
            manifest=manifest,
            slot=slot,
            skill_dir=skill_dir,
        )
        self._sync_skill_env(env=env, skill_dir=skill_dir, slot=slot)
        return interpreter, python_paths

    def _install_python_dependencies(
        self,
        *,
        manifest: Mapping[str, Any],
        slot: SkillSlotPaths,
        skill_dir: Path,
    ) -> list[str]:
        requirements_file = skill_dir / "requirements.in"
        has_requirements_file = requirements_file.exists()
        dependencies = resolve_skill_dependency_args(
            self._collect_dependencies(manifest),
            skill_dir=skill_dir,
            repo_root=self._repo_root_for_dependency_resolution(),
        )
        python_args: list[str] = []
        if has_requirements_file:
            python_args.extend(["-r", str(requirements_file)])
        if dependencies:
            python_args.extend(dependencies)

        if not python_args:
            return []

        constraints = self._constraints_file()
        base_cmd = [
            str(sys.executable),
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--disable-pip-version-check",
        ]
        if constraints:
            base_cmd.extend(["-c", str(constraints)])

        mode = self._dependency_install_mode(manifest)
        policy_args = self._dependency_policy_scan_args(python_args, requirements_file=requirements_file)
        heavy_deps = heavy_dependency_names(policy_args)
        if heavy_deps and not self._allow_heavy_in_process_dependencies(manifest):
            deps_label = ", ".join(heavy_deps)
            runtime_cfg = manifest.get("runtime") or {}
            if isinstance(runtime_cfg, Mapping) and runtime_cfg.get("kind") == "service":
                raise SkillDependencyIsolationError(
                    f"service skill '{slot.skill_name}' declares heavy/native Python dependencies ({deps_label}) "
                    "that cannot be loaded through the in-process action runner. Keep heavy dependencies inside "
                    "the service runtime venv and expose those operations through the service boundary, or set "
                    "runtime.env.allow_heavy_dependencies: true for a controlled transitional vendor install."
                )
            raise SkillDependencyIsolationError(
                f"skill '{slot.skill_name}' declares heavy/native Python dependencies ({deps_label}) "
                "but is not a service skill. In-process skills install only light dependencies into "
                "the runtime bucket vendor by default. Convert the skill to runtime.kind: service "
                "with runtime.env.mode: venv, or set runtime.env.allow_heavy_dependencies: true "
                "for a controlled transitional install."
            )

        vendor_dir = slot.vendor_dir

        marker_path = vendor_dir / ".adaos-runtime-vendor-deps.json"
        requirements_sha256: str | None = None
        if has_requirements_file:
            try:
                requirements_sha256 = hashlib.sha256(
                    requirements_file.read_bytes()
                ).hexdigest()
            except OSError:
                requirements_sha256 = "unreadable"
        constraints_sha256: str | None = None
        if constraints:
            try:
                constraints_sha256 = hashlib.sha256(constraints.read_bytes()).hexdigest()
            except OSError:
                constraints_sha256 = "unreadable"
        vendor_marker = {
            "schema": "adaos.skill_runtime.vendor_dependencies.v1",
            "install_mode": mode,
            "requirements_sha256": requirements_sha256,
            "dependency_args": list(dependencies),
            "constraints_sha256": constraints_sha256,
            "python_implementation": str(sys.implementation.name),
            "python_cache_tag": str(getattr(sys.implementation, "cache_tag", "") or ""),
        }
        current_vendor_marker = self._read_json_object(marker_path)
        if (
            mode != "shared"
            and vendor_dir.is_dir()
            and current_vendor_marker == vendor_marker
        ):
            _log.info(
                "reusing digest-matched runtime vendor dependencies skill=%s vendor=%s",
                slot.skill_name,
                vendor_dir,
            )
            return [str(vendor_dir)]

        # Releases created before the marker existed can still be adopted
        # without one final full reinstall when their plain requirements graph
        # is already complete.  Complex requirements files remain fail-safe
        # and go through the installer.
        if mode != "shared" and has_requirements_file and not dependencies:
            requirement_specs = _plain_requirements_file_specs(requirements_file)
            if requirement_specs and _vendor_satisfies_requirements(
                vendor_dir, requirement_specs
            ):
                self._write_json_object(marker_path, vendor_marker)
                _log.info(
                    "adopted satisfied runtime vendor dependencies skill=%s vendor=%s",
                    slot.skill_name,
                    vendor_dir,
                )
                return [str(vendor_dir)]

        run_cwd = skill_dir if skill_dir.exists() else slot.src_dir

        def _run(cmd: list[str]) -> tuple[bool, str]:
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, cwd=str(run_cwd))
            except FileNotFoundError as e:
                return False, str(e)
            ok = (p.returncode == 0)
            out = (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")
            return ok, out

        uv_base = ["uv", "pip", "install", "--upgrade"]
        if constraints:
            uv_base.extend(["-c", str(constraints)])

        if mode == "shared":
            if not has_requirements_file and _environment_satisfies_requirements(python_args):
                _log.info(
                    "reusing satisfied shared dependencies skill=%s interpreter=%s",
                    slot.skill_name,
                    sys.executable,
                )
                self._clear_runtime_vendor(vendor_dir)
                return []
            shared_cmd = [*base_cmd, *python_args]
            ensure_dependency_disk_budget(
                Path(sys.prefix),
                python_args,
                has_requirements_file=has_requirements_file,
                skill_name=slot.skill_name,
            )
            ok, out = _run(shared_cmd)
            if not ok and ("No module named pip" in out or "No module named pip" in out.replace("\r", "\n")):
                _run([str(sys.executable), "-m", "ensurepip", "--upgrade"])  # best-effort
                ok, out = _run(shared_cmd)
            if ok:
                self._clear_runtime_vendor(vendor_dir)
                return []

            ok3, out3 = _run([*uv_base, *python_args])
            if ok3:
                self._clear_runtime_vendor(vendor_dir)
                return []

            raise RuntimeError(
                f"failed to install shared dependencies for skill '{slot.skill_name}':\n"
                f"pip(shared) -> {out}\n"
                f"uv(shared) -> {out3}"
            )

        # Default non-service dependencies are isolated from the active core
        # interpreter in the runtime bucket vendor overlay.
        if not has_requirements_file and _vendor_satisfies_requirements(vendor_dir, python_args):
            _log.info(
                "reusing satisfied runtime vendor dependencies skill=%s vendor=%s",
                slot.skill_name,
                vendor_dir,
            )
            return [str(vendor_dir)]
        vendor_dir.mkdir(parents=True, exist_ok=True)
        ensure_dependency_disk_budget(
            vendor_dir,
            python_args,
            has_requirements_file=has_requirements_file,
            skill_name=slot.skill_name,
        )
        vendor_cmd = [
            *base_cmd,
            "--target",
            str(vendor_dir),
            "--no-warn-script-location",
            *python_args,
        ]
        ok2, out2 = _run(vendor_cmd)
        if not ok2 and ("No module named pip" in out2 or "No module named pip" in out2.replace("\r", "\n")):
            _run([str(sys.executable), "-m", "ensurepip", "--upgrade"])  # best-effort
            ok2, out2 = _run(vendor_cmd)
        if ok2:
            self._write_json_object(marker_path, vendor_marker)
            return [str(vendor_dir)]

        # Last resort: try `uv pip install --target` (if available)
        uv_vendor = [*uv_base, "--target", str(vendor_dir), *python_args]
        ok4, out4 = _run(uv_vendor)
        if ok4:
            self._write_json_object(marker_path, vendor_marker)
            return [str(vendor_dir)]

        # Failed all strategies
        raise RuntimeError(
            f"failed to install dependencies for skill '{slot.skill_name}':\n"
            f"pip(target) -> {out2}\n"
            f"uv(target) -> {out4}"
        )

    def _dependency_install_mode(self, manifest: Mapping[str, Any]) -> str:
        runtime_cfg = manifest.get("runtime") or {}
        env_cfg = runtime_cfg.get("env") if isinstance(runtime_cfg, Mapping) else {}
        runtime_kind = runtime_cfg.get("kind") if isinstance(runtime_cfg, Mapping) else None
        if not isinstance(env_cfg, Mapping):
            env_cfg = {}

        raw_mode = env_cfg.get("dependency_mode") or env_cfg.get("install_mode")
        if raw_mode is None and runtime_kind != "service":
            raw_mode = env_cfg.get("mode")
        mode = str(raw_mode or "auto").strip().lower()
        if mode in {"", "auto", "vendor"}:
            return "vendor"
        if mode in {"shared", "core", "global"}:
            return "shared"
        if mode == "venv":
            raise SkillDependencyIsolationError(
                "runtime.env.mode: venv is only supported for runtime.kind: service skills"
            )
        raise SkillDependencyIsolationError(f"unsupported runtime.env.mode for Python dependency install: {mode}")

    def _dependency_policy_scan_args(self, python_args: list[str], *, requirements_file: Path) -> list[str]:
        args = list(python_args)
        if not requirements_file.exists():
            return args
        try:
            text = requirements_file.read_text(encoding="utf-8")
        except Exception:
            return args
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            try:
                args.extend(shlex.split(stripped, comments=True, posix=True))
            except ValueError:
                args.extend(stripped.split())
        return args

    def _allow_heavy_in_process_dependencies(self, manifest: Mapping[str, Any]) -> bool:
        runtime_cfg = manifest.get("runtime") or {}
        env_cfg = runtime_cfg.get("env") if isinstance(runtime_cfg, Mapping) else {}
        if not isinstance(runtime_cfg, Mapping):
            runtime_cfg = {}
        if not isinstance(env_cfg, Mapping):
            env_cfg = {}
        keys = (
            "allow_heavy_dependencies",
            "allow_native_dependencies",
            "allow_unsafe_dependencies",
            "allow_heavy_vendor",
            "allow_native_vendor",
        )
        for cfg in (env_cfg, runtime_cfg):
            if any(self._manifest_bool(cfg.get(key)) for key in keys):
                return True
        return False

    @staticmethod
    def _manifest_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return False

    def _clear_runtime_vendor(self, vendor_dir: Path) -> None:
        if not vendor_dir.exists():
            return
        for child in vendor_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except FileNotFoundError:
                    pass

    def _constraints_file(self) -> Path | None:
        candidates: list[Path] = []
        workspace = self.ctx.paths.workspace_dir()
        candidates.append(workspace / "constraints.txt")
        candidates.append(workspace / "requirements" / "constraints.txt")
        package_dir = getattr(self.ctx.paths, "package_dir", None)
        if callable(package_dir):
            package_dir = package_dir()
        if package_dir:
            package_root = Path(package_dir).resolve().parent
            candidates.append(package_root / "constraints.txt")
            candidates.append(package_root / "requirements" / "constraints.txt")
        for candidate in candidates:
            if candidate.exists():
                return candidate
        return None

    def _repo_root_for_dependency_resolution(self) -> Path | None:
        repo_root_attr = getattr(self.ctx.paths, "repo_root", None)
        try:
            repo_root = repo_root_attr() if callable(repo_root_attr) else repo_root_attr
        except Exception:
            return None
        if not repo_root:
            return None
        try:
            return Path(repo_root).expanduser().resolve()
        except Exception:
            return None

    def _collect_dependencies(self, manifest: Mapping[str, Any]) -> list[str]:
        deps = manifest.get("dependencies") or []
        runtime_cfg = manifest.get("runtime") or {}
        runtime_deps = runtime_cfg.get("dependencies") or []
        combined: list[str] = []
        for value in list(deps) + list(runtime_deps):
            if not value:
                continue
            if isinstance(value, str):
                combined.append(value)
            elif isinstance(value, Mapping) and "name" in value:
                version = value.get("version")
                combined.append(f"{value['name']}{version or ''}")
        return combined

    def _read_json_object(self, path: Path) -> dict[str, Any]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return dict(payload) if isinstance(payload, dict) else {}

    def _deep_merge_json(self, base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
        merged = dict(base)
        for key, value in overlay.items():
            existing = merged.get(key)
            if isinstance(existing, dict) and isinstance(value, Mapping):
                merged[key] = self._deep_merge_json(existing, value)
            else:
                merged[key] = value
        return merged

    def _write_json_object(self, path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _sync_skill_env(self, *, env: SkillRuntimeEnvironment, skill_dir: Path, slot: SkillSlotPaths) -> None:
        store_path = slot.skill_env_path
        staged_skill_root = slot.src_dir / "skills" / slot.skill_name
        merged: dict[str, Any] = {}
        found = False
        candidates = [
            skill_dir / ".skill_env.json",
            skill_dir / ".skill_memory.json",
            staged_skill_root / ".skill_env.json",
            staged_skill_root / ".skill_memory.json",
            slot.legacy_skill_memory_path,
            slot.legacy_skill_env_path,
            slot.files_dir / ".skill_env.json",
            store_path,
        ]
        for candidate in candidates:
            if not candidate.exists() or not candidate.is_file():
                continue
            payload = self._read_json_object(candidate)
            if not payload:
                continue
            merged = self._deep_merge_json(merged, payload)
            found = True
        if found:
            self._write_json_object(store_path, merged)

    def _remove_tree_contents(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        for child in list(path.iterdir()):
            if child.is_dir():
                self._remove_tree(child)
            else:
                try:
                    child.unlink()
                except FileNotFoundError:
                    pass

    def _copy_tree_contents(self, source: Path, target: Path) -> int:
        self._remove_tree_contents(target)
        copied = 0
        if not source.exists():
            return copied
        for child in source.iterdir():
            destination = target / child.name
            if child.is_dir():
                shutil.copytree(child, destination, dirs_exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(child, destination)
            copied += 1
        return copied

    def _adopt_legacy_skill_state(
        self,
        *,
        skill_name: str,
        target_state_dir: Path,
        marker_path: Path,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Stage one legacy core-state directory into the versioned skill runtime.

        The legacy directory remains authoritative until activation succeeds. A
        second, refresh copy immediately before the runtime pointer switch closes
        the prepare-to-activate window without making a failed candidate consume
        or mutate the old runtime's state.
        """

        state_root = Path(self.ctx.paths.state_dir()).expanduser().resolve()
        legacy_root = (state_root / "skills").resolve()
        source = (legacy_root / skill_name).resolve()
        try:
            source.relative_to(legacy_root)
        except ValueError:
            raise ValueError(f"invalid skill identity for legacy state adoption: {skill_name}") from None
        result: dict[str, Any] = {
            "schema": "adaos.skill_state.legacy_adoption.v1",
            "skill": skill_name,
            "source": str(source),
            "target": str(target_state_dir),
            "marker": str(marker_path),
        }
        marker = self._read_json_dict(marker_path)
        legacy_marker_path = (
            target_state_dir.parent / "internal" / "legacy-state-adoption.json"
        )
        if (
            not marker
            and legacy_marker_path != marker_path
            and legacy_marker_path.is_file()
        ):
            legacy_marker = self._read_json_dict(legacy_marker_path)
            if (
                legacy_marker.get("schema") == result["schema"]
                and str(legacy_marker.get("skill") or "") == skill_name
                and str(legacy_marker.get("source") or "") == str(source)
            ):
                marker = {**legacy_marker, "marker": str(marker_path)}
                self._write_json_object(marker_path, marker)
                legacy_marker_path.unlink(missing_ok=True)
        if not source.is_dir():
            return {**result, "ok": True, "skipped": True, "reason": "legacy_state_absent"}

        existing = list(target_state_dir.iterdir()) if target_state_dir.is_dir() else []
        adopted_before = (
            marker.get("schema") == result["schema"]
            and str(marker.get("source") or "") == str(source)
        )
        if existing and not adopted_before:
            raise RuntimeError(
                "legacy skill state conflicts with an independently initialized versioned state; "
                f"skill={skill_name} source={source} target={target_state_dir}"
            )
        if adopted_before and not refresh:
            return {**result, "ok": True, "skipped": True, "reason": "already_staged"}

        copied = self._copy_tree_contents(source, target_state_dir)
        receipt = {
            **result,
            "ok": True,
            "skipped": False,
            "phase": "activation_refresh" if refresh else "prepare",
            "copied_entries": copied,
            "staged_at": datetime.now(timezone.utc).isoformat(),
        }
        self._write_json_object(marker_path, receipt)
        return receipt

    def _archive_adopted_legacy_skill_state(
        self,
        *,
        skill_name: str,
        target_state_dir: Path,
        marker_path: Path,
    ) -> dict[str, Any]:
        """Move adopted legacy state out of core state after a healthy activation."""

        marker = self._read_json_dict(marker_path)
        source_text = str(marker.get("source") or "").strip()
        if marker.get("schema") != "adaos.skill_state.legacy_adoption.v1" or not source_text:
            return {"ok": True, "skipped": True, "reason": "no_staged_legacy_state"}
        source = Path(source_text).expanduser().resolve()
        expected = (Path(self.ctx.paths.state_dir()).expanduser().resolve() / "skills" / skill_name).resolve()
        if source != expected or not source.is_dir():
            return {"ok": True, "skipped": True, "reason": "legacy_state_absent"}
        source_has_entries = any(source.iterdir())
        target_has_entries = target_state_dir.is_dir() and any(target_state_dir.iterdir())
        if source_has_entries and not target_has_entries:
            raise RuntimeError(f"refusing to archive legacy state without materialized target: {skill_name}")

        base_dir = Path(self.ctx.paths.base_dir()).expanduser().resolve()
        archive_root = (base_dir / "private" / "skill-state-migrations" / skill_name).resolve()
        archive_root.mkdir(parents=True, exist_ok=True)
        archive = archive_root / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        source.replace(archive)
        receipt = {
            **marker,
            "archived": True,
            "archived_at": datetime.now(timezone.utc).isoformat(),
            "archive": str(archive),
        }
        self._write_json_object(marker_path, receipt)
        return {"ok": True, "skipped": False, "source": str(source), "archive": str(archive)}

    def _data_migration_config(self, resolved_manifest: Mapping[str, Any]) -> dict[str, Any]:
        config = resolved_manifest.get("data_migration")
        if isinstance(config, Mapping):
            return dict(config)
        tool_name = resolved_manifest.get("data_migration_tool")
        if isinstance(tool_name, str) and tool_name.strip():
            return {"tool": tool_name.strip()}
        return {}

    def _data_migration_file(self, *, skill_dir: Path, config: Mapping[str, Any]) -> Path | None:
        raw = config.get("file") if isinstance(config, Mapping) else None
        relative = str(raw or "migrations/data_migration.py").strip()
        if not relative:
            relative = "migrations/data_migration.py"
        candidate = (skill_dir / relative).resolve()
        try:
            candidate.relative_to(skill_dir.resolve())
        except ValueError:
            raise ValueError(f"data migration file must stay inside skill source: {relative}") from None
        return candidate if candidate.is_file() else None

    def _lifecycle_config(self, resolved_manifest: Mapping[str, Any]) -> dict[str, str]:
        config = resolved_manifest.get("lifecycle")
        out: dict[str, str] = {}
        if isinstance(config, Mapping):
            for key in ("persist_before_switch", "after_activate", "rehydrate", "before_deactivate", "dispose", "drain"):
                value = config.get(key)
                if isinstance(value, str) and value.strip():
                    out[key] = value.strip()
        for key in ("persist_before_switch", "after_activate", "rehydrate", "before_deactivate", "dispose", "drain"):
            value = resolved_manifest.get(key)
            if isinstance(value, str) and value.strip() and key not in out:
                out[key] = value.strip()
        return out

    def _prepared_lifecycle_state(self) -> dict[str, Any]:
        return {
            "persist": {"ok": False, "skipped": True, "reason": "not_activated"},
            "migrate": {},
            "drain": {"ok": False, "skipped": True, "reason": "not_triggered"},
            "dispose": {"ok": False, "skipped": True, "reason": "not_triggered"},
            "after_activate": {"ok": False, "skipped": True, "reason": "not_activated"},
            "rehydrate": {"ok": False, "skipped": True, "reason": "not_activated"},
            "before_deactivate": {"ok": False, "skipped": True, "reason": "not_triggered"},
            "rollback": {"ok": False, "skipped": True, "reason": "not_triggered"},
            "healthcheck": {},
        }

    def _slot_lifecycle_state(self, *, metadata: Mapping[str, Any], slot: str) -> dict[str, Any]:
        slots = metadata.get("slots")
        if isinstance(slots, Mapping):
            current = slots.get(slot)
            if isinstance(current, Mapping):
                value = current.get("lifecycle")
                if isinstance(value, Mapping):
                    state = self._prepared_lifecycle_state()
                    state.update({str(k): v for k, v in value.items()})
                    return state
        return self._prepared_lifecycle_state()

    def _mark_slot_activation_pending(
        self, env: SkillRuntimeEnvironment, version: str, slot: str,
        metadata: dict[str, Any], lifecycle: dict[str, Any],
    ) -> None:
        # Fresh preparation already blocks execution. A previously activated
        # target needs a durable phase before the current selection changes.
        if runtime_activation_blocker({"lifecycle": lifecycle}) == "runtime_activation_pending":
            return
        target = metadata.setdefault("slots", {}).setdefault(slot, {})
        target["lifecycle"] = {**lifecycle, "healthcheck": {"ok": False, "stage": "activate", "pending": True}}
        env.write_version_metadata(version, metadata)

    @staticmethod
    def _retain_restored_slot_healthcheck(
        lifecycle: dict[str, Any], previous: Any, version: str, slot: str,
    ) -> None:
        rollback = lifecycle["rollback"]
        if (
            rollback.get("ok") is True
            and rollback.get("restored_active_version") == version
            and rollback.get("restored_active_slot") == slot
            and isinstance(previous, Mapping)
            and runtime_activation_blocker({"lifecycle": {"healthcheck": previous}}) is None
        ):
            rollback["failed_activation_healthcheck"] = lifecycle["healthcheck"]
            lifecycle["healthcheck"] = dict(previous)

    def _read_json_dict(self, path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _run_slot_tool(
        self,
        *,
        env: SkillRuntimeEnvironment,
        slot: SkillSlotPaths,
        resolved_manifest: Mapping[str, Any],
        tool_name: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        tools = resolved_manifest.get("tools") or {}
        tool_spec = tools.get(tool_name) if isinstance(tools, Mapping) else None
        if not isinstance(tool_spec, Mapping):
            raise KeyError(f"lifecycle tool '{tool_name}' not found in resolved manifest")
        module = tool_spec.get("module")
        attr = tool_spec.get("callable") or tool_name
        runtime_cfg = resolved_manifest.get("runtime") if isinstance(resolved_manifest.get("runtime"), Mapping) else {}
        python_paths = runtime_cfg.get("python_paths") if isinstance(runtime_cfg, Mapping) else []
        extra_paths = [Path(p) for p in python_paths if isinstance(p, str) and p]

        ctx = self.ctx
        previous = ctx.skill_ctx.get()
        prev_env = os.environ.get("ADAOS_SKILL_ENV_PATH")
        prev_memory = os.environ.get("ADAOS_SKILL_MEMORY_PATH")
        prev_state = os.environ.get("ADAOS_SKILL_STATE_DIR")
        prev_internal_root = os.environ.get("ADAOS_SKILL_INTERNAL_DATA_ROOT")
        prev_internal_active = os.environ.get("ADAOS_SKILL_INTERNAL_ACTIVE_PATH")
        prev_internal_target = os.environ.get("ADAOS_SKILL_INTERNAL_TARGET_PATH")
        prev_secrets = ctx.secrets
        ctx.secrets = SecretsService(SkillSecretsBackend(slot.data_root / "files" / "secrets.json"), ctx.caps)
        skill_dir = slot.src_dir / "skills" / slot.skill_name

        def _call_tool() -> Any:
            with use_ctx(ctx):
                return execute_tool(
                    skill_dir,
                    module=module,
                    attr=attr,
                    payload=payload,
                    extra_paths=extra_paths,
                )

        try:
            if not ctx.skill_ctx.set(slot.skill_name, skill_dir):
                raise RuntimeError(f"failed to establish context for skill '{slot.skill_name}'")
            os.environ["ADAOS_SKILL_ENV_PATH"] = str(slot.skill_env_path)
            os.environ["ADAOS_SKILL_MEMORY_PATH"] = str(slot.skill_memory_path)
            os.environ["ADAOS_SKILL_STATE_DIR"] = str(slot.state_dir)
            os.environ["ADAOS_SKILL_INTERNAL_DATA_ROOT"] = str(slot.internal_data_dir)
            os.environ["ADAOS_SKILL_INTERNAL_ACTIVE_PATH"] = str(slot.internal_data_dir)
            os.environ["ADAOS_SKILL_INTERNAL_TARGET_PATH"] = str(slot.internal_data_dir)
            with _bound_skill_owner_identity(ctx):
                result = _call_tool()
        finally:
            ctx.secrets = prev_secrets
            if previous is None:
                ctx.skill_ctx.clear()
            else:
                ctx.skill_ctx.set(previous.name, Path(previous.path))
            if prev_env is None:
                os.environ.pop("ADAOS_SKILL_ENV_PATH", None)
            else:
                os.environ["ADAOS_SKILL_ENV_PATH"] = prev_env
            if prev_memory is None:
                os.environ.pop("ADAOS_SKILL_MEMORY_PATH", None)
            else:
                os.environ["ADAOS_SKILL_MEMORY_PATH"] = prev_memory
            if prev_state is None:
                os.environ.pop("ADAOS_SKILL_STATE_DIR", None)
            else:
                os.environ["ADAOS_SKILL_STATE_DIR"] = prev_state
            if prev_internal_root is None:
                os.environ.pop("ADAOS_SKILL_INTERNAL_DATA_ROOT", None)
            else:
                os.environ["ADAOS_SKILL_INTERNAL_DATA_ROOT"] = prev_internal_root
            if prev_internal_active is None:
                os.environ.pop("ADAOS_SKILL_INTERNAL_ACTIVE_PATH", None)
            else:
                os.environ["ADAOS_SKILL_INTERNAL_ACTIVE_PATH"] = prev_internal_active
            if prev_internal_target is None:
                os.environ.pop("ADAOS_SKILL_INTERNAL_TARGET_PATH", None)
            else:
                os.environ["ADAOS_SKILL_INTERNAL_TARGET_PATH"] = prev_internal_target

        return result if isinstance(result, dict) else {"result": result}

    def _run_data_migration_tool(
        self,
        *,
        env: SkillRuntimeEnvironment,
        slot: SkillSlotPaths,
        resolved_manifest: Mapping[str, Any],
        skill_dir: Path,
        python_paths: Iterable[str],
        tool_name: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        tools = resolved_manifest.get("tools") or {}
        tool_spec = tools.get(tool_name) if isinstance(tools, Mapping) else None
        if not isinstance(tool_spec, Mapping):
            raise KeyError(f"data migration tool '{tool_name}' not found in resolved manifest")
        module = tool_spec.get("module")
        attr = tool_spec.get("callable") or tool_name
        extra_paths = [Path(p) for p in python_paths if p]

        ctx = self.ctx
        previous = ctx.skill_ctx.get()
        prev_env = os.environ.get("ADAOS_SKILL_ENV_PATH")
        prev_memory = os.environ.get("ADAOS_SKILL_MEMORY_PATH")
        prev_state = os.environ.get("ADAOS_SKILL_STATE_DIR")
        prev_internal_root = os.environ.get("ADAOS_SKILL_INTERNAL_DATA_ROOT")
        prev_internal_active = os.environ.get("ADAOS_SKILL_INTERNAL_ACTIVE_PATH")
        prev_internal_target = os.environ.get("ADAOS_SKILL_INTERNAL_TARGET_PATH")
        prev_secrets = ctx.secrets
        ctx.secrets = SecretsService(SkillSecretsBackend(slot.data_root / "files" / "secrets.json"), ctx.caps)

        def _call_tool() -> Any:
            with use_ctx(ctx):
                return execute_tool(
                    skill_dir,
                    module=module,
                    attr=attr,
                    payload=payload,
                    extra_paths=extra_paths,
                )

        try:
            if not ctx.skill_ctx.set(slot.skill_name, skill_dir):
                raise RuntimeError(f"failed to establish context for skill '{slot.skill_name}'")
            os.environ["ADAOS_SKILL_ENV_PATH"] = str(slot.skill_env_path)
            os.environ["ADAOS_SKILL_MEMORY_PATH"] = str(slot.skill_memory_path)
            os.environ["ADAOS_SKILL_STATE_DIR"] = str(slot.state_dir)
            os.environ["ADAOS_SKILL_INTERNAL_DATA_ROOT"] = str(slot.internal_data_dir)
            os.environ["ADAOS_SKILL_INTERNAL_ACTIVE_PATH"] = str(payload.get("source_internal_dir") or "")
            os.environ["ADAOS_SKILL_INTERNAL_TARGET_PATH"] = str(payload.get("target_internal_dir") or "")
            with _bound_skill_owner_identity(ctx):
                result = _call_tool()
        finally:
            ctx.secrets = prev_secrets
            if previous is None:
                ctx.skill_ctx.clear()
            else:
                ctx.skill_ctx.set(previous.name, Path(previous.path))
            if prev_env is None:
                os.environ.pop("ADAOS_SKILL_ENV_PATH", None)
            else:
                os.environ["ADAOS_SKILL_ENV_PATH"] = prev_env
            if prev_memory is None:
                os.environ.pop("ADAOS_SKILL_MEMORY_PATH", None)
            else:
                os.environ["ADAOS_SKILL_MEMORY_PATH"] = prev_memory
            if prev_state is None:
                os.environ.pop("ADAOS_SKILL_STATE_DIR", None)
            else:
                os.environ["ADAOS_SKILL_STATE_DIR"] = prev_state
            if prev_internal_root is None:
                os.environ.pop("ADAOS_SKILL_INTERNAL_DATA_ROOT", None)
            else:
                os.environ["ADAOS_SKILL_INTERNAL_DATA_ROOT"] = prev_internal_root
            if prev_internal_active is None:
                os.environ.pop("ADAOS_SKILL_INTERNAL_ACTIVE_PATH", None)
            else:
                os.environ["ADAOS_SKILL_INTERNAL_ACTIVE_PATH"] = prev_internal_active
            if prev_internal_target is None:
                os.environ.pop("ADAOS_SKILL_INTERNAL_TARGET_PATH", None)
            else:
                os.environ["ADAOS_SKILL_INTERNAL_TARGET_PATH"] = prev_internal_target

        return result if isinstance(result, dict) else {"result": result}

    def _run_data_migration_file(
        self,
        *,
        slot: SkillSlotPaths,
        migration_file: Path,
        skill_dir: Path,
        python_paths: Iterable[str],
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        spec = importlib.util.spec_from_file_location(
            f"adaos_skill_{slot.skill_name}_data_migration",
            migration_file,
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"failed to load data migration file: {migration_file}")
        module = importlib.util.module_from_spec(spec)
        extra_paths = [str(Path(p)) for p in python_paths if p]
        src_root = str(slot.src_dir)

        ctx = self.ctx
        previous = ctx.skill_ctx.get()
        prev_env = os.environ.get("ADAOS_SKILL_ENV_PATH")
        prev_memory = os.environ.get("ADAOS_SKILL_MEMORY_PATH")
        prev_state = os.environ.get("ADAOS_SKILL_STATE_DIR")
        prev_internal_root = os.environ.get("ADAOS_SKILL_INTERNAL_DATA_ROOT")
        prev_internal_active = os.environ.get("ADAOS_SKILL_INTERNAL_ACTIVE_PATH")
        prev_internal_target = os.environ.get("ADAOS_SKILL_INTERNAL_TARGET_PATH")
        prev_secrets = ctx.secrets
        ctx.secrets = SecretsService(SkillSecretsBackend(slot.data_root / "files" / "secrets.json"), ctx.caps)

        try:
            if not ctx.skill_ctx.set(slot.skill_name, skill_dir):
                raise RuntimeError(f"failed to establish context for skill '{slot.skill_name}'")
            os.environ["ADAOS_SKILL_ENV_PATH"] = str(slot.skill_env_path)
            os.environ["ADAOS_SKILL_MEMORY_PATH"] = str(slot.skill_memory_path)
            os.environ["ADAOS_SKILL_STATE_DIR"] = str(slot.state_dir)
            os.environ["ADAOS_SKILL_INTERNAL_DATA_ROOT"] = str(slot.internal_data_dir)
            os.environ["ADAOS_SKILL_INTERNAL_ACTIVE_PATH"] = str(payload.get("source_internal_dir") or "")
            os.environ["ADAOS_SKILL_INTERNAL_TARGET_PATH"] = str(payload.get("target_internal_dir") or "")
            with _bound_skill_owner_identity(ctx):
                with isolated_skill_import_state(
                    skill_dir,
                    extra_paths=[Path(src_root), *(Path(item) for item in extra_paths)],
                ):
                    with use_ctx(ctx):
                        spec.loader.exec_module(module)
                        migrate = getattr(module, "migrate", None)
                        if not callable(migrate):
                            raise AttributeError(f"data migration file must expose migrate(payload): {migration_file}")
                        result = migrate(dict(payload))
        finally:
            ctx.secrets = prev_secrets
            if previous is None:
                ctx.skill_ctx.clear()
            else:
                ctx.skill_ctx.set(previous.name, Path(previous.path))
            if prev_env is None:
                os.environ.pop("ADAOS_SKILL_ENV_PATH", None)
            else:
                os.environ["ADAOS_SKILL_ENV_PATH"] = prev_env
            if prev_memory is None:
                os.environ.pop("ADAOS_SKILL_MEMORY_PATH", None)
            else:
                os.environ["ADAOS_SKILL_MEMORY_PATH"] = prev_memory
            if prev_state is None:
                os.environ.pop("ADAOS_SKILL_STATE_DIR", None)
            else:
                os.environ["ADAOS_SKILL_STATE_DIR"] = prev_state
            if prev_internal_root is None:
                os.environ.pop("ADAOS_SKILL_INTERNAL_DATA_ROOT", None)
            else:
                os.environ["ADAOS_SKILL_INTERNAL_DATA_ROOT"] = prev_internal_root
            if prev_internal_active is None:
                os.environ.pop("ADAOS_SKILL_INTERNAL_ACTIVE_PATH", None)
            else:
                os.environ["ADAOS_SKILL_INTERNAL_ACTIVE_PATH"] = prev_internal_active
            if prev_internal_target is None:
                os.environ.pop("ADAOS_SKILL_INTERNAL_TARGET_PATH", None)
            else:
                os.environ["ADAOS_SKILL_INTERNAL_TARGET_PATH"] = prev_internal_target

        return result if isinstance(result, dict) else {"result": result}

    def _invoke_slot_lifecycle_hook(
        self,
        *,
        env: SkillRuntimeEnvironment,
        slot: SkillSlotPaths,
        resolved_manifest: Mapping[str, Any],
        hook_key: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        config = self._lifecycle_config(resolved_manifest)
        tool_name = str(config.get(hook_key) or "").strip()
        if not tool_name:
            return {"ok": True, "skipped": True, "hook": hook_key, "tool": ""}
        tools = resolved_manifest.get("tools") or {}
        tool_spec = tools.get(tool_name) if isinstance(tools, Mapping) else None
        permissions = (
            tool_spec.get("permissions") or []
            if isinstance(tool_spec, Mapping)
            else []
        )
        with verified_lifecycle_authority(
            skill_name=slot.skill_name,
            hook_key=hook_key,
            tool_name=tool_name,
            permissions=permissions,
        ):
            result = self._run_slot_tool(
                env=env,
                slot=slot,
                resolved_manifest=resolved_manifest,
                tool_name=tool_name,
                payload=payload,
            )
        return {"ok": True, "skipped": False, "hook": hook_key, "tool": tool_name, "result": result}

    def _invoke_persist_before_switch(
        self,
        *,
        env: SkillRuntimeEnvironment,
        name: str,
        target_version: str,
        metadata: Mapping[str, Any],
    ) -> dict[str, Any]:
        current_version = env.resolve_active_version()
        if not current_version:
            return {"ok": True, "skipped": True, "hook": "persist_before_switch", "reason": "no_active_version"}
        current_slot = env.read_active_slot(current_version)
        current_paths = env.build_slot_paths(current_version, current_slot)
        manifest_path = current_paths.resolved_manifest
        resolved_manifest = self._read_json_dict(manifest_path)
        if not resolved_manifest:
            return {"ok": True, "skipped": True, "hook": "persist_before_switch", "reason": "no_resolved_manifest"}
        return self._invoke_slot_lifecycle_hook(
            env=env,
            slot=current_paths,
            resolved_manifest=resolved_manifest,
            hook_key="persist_before_switch",
            payload={
                "skill": name,
                "current_version": current_version,
                "current_slot": current_slot,
                "target_version": target_version,
                "state": "persist_before_switch",
            },
        )

    def _invoke_dispose_before_switch(
        self,
        *,
        env: SkillRuntimeEnvironment,
        name: str,
        target_version: str,
        target_slot: str,
        previous_active_version: str | None,
        previous_active_slot: str | None,
    ) -> dict[str, Any]:
        previous_version = str(previous_active_version or "").strip()
        previous_slot = str(previous_active_slot or "").strip().upper()
        if not previous_version or previous_slot not in {"A", "B"}:
            return {"ok": True, "skipped": True, "hook": "dispose", "reason": "no_previous_runtime"}
        if (previous_version, previous_slot) == (
            str(target_version or "").strip(),
            str(target_slot or "").strip().upper(),
        ):
            return {
                "ok": True,
                "skipped": True,
                "hook": "dispose",
                "reason": "runtime_selection_unchanged",
            }
        previous_paths = env.build_slot_paths(previous_version, previous_slot)
        previous_manifest = self._read_json_dict(previous_paths.resolved_manifest)
        if not previous_manifest:
            return {
                "ok": True,
                "skipped": True,
                "hook": "dispose",
                "reason": "previous_runtime_manifest_unavailable",
                "skill": name,
                "version": previous_version,
                "slot": previous_slot,
            }
        return self._invoke_slot_lifecycle_hook(
            env=env,
            slot=previous_paths,
            resolved_manifest=previous_manifest,
            hook_key="dispose",
            payload={
                "skill": name,
                "version": previous_version,
                "slot": previous_slot,
                "target_version": str(target_version or "").strip(),
                "target_slot": str(target_slot or "").strip().upper(),
                "reason": "runtime_slot_switch",
                "state": "disposing",
            },
        )

    def _invoke_shutdown_hooks(
        self,
        *,
        env: SkillRuntimeEnvironment,
        slot: SkillSlotPaths,
        resolved_manifest: Mapping[str, Any],
        payload: Mapping[str, Any],
        hooks: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        results: dict[str, Any] = {}
        hook_chain = tuple(str(item or "").strip() for item in (hooks or ("drain", "dispose", "before_deactivate")) if str(item or "").strip())
        for hook_key in hook_chain:
            try:
                results[hook_key] = self._invoke_slot_lifecycle_hook(
                    env=env,
                    slot=slot,
                    resolved_manifest=resolved_manifest,
                    hook_key=hook_key,
                    payload=payload,
                )
            except Exception as exc:
                results[hook_key] = {
                    "ok": False,
                    "skipped": False,
                    "hook": hook_key,
                    "error": str(exc),
                }
        return results

    def _invoke_active_runtime_lifecycle_hook(
        self,
        name: str,
        *,
        hook_key: str,
        reason: str,
        event_type: str,
        state: str,
    ) -> dict[str, Any]:
        status = self.runtime_status(name)
        entry: dict[str, Any] = {
            "ok": True,
            "skipped": False,
            "skill": name,
            "hook": hook_key,
            "reason": reason,
            "event_type": event_type,
            "version": str(status.get("version") or ""),
            "slot": str(status.get("active_slot") or ""),
        }
        if bool(status.get("deactivated")):
            entry["skipped"] = True
            entry["reason_detail"] = str(
                (status.get("deactivation") or {}).get("reason") or "runtime_deactivated"
            )
            return entry
        version = str(status.get("version") or "").strip()
        slot_name = str(status.get("active_slot") or "").strip().upper()
        if not version or slot_name not in {"A", "B"}:
            entry["skipped"] = True
            entry["reason_detail"] = "inactive_runtime"
            return entry
        env = self._runtime_env(name)
        slot = env.build_slot_paths(version, slot_name)
        resolved_manifest = self._read_json_dict(slot.resolved_manifest)
        if not resolved_manifest:
            entry["skipped"] = True
            entry["reason_detail"] = "missing_resolved_manifest"
            return entry
        hook_result = self._invoke_slot_lifecycle_hook(
            env=env,
            slot=slot,
            resolved_manifest=resolved_manifest,
            hook_key=hook_key,
            payload={
                "skill": name,
                "version": version,
                "slot": slot_name,
                "reason": reason,
                "event_type": event_type,
                "state": state,
            },
        )
        metadata = env.read_version_metadata(version)
        lifecycle = self._slot_lifecycle_state(metadata=metadata, slot=slot_name)
        lifecycle[hook_key] = hook_result
        metadata.setdefault("slots", {}).setdefault(slot_name, {})["lifecycle"] = lifecycle
        env.write_version_metadata(version, metadata)
        entry["hook_result"] = hook_result
        entry["ok"] = bool(hook_result.get("ok", True))
        entry["skipped"] = bool(hook_result.get("skipped", False))
        return entry

    def invoke_active_runtime_lifecycle_hook(
        self,
        name: str,
        *,
        hook_key: str,
        reason: str,
        event_type: str,
        state: str,
    ) -> dict[str, Any]:
        """Run an owner lifecycle hook even while normal Application work is fenced."""

        if hook_key not in {
            "drain",
            "dispose",
            "before_deactivate",
            "persist_before_switch",
            "rehydrate",
            "after_activate",
        }:
            raise ValueError("Unsupported active runtime lifecycle hook")
        return self._invoke_active_runtime_lifecycle_hook(
            name,
            hook_key=hook_key,
            reason=reason,
            event_type=event_type,
            state=state,
        )

    def dispose_runtime_process_resources(
        self,
        name: str,
        *,
        reason: str = "runtime_process_exit",
        event_type: str = "skill.runtime.process_exit",
    ) -> dict[str, Any]:
        """Release resources created by lifecycle hooks in this process only."""

        return self._invoke_active_runtime_lifecycle_hook(
            name,
            hook_key="dispose",
            reason=reason,
            event_type=event_type,
            state="disposing_process_resources",
        )

    def rehydrate_active_runtime(
        self,
        name: str,
        *,
        reason: str = "runtime_owner_rehydrate",
        event_type: str = "skill.runtime.owner_rehydrate",
        state: str = "rehydrating_owner_resources",
    ) -> dict[str, Any]:
        """Recreate active-skill process resources in the long-lived owner."""

        return self._invoke_active_runtime_lifecycle_hook(
            name,
            hook_key="rehydrate",
            reason=reason,
            event_type=event_type,
            state=state,
        )

    def shutdown_active_runtimes(
        self,
        *,
        reason: str = "runtime_shutdown",
        event_type: str = "subnet.stopping",
        hooks: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        hook_chain = tuple(str(item or "").strip() for item in (hooks or ("drain", "dispose", "before_deactivate")) if str(item or "").strip())
        items: list[dict[str, Any]] = []
        for row in self.reg.list():
            name = getattr(row, "name", None) or getattr(row, "id", None)
            if not name or not bool(getattr(row, "installed", True)):
                continue
            skill_name = str(name)
            entry: dict[str, Any] = {
                "skill": skill_name,
                "ok": True,
                "reason": reason,
                "event_type": event_type,
                "hooks": list(hook_chain),
                "active": False,
                "skipped": False,
            }
            try:
                status = self.runtime_status(skill_name)
            except Exception as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
                items.append(entry)
                continue
            entry["version"] = str(status.get("version") or "")
            entry["slot"] = str(status.get("active_slot") or "")
            entry["deactivated"] = bool(status.get("deactivated"))
            if bool(status.get("deactivated")):
                entry["skipped"] = True
                entry["reason_detail"] = str((status.get("deactivation") or {}).get("reason") or "already_deactivated")
                items.append(entry)
                continue
            version = str(status.get("version") or "").strip()
            slot_name = str(status.get("active_slot") or "").strip()
            if not version or not slot_name:
                entry["skipped"] = True
                entry["reason_detail"] = "inactive_runtime"
                items.append(entry)
                continue
            env = self._runtime_env(skill_name)
            slot = env.build_slot_paths(version, slot_name)
            resolved_manifest = self._read_json_dict(slot.resolved_manifest)
            if not resolved_manifest:
                entry["skipped"] = True
                entry["reason_detail"] = "missing_resolved_manifest"
                items.append(entry)
                continue
            metadata = env.read_version_metadata(version)
            lifecycle = self._slot_lifecycle_state(metadata=metadata, slot=slot_name)
            shutdown_payload = {
                "skill": skill_name,
                "version": version,
                "slot": slot_name,
                "reason": reason,
                "event_type": event_type,
                "state": "runtime_shutdown",
            }
            results = self._invoke_shutdown_hooks(
                env=env,
                slot=slot,
                resolved_manifest=resolved_manifest,
                payload=shutdown_payload,
                hooks=hook_chain,
            )
            lifecycle.update(results)
            metadata.setdefault("slots", {}).setdefault(slot_name, {})["lifecycle"] = lifecycle
            env.write_version_metadata(version, metadata)
            entry["active"] = True
            entry["lifecycle"] = lifecycle
            entry["hooks_result"] = results
            if any(isinstance(payload, Mapping) and payload.get("ok") is False for payload in results.values()):
                entry["ok"] = False
            items.append(entry)

        failed = [item for item in items if not bool(item.get("ok"))]
        active_total = sum(1 for item in items if bool(item.get("active")))
        skipped_total = sum(1 for item in items if bool(item.get("skipped")))
        return {
            "ok": not failed,
            "reason": reason,
            "event_type": event_type,
            "hooks": list(hook_chain),
            "total": len(items),
            "active_total": active_total,
            "failed_total": len(failed),
            "skipped_total": skipped_total,
            "skills": items,
        }

    def _restore_runtime_selection(
        self,
        *,
        env: SkillRuntimeEnvironment,
        previous_active_version: str | None,
        previous_active_slot: str | None,
        previous_deactivation: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "ok": True,
            "restored_active_version": str(previous_active_version or ""),
            "restored_active_slot": str(previous_active_slot or ""),
            "restored_deactivation": bool(previous_deactivation),
        }
        try:
            if previous_active_version:
                selection = self._runtime_selection_evidence(
                    env=env,
                    name=env.skill_name,
                    version=previous_active_version,
                    slot=previous_active_slot,
                )
                if not selection["valid"]:
                    raise RuntimeError(
                        "previous runtime selection is invalid: "
                        f"version={previous_active_version} slot={previous_active_slot or '-'} "
                        f"reason={selection['reason']}"
                    )
                env.set_active_slot(previous_active_version, str(previous_active_slot))
                env.active_version_marker().write_text(previous_active_version, encoding="utf-8")
                if previous_active_slot:
                    env.record_active_selection(previous_active_version, previous_active_slot)
            else:
                try:
                    env.active_version_marker().unlink(missing_ok=True)
                except Exception:
                    pass
                env.clear_runtime_selection()
            if previous_deactivation:
                env.write_deactivation(dict(previous_deactivation))
            else:
                env.clear_deactivation()
        except Exception as exc:
            result["ok"] = False
            result["error"] = str(exc)
        return result

    def _restore_and_rehydrate_runtime_selection(
        self,
        *,
        env: SkillRuntimeEnvironment,
        previous_active_version: str | None,
        previous_active_slot: str | None,
        previous_deactivation: Mapping[str, Any] | None,
        reason: str,
    ) -> dict[str, Any]:
        result = self._restore_runtime_selection(
            env=env,
            previous_active_version=previous_active_version,
            previous_active_slot=previous_active_slot,
            previous_deactivation=previous_deactivation,
        )
        if not result.get("ok") or not previous_active_version or not previous_active_slot:
            result["rehydrate"] = {
                "ok": bool(result.get("ok")),
                "skipped": True,
                "hook": "rehydrate",
                "reason": "runtime_selection_not_restored",
            }
            return result
        previous_paths = env.build_slot_paths(str(previous_active_version), str(previous_active_slot))
        previous_manifest = self._read_json_dict(previous_paths.resolved_manifest)
        try:
            result["rehydrate"] = self._invoke_slot_lifecycle_hook(
                env=env,
                slot=previous_paths,
                resolved_manifest=previous_manifest,
                hook_key="rehydrate",
                payload={
                    "skill": env.skill_name,
                    "version": str(previous_active_version),
                    "slot": str(previous_active_slot).upper(),
                    "reason": str(reason or "activation_rollback"),
                    "state": "active",
                    "rollback": True,
                },
            )
        except Exception as exc:
            result["ok"] = False
            result["rehydrate"] = {
                "ok": False,
                "skipped": False,
                "hook": "rehydrate",
                "error": str(exc),
            }
        return result

    def _runtime_selection_evidence(
        self,
        *,
        env: SkillRuntimeEnvironment,
        name: str,
        version: str | None,
        slot: str | None,
    ) -> dict[str, Any]:
        selected_version = str(version or "").strip()
        selected_slot = str(slot or "").strip().upper()
        if not selected_version:
            return {"valid": False, "reason": "missing_version", "version": "", "slot": selected_slot}
        if selected_slot not in {"A", "B"}:
            return {
                "valid": False,
                "reason": "invalid_slot",
                "version": selected_version,
                "slot": selected_slot,
            }

        return observe_slot(
            env, name, selected_version, selected_slot, env.read_version_metadata(selected_version),
        ).evidence

    def _record_slot_quarantine(
        self,
        *,
        env: SkillRuntimeEnvironment,
        payload: Mapping[str, Any],
    ) -> None:
        if (
            not bool(payload.get("deactivated"))
            or bool(payload.get("transient"))
            or str(payload.get("status") or "quarantined").strip() != "quarantined"
        ):
            return
        version = str(payload.get("version") or "").strip()
        slot = str(payload.get("slot") or "").strip().upper()
        if not version or slot not in {"A", "B"}:
            return
        metadata = env.read_version_metadata(version)
        slot_meta = metadata.setdefault("slots", {}).setdefault(slot, {})
        slot_meta["quarantine"] = {
            "quarantined": True,
            "reason": str(payload.get("reason") or "deactivated").strip(),
            "failure_kind": str(payload.get("failure_kind") or "").strip(),
            "failed_stage": str(payload.get("failed_stage") or "").strip(),
            "source": str(payload.get("source") or "").strip(),
            "operation_id": str(payload.get("operation_id") or "").strip(),
            "comment": str(payload.get("comment") or "").strip(),
            "updated_at": time.time(),
        }
        env.write_version_metadata(version, metadata)

    def _select_valid_rollback_runtime(
        self,
        *,
        env: SkillRuntimeEnvironment,
        name: str,
        current_version: str,
        current_slot: str,
    ) -> tuple[str, str]:
        candidates: list[tuple[str, str, str]] = []
        previous_selection = env.read_runtime_selection(previous=True)
        candidates.append(
            (
                str(previous_selection.get("version") or "").strip(),
                str(previous_selection.get("slot") or "").strip().upper(),
                "previous_selection",
            )
        )
        previous_marker = env.previous_marker(current_version)
        if previous_marker.exists():
            candidates.append(
                (
                    current_version,
                    previous_marker.read_text(encoding="utf-8").strip().upper(),
                    "previous_slot_marker",
                )
            )

        rejected: list[str] = []
        seen: set[tuple[str, str]] = set()
        deactivation = env.read_deactivation()
        for version, slot, source in candidates:
            identity = (version, slot)
            if not version or slot not in {"A", "B"} or identity == (current_version, current_slot) or identity in seen:
                continue
            seen.add(identity)
            if _deactivation_applies_to_runtime(deactivation, version=version, slot=slot):
                rejected.append(f"{source}:{version}/{slot}:quarantined_runtime")
                continue
            evidence = self._runtime_selection_evidence(
                env=env,
                name=name,
                version=version,
                slot=slot,
            )
            if evidence["valid"]:
                return version, slot
            rejected.append(f"{source}:{version}/{slot}:{evidence['reason']}")
        detail = ",".join(rejected) or "no_recorded_previous_selection"
        raise RuntimeError(
            "no valid previous runtime selection for rollback; "
            f"skill={name} active={current_version}/{current_slot} rejected={detail}"
        )

    def _prepare_bucket_data(
        self,
        *,
        env: SkillRuntimeEnvironment,
        slot: SkillSlotPaths,
        resolved_manifest: Mapping[str, Any],
        skill_dir: Path,
        python_paths: Iterable[str],
    ) -> dict[str, Any]:
        config = self._data_migration_config(resolved_manifest)
        target_version = str(resolved_manifest.get("version") or slot.version or "0.0.0")
        target_bucket = env.runtime_bucket(target_version)
        active_version = env.resolve_active_version()
        active_bucket = env.runtime_bucket(active_version) if active_version else ""
        target_data_root = slot.data_root
        target_dir = slot.internal_data_dir
        env.ensure_data_dirs(target_version)

        if active_version and active_bucket != target_bucket and (resolved_manifest.get('data_lifecycle') or {}).get('execution') == 'native_tools':
            from adaos.services.applications.native_data_adoption import is_adopted_native_data
            from adaos.services.applications.data_lifecycle import declared_databases
            from adaos.services.applications.sqlite_data_transition import verify_sqlite_schema
            if not is_adopted_native_data(target_data_root, resolved_manifest):
                raise RuntimeError('Native Application bucket upgrade requires its fenced data lifecycle; legacy bucket copying is forbidden')
            for relative, migrations in declared_databases(resolved_manifest).items():
                verify_sqlite_schema(target_data_root / relative, migrations)
            return {'mode': 'application_data_lifecycle', 'ok': True, 'skipped': True,
                'reason': 'fenced_data_already_adopted', 'bucket_migration': True,
                'source_version': active_version, 'source_runtime_bucket': active_bucket,
                'target_version': target_version, 'runtime_bucket': target_bucket,
                'data_root': str(target_data_root), 'internal_root': str(target_dir)}

        base_result = {
            "tool": "",
            "runtime_bucket": target_bucket,
            "data_root": str(target_data_root),
            "internal_root": str(target_dir),
            "target_version": target_version,
            "target_runtime_bucket": target_bucket,
            "bucket_migration": False,
        }
        if not active_version or active_bucket == target_bucket:
            legacy_state = self._adopt_legacy_skill_state(
                skill_name=slot.skill_name,
                target_state_dir=slot.state_dir,
                marker_path=slot.legacy_state_adoption_marker,
            )
            return {
                **base_result,
                "mode": "shared",
                "skipped": True,
                "reason": "same_runtime_bucket" if active_version else "no_active_version",
                "source_version": str(active_version or ""),
                "source_runtime_bucket": str(active_bucket or ""),
                "legacy_state": legacy_state,
            }

        metadata = env.read_version_metadata(target_version)
        previous_migration = metadata.get("bucket_data_migration")
        if isinstance(previous_migration, Mapping) and previous_migration.get("ok") is True:
            if previous_migration.get("source_runtime_bucket") == active_bucket:
                legacy_state = self._adopt_legacy_skill_state(
                    skill_name=slot.skill_name,
                    target_state_dir=slot.state_dir,
                    marker_path=slot.legacy_state_adoption_marker,
                )
                return {
                    **base_result,
                    "mode": "already_migrated",
                    "skipped": True,
                    "bucket_migration": True,
                    "source_version": active_version,
                    "source_runtime_bucket": active_bucket,
                    "previous": dict(previous_migration),
                    "legacy_state": legacy_state,
                }

        tool_name = str(config.get("tool") or "").strip()
        migration_file = self._data_migration_file(skill_dir=skill_dir, config=config)

        source_data_root = env.data_root(active_version)
        source_dir = source_data_root / "internal"
        if not tool_name and migration_file is None:
            copied = self._copy_tree_contents(source_data_root, target_data_root)
            env.ensure_data_dirs(target_version)
            legacy_state = self._adopt_legacy_skill_state(
                skill_name=slot.skill_name,
                target_state_dir=slot.state_dir,
                marker_path=slot.legacy_state_adoption_marker,
            )
            _log.warning(
                "skill data migration file missing; copied bucket data without schema mutation skill=%s source_version=%s target_version=%s source_bucket=%s target_bucket=%s",
                slot.skill_name,
                active_version,
                target_version,
                active_bucket,
                target_bucket,
            )
            return {
                **base_result,
                "mode": "copy",
                "ok": True,
                "skipped": True,
                "reason": "data_migration_file_missing",
                "source_version": active_version,
                "source_runtime_bucket": active_bucket,
                "source_data_root": str(source_data_root),
                "target_data_root": str(target_data_root),
                "copied_entries": copied,
                "bucket_migration": True,
                "legacy_state": legacy_state,
            }

        self._remove_tree_contents(target_data_root)
        env.ensure_data_dirs(target_version)
        payload = {
            "skill": slot.skill_name,
            "version": target_version,
            "runtime_slot": slot.slot,
            "source_version": active_version,
            "target_version": target_version,
            "source_runtime_bucket": active_bucket,
            "target_runtime_bucket": target_bucket,
            "source_data_root": str(source_data_root),
            "target_data_root": str(target_data_root),
            "source_internal_dir": str(source_dir),
            "target_internal_dir": str(target_dir),
            "data_root": str(target_data_root),
            "internal_root": str(target_dir),
            "source_exists": source_data_root.exists(),
        }
        try:
            if migration_file is not None:
                result = self._run_data_migration_file(
                    slot=slot,
                    migration_file=migration_file,
                    skill_dir=skill_dir,
                    python_paths=python_paths,
                    payload=payload,
                )
                mode = "file"
                tool_label = str(migration_file.relative_to(skill_dir))
            else:
                result = self._run_data_migration_tool(
                    env=env,
                    slot=slot,
                    resolved_manifest=resolved_manifest,
                    skill_dir=skill_dir,
                    python_paths=python_paths,
                    tool_name=tool_name,
                    payload=payload,
                )
                mode = "tool"
                tool_label = tool_name
        except Exception:
            self._remove_tree_contents(target_data_root)
            env.ensure_data_dirs(target_version)
            raise

        legacy_state = self._adopt_legacy_skill_state(
            skill_name=slot.skill_name,
            target_state_dir=slot.state_dir,
            marker_path=slot.legacy_state_adoption_marker,
        )
        return {
            **base_result,
            "mode": mode,
            "ok": True,
            "skipped": False,
            "tool": tool_label,
            "source_version": active_version,
            "source_runtime_bucket": active_bucket,
            "source_internal_dir": str(source_dir),
            "target_internal_dir": str(target_dir),
            "source_data_root": str(source_data_root),
            "target_data_root": str(target_data_root),
            "bucket_migration": True,
            "result": result,
            "legacy_state": legacy_state,
        }

    def _persist_skill_env(self, env: SkillRuntimeEnvironment, slot: SkillSlotPaths) -> None:
        source = slot.skill_env_path
        if not source.exists():
            return
        target = slot.skill_env_path
        if source.resolve() == target.resolve():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    def _slot_version(
        self,
        *,
        env: SkillRuntimeEnvironment,
        metadata: Mapping[str, Any],
        slot: str,
        fallback: str,
    ) -> str:
        slot_meta = (metadata.get("slots") or {}).get(slot) if isinstance(metadata.get("slots"), Mapping) else None
        if isinstance(slot_meta, Mapping):
            value = slot_meta.get("version")
            if isinstance(value, str) and value.strip():
                return value.strip()
            resolved = slot_meta.get("resolved_manifest")
            if isinstance(resolved, str) and resolved.strip():
                payload = self._read_json_dict(Path(resolved))
                value = payload.get("version")
                if isinstance(value, str) and value.strip():
                    return value.strip()
        candidate = env.build_slot_paths(fallback, slot).resolved_manifest
        payload = self._read_json_dict(candidate)
        value = payload.get("version")
        return value.strip() if isinstance(value, str) and value.strip() else fallback

    def _latest_prepared_version(self, env: SkillRuntimeEnvironment) -> Optional[str]:
        latest_version: Optional[str] = None
        latest_time: Optional[datetime] = None
        for version in env.list_versions():
            metadata = env.read_version_metadata(version)
            history = metadata.get("history", {})
            stamp = history.get("last_install_at")
            if not stamp:
                continue
            try:
                ts = datetime.fromisoformat(stamp)
            except ValueError:
                continue
            if latest_time is None or ts > latest_time:
                latest_time = ts
                latest_version = str(history.get("last_install_version") or version)
        return latest_version

    def _prune_runtime_history(
        self,
        *,
        env: SkillRuntimeEnvironment,
        current_version: str,
        previous_version: str | None,
    ) -> list[str]:
        keep_buckets = {env.runtime_bucket(current_version)}
        if previous_version:
            keep_buckets.add(env.runtime_bucket(previous_version))
        removed: list[str] = []
        if not env.runtime_root.exists():
            return removed
        for child in list(env.runtime_root.iterdir()):
            if not child.is_dir() or not env.is_runtime_bucket_name(child.name):
                continue
            if child.name in keep_buckets:
                continue
            try:
                self._remove_tree(child)
                removed.append(child.name)
            except Exception:
                _log.warning(
                    "failed to prune obsolete skill runtime bucket skill=%s bucket=%s current=%s previous=%s",
                    env.skill_name,
                    child.name,
                    current_version,
                    previous_version or "",
                    exc_info=True,
                )
        return removed

    def _preferred_activation_slot(
        self,
        env: SkillRuntimeEnvironment,
        version: str,
        metadata: Mapping[str, Any],
    ) -> str:
        history = metadata.get("history", {})
        preferred = history.get("last_install_slot")
        if preferred in {"A", "B"}:
            slot_paths = env.build_slot_paths(version, preferred)
            slot_meta = metadata.get("slots", {}).get(preferred, {})
            manifest_path = Path(slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest)
            slot_version = self._prepared_slot_version(slot_meta=slot_meta, manifest_path=manifest_path)
            if manifest_path.exists() and slot_version == str(version or "").strip():
                return preferred
        return env.select_inactive_slot(version)

    def _prepared_slot_version(self, *, slot_meta: Any, manifest_path: Path) -> str:
        if isinstance(slot_meta, Mapping):
            value = slot_meta.get("version")
            if isinstance(value, str) and value.strip():
                return value.strip()
        if manifest_path.exists():
            payload = self._read_json_dict(manifest_path)
            value = payload.get("version")
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def _policy_defaults(self) -> PolicyDefaults:
        settings = self.ctx.settings
        return PolicyDefaults(
            timeout_seconds=settings.default_wall_time_sec,
            retry_count=1,
            telemetry_enabled=True,
            sandbox_memory_mb=settings.default_max_rss_mb,
            sandbox_cpu_seconds=settings.default_cpu_time_sec,
        )

    def _policy_overrides(self) -> Dict[str, Any]:
        settings = self.ctx.settings
        return {
            "profile": getattr(settings, "profile", None),
            "default_wall_time_sec": getattr(settings, "default_wall_time_sec", None),
            "default_cpu_time_sec": getattr(settings, "default_cpu_time_sec", None),
            "default_max_rss_mb": getattr(settings, "default_max_rss_mb", None),
        }

    @staticmethod
    def _tool_timeout_seconds(tool_spec: Mapping[str, Any], default: float) -> float:
        raw = tool_spec.get("timeout_seconds")
        if raw is None:
            raw = tool_spec.get("timeout")
        try:
            if raw is not None:
                return float(raw)
        except Exception:
            pass
        return float(default)

    def _enrich_manifest(
        self,
        *,
        manifest: Mapping[str, Any],
        slot: SkillSlotPaths,
        interpreter: Path,
        python_paths: Iterable[str],
        defaults: PolicyDefaults,
        policy_overrides: Mapping[str, Any],
        skill_dir: Path,
    ) -> Dict[str, Any]:
        from adaos.services.skill.tool_contract import authored_tool_policy_fields

        runtime_manifest = manifest.get("runtime") if isinstance(manifest.get("runtime"), Mapping) else {}
        service_manifest = manifest.get("service") if isinstance(manifest.get("service"), Mapping) else None
        tools: Dict[str, Dict[str, Any]] = {}
        tool_entries = manifest.get("tools", []) or []
        default_tool = manifest.get("default_tool")
        for item in tool_entries:
            tool_name = item.get("name")
            if not tool_name:
                continue
            module_path, attr = self._resolve_tool_entry(tool_name, item, manifest)
            policy_fields = authored_tool_policy_fields(manifest, item)
            tools[tool_name] = {
                "name": tool_name,
                "module": module_path,
                "callable": attr,
                "timeout_seconds": self._tool_timeout_seconds(item, defaults.timeout_seconds),
                "retries": item.get("retries", defaults.retry_count),
                "schema": {
                    "input": item.get("input_schema"),
                    "output": item.get("output_schema"),
                },
                "permissions": policy_fields.pop("permissions"),
                "secrets": self._preserve_secret_placeholders(item.get("secrets", [])),
            }
            tools[tool_name].update(policy_fields)

        if not default_tool and len(tools) == 1:
            default_tool = next(iter(tools))

        data_migration = manifest.get("data_migration") if isinstance(manifest.get("data_migration"), Mapping) else {}
        data_migration_tool = str(
            data_migration.get("tool")
            or manifest.get("data_migration_tool")
            or ""
        ).strip()
        data_migration_entry = str(
            data_migration.get("entry")
            or data_migration.get("script")
            or manifest.get("data_migration_script")
            or ""
        ).strip()
        if not data_migration_tool and data_migration_entry:
            module_path, _, attr = data_migration_entry.partition(":")
            if module_path and attr:
                data_migration_tool = "__data_migration__"
                tools[data_migration_tool] = {
                    "name": data_migration_tool,
                    "module": module_path,
                    "callable": attr,
                    "timeout_seconds": defaults.timeout_seconds,
                    "retries": defaults.retry_count,
                    "schema": {"input": None, "output": None},
                    "permissions": manifest.get("permissions"),
                    "secrets": [],
                }
                data_migration = {**dict(data_migration), "tool": data_migration_tool, "entry": data_migration_entry}
        reserved_migration = skill_dir / "migrations" / "data_migration.py"
        if reserved_migration.is_file():
            data_migration = {
                **dict(data_migration),
                "file": "migrations/data_migration.py",
                "callable": "migrate",
            }

        resolved_runtime = {
            **dict(runtime_manifest),
            "type": runtime_manifest.get("type", "python"),
            "bucket": slot.root.parent.parent.name,
            "interpreter": str(interpreter),
            "src": str(slot.src_dir),
            "vendor": str(slot.vendor_dir),
            "venv": str(slot.venv_dir),
            "runtime_dir": str(slot.runtime_dir),
            "logs": str(slot.logs_dir),
            "tmp": str(slot.tmp_dir),
            "tests": str(slot.tests_dir),
            "python_paths": list(python_paths),
            "skill_env": str(slot.skill_env_path),
            "skill_memory": str(slot.skill_memory_path),
            "skill_state": str(slot.state_dir),
            "internal_data": str(slot.internal_data_dir),
        }

        return {
            "name": manifest.get("name", slot.skill_name),
            "version": manifest.get("version"),
            # These declarations participate in runtime authorization and UI
            # composition.  Keep them in the immutable resolved manifest so
            # admission never has to trust mutable workspace source.
            "webui_owner": str(manifest.get("webui_owner") or "").strip().lower(),
            "capabilities": sorted(
                {
                    str(item).strip().lower()
                    for item in (manifest.get("capabilities") or [])
                    if str(item).strip()
                }
            ),
            "runtime_bucket": slot.root.parent.parent.name,
            "slot": slot.slot,
            "source": str(skill_dir.resolve()),
            "runtime": resolved_runtime,
            "service": dict(service_manifest) if service_manifest is not None else None,
            "tools": tools,
            "default_tool": default_tool,
            "data_migration_tool": data_migration_tool,
            "data_migration": dict(data_migration) if data_migration_tool or data_migration else {},
            # Bucket preparation must see the same native data contract as
            # the fenced Application coordinator. Dropping it here would
            # select legacy copying and overwrite an already migrated store.
            "data_lifecycle": manifest.get("data_lifecycle") if isinstance(manifest.get("data_lifecycle"), Mapping) else {},
            "policy": {
                "timeout_seconds": defaults.timeout_seconds,
                "retry_count": defaults.retry_count,
                "telemetry_enabled": defaults.telemetry_enabled,
                "sandbox_memory_mb": defaults.sandbox_memory_mb,
                "sandbox_cpu_seconds": defaults.sandbox_cpu_seconds,
            },
            "policy_overrides": dict(policy_overrides),
            "compatibility": manifest.get("compatibility") if isinstance(manifest.get("compatibility"), Mapping) else {},
            "secrets": self._preserve_secret_placeholders(manifest.get("secrets", [])),
            "events": manifest.get("events"),
            "activation": manifest.get("activation"),
            "webui": manifest.get("webui"),
            "data_routes": manifest.get("data_routes") if isinstance(manifest.get("data_routes"), list) else [],
            "data_projections": manifest.get("data_projections") if isinstance(manifest.get("data_projections"), list) else [],
            "resource_runtime": manifest.get("resource_runtime") if isinstance(manifest.get("resource_runtime"), Mapping) else {},
            "memory_budget": manifest.get("memory_budget") if isinstance(manifest.get("memory_budget"), Mapping) else {},
            "lifecycle": manifest.get("lifecycle") if isinstance(manifest.get("lifecycle"), Mapping) else {},
            "models": manifest.get("models"),
            "slot_root": str(slot.root),
        }

    def _resolve_tool_entry(
        self,
        tool_name: str,
        item: Mapping[str, Any],
        manifest: Mapping[str, Any],
    ) -> tuple[str, str]:
        runtime_cfg = manifest.get("runtime") or {}
        entry = item.get("entry")
        if entry:
            module_path, _, attr = entry.partition(":")
            module_path = module_path or runtime_cfg.get("module") or "handlers.main"
            attr = attr or tool_name
            return module_path, attr
        module_path = runtime_cfg.get("module") or "handlers.main"
        return module_path, tool_name

    def _preserve_secret_placeholders(self, values: Iterable[Any]) -> list[Any]:
        preserved: list[Any] = []
        for value in values or []:
            if isinstance(value, str) and not value.startswith("${secret:"):
                preserved.append(f"${{secret:{value}}}")
            else:
                preserved.append(value)
        return preserved

    def _write_resolved_manifest(self, slot: SkillSlotPaths, payload: Mapping[str, Any]) -> None:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp = slot.resolved_manifest.with_suffix(".tmp")
        slot.resolved_manifest.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, slot.resolved_manifest)

    def _remove_tree(self, path: Path) -> None:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return
        # Runtime aliases can point at shared state or another slot. Remove
        # their directory entries without traversing their targets, including
        # dangling POSIX links and Windows directory junctions.
        if stat.S_ISLNK(metadata.st_mode):
            path.unlink()
            return
        if getattr(metadata, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
            if stat.S_ISDIR(metadata.st_mode):
                path.rmdir()
            else:
                path.unlink()
            return
        for child in path.iterdir():
            if child.is_dir():
                self._remove_tree(child)
            else:
                try:
                    child.unlink()
                except FileNotFoundError:
                    pass
        try:
            path.rmdir()
        except OSError:
            pass

    @_serialize_runtime_mutation(dev=True)
    def prepare_dev_runtime(
        self,
        name: str,
        *,
        version_override: str | None = None,
        run_tests: bool = False,
        preferred_slot: str | None = None,
    ) -> RuntimeInstallResult:
        """Prepare a runtime for a DEV skill under .adaos/dev/<subnet>/skills.

        Mirrors prepare_runtime but uses the DEV skills root as the source and runtime root.
        """
        dev_root = self.ctx.paths.dev_skills_dir()
        skill_dir = dev_root / name
        if not skill_dir.exists():
            raise FileNotFoundError(f"skill '{name}' not found at {skill_dir}")

        manifest = self._load_manifest(skill_dir)
        self._ensure_core_compatible(manifest, skill_name=name, stage="prepare")
        version = version_override or str(manifest.get("version") or "dev")
        source_manifest_digest = source_tree_digest(
            skill_dir,
            excluded_dirs=frozenset({".runtime"}),
        )

        env = SkillRuntimeEnvironment(skills_root=dev_root, skill_name=name)
        env.prepare_version(version)

        slot_name = preferred_slot or env.select_inactive_slot(version)
        slot = env.build_slot_paths(version, slot_name)

        # Ensure clean slot state before preparing runtime
        env.cleanup_slot(version, slot_name)
        env.prepare_version(version)
        slot = env.build_slot_paths(version, slot_name)

        try:
            staged_dir = self._stage_skill_sources(skill_dir, slot)
        except Exception:
            env.cleanup_slot(version, slot_name)
            raise

        try:
            interpreter, python_paths = self._prepare_runtime_environment(
                env=env,
                slot=slot,
                manifest=manifest,
                skill_dir=staged_dir,
            )
        except Exception:
            env.cleanup_slot(version, slot_name)
            raise
        defaults = self._policy_defaults()
        policy_overrides = self._policy_overrides()

        resolved = self._enrich_manifest(
            manifest=manifest,
            slot=slot,
            interpreter=interpreter,
            python_paths=python_paths,
            defaults=defaults,
            policy_overrides=policy_overrides,
            skill_dir=staged_dir,
        )
        self._write_resolved_manifest(slot, resolved)
        lifecycle = self._prepared_lifecycle_state()
        data_migration = self._prepare_bucket_data(
            env=env,
            slot=slot,
            resolved_manifest=resolved,
            skill_dir=staged_dir,
            python_paths=python_paths,
        )
        lifecycle["migrate"] = {"ok": True, "mode": str(data_migration.get("mode") or "shared")}
        model_artifacts = self._install_declared_model_artifacts(
            name=name,
            manifest=resolved,
            skill_dir=skill_dir,
            slot=slot,
        )
        if model_artifacts:
            lifecycle["models"] = {"ok": True, "artifacts": model_artifacts}

        tests: Dict[str, TestResult] = {}
        if run_tests:
            log_file = slot.logs_dir / "tests.log"
            tests = run_skill_tests(
                staged_dir,
                log_path=log_file,
                interpreter=interpreter,
                python_paths=python_paths,
                skill_env_path=slot.skill_env_path,
                skill_name=name,
                skill_version=version,
                slot_current_dir=slot.root,
            )
            failed_tests = {
                test_name: {
                    "status": str(result.status or ""),
                    "detail": str(result.detail or ""),
                }
                for test_name, result in tests.items()
                if result.status != "passed"
            }
            if failed_tests:
                archived_log = _archive_failed_candidate_test_log(
                    env=env,
                    version=version,
                    slot=slot_name,
                    log_path=log_file,
                )
                if archived_log is not None:
                    for failure in failed_tests.values():
                        failure["log"] = str(archived_log)
                env.cleanup_slot(version, slot_name)
                raise RuntimeError(f"skill tests failed: {failed_tests}")
        lifecycle["healthcheck"] = {
            "ok": True,
            "stage": "prepare",
            "tests": {name: result.status for name, result in tests.items()},
        }

        metadata = env.read_version_metadata(version)
        slots_meta = metadata.setdefault("slots", {})
        slots_meta[slot_name] = {
            "version": version,
            "runtime_bucket": env.runtime_bucket(version),
            "resolved_manifest": str(slot.resolved_manifest),
            "source_manifest_digest": source_manifest_digest,
            "preparation_identity": _runtime_preparation_identity(dev=True),
            "installed_at": datetime.now(timezone.utc).isoformat(),
            "tests": {name: result.status for name, result in tests.items()},
            "data_migration": dict(data_migration),
            "lifecycle": dict(lifecycle),
        }
        metadata["version"] = version
        metadata["runtime_bucket"] = env.runtime_bucket(version)
        if data_migration.get("bucket_migration"):
            metadata["bucket_data_migration"] = dict(data_migration)
        history = metadata.setdefault("history", {})
        history["last_install_slot"] = slot_name
        history["last_install_version"] = version
        history["last_install_at"] = datetime.now(timezone.utc).isoformat()
        history["last_default_tool"] = resolved.get("default_tool")
        env.write_version_metadata(version, metadata)

        return RuntimeInstallResult(
            name=name,
            version=version,
            slot=slot_name,
            resolved_manifest=slot.resolved_manifest,
            tests=tests,
            data_migration=dict(data_migration),
            lifecycle=dict(lifecycle),
        )

    def _admit_dev_runtime(self, name: str, *, verify_source: bool) -> str:
        """Admit an exact prepared DEV runtime without process-local mounting.

        Catalog materialization only needs proof that declared dependencies are
        prepared and selected.  Loading their process-local declarations also
        materializes resources and belongs to action/runtime activation, not to
        this read-mostly admission path.  Source or Core identity changes still
        fall through to the full activation path.
        """

        env = self._runtime_env_dev(name)
        skill_dir = self.ctx.paths.dev_skills_dir() / name
        if not skill_dir.exists():
            raise FileNotFoundError(f"skill '{name}' not found at {skill_dir}")

        manifest = self._load_manifest(skill_dir)
        target_version = str(manifest.get("version") or "").strip()
        active_version = str(env.resolve_active_version() or "").strip()
        if not target_version or active_version != target_version:
            return self.activate_dev_runtime(name, version=target_version or None)

        active_slot = env.read_active_slot(active_version)
        metadata = env.read_version_metadata(active_version)
        slot_meta = metadata.get("slots", {}).get(active_slot, {})
        slot_paths = env.build_slot_paths(active_version, active_slot)
        resolved_path = Path(
            slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest
        )
        slot_source_root = slot_paths.src_dir / "skills" / name
        source_manifest_digest = (
            source_tree_digest(
                skill_dir,
                excluded_dirs=frozenset({".runtime"}),
            )
            if verify_source
            else None
        )
        active_selection = self._runtime_selection_evidence(
            env=env,
            name=name,
            version=active_version,
            slot=active_slot,
        )
        prepared = (
            resolved_path.exists()
            and slot_source_root.exists()
            and any(slot_source_root.iterdir())
            and self._prepared_slot_version(
                slot_meta=slot_meta,
                manifest_path=resolved_path,
            )
            == target_version
            and (
                not verify_source
                or str(slot_meta.get("source_manifest_digest") or "").strip()
                == source_manifest_digest
            )
            and slot_meta.get("preparation_identity")
            == _runtime_preparation_identity(dev=True)
            and bool(active_selection.get("valid"))
        )
        if not prepared:
            return self.activate_dev_runtime(name, version=target_version)

        if verify_source:
            resolved_manifest = self._read_json_dict(resolved_path)
            self._ensure_core_compatible(
                resolved_manifest,
                skill_name=name,
                stage="admit",
            )
        return active_slot

    def admit_dev_runtime(self, name: str) -> str:
        """Admit a DEV runtime and verify its executable source bytes."""

        return self._admit_dev_runtime(name, verify_source=True)

    def admit_dev_catalog_dependency(self, name: str) -> str:
        """Admit catalog metadata without rehashing executable source trees.

        DEV catalog collection fingerprints its own declarations. Exact source
        verification remains mandatory when the runtime is mounted or invoked.
        """

        return self._admit_dev_runtime(name, verify_source=False)

    def mount_dev_runtime(self, name: str) -> str:
        """Mount an admitted DEV runtime's declarations in this process."""

        active_slot = self.admit_dev_runtime(name)
        env = self._runtime_env_dev(name)
        active_version = str(env.resolve_active_version() or "").strip()
        metadata = env.read_version_metadata(active_version)
        slot_meta = metadata.get("slots", {}).get(active_slot, {})
        slot_paths = env.build_slot_paths(active_version, active_slot)
        resolved_path = Path(
            slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest
        )
        slot_source_root = slot_paths.src_dir / "skills" / name
        resolved_manifest = self._read_json_dict(resolved_path)
        mounted = runtime_skill_declarations_snapshot(name, source_scoped=True)
        if Path(str(mounted.get("artifact_root") or ".")).resolve() == slot_source_root.resolve():
            return active_slot
        self._load_runtime_declarations(
            name,
            resolved_manifest,
            artifact_root=slot_source_root,
            dev=True,
        )
        return active_slot

    @_serialize_runtime_mutation(dev=True)
    def activate_dev_runtime(self, name: str, *, version: str | None = None, slot: str | None = None) -> str:
        """Activate a prepared DEV runtime (under .adaos/dev/<subnet>/skills).

        If the requested version/slot is not prepared yet, prepare from the DEV skill sources first.
        """
        env = self._runtime_env_dev(name)
        dev_root = self.ctx.paths.dev_skills_dir()
        skill_dir = dev_root / name
        if not skill_dir.exists():
            raise FileNotFoundError(f"skill '{name}' not found at {skill_dir}")

        target_version = str(version or "").strip()
        if not target_version:
            manifest = self._load_manifest(skill_dir)
            target_version = str(manifest.get("version") or "").strip()
        if not target_version:
            target_version = str(env.resolve_active_version() or "dev").strip() or "dev"

        # Ensure version layout exists and slot is prepared
        env.prepare_version(target_version)
        metadata = env.read_version_metadata(target_version)
        target_slot = slot or self._preferred_activation_slot(env, target_version, metadata)
        slot_paths = env.build_slot_paths(target_version, target_slot)
        slot_meta = metadata.get("slots", {}).get(target_slot, {})
        manifest_path = Path(slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest)
        slot_version = self._prepared_slot_version(slot_meta=slot_meta, manifest_path=manifest_path)
        slot_source_root = slot_paths.src_dir / "skills" / name
        source_manifest_digest = source_tree_digest(
            skill_dir,
            excluded_dirs=frozenset({".runtime"}),
        )
        needs_prepare = (
            not manifest_path.exists()
            or slot_version != str(target_version).strip()
            or not slot_source_root.exists()
            or not any(slot_source_root.iterdir())
            or str(slot_meta.get("source_manifest_digest") or "").strip()
            != source_manifest_digest
            or slot_meta.get("preparation_identity")
            != _runtime_preparation_identity(dev=True)
        )
        if needs_prepare:
            if slot is None:
                active_slot = env.read_active_slot(target_version)
                if target_slot == active_slot:
                    target_slot = env.select_inactive_slot(target_version)
                    slot_paths = env.build_slot_paths(target_version, target_slot)
                    slot_meta = metadata.get("slots", {}).get(target_slot, {})
                    manifest_path = Path(
                        slot_meta.get("resolved_manifest")
                        or slot_paths.resolved_manifest
                    )
                    slot_source_root = slot_paths.src_dir / "skills" / name
            # Prepare from DEV sources when the slot is absent, incomplete, or
            # belongs to another patch version in the same runtime bucket.
            self.prepare_dev_runtime(name, version_override=target_version, run_tests=False, preferred_slot=target_slot)
            metadata = env.read_version_metadata(target_version)
            slot_meta = metadata.get("slots", {}).get(target_slot, {})
            manifest_path = Path(slot_meta.get("resolved_manifest") or slot_paths.resolved_manifest)
            slot_version = self._prepared_slot_version(slot_meta=slot_meta, manifest_path=manifest_path)
            if not manifest_path.exists() or slot_version != str(target_version).strip():
                raise RuntimeError(f"slot {target_slot} of version {target_version} is not prepared")

        target_manifest = self._read_json_dict(manifest_path)
        self._ensure_core_compatible(target_manifest, skill_name=name, stage="activate")
        lifecycle = self._slot_lifecycle_state(metadata=metadata, slot=target_slot)
        lifecycle["persist"] = {"ok": True, "skipped": True, "hook": "persist_before_switch", "reason": "dev_runtime"}
        self._load_runtime_declarations(
            name,
            target_manifest,
            artifact_root=slot_source_root,
            dev=True,
        )
        previous_active_version = env.resolve_active_version()
        previous_active_slot = env.read_active_slot(previous_active_version) if previous_active_version else None
        previous_deactivation = env.read_deactivation()
        lifecycle["previous_dispose"] = self._invoke_dispose_before_switch(
            env=env,
            name=name,
            target_version=target_version,
            target_slot=target_slot,
            previous_active_version=previous_active_version,
            previous_active_slot=previous_active_slot,
        )
        previous_healthcheck = lifecycle.get("healthcheck", {})
        self._mark_slot_activation_pending(env, target_version, target_slot, metadata, lifecycle)
        env.set_active_slot(target_version, target_slot)
        env.active_version_marker().write_text(target_version, encoding="utf-8")
        env.record_active_selection(
            target_version,
            target_slot,
            previous_version=previous_active_version,
            previous_slot=previous_active_slot,
        )
        if previous_deactivation and (
            str(previous_deactivation.get("version") or "").strip(),
            str(previous_deactivation.get("slot") or "").strip().upper(),
        ) != (target_version, target_slot):
            self._record_slot_quarantine(env=env, payload=previous_deactivation)
        env.clear_deactivation()
        try:
            lifecycle["after_activate"] = self._invoke_slot_lifecycle_hook(
                env=env,
                slot=slot_paths,
                resolved_manifest=target_manifest,
                hook_key="after_activate",
                payload={"skill": name, "version": target_version, "slot": target_slot, "state": "active", "dev": True},
            )
            lifecycle["rehydrate"] = self._invoke_slot_lifecycle_hook(
                env=env,
                slot=slot_paths,
                resolved_manifest=target_manifest,
                hook_key="rehydrate",
                payload={"skill": name, "version": target_version, "slot": target_slot, "state": "active", "dev": True},
            )
            lifecycle["healthcheck"] = {"ok": True, "stage": "activate"}
        except Exception as exc:
            lifecycle["healthcheck"] = {"ok": False, "stage": "activate", "error": str(exc)}
            lifecycle.update(
                self._invoke_shutdown_hooks(
                    env=env,
                    slot=slot_paths,
                    resolved_manifest=target_manifest,
                    payload={
                        "skill": name,
                        "version": target_version,
                        "slot": target_slot,
                        "reason": "activation_rehydrate_failed",
                        "state": "deactivating",
                        "dev": True,
                    },
                )
            )
            lifecycle["rollback"] = self._restore_and_rehydrate_runtime_selection(
                env=env,
                previous_active_version=previous_active_version,
                previous_active_slot=previous_active_slot,
                previous_deactivation=previous_deactivation,
                reason="activation_rehydrate_failed",
            )
            self._retain_restored_slot_healthcheck(lifecycle, previous_healthcheck, target_version, target_slot)
            metadata.setdefault("slots", {}).setdefault(target_slot, {})["lifecycle"] = dict(lifecycle)
            env.write_version_metadata(target_version, metadata)
            raise RuntimeError(f"activation rehydrate failed: {exc}") from exc
        history = metadata.setdefault("history", {})
        history["last_active_slot"] = target_slot
        history["last_active_version"] = target_version
        history["last_active_at"] = datetime.now(timezone.utc).isoformat()
        target_slot_meta = metadata.setdefault("slots", {}).setdefault(target_slot, {})
        target_slot_meta.setdefault("version", target_version)
        target_slot_meta.setdefault("runtime_bucket", env.runtime_bucket(target_version))
        target_slot_meta.pop("quarantine", None)
        target_slot_meta["lifecycle"] = dict(lifecycle)
        env.write_version_metadata(target_version, metadata)
        self._prune_runtime_history(env=env, current_version=target_version, previous_version=previous_active_version)
        self._smoke_import(env=env, name=name, version=target_version)
        return target_slot

    def run_dev_skill_tests(self, name: str) -> Dict[str, TestResult]:
        """Запуск тестов DEV-навыка прямо из исходников (без install/slots/.runtime).
        - Ищем тесты в <dev>/skills/<name>/tests/**/*.py (pytest discovery).
        - Логи пишем в bucket data текущей DEV-версии.
        - Запрещаем произвольные пути; только внутри DEV root.
        """
        self.caps.require("core", "skills.manage")

        sub = name.strip()
        if not _name_re.match(sub):
            raise ValueError("invalid skill name")

        dev_root = self.ctx.paths.dev_skills_dir()
        skill_dir = (dev_root / sub).resolve()
        try:
            skill_dir.relative_to(dev_root)
        except ValueError:
            raise PermissionError("skill path escapes dev root")
        if not skill_dir.exists() or not skill_dir.is_dir():
            raise FileNotFoundError(f"skill '{name}' not found in DEV at {skill_dir}")
        # Манифест нужен только для подсказок рантайма; отсутствие не фатально
        try:
            manifest = self._load_manifest(skill_dir)
        except FileNotFoundError:
            manifest = {}

        runtime_info = manifest.get("runtime", {}) or {}
        interpreter_value = runtime_info.get("interpreter")
        interpreter = Path(interpreter_value) if interpreter_value else Path(sys.executable)

        # PYTHONPATH: из манифеста + корень пакета AdaOS (безопасно)
        python_paths: list[str] = [p for p in runtime_info.get("python_paths", []) if p]
        package_dir = getattr(self.ctx.paths, "package_dir", None)
        if callable(package_dir):
            package_dir = package_dir()
        package_root = Path(package_dir).resolve().parent if package_dir else None
        if package_root:
            python_paths.append(str(package_root))
        try:
            python_paths.append(str(self.ctx.paths.package_path()))
        except Exception:
            pass

        dev_dir = self.ctx.paths.dev_dir()  # ...\.adaos\dev\sn_xxxx\
        python_paths.insert(0, str(skill_dir))  # ...\.adaos\dev\sn_xxxx\skills\<name>\
        python_paths.insert(0, str(dev_dir))  # родитель 'skills' — нужен для 'import skills.*'

        extra_env = {
            "ADAOS_DEV_DIR": str(dev_dir),
            "ADAOS_DEV_SKILL_DIR": str(skill_dir),
            "ADAOS_SKILL_NAME": name,
            "ADAOS_SKILL_PACKAGE": f"skills.{name}",
        }

        env = self._runtime_env_dev(name)
        env.ensure_base()
        logs_dir = env.data_root() / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = logs_dir / "tests.dev.log"

        # Canonical runtime store lives under .runtime/<skill>/v<major>.<minor>/data/files/.skill_env.json.
        # A local .skill_env.json in the skill sources is treated as a template/seed only.
        skill_env_path: Path | None = None
        skill_env_raw = runtime_info.get("skill_env")
        if skill_env_raw:
            skill_env_path = Path(skill_env_raw)
        else:
            local_env = skill_dir / ".skill_env.json"
            if local_env.exists():
                skill_env_path = local_env

        # Запускаем тесты: источник — каталог навыка; pytest сам найдёт tests/**/*.py
        return run_skill_tests(
            skill_dir,  # skill_source
            log_path=log_path,
            interpreter=interpreter,  # sys.executable или из манифеста
            python_paths=python_paths,  # из манифеста + package_root
            skill_env_path=skill_env_path,  # опционально
            skill_name=name,
            skill_version=manifest.get("version") or "dev",
            slot_current_dir=skill_dir,  # для совместимости сигнатуры; слотов нет
            dev_mode=True,
            extra_env=extra_env,
        )
