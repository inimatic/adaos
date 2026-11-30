# src/adaos/adapters/fs/path_provider.py
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
import re
from adaos.services.settings import Settings


_SAFE_LOG_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_log_token(value: str) -> str:
    token = _SAFE_LOG_TOKEN_RE.sub("_", str(value or "").strip())
    return token.strip(".") or "unknown"


@dataclass(slots=True)
class PathProvider:
    """Единая точка истинны для путей. Всегда работает с pathlib.Path."""

    base: Path
    package_dir: Path
    subnet_id: str
    ctx: object | None

    # --- конструкторы ---
    @classmethod
    def from_settings(cls, settings: Settings) -> "PathProvider":
        return cls(settings)

    # совместимость со старым стилем: PathProvider(settings)
    def __init__(self, settings: Settings | str | Path):
        if isinstance(settings, Settings):
            base = settings.base_dir
            package_dir = settings.package_dir
            subnet_id = settings.subnet_id or ""
        else:
            base = Path(settings)
            package_dir = Path(__file__).resolve().parents[2]
            subnet_id = ""

        self.subnet_id = subnet_id
        object.__setattr__(self, "base", Path(base).expanduser().resolve())
        object.__setattr__(self, "package_dir", Path(package_dir).expanduser().resolve())
        object.__setattr__(self, "ctx", None)

    # --- базовые каталоги ---
    def package_path(self) -> Path:
        """Package-level locales shipped with AdaOS (see ``get_ctx().paths``)."""
        return self.package_dir

    def repo_root(self) -> Path:
        return self.package_dir.parents[1]

    def locales_dir(self) -> Path:
        """Package-level locales shipped with AdaOS (see ``get_ctx().paths``)."""
        return self.package_dir / "locales"

    def skill_templates_dir(self) -> Path:
        return self.package_dir / "skills_templates"

    def scenario_templates_dir(self) -> Path:
        return self.package_dir / "scenario_templates"

    def base_dir(self) -> Path:
        return self.base

    # --- workspace helpers ---

    def workspace_dir(self) -> Path:
        return self.base / "workspace"

    def skills_workspace_dir(self) -> Path:
        return self.workspace_dir() / "skills"

    def scenarios_workspace_dir(self) -> Path:
        return self.workspace_dir() / "scenarios"

    # --- registry caches ---

    def skills_cache_dir(self) -> Path:
        return self.base / "skills"

    def scenarios_cache_dir(self) -> Path:
        return self.base / "scenarios"

    def skills_dir(self) -> Path:
        return self.skills_workspace_dir()

    def scenarios_dir(self) -> Path:
        return self.scenarios_workspace_dir()

    def models_dir(self) -> Path:
        return self.base / "models"

    def mcp_dir(self) -> Path:
        return self.base / "mcp"

    def logs_dir(self) -> Path:
        return self.base / "logs"

    def versioned_skill_logs_dir(self, skill_name: str, version: str, application_id: str | None = None) -> Path:
        skill = _safe_log_token(skill_name)
        # A SemVer build identifier is part of the release's log identity.
        release = re.sub(r"[^A-Za-z0-9_.+-]+", "_", version).strip(".") or "unknown"
        if application_id:
            return self.logs_dir() / "applications" / _safe_log_token(application_id) / release / skill
        return self.logs_dir() / "skills" / skill / release

    def skill_service_log_path(self, skill_name: str) -> Path:
        return self.logs_dir() / f"service.{_safe_log_token(skill_name)}.log"

    def skill_runtime_log_path(self, skill_name: str) -> Path:
        return self.logs_dir() / f"service.{_safe_log_token(skill_name)}.runtime.log"

    def skill_ui_diagnostics_log_path(self, skill_name: str) -> Path:
        return self.logs_dir() / f"service.{_safe_log_token(skill_name)}.ui_runtime.log"

    def cache_dir(self) -> Path:
        return self.base / "cache"

    def state_dir(self) -> Path:
        return self.base / "state"

    def root_mcp_state_dir(self) -> Path:
        return self.state_dir() / "root_mcp"

    def locales_base_dir(self) -> Path:
        """Base directory for runtime locales exposed via ``get_ctx().paths``."""

        return self.base / "i18n"

    def skills_locales_dir(self) -> Path:
        """Skill locales managed through the global context."""

        return self.locales_base_dir()

    def scenarios_locales_dir(self) -> Path:
        """Scenario locales managed through the global context."""

        return self.locales_base_dir()

    # dev section

    def dev_dir(self) -> Path:
        subnet_id = self.subnet_id
        if not subnet_id:
            try:
                config = getattr(getattr(self, "ctx", None), "config", None)
                subnet_id = str(getattr(config, "subnet_id", "") or "").strip()
            except Exception:
                subnet_id = ""
        return self.base / "dev" / subnet_id

    def dev_skills_dir(self) -> Path:
        return self.dev_dir() / "skills"

    def dev_scenarios_dir(self) -> Path:
        return self.dev_dir() / "scenarios"

    def dev_projects_dir(self) -> Path:
        """Declarative multi-component projects in the active DEV snapshot."""

        return self.dev_dir() / "projects"

    def tmp_dir(self) -> Path:
        return self.base / "tmp"

    def ensure_tree(self) -> None:
        for p in (
            self.locales_dir(),
            self.locales_base_dir(),
            self.base_dir(),
            self.workspace_dir(),
            self.skill_templates_dir(),
            self.scenario_templates_dir(),
            self.models_dir(),
            self.mcp_dir(),
            self.logs_dir(),
            self.cache_dir(),
            self.state_dir(),
            self.root_mcp_state_dir(),
            self.tmp_dir(),
        ):
            p.mkdir(parents=True, exist_ok=True)
