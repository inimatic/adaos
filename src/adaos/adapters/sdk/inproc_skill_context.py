# src\adaos\adapters\sdk\inproc_skill_context.py
from __future__ import annotations
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

from adaos.ports.skill_context import SkillContextPort, CurrentSkill

_current_skill: ContextVar[Optional[CurrentSkill]] = ContextVar("adaos_current_skill", default=None)


class InprocSkillContext(SkillContextPort):
    def set(
        self,
        name: str,
        path: Path,
        *,
        logs_dir: Path | None = None,
        service_log_path: Path | None = None,
        runtime_log_path: Path | None = None,
        ui_diagnostics_log_path: Path | None = None,
        detachable_log_root: Path | None = None,
    ) -> bool:
        if not path.exists():
            return False
        if logs_dir is None or service_log_path is None or runtime_log_path is None or ui_diagnostics_log_path is None:
            try:
                from adaos.services.agent_context import get_ctx  # pylint: disable=import-outside-toplevel
                from adaos.services.skill.log_paths import bound_skill_log_paths

                resolved = bound_skill_log_paths(get_ctx(), name, path)
                detachable_log_root = detachable_log_root or resolved.get("detachable_log_root")
                logs_dir = logs_dir or resolved["logs_dir"]
                service_log_path = service_log_path or resolved["service_log_path"]
                runtime_log_path = runtime_log_path or resolved["runtime_log_path"]
                ui_diagnostics_log_path = ui_diagnostics_log_path or resolved["ui_diagnostics_log_path"]
            except Exception:
                pass
        return self.set_loaded(
            name,
            path,
            logs_dir=logs_dir,
            service_log_path=service_log_path,
            runtime_log_path=runtime_log_path,
            ui_diagnostics_log_path=ui_diagnostics_log_path,
            detachable_log_root=detachable_log_root,
        )

    def set_loaded(
        self,
        name: str,
        path: Path,
        *,
        logs_dir: Path | None = None,
        service_log_path: Path | None = None,
        runtime_log_path: Path | None = None,
        ui_diagnostics_log_path: Path | None = None,
        detachable_log_root: Path | None = None,
    ) -> bool:
        """Bind an imported skill without filesystem or repository discovery."""

        _current_skill.set(
            CurrentSkill(
                name=name,
                path=path,
                logs_dir=logs_dir,
                service_log_path=service_log_path,
                runtime_log_path=runtime_log_path,
                ui_diagnostics_log_path=ui_diagnostics_log_path,
                detachable_log_root=detachable_log_root,
            )
        )
        return True

    def clear(self) -> None:
        _current_skill.set(None)

    def get(self) -> Optional[CurrentSkill]:
        return _current_skill.get()
