"""Python environment of the tool admitted by SkillManager."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import os
import sys
from typing import Iterator, Sequence


_CORE_PATH = Path(__file__).resolve().parents[3]
_RUNTIME: ContextVar[tuple[Path, str, Sequence[Path], str] | None] = ContextVar("execution_python_runtime", default=None)


@contextmanager
def bind_python_runtime(
    source: Path, interpreter: str | None, paths: Sequence[Path], *, source_revision: str | None = None,
) -> Iterator[None]:
    token = _RUNTIME.set((source.resolve(), interpreter or sys.executable, paths, source_revision or ""))
    try:
        yield
    finally:
        _RUNTIME.reset(token)


def current_python_runtime(source: Path) -> tuple[str, str]:
    runtime = _RUNTIME.get()
    if runtime is None or runtime[0].resolve() != source.resolve():
        raise RuntimeError("execution.python_spec requires the active skill tool runtime")
    source, interpreter, paths, _ = runtime
    imports = os.pathsep.join(str(path) for path in dict.fromkeys((source, source.parent, *paths, _CORE_PATH)))
    return interpreter, imports


def current_source_revision(source: Path) -> str:
    runtime = _RUNTIME.get()
    return runtime[3] if runtime is not None and runtime[0] == source else ""
