from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from adaos.adapters.db import SqliteScenarioRegistry, SqliteSkillRegistry
from adaos.adapters.git.workspace import SparseWorkspace
from adaos.services.git.workspace_guard import ensure_clean
from adaos.services.mutation_lock import mutation_lock
from adaos.services.project_deployment.materialization import (
    restore_project_owned_materializations,
)
from adaos.services.artifact_pipeline.activation import WorkspaceActivationManager
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment
from adaos.services.workspace_registry import (
    load_workspace_registry,
    rebuild_workspace_registry,
    registry_pattern_set,
    resolve_registry_payload_install_name,
    workspace_registry_is_git_tracked,
    write_workspace_registry,
)


_LOG = logging.getLogger("adaos.workspace_sync")
_ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_BOOTSTRAP_SCENARIOS = ("web_desktop",)


def _materialize_archive_registry_metadata(
    ctx, workspace_root: Path, *, stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Refresh the registry indexes needed by a node without Git.

    Project, scenario, and skill archive installers fetch their own source
    subpaths.  The immutable Application catalog lives at the registry root,
    so it must be refreshed explicitly before release discovery can run.
    """

    from adaos.config.const import REGISTRY_URL
    from adaos.services.git.archive import extract_github_zip_subpaths

    settings = getattr(ctx, "settings", None)
    repo_url = str(
        os.getenv("ADAOS_WORKSPACE_REGISTRY_REPO")
        or getattr(settings, "scenarios_monorepo_url", None)
        or getattr(settings, "skills_monorepo_url", None)
        or REGISTRY_URL
    ).strip()
    branch = _configured_workspace_branch(ctx)
    extract_github_zip_subpaths(
        repo_url=repo_url,
        branch=branch,
        dest_root=workspace_root,
        subpaths=("registry.json", "semantic"),
        **({"stop_requested": stop_requested} if stop_requested is not None else {}),
    )
    return {
        "ok": True,
        "mode": "archive",
        "repository": repo_url,
        "branch": branch,
        "paths": ["registry.json", "semantic"],
    }


def _import_semantic_registry(ctx, workspace_root: Path) -> dict[str, Any]:
    from adaos.services.capability_binding_state.registry_projection import (
        SemanticRegistryProjection,
    )

    state_dir_resolver = getattr(ctx.paths, "state_dir", None)
    state_dir = (
        Path(state_dir_resolver())
        if callable(state_dir_resolver)
        else Path(getattr(ctx.settings, "base_dir")) / ".adaos" / "state"
    )
    config = getattr(ctx, "config", None)
    subnet_id = str(
        getattr(config, "subnet_id_value", None)
        or getattr(config, "subnet_id", None)
        or ""
    ).strip()
    local_publisher_ref = (
        subnet_id if subnet_id.startswith("subnet:") else f"subnet:{subnet_id}"
    ) if subnet_id else None
    return SemanticRegistryProjection(
        registry_root=workspace_root,
        state_dir=state_dir,
    ).import_to_local_catalog(
        local_publisher_ref=local_publisher_ref,
        conflict_policy="retain_local",
    )


def _apply_automatic_application_updates(
    ctx,
    semantic_registry: dict[str, Any] | None,
    *, trigger: str = "registry_sync", registry_notice: dict | None = None,
) -> dict[str, Any]:
    """Apply safe auto-compatible updates after the registry import commits."""

    if not isinstance(semantic_registry, dict):
        return {
            "schema": "adaos.application.auto_update_run.v1",
            "status": "skipped",
            "reason": "semantic_registry_unavailable",
        }
    application_catalog = semantic_registry.get("application_catalog")
    if (
        not isinstance(application_catalog, dict)
        or application_catalog.get("status") != "imported"
    ):
        return {
            "schema": "adaos.application.auto_update_run.v1",
            "status": "skipped",
            "reason": "application_catalog_unavailable",
        }
    from adaos.services.applications import get_application_service
    from adaos.services.applications.auto_update import ApplicationAutoUpdateService
    from adaos.services.project_deployment.default_runtime import (
        configure_default_distributed_runtimes,
    )

    state_dir_resolver = getattr(ctx.paths, "state_dir", None)
    state_dir = (
        Path(state_dir_resolver())
        if callable(state_dir_resolver)
        else Path(getattr(ctx.settings, "base_dir")) / ".adaos" / "state"
    )
    authority_state_dir = getattr(ctx, "authority_state_dir", None)
    if authority_state_dir:
        state_dir = Path(authority_state_dir)
    config = getattr(ctx, "config", None)
    subnet_id = str(
        getattr(config, "subnet_id_value", None)
        or getattr(config, "subnet_id", None)
        or ""
    ).strip()
    if not subnet_id:
        return {
            "schema": "adaos.application.auto_update_run.v1",
            "status": "skipped",
            "reason": "subnet_identity_unavailable",
        }
    # A CLI registry synchronization runs in a fresh process.  Unlike the API
    # runtime, that process has not composed the Project deployment executor,
    # so discovery can find an update but ApplicationService cannot apply it.
    # Compose the same package/release deployment rail before constructing the
    # service; this remains package-based and does not turn registry Git
    # synchronization into an Application source-install path.
    configure_default_distributed_runtimes(ctx, authoritative=True)
    subnet_ref = subnet_id if subnet_id.startswith("subnet:") else f"subnet:{subnet_id}"
    return ApplicationAutoUpdateService(
        state_dir,
        get_application_service(state_dir),
    ).run(
        subnet_ref=subnet_ref,
        trigger=trigger,
        registry_notice=registry_notice,
        registry_index_digest=str(
            application_catalog.get("index_digest")
            or semantic_registry.get("index_digest")
            or ""
        )
        or None,
    )


def _automatic_application_update_result(
    ctx,
    semantic_registry: dict[str, Any] | None,
    *, trigger: str = "registry_sync", registry_notice: dict | None = None,
) -> dict[str, Any]:
    try:
        return _apply_automatic_application_updates(ctx, semantic_registry, trigger=trigger, registry_notice=registry_notice)
    except Exception as exc:
        _LOG.warning("automatic Application update failed after registry import", exc_info=True)
        return {
            "schema": "adaos.application.auto_update_run.v1",
            "status": "failed",
            "reason": "auto_update_runner_failed",
            "error": {"type": type(exc).__name__, "message": str(exc)[:500]},
        }


def _reconcile_after_application_auto_update(
    ctx,
    application_auto_update: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Refresh legacy registries after an Application changed the workspace."""

    result = (
        application_auto_update
        if isinstance(application_auto_update, Mapping)
        else {}
    )
    if (
        str(result.get("status") or "").strip().lower() != "completed"
        or int(result.get("applied_count") or 0) <= 0
    ):
        return None
    return reconcile_workspace_db_to_materialized(ctx)


def _environment_type() -> str:
    return str(os.getenv("ENV_TYPE") or os.getenv("ADAOS_ENV_TYPE") or "prod").strip().lower()


def _configured_workspace_branch(ctx) -> str:
    if _environment_type() != "dev":
        from adaos.services.source_policy import source_policy
        policy = source_policy(getattr(ctx, "config", None))
        if not policy.get("confirmed"):
            raise RuntimeError("source_policy_not_confirmed")
        return str(policy["branch"])
    if str(os.getenv("SRC_BRANCH") or "").strip():
        from adaos.services.source_policy import configured_source_branch
        return configured_source_branch()
    override = str(os.getenv("ADAOS_WORKSPACE_REGISTRY_BRANCH") or "").strip()
    if override:
        return override
    settings = getattr(ctx, "settings", None)
    skills_branch = str(getattr(settings, "skills_monorepo_branch", None) or "").strip()
    scenarios_branch = str(getattr(settings, "scenarios_monorepo_branch", None) or "").strip()
    configured = {value for value in (skills_branch, scenarios_branch) if value}
    if len(configured) > 1:
        raise RuntimeError(
            "shared workspace requires the same skills and scenarios registry branch: "
            f"skills={skills_branch} scenarios={scenarios_branch}"
        )
    return next(iter(configured), "main")


def _align_production_workspace_source(ctx, workspace_root: Path) -> dict[str, Any]:
    if _environment_type() == "dev":
        return {"ok": True, "skipped": True, "reason": "development_workspace"}
    align = getattr(ctx.git, "align_to_remote_branch", None)
    if not callable(align):
        return {"ok": True, "skipped": True, "reason": "git_adapter_unsupported"}
    remote = str(os.getenv("ADAOS_WORKSPACE_SYNC_REMOTE") or "origin").strip() or "origin"
    branch = _configured_workspace_branch(ctx)
    result = align(str(workspace_root), remote=remote, branch=branch)
    return {"ok": True, "skipped": False, **dict(result or {})}


def runtime_required_scenario_refs() -> list[str]:
    """Return scenarios that must remain materialized for runtime webspaces."""

    names = set(_BOOTSTRAP_SCENARIOS)
    try:
        from adaos.services.workspaces.index import list_workspaces

        for workspace in list_workspaces():
            candidates = [
                getattr(workspace, "effective_home_scenario", None),
                getattr(workspace, "current_scenario_overlay", None),
            ]
            home_ref = getattr(workspace, "home_scenario_ref_overlay", None)
            if isinstance(home_ref, dict):
                candidates.append(home_ref.get("scenario_id"))
            for candidate in candidates:
                token = str(candidate or "").strip()
                if token:
                    names.add(token)
    except Exception:
        _LOG.warning("failed to enumerate webspace scenario requirements", exc_info=True)
    return sorted(names)


def resolve_scenario_requirements(
    registry_payload: dict[str, Any],
    scenario_refs: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """Resolve scenario aliases and their required skill dependency closure."""

    scenarios: set[str] = set()
    required_skills: set[str] = set()
    unresolved: set[str] = set()
    entries: dict[str, dict[str, Any]] = {}

    for raw in scenario_refs:
        ref = str(raw or "").strip()
        if not ref or not _ARTIFACT_NAME_RE.fullmatch(ref):
            if ref:
                unresolved.add(ref)
            continue
        resolved, entry = resolve_registry_payload_install_name(
            registry_payload,
            kind="scenarios",
            name_or_id=ref,
        )
        resolved = str(resolved or "").strip()
        if not resolved or not _ARTIFACT_NAME_RE.fullmatch(resolved):
            unresolved.add(ref)
            continue
        scenarios.add(resolved)
        if entry is None:
            unresolved.add(ref)
            continue
        entries[resolved] = entry

    for scenario in scenarios:
        entry = entries.get(scenario)
        if not isinstance(entry, dict):
            _, entry = resolve_registry_payload_install_name(
                registry_payload,
                kind="scenarios",
                name_or_id=scenario,
            )
        skills = entry.get("skills") if isinstance(entry, dict) else None
        required = skills.get("required") if isinstance(skills, dict) else None
        if not isinstance(required, list):
            continue
        for raw in required:
            name = str(raw or "").strip()
            if name and _ARTIFACT_NAME_RE.fullmatch(name):
                required_skills.add(name)

    return sorted(scenarios), sorted(required_skills), sorted(unresolved)


def _runtime_requirement_status(
    workspace_root: Path,
    *,
    materialized_skills: set[str],
    materialized_scenarios: set[str],
    registry_payload: dict[str, Any],
) -> dict[str, Any]:
    runtime_scenario_refs = runtime_required_scenario_refs()
    runtime_scenarios, runtime_required_skills, unresolved_runtime_scenarios = resolve_scenario_requirements(
        registry_payload,
        runtime_scenario_refs,
    )
    startup_scenario_refs: list[str] = []
    for raw in runtime_scenario_refs:
        ref = str(raw or "").strip()
        resolved, entry = resolve_registry_payload_install_name(
            registry_payload,
            kind="scenarios",
            name_or_id=ref,
        )
        activation = entry.get("activation") if isinstance(entry, dict) else None
        if ref in _BOOTSTRAP_SCENARIOS or (
            isinstance(activation, dict) and activation.get("startup_allowed") is True
        ):
            startup_scenario_refs.append(str(resolved or ref).strip())
    startup_scenarios, startup_required_skills, unresolved_startup_scenarios = resolve_scenario_requirements(
        registry_payload,
        sorted(set(startup_scenario_refs)),
    )
    return {
        "scenario_refs": runtime_scenario_refs,
        "scenarios": runtime_scenarios,
        "scenario_skills": runtime_required_skills,
        "unresolved_scenarios": unresolved_runtime_scenarios,
        "missing_scenarios": sorted(set(runtime_scenarios) - materialized_scenarios),
        "missing_skills": sorted(set(runtime_required_skills) - materialized_skills),
        "startup_scenario_refs": sorted(set(startup_scenario_refs)),
        "startup_scenarios": startup_scenarios,
        "startup_scenario_skills": startup_required_skills,
        "unresolved_startup_scenarios": unresolved_startup_scenarios,
        "startup_missing_scenarios": sorted(set(startup_scenarios) - materialized_scenarios),
        "startup_missing_skills": sorted(set(startup_required_skills) - materialized_skills),
        "workspace_root": str(workspace_root),
    }


def audit_workspace_materialization(ctx) -> dict[str, Any]:
    """Inspect sparse runtime requirements without mutating SQLite or Git."""

    workspace_root = Path(ctx.paths.workspace_dir())
    materialized_payload = rebuild_workspace_registry(workspace_root)
    materialized_skills = {
        str(entry.get("name") or entry.get("id") or "").strip()
        for entry in (materialized_payload.get("skills") or [])
        if isinstance(entry, dict) and str(entry.get("name") or entry.get("id") or "").strip()
    }
    materialized_scenarios = {
        str(entry.get("name") or entry.get("id") or "").strip()
        for entry in (materialized_payload.get("scenarios") or [])
        if isinstance(entry, dict) and str(entry.get("name") or entry.get("id") or "").strip()
    }
    registry_is_authoritative = workspace_registry_is_git_tracked(workspace_root)
    registry_payload = (
        load_workspace_registry(workspace_root, fallback_to_scan=False)
        if registry_is_authoritative
        else materialized_payload
    )
    return {
        "ok": True,
        "skills": sorted(materialized_skills),
        "scenarios": sorted(materialized_scenarios),
        "registry_authority": "git" if registry_is_authoritative else "materialized_workspace",
        "runtime_requirements": _runtime_requirement_status(
            workspace_root,
            materialized_skills=materialized_skills,
            materialized_scenarios=materialized_scenarios,
            registry_payload=registry_payload,
        ),
    }


def installed_names(rows: list[object]) -> list[str]:
    names: list[str] = []
    for row in rows:
        if not bool(getattr(row, "installed", True)):
            continue
        name = getattr(row, "name", None) or getattr(row, "id", None)
        if not name:
            continue
        names.append(str(name))
    return sorted(set(names))


def selected_runtime_skill_names(ctx) -> list[str]:
    """Return skills with an authoritative selected immutable runtime."""

    try:
        skills_dir_attr = getattr(ctx.paths, "skills_dir", None)
        if skills_dir_attr is None:
            skills_root = Path(ctx.paths.workspace_dir()) / "skills"
        else:
            skills_root = Path(skills_dir_attr() if callable(skills_dir_attr) else skills_dir_attr)
    except Exception:
        return []
    runtime_root = skills_root / ".runtime"
    if not runtime_root.is_dir():
        return []
    names: set[str] = set()
    for skill_root in runtime_root.iterdir():
        if not skill_root.is_dir():
            continue
        name = skill_root.name
        if not _ARTIFACT_NAME_RE.fullmatch(name):
            continue
        env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name=name)
        payload = env.read_runtime_selection()
        version = str(payload.get("version") or "").strip() if payload else ""
        slot = str(payload.get("slot") or payload.get("active_slot") or "").strip().upper() if payload else ""
        if version and slot in {"A", "B"}:
            names.add(name)
            continue

        # Legacy runtimes selected their immutable version and slot with two
        # text markers before current_runtime.json was introduced.
        version_marker = env.active_version_marker()
        if not version_marker.is_file():
            continue
        try:
            legacy_version = str(version_marker.read_text(encoding="utf-8") or "").strip()
            active_marker = env.active_marker(legacy_version)
            legacy_slot = str(active_marker.read_text(encoding="utf-8") or "").strip().upper()
        except Exception:
            continue
        if legacy_version and legacy_slot in {"A", "B"}:
            names.add(name)
    return sorted(names)


def _artifact_activation_manager(ctx, workspace_root: Path) -> WorkspaceActivationManager:
    state_dir_resolver = getattr(getattr(ctx, "paths", None), "state_dir", None)
    state_dir = (
        Path(state_dir_resolver()).resolve()
        if callable(state_dir_resolver)
        else (Path(getattr(ctx.settings, "base_dir")) / ".adaos" / "state").resolve()
    )
    return WorkspaceActivationManager(
        workspace_root=workspace_root,
        package_store=ContentAddressedPackageStore(
            state_dir / "artifact_pipeline" / "packages"
        ),
        state_root=state_dir / "artifact_pipeline" / "activation",
    )


def active_workspace_lock_components(
    ctx,
    workspace_root: Path,
) -> tuple[list[str], list[str], list[str]]:
    """Return lock-pinned component ids and their canonical sparse paths."""

    manager = _artifact_activation_manager(ctx, workspace_root)
    active = manager.load_lock()
    if active is None:
        return [], [], []
    skills: set[str] = set()
    scenarios: set[str] = set()
    paths: set[str] = set()
    for package in active.components:
        relative = str(
            package.materialization_path
            or (
                f"skills/{package.artifact_id}"
                if package.kind == "skill"
                else f"scenarios/{package.artifact_id}"
            )
        ).strip().replace("\\", "/").strip("/")
        expected = f"{package.kind}s/{package.artifact_id}"
        if relative != expected:
            raise RuntimeError(
                "WorkspaceLock component has a non-canonical materialization path: "
                f"{package.key} -> {relative or '<empty>'}"
            )
        paths.add(relative)
        (skills if package.kind == "skill" else scenarios).add(package.artifact_id)
    return sorted(skills), sorted(scenarios), sorted(paths)


def active_workspace_lock_projects(
    ctx,
    workspace_root: Path,
) -> tuple[list[str], list[str]]:
    """Return Project identities pinned by the active WorkspaceLock slots.

    Project manifests and public documents are retained development/publication
    source rather than executable package members.  They still must stay in
    the sparse checkout: removing ``projects/<id>`` after promotion can erase
    README and other publishable source while the corresponding release remains
    active.
    """

    manager = _artifact_activation_manager(ctx, workspace_root)
    active = manager.load_lock()
    if active is None:
        return [], []
    raw_slots = getattr(active, "slots", ()) or ()
    slots = raw_slots.values() if isinstance(raw_slots, Mapping) else raw_slots
    projects = sorted(
        {
            str(getattr(slot, "project_id", "") or "").strip()
            for slot in slots
            if str(getattr(slot, "project_id", "") or "").strip()
        }
    )
    return projects, [f"projects/{project_id}" for project_id in projects]


def restore_workspace_lock_materializations(ctx, workspace_root: Path) -> dict[str, Any]:
    """Reassert the active immutable WorkspaceLock after source synchronization."""

    return _artifact_activation_manager(
        ctx,
        workspace_root,
    ).restore_active_materializations()


def workspace_kind_names(ctx, workspace_root: Path, kind: str) -> list[str]:
    names: set[str] = set()
    prefix = f"{kind}/"
    workspace_root = workspace_root.resolve()

    try:
        sparse = SparseWorkspace(ctx.git, workspace_root)
        for pattern in sparse.read_patterns():
            value = str(pattern or "").strip()
            if not value.startswith(prefix):
                continue
            tail = value[len(prefix) :].strip().strip("/")
            if tail:
                names.add(tail)
    except Exception:
        pass

    try:
        kind_root = workspace_root / kind
        if kind_root.exists():
            for child in kind_root.iterdir():
                if child.is_dir() and not child.name.startswith("."):
                    names.add(child.name)
    except Exception:
        pass

    return sorted(names)


def effective_registry_names(ctx, registry_names: list[str], workspace_root: Path, kind: str) -> tuple[list[str], bool]:
    names = sorted(set(str(name) for name in (registry_names or []) if str(name).strip()))
    if names:
        return names, False
    fallback = workspace_kind_names(ctx, workspace_root, kind)
    if fallback:
        return fallback, True
    return [], False


def _materialized_authoritative_registry_entries(
    workspace_root: Path,
    registry_payload: Mapping[str, Any],
    *,
    kind: str,
) -> list[dict[str, Any]]:
    """Filter a shared registry index to artifacts present in this sparse checkout.

    Production ``registry.json`` is the immutable metadata authority, while a
    sparse workspace contains only the selected runtime closure.  Directory
    and manifest presence are sufficient to distinguish that closure; parsing
    every manifest again on each boot duplicates registry work and turns disk
    pressure into startup latency.
    """

    default_manifest = "skill.yaml" if kind == "skills" else "scenario.yaml"
    root = Path(workspace_root).resolve()
    entries: list[dict[str, Any]] = []
    raw_entries = registry_payload.get(kind)
    if not isinstance(raw_entries, list):
        return entries
    registry_dict = dict(registry_payload)
    for raw_entry in raw_entries:
        if not isinstance(raw_entry, Mapping):
            continue
        entry = dict(raw_entry)
        identity = str(entry.get("id") or entry.get("name") or "").strip()
        install_name, _matched = resolve_registry_payload_install_name(
            registry_dict,
            kind=kind,
            name_or_id=identity,
        )
        install_name = str(install_name or "").strip()
        if not install_name or not _ARTIFACT_NAME_RE.fullmatch(install_name):
            continue
        artifact_dir = (root / kind / install_name).resolve()
        try:
            artifact_dir.relative_to(root)
        except ValueError:
            continue
        if not artifact_dir.is_dir():
            continue
        manifest_value = str(entry.get("manifest") or "").strip().replace("\\", "/")
        manifest_path: Path | None = None
        if manifest_value:
            candidate = (root / manifest_value).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                candidate = Path()
            if candidate.is_file():
                manifest_path = candidate
        if manifest_path is None:
            candidate = artifact_dir / default_manifest
            if candidate.is_file():
                manifest_path = candidate
        if manifest_path is None:
            continue
        entries.append(entry)
    return entries


def reconcile_workspace_db_to_materialized(ctx) -> dict[str, Any]:
    workspace_root = Path(ctx.paths.workspace_dir())
    registry_is_authoritative = workspace_registry_is_git_tracked(workspace_root)
    if registry_is_authoritative:
        authoritative_registry = load_workspace_registry(
            workspace_root,
            fallback_to_scan=False,
        )
        payload: dict[str, Any] = {
            **authoritative_registry,
            "skills": _materialized_authoritative_registry_entries(
                workspace_root,
                authoritative_registry,
                kind="skills",
            ),
            "scenarios": _materialized_authoritative_registry_entries(
                workspace_root,
                authoritative_registry,
                kind="scenarios",
            ),
        }
        registry_load_mode = "authoritative_index"
    else:
        payload = rebuild_workspace_registry(workspace_root)
        write_workspace_registry(workspace_root, payload)
        authoritative_registry = payload
        registry_load_mode = "materialized_scan"

    skill_entries = payload.get("skills") if isinstance(payload.get("skills"), list) else []
    scenario_entries = payload.get("scenarios") if isinstance(payload.get("scenarios"), list) else []

    skill_registry = SqliteSkillRegistry(ctx.sql)
    scenario_registry = SqliteScenarioRegistry(ctx.sql)

    current_skills = {str(row.name or "").strip(): row for row in skill_registry.list() if str(getattr(row, "name", "") or "").strip()}
    current_scenarios = {
        str(row.name or "").strip(): row
        for row in scenario_registry.list()
        if str(getattr(row, "name", "") or "").strip()
    }
    selected_runtime_skills = set(selected_runtime_skill_names(ctx))

    materialized_skills: dict[str, dict[str, Any]] = {}
    for entry in skill_entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or entry.get("id") or "").strip()
        if name:
            materialized_skills[name] = dict(entry)

    materialized_scenarios: dict[str, dict[str, Any]] = {}
    for entry in scenario_entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or entry.get("id") or "").strip()
        if name:
            materialized_scenarios[name] = dict(entry)

    skills_unchanged: list[str] = []
    skills_registered: list[str] = []
    for name, entry in materialized_skills.items():
        active_version = str(entry.get("version") or "").strip() or None
        current = current_skills.get(name)
        if current is not None and (active_version is None or current.active_version == active_version):
            skills_unchanged.append(name)
            continue
        skill_registry.register(name, active_version=active_version)
        skills_registered.append(name)
    removed_skills = set(current_skills) - set(materialized_skills) - selected_runtime_skills
    for name in sorted(removed_skills):
        skill_registry.unregister(name)

    scenarios_unchanged: list[str] = []
    scenarios_registered: list[str] = []
    for name, entry in materialized_scenarios.items():
        active_version = str(entry.get("version") or "").strip() or None
        current = current_scenarios.get(name)
        if current is not None and (active_version is None or current.active_version == active_version):
            scenarios_unchanged.append(name)
            continue
        scenario_registry.register(name, active_version=active_version)
        scenarios_registered.append(name)
    for name in sorted(set(current_scenarios) - set(materialized_scenarios)):
        scenario_registry.unregister(name)

    try:
        runtime_requirements = _runtime_requirement_status(
            workspace_root,
            materialized_skills=set(materialized_skills),
            materialized_scenarios=set(materialized_scenarios),
            registry_payload=authoritative_registry,
        )
    except Exception:
        _LOG.warning("failed to evaluate materialized runtime requirements", exc_info=True)
        runtime_requirements = {
            "scenario_refs": list(_BOOTSTRAP_SCENARIOS),
            "scenarios": [],
            "scenario_skills": [],
            "unresolved_scenarios": [],
            "missing_scenarios": [],
            "missing_skills": [],
            "workspace_root": str(workspace_root),
        }

    return {
        "ok": True,
        "skills": sorted(materialized_skills),
        "scenarios": sorted(materialized_scenarios),
        "skills_registered": sorted(skills_registered),
        "skills_unchanged": sorted(skills_unchanged),
        "skills_removed": sorted(removed_skills),
        "skills_preserved_by_runtime": sorted(
            (set(current_skills) - set(materialized_skills)) & selected_runtime_skills
        ),
        "scenarios_removed": sorted(set(current_scenarios) - set(materialized_scenarios)),
        "scenarios_registered": sorted(scenarios_registered),
        "scenarios_unchanged": sorted(scenarios_unchanged),
        "registry_updated_at": payload.get("updated_at"),
        "registry_persisted": not registry_is_authoritative,
        "registry_authority": "git" if registry_is_authoritative else "materialized_workspace",
        "registry_load_mode": registry_load_mode,
        "runtime_requirements": runtime_requirements,
    }


def _sync_workspace_sparse_to_registry_unlocked(
    ctx, *, stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """
    Skills and scenarios share the same workspace monorepo checkout; sparse
    patterns must be applied as a union, otherwise one sync overwrites the other.
    """

    workspace_root = Path(ctx.paths.workspace_dir())
    source_alignment: dict[str, Any] = {"ok": True, "skipped": True, "reason": "git_unavailable"}
    try:
        from adaos.services.git.availability import get_git_availability

        av = get_git_availability(base_dir=ctx.settings.base_dir)
    except Exception:
        av = None

    archive_registry_metadata: dict[str, Any] | None = None
    if av is None or av.enabled:
        try:
            source_alignment = _align_production_workspace_source(ctx, workspace_root)
        except Exception as exc:
            return {
                "ok": False,
                "error": f"workspace source alignment failed: {exc}",
                "source_alignment": {"ok": False, "error": str(exc)},
            }
    else:
        from adaos.services.git.archive import GithubArchiveCancelled

        try:
            archive_registry_metadata = _materialize_archive_registry_metadata(
                ctx, workspace_root, stop_requested=stop_requested,
            )
        except GithubArchiveCancelled:
            return {"ok": False, "deferred": True, "reason": "runtime_unavailable"}
        except Exception as exc:
            return {
                "ok": False,
                "error": f"archive registry metadata refresh failed: {exc}",
                "archive_registry_metadata": {"ok": False, "error": str(exc)},
                "source_alignment": source_alignment,
            }

    skill_rows = SqliteSkillRegistry(ctx.sql).list()
    scenario_rows = SqliteScenarioRegistry(ctx.sql).list()
    registry_skills = installed_names(skill_rows)
    registry_scenarios = installed_names(scenario_rows)
    selected_runtime_skills = selected_runtime_skill_names(ctx)
    skills, skills_fallback = effective_registry_names(ctx, registry_skills, workspace_root, "skills")
    scenarios, scenarios_fallback = effective_registry_names(ctx, registry_scenarios, workspace_root, "scenarios")
    locked_skills, locked_scenarios, locked_patterns = active_workspace_lock_components(
        ctx,
        workspace_root,
    )
    locked_projects, locked_project_patterns = active_workspace_lock_projects(
        ctx,
        workspace_root,
    )
    locked_patterns = sorted(set(locked_patterns) | set(locked_project_patterns))
    skills = sorted(set(skills) | set(selected_runtime_skills) | set(locked_skills))
    scenarios = sorted(set(scenarios) | set(locked_scenarios))
    runtime_scenario_refs = runtime_required_scenario_refs()

    try:
        registry_payload = load_workspace_registry(workspace_root, fallback_to_scan=False)
    except Exception as exc:
        return {
            "ok": False,
            "skills": skills,
            "scenarios": scenarios,
            "registry_skills": registry_skills,
            "registry_scenarios": registry_scenarios,
            "selected_runtime_skills": selected_runtime_skills,
            "runtime_scenario_refs": runtime_scenario_refs,
            "error": f"workspace registry unavailable: {exc}",
        }

    resolved_scenarios, scenario_required_skills, unresolved_runtime_scenarios = resolve_scenario_requirements(
        registry_payload,
        sorted(set(scenarios) | set(runtime_scenario_refs)),
    )
    scenarios = sorted(set(scenarios) | set(resolved_scenarios))
    skills = sorted(set(skills) | set(scenario_required_skills))
    desired = registry_pattern_set(
        [
            *(f"projects/{n}" for n in locked_projects),
            *(f"skills/{n}" for n in skills),
            *(f"scenarios/{n}" for n in scenarios),
        ]
    )
    fallback_used: dict[str, list[str]] = {}
    if skills_fallback:
        fallback_used["skills"] = skills
    if scenarios_fallback:
        fallback_used["scenarios"] = scenarios

    if av is not None and not av.enabled:
        errors: list[str] = []
        warnings: list[str] = []
        for name in skills:
            try:
                ctx.skills_repo.install(name)
            except Exception as exc:
                errors.append(f"skills/{name}: {exc}")
        for name in scenarios:
            try:
                ctx.scenarios_repo.install(name)
            except Exception as exc:
                message = f"scenarios/{name}: {exc}"
                # A stale non-bootstrap Webspace pointer must not prevent the
                # immutable Application catalog from synchronizing on an
                # archive-only node. The affected Webspace remains degraded
                # and observable, while required bootstrap/lock materialization
                # still fails closed below.
                if (
                    name in runtime_scenario_refs
                    and name not in _BOOTSTRAP_SCENARIOS
                    and name not in locked_scenarios
                ):
                    warnings.append(message)
                else:
                    errors.append(message)
        project_materialization = restore_project_owned_materializations(ctx)
        if project_materialization.get("ok") is not True:
            errors.append("project materialization restore failed")
        workspace_lock_materialization = restore_workspace_lock_materializations(
            ctx,
            workspace_root,
        )
        if workspace_lock_materialization.get("ok") is not True:
            errors.append("WorkspaceLock materialization restore failed")
        reconcile_result: dict[str, Any] | None = None
        try:
            reconcile_result = reconcile_workspace_db_to_materialized(ctx)
        except Exception as exc:
            errors.append(f"reconcile: {exc}")
        semantic_registry: dict[str, Any] | None = None
        try:
            semantic_registry = _import_semantic_registry(ctx, workspace_root)
        except Exception as exc:
            errors.append(f"semantic registry: {exc}")
        return {
            "ok": len(errors) == 0,
            "mode": "archive",
            "skills": skills,
            "scenarios": scenarios,
            "registry_skills": registry_skills,
            "registry_scenarios": registry_scenarios,
            "selected_runtime_skills": selected_runtime_skills,
            "locked_skills": locked_skills,
            "locked_scenarios": locked_scenarios,
            "locked_projects": locked_projects,
            "runtime_scenario_refs": runtime_scenario_refs,
            "scenario_required_skills": scenario_required_skills,
            "unresolved_runtime_scenarios": unresolved_runtime_scenarios,
            "fallback_used": fallback_used,
            "project_materialization": project_materialization,
            "workspace_lock_materialization": workspace_lock_materialization,
            "errors": errors,
            "warnings": warnings,
            "reconcile": reconcile_result,
            "semantic_registry": semantic_registry,
            "archive_registry_metadata": archive_registry_metadata,
            "patterns": desired,
            "source_alignment": source_alignment,
        }

    sparse = SparseWorkspace(ctx.git, workspace_root)
    current = sparse.read_patterns()
    to_remove = [pattern for pattern in current if pattern not in desired]

    # Expand the checkout before cleanliness admission.  Missing lock-pinned
    # paths otherwise remain marked skip-worktree and disappear even though
    # their immutable packages are still active.  Removal still happens only
    # after the normal dirty-tree guard succeeds.
    sparse.update(add=locked_patterns, remove=())
    ensure_clean(ctx.git, str(workspace_root), desired)
    sparse.update(add=desired, remove=to_remove)
    try:
        if bool(source_alignment.get("skipped")):
            ctx.git.pull(str(workspace_root))
    except Exception as exc:
        return {
            "ok": False,
            "skills": skills,
            "scenarios": scenarios,
            "registry_skills": registry_skills,
            "registry_scenarios": registry_scenarios,
            "selected_runtime_skills": selected_runtime_skills,
            "runtime_scenario_refs": runtime_scenario_refs,
            "scenario_required_skills": scenario_required_skills,
            "unresolved_runtime_scenarios": unresolved_runtime_scenarios,
            "fallback_used": fallback_used,
            "error": str(exc),
            "patterns": desired,
            "source_alignment": source_alignment,
        }

    # Pull may advance registry.json. Recompute aliases and dependency closure
    # before reconciling SQLite so newly declared requirements materialize in
    # the same update operation.
    try:
        refreshed_payload = load_workspace_registry(workspace_root, fallback_to_scan=False)
        resolved_scenarios, scenario_required_skills, unresolved_runtime_scenarios = resolve_scenario_requirements(
            refreshed_payload,
            sorted(set(registry_scenarios) | set(scenarios) | set(runtime_scenario_refs)),
        )
        scenarios = sorted(set(scenarios) | set(resolved_scenarios))
        skills = sorted(set(skills) | set(scenario_required_skills))
        desired = registry_pattern_set(
            [
                *(f"projects/{n}" for n in locked_projects),
                *(f"skills/{n}" for n in skills),
                *(f"scenarios/{n}" for n in scenarios),
            ]
        )
        current = sparse.read_patterns()
        ensure_clean(ctx.git, str(workspace_root), desired)
        sparse.update(
            add=desired,
            remove=[pattern for pattern in current if pattern not in desired],
        )
    except Exception as exc:
        return {
            "ok": False,
            "skills": skills,
            "scenarios": scenarios,
            "registry_skills": registry_skills,
            "registry_scenarios": registry_scenarios,
            "selected_runtime_skills": selected_runtime_skills,
            "runtime_scenario_refs": runtime_scenario_refs,
            "scenario_required_skills": scenario_required_skills,
            "unresolved_runtime_scenarios": unresolved_runtime_scenarios,
            "fallback_used": fallback_used,
            "error": f"workspace requirements failed after pull: {exc}",
            "patterns": desired,
        }

    project_materialization = restore_project_owned_materializations(ctx)
    if project_materialization.get("ok") is not True:
        return {
            "ok": False,
            "skills": skills,
            "scenarios": scenarios,
            "registry_skills": registry_skills,
            "registry_scenarios": registry_scenarios,
            "selected_runtime_skills": selected_runtime_skills,
            "runtime_scenario_refs": runtime_scenario_refs,
            "scenario_required_skills": scenario_required_skills,
            "unresolved_runtime_scenarios": unresolved_runtime_scenarios,
            "fallback_used": fallback_used,
            "project_materialization": project_materialization,
            "error": "project materialization restore failed",
            "patterns": desired,
        }

    workspace_lock_materialization = restore_workspace_lock_materializations(
        ctx,
        workspace_root,
    )
    if workspace_lock_materialization.get("ok") is not True:
        return {
            "ok": False,
            "skills": skills,
            "scenarios": scenarios,
            "registry_skills": registry_skills,
            "registry_scenarios": registry_scenarios,
            "selected_runtime_skills": selected_runtime_skills,
            "locked_skills": locked_skills,
            "locked_scenarios": locked_scenarios,
            "locked_projects": locked_projects,
            "runtime_scenario_refs": runtime_scenario_refs,
            "scenario_required_skills": scenario_required_skills,
            "unresolved_runtime_scenarios": unresolved_runtime_scenarios,
            "fallback_used": fallback_used,
            "project_materialization": project_materialization,
            "workspace_lock_materialization": workspace_lock_materialization,
            "error": "WorkspaceLock materialization restore failed",
            "patterns": desired,
        }

    try:
        reconcile_result = reconcile_workspace_db_to_materialized(ctx)
    except Exception as exc:
        return {
            "ok": False,
            "skills": skills,
            "scenarios": scenarios,
            "registry_skills": registry_skills,
            "registry_scenarios": registry_scenarios,
            "selected_runtime_skills": selected_runtime_skills,
            "runtime_scenario_refs": runtime_scenario_refs,
            "scenario_required_skills": scenario_required_skills,
            "unresolved_runtime_scenarios": unresolved_runtime_scenarios,
            "fallback_used": fallback_used,
            "error": f"workspace reconcile failed after pull: {exc}",
            "patterns": desired,
        }

    try:
        semantic_registry = _import_semantic_registry(ctx, workspace_root)
    except Exception as exc:
        return {
            "ok": False,
            "skills": skills,
            "scenarios": scenarios,
            "registry_skills": registry_skills,
            "registry_scenarios": registry_scenarios,
            "selected_runtime_skills": selected_runtime_skills,
            "runtime_scenario_refs": runtime_scenario_refs,
            "scenario_required_skills": scenario_required_skills,
            "unresolved_runtime_scenarios": unresolved_runtime_scenarios,
            "fallback_used": fallback_used,
            "error": f"semantic registry import failed after pull: {exc}",
            "patterns": desired,
        }

    return {
        "ok": True,
        "skills": skills,
        "scenarios": scenarios,
        "registry_skills": registry_skills,
        "registry_scenarios": registry_scenarios,
        "selected_runtime_skills": selected_runtime_skills,
        "locked_skills": locked_skills,
        "locked_scenarios": locked_scenarios,
        "locked_projects": locked_projects,
        "runtime_scenario_refs": runtime_scenario_refs,
        "scenario_required_skills": scenario_required_skills,
        "unresolved_runtime_scenarios": unresolved_runtime_scenarios,
        "fallback_used": fallback_used,
        "project_materialization": project_materialization,
        "workspace_lock_materialization": workspace_lock_materialization,
        "reconcile": reconcile_result,
        "semantic_registry": semantic_registry,
        "patterns": desired,
        "source_alignment": source_alignment,
    }


def _project_deployment_mutation_lock_path(ctx) -> Path:
    state_dir_resolver = getattr(getattr(ctx, "paths", None), "state_dir", None)
    if callable(state_dir_resolver):
        state_dir = Path(state_dir_resolver())
    else:
        state_dir = Path(getattr(ctx.settings, "base_dir")) / ".adaos" / "state"
    return (
        state_dir
        / "project_deployments"
        / "component_operations"
        / ".mutation.lock"
    )


def _workspace_sync_mutation_timeout_s() -> float:
    try:
        value = float(
            os.getenv("ADAOS_WORKSPACE_SYNC_MUTATION_LOCK_TIMEOUT_S", "1800")
            or "1800"
        )
    except ValueError:
        value = 1800.0
    return max(60.0, min(value, 3600.0))


def _development_workspace_preflight(ctx: Any) -> dict[str, Any] | None:
    """Automatic synchronization must not replace a developer's authoring tree."""
    if _environment_type() != "dev":
        return None
    try:
        workspace_root = str(ctx.paths.workspace_dir())
        changed = sorted({
            str(path).replace("\\", "/")
            for path in ctx.git.changed_files(workspace_root) if str(path).strip()
        })
    except Exception:
        _LOG.debug("failed to inspect development workspace", exc_info=True)
        return None
    if not changed:
        return None
    return {
        "ok": True, "skipped": True, "reason": "dirty_development_workspace",
        "workspace_root": workspace_root, "changed_count": len(changed),
        "application_auto_update": {
            "schema": "adaos.application.auto_update_run.v1",
            "status": "skipped", "reason": "dirty_development_workspace",
            "changed_count": len(changed),
        },
    }


def sync_workspace_sparse_to_registry(ctx, *, trigger: str = "registry_sync", registry_notice: dict | None = None,
                                      preserve_dirty_development: bool = False,
                                      stop_requested: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Synchronize registry source without racing project materialization.

    Sparse Git alignment mutates the same canonical component paths that a
    project deployment replaces atomically.  Keep source alignment, project
    materialization restore, and registry import under the deployment mutation
    lock.  Application updates run after that lock is released because the
    deployment runtime executes component phases on its worker thread and owns
    the same lock there.
    """

    from adaos.services.runtime_lifecycle import admit_runtime_work

    # Admission precedes Git status, source/materialization scans and waiting
    # for the deployment lock. The synchronous worker retains its reservation
    # until actual completion, even if its asynchronous caller is cancelled.
    with admit_runtime_work("applications.registry_sync", "workspace") as admitted:
        if not admitted:
            return {"ok": False, "deferred": True, "reason": "runtime_unavailable"}
        if preserve_dirty_development:
            skipped = _development_workspace_preflight(ctx)
            if skipped is not None:
                return skipped
        lock_path = _project_deployment_mutation_lock_path(ctx)
        with mutation_lock(lock_path, timeout_s=_workspace_sync_mutation_timeout_s()):
            result = _sync_workspace_sparse_to_registry_unlocked(
                ctx, **({"stop_requested": stop_requested} if stop_requested is not None else {}),
            )

    if not bool(result.get("ok")):
        return result

    application_auto_update = _automatic_application_update_result(
        ctx,
        result.get("semantic_registry"),
        trigger=trigger, registry_notice=registry_notice,
    )
    result["application_auto_update"] = application_auto_update
    try:
        result["post_application_reconcile"] = (
            _reconcile_after_application_auto_update(
                ctx,
                application_auto_update,
            )
        )
    except Exception as exc:
        result["ok"] = False
        result["error"] = (
            f"workspace reconcile failed after Application update: {exc}"
        )
        errors = result.get("errors")
        if isinstance(errors, list):
            errors.append(f"post-Application-update reconcile: {exc}")
    return result


__all__ = [
    "audit_workspace_materialization",
    "effective_registry_names",
    "installed_names",
    "reconcile_workspace_db_to_materialized",
    "resolve_scenario_requirements",
    "runtime_required_scenario_refs",
    "selected_runtime_skill_names",
    "active_workspace_lock_components",
    "active_workspace_lock_projects",
    "restore_workspace_lock_materializations",
    "sync_workspace_sparse_to_registry",
    "workspace_kind_names",
]
