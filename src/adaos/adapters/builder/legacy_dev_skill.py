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
    """Execute the route owned by the active Builder package."""
    adapter_id = "workspace_skill.v1"

    def _invoke(self, tool, payload, *, timeout_seconds):
        from adaos.services.skill.manager import executing_dev_tool

        manager = self._manager()
        # A reviewed chat action can be handled by the actual Builder DEV
        # executor. Keep its nested call on that channel. Other invocations
        # retain the selected Workspace or Trial package and its fence.
        execute = manager.run_dev_tool if executing_dev_tool("builder_skill") else manager.run_tool
        return execute("builder_skill", tool, dict(payload), timeout=timeout_seconds)

    def submit_turn(self, payload: Mapping[str, Any], *, timeout_seconds: float) -> Mapping[str, Any]:
        from adaos.services.builder.semantic_request_scope import current_target

        metadata = payload.get("_meta") or {}
        target = current_target()
        if (target and target.startswith("scenario:") and metadata.get("reviewed_native_edit") is True
                and metadata.get("builder_semantic_edit_mode") in (None, "full_candidate")):
            # A signed Prototype edit has its own ingress and scope. The chat
            # tool would try to admit this as a second author turn.
            arguments = dict(payload)
            arguments["instruction"] = arguments.pop("text")
            arguments["scenario_id"] = target.removeprefix("scenario:")
            arguments["_meta"] = {**metadata, "builder_chat_owns_result_emit": True}
            return self._invoke("update_current_scenario", arguments, timeout_seconds=timeout_seconds)
        return self._invoke(_PROTOTYPE_ENTRIES, payload, timeout_seconds=timeout_seconds)

    def get_session(self, session_id: str, *, webspace_id: str, timeout_seconds: float) -> Mapping[str, Any]:
        return self._invoke("get_session", {"session_id": session_id, "webspace_id": webspace_id},
                            timeout_seconds=timeout_seconds)


class PersonalChatGPTPrototypeExecution(WorkspaceSkillPrototypeExecution):
    """Exact opt-in endpoint; an older Builder must fail, never ignore selection."""
    adapter_id = 'personal_chatgpt_prototype.v1'

    def submit_turn(self, payload: Mapping[str, Any], *, timeout_seconds: float) -> Mapping[str, Any]:
        return self._invoke('prototype_chatgpt_edit', payload, timeout_seconds=timeout_seconds)


__all__ = ['LegacyDevSkillPrototypeExecution', 'WorkspaceSkillPrototypeExecution',
           'PersonalChatGPTPrototypeExecution']
