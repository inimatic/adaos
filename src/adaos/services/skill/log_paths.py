from __future__ import annotations

import re
from pathlib import Path

from yaml import YAMLError

from adaos.services.policy.application import current_application
from adaos.services.yaml_documents import load_safe_yaml


def skill_log_directory(paths, name: str, version: str | None, application_id: str | None = None) -> Path | None:
    versioned = getattr(paths, "versioned_skill_logs_dir", None)
    if version and callable(versioned):
        return Path(versioned(name, version, application_id))
    directory = getattr(paths, "logs_dir", None)
    return Path(directory() if callable(directory) else directory) if directory is not None else None


def bound_skill_log_paths(ctx, name: str, skill_root: Path) -> dict[str, Path | None]:
    """Resolve the log target while binding the exact loaded skill source."""
    owner = _application_log_identity(ctx, name)
    if owner:
        application_id, version = owner
    else:
        application_id = None
        try:
            manifest = load_safe_yaml((skill_root / "skill.yaml").read_text(encoding="utf-8"))
            version = str(manifest.get("version") or "").strip() if isinstance(manifest, dict) else None
        except (OSError, ValueError, YAMLError):
            version = None
    paths = ctx.paths
    directory = skill_log_directory(paths, name, version, application_id)
    versioned = version and callable(getattr(paths, "versioned_skill_logs_dir", None))
    resolved = {"logs_dir": directory}
    if scope := getattr(paths, "detachable_log_root", None):
        resolved["detachable_log_root"] = Path(scope)
    for attr in ("service_log_path", "runtime_log_path", "ui_diagnostics_log_path"):
        fallback = getattr(paths, f"skill_{attr}", None)
        path = Path(fallback(name)) if callable(fallback) else None
        resolved[attr] = directory / path.name if versioned and directory is not None and path is not None else path
    return resolved


def _application_log_identity(ctx, name: str) -> tuple[str, str] | None:
    verified = current_application() or {}
    if verified.get("component_ref") == f"skill:{name}":
        application_id = verified.get("application_id")
        version = verified.get("application_release_version")
        if isinstance(application_id, str) and application_id and isinstance(version, str) and version:
            return application_id, version
    return getattr(ctx, "application_log_identity", None)


def active_skill_ui_log_path(ctx, name: str) -> Path:
    paths = ctx.paths
    path_fn = getattr(paths, "skill_ui_diagnostics_log_path", None)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip(".") or "unknown"
    fallback = Path(path_fn(name)) if callable(path_fn) else Path(paths.logs_dir()) / f"service.{safe_name}.ui_runtime.log"
    context = getattr(ctx, "skill_ctx", None)
    current = context.get() if context is not None else None
    current_path = getattr(current, "ui_diagnostics_log_path", None)
    if current_path and current.name == name:
        return Path(current_path)
    versioned = getattr(paths, "versioned_skill_logs_dir", None)
    if not callable(versioned) or safe_name != name:
        return fallback
    owner = _application_log_identity(ctx, name)
    if owner:
        return Path(versioned(name, owner[1], owner[0])) / fallback.name

    from adaos.services.skill.runtime_env import SkillRuntimeEnvironment

    runtime = SkillRuntimeEnvironment(skills_root=Path(paths.skills_dir()), skill_name=name)
    try:
        version = runtime.active_version_marker().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return fallback
    return Path(versioned(name, version)) / fallback.name if version else fallback
