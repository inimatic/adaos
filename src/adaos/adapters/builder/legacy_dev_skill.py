"""Compatibility execution port for the transitional DEV Builder skill."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from threading import RLock
from typing import Any


_PROTOTYPE_ENTRIES = ("prototype_execute", "chat")


def observe_prototype_attempt(
    project_root: Path, scenario_id: str, attempt_id: str, *, owner_journal: Path | None = None,
) -> dict[str, Any]:
    """Compatibility result port for one admitted Prototype execution.

    A provider's completed response alone does not establish that Builder
    validated or recorded a new revision. Read only the exact owner's result,
    never a different job or the content of its prompt.
    """
    result = {"attempt_id": attempt_id, "status": "submitted"}
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]{0,149}", attempt_id or ""):
        return {**result, "status": "observation_unavailable"}
    directory = owner_journal if owner_journal is not None else (project_root / "llm_jobs").resolve()
    if owner_journal is None and directory.parent != project_root.resolve():
        return {**result, "status": "observation_unavailable"}
    path = directory / (attempt_id + ".json")
    if not path.is_file():
        return result
    try:
        if path.resolve().parent != directory:
            raise ValueError("Prototype result escaped its journal")
        with path.open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("Prototype result exceeds admitted observation size")
        row = json.loads(raw)
        if (row.get("schema") != "adaos.builder.llm_job_result.v1" or row.get("scenario_id") != scenario_id
                or attempt_id not in (row.get("job_id"), row.get("root_job_id"))
                or row.get("status") not in {"succeeded", "failed", "cancelled", "canceled", "interrupted"}):
            raise ValueError("Prototype result identity or terminal state differs")
        finished = row.get("finished_at")
        if type(finished) in (int, float):
            finished = datetime.fromtimestamp(finished, timezone.utc).isoformat()
        if not isinstance(finished, str) or not finished:
            raise ValueError("Prototype result has no completion observation")
        return {**result, "status": row["status"], "finished_at": finished[:80],
                "detail": str(row.get("detail") or "")[:1000], "source": "builder_result"}
    except (OSError, ValueError, AttributeError, TypeError, OverflowError):
        return {**result, "status": "observation_unavailable"}


class LegacyDevSkillPrototypeExecution:
    adapter_id = "legacy_dev_skill.v1"

    def __init__(self) -> None:
        self._skill_manager: Any = None
        self._manager_context_key: tuple[str, str] | None = None
        self._manager_lock = RLock()

    def _manager(self) -> Any:
        from adaos.services.agent_context import get_ctx
        ctx = get_ctx()
        key = (str(ctx.paths.skills_dir()), str(ctx.paths.state_dir()))
        with self._manager_lock:
            return self._manager_for_context(ctx, key)

    def _manager_for_context(self, ctx: Any, key: tuple[str, str]) -> Any:
        if self._skill_manager is not None and self._manager_context_key is None:
            # Preserve explicit test/embedding injection, binding it to only
            # its first context instead of reusing it across Trial/Stable.
            self._manager_context_key = key
        if self._skill_manager is None or self._manager_context_key != key:
            from adaos.adapters.db import SqliteSkillRegistry
            from adaos.services.skill.manager import SkillManager

            self._skill_manager = SkillManager(
                repo=ctx.skills_repo,
                registry=SqliteSkillRegistry(ctx.sql),
                git=ctx.git,
                paths=ctx.paths,
                bus=getattr(ctx, "bus", None),
                caps=ctx.caps,
                settings=ctx.settings,
            )
            self._manager_context_key = key
        return self._skill_manager

    def submit_turn(
        self, payload: Mapping[str, Any], *, timeout_seconds: float
    ) -> Mapping[str, Any]:
        return self._manager().run_dev_tool(
            "builder_skill",
            _PROTOTYPE_ENTRIES,
            dict(payload),
            timeout=timeout_seconds,
        )

    def get_session(
        self,
        session_id: str,
        *,
        webspace_id: str,
        timeout_seconds: float,
    ) -> Mapping[str, Any]:
        return self._manager().run_dev_tool(
            "builder_skill",
            "get_session",
            {"session_id": session_id, "webspace_id": webspace_id},
            timeout=timeout_seconds,
        )


class WorkspaceSkillPrototypeExecution(LegacyDevSkillPrototypeExecution):
    """Execute the admitted opt-in route in the active Workspace package.

    The separate legacy DEV slot is not an attestation of the installed Builder.
    No fallback to another package is permitted after an installed-route failure.
    """
    adapter_id = "workspace_skill.v1"

    def submit_turn(self, payload: Mapping[str, Any], *, timeout_seconds: float) -> Mapping[str, Any]:
        return self._manager().run_tool("builder_skill", _PROTOTYPE_ENTRIES, dict(payload), timeout=timeout_seconds)

    def get_session(self, session_id: str, *, webspace_id: str, timeout_seconds: float) -> Mapping[str, Any]:
        return self._manager().run_tool("builder_skill", "get_session",
            {"session_id": session_id, "webspace_id": webspace_id}, timeout=timeout_seconds)


class PersonalChatGPTPrototypeExecution(WorkspaceSkillPrototypeExecution):
    """Exact opt-in endpoint; an older Builder must fail, never ignore selection."""
    adapter_id = 'personal_chatgpt_prototype.v1'

    def submit_turn(self, payload: Mapping[str, Any], *, timeout_seconds: float) -> Mapping[str, Any]:
        return self._manager().run_tool('builder_skill', 'prototype_chatgpt_edit',
            dict(payload), timeout=timeout_seconds)


__all__ = ['LegacyDevSkillPrototypeExecution', 'WorkspaceSkillPrototypeExecution',
           'PersonalChatGPTPrototypeExecution']
