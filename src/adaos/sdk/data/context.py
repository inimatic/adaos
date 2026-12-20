from __future__ import annotations
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional, ParamSpec, TypeVar

from adaos.services.agent_context import AgentContext, use_ctx
from adaos.services.scenario.projection_registry import (
    _SkillRules,
    bind_skill_projection_rules,
    current_skill_projection_rules,
)
from adaos.services.skill.context import SkillContextService
from adaos.ports.skill_context import CurrentSkill

from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.core.errors import SdkRuntimeNotInitialized
from adaos.sdk.data.preview_binding import _PREVIEW_DATA_BINDING, _bind_preview_data_binding, _preview_data_root_path


_P = ParamSpec("_P")
_T = TypeVar("_T")
_BACKGROUND_SOURCE: ContextVar[tuple[Path, str] | None] = ContextVar("adaos_background_source", default=None)


def _source_revision(path: Path) -> str:
    from adaos.services.execution.python_runtime import current_source_revision

    background = _BACKGROUND_SOURCE.get()
    if background is not None and background[0] == path:
        return background[1]
    return current_source_revision(path)


@dataclass(frozen=True, slots=True)
class SkillRuntimeBinding:
    """An in-process binding to the loaded skill and its verified data profile."""

    _ctx: AgentContext = field(repr=False)
    _skill: CurrentSkill = field(repr=False)
    _revision: str = field(repr=False)
    _preview: dict | None = field(repr=False)
    _projections: _SkillRules | None = field(repr=False)

    def run(self, callback: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        """Run a synchronous callback in a fresh context with the captured runtime.

        User credentials and invocation grants are not propagated. Capture again
        when a different revision or data profile takes ownership of the work.
        For durable processes, use execution.jobs and a persisted checkpoint.
        """

        def invoke() -> _T:
            with (
                use_ctx(self._ctx),
                _bind_preview_data_binding(self._preview),
                bind_skill_projection_rules(self._projections),
            ):
                if not SkillContextService(self._ctx).restore_current_skill(self._skill):
                    raise RuntimeError("could not restore the captured skill runtime")
                _BACKGROUND_SOURCE.set((self._skill.path, self._revision))
                return callback(*args, **kwargs)

        return Context().run(invoke)


def capture_runtime_binding() -> SkillRuntimeBinding:
    """Capture the active skill runtime for an in-process background callback."""
    ctx = require_ctx("sdk.data.context.capture_runtime_binding")
    current = ctx.skill_ctx.get()
    if current is None:
        raise RuntimeError("capture_runtime_binding requires a loaded skill")
    path = Path(current.path).resolve()
    preview = _PREVIEW_DATA_BINDING.get()
    return SkillRuntimeBinding(
        ctx, replace(current, path=path), _source_revision(path), dict(preview) if preview else None,
        current_skill_projection_rules(),
    )


def _projection_runtime_scope(skill_id: str) -> tuple[str, str, str, str]:
    try:
        ctx = require_ctx("sdk.data.projections")
    except SdkRuntimeNotInitialized:
        return "", "", "", ""
    paths = getattr(ctx, "paths", None)
    state_dir = getattr(paths, "state_dir", None)
    realm = str(state_dir()) if callable(state_dir) else ""
    skill_ctx = getattr(ctx, "skill_ctx", None)
    current = skill_ctx.get() if skill_ctx is not None else None
    if current is None or current.name != skill_id:
        return realm, "", "", ""
    path = Path(current.path).resolve()
    return realm, str(path), _source_revision(path), str(_preview_data_root_path() or "")


def _service() -> SkillContextService:
    ctx = require_ctx("sdk.data.context")
    return SkillContextService(ctx)


def set_current_skill(name: str) -> bool:
    return _service().set_current_skill(name)


def clear_current_skill() -> None:
    _service().clear_current_skill()


def get_current_skill() -> Optional[CurrentSkill]:
    return _service().get_current_skill()


@contextmanager
def use_current_skill(name: str) -> Iterator[bool]:
    """Bind a skill for one scope and restore any outer binding on exit."""

    service = _service()
    previous = service.get_current_skill()
    if previous is not None and previous.name == str(name or "").strip():
        yield True
        return

    pushed = service.set_current_skill(name)
    try:
        yield pushed
    finally:
        if pushed:
            service.restore_current_skill(previous)


__all__ = [
    "SkillRuntimeBinding",
    "capture_runtime_binding",
    "clear_current_skill",
    "get_current_skill",
    "set_current_skill",
    "use_current_skill",
]
