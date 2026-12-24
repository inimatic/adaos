"""Recognize a legacy personal Prototype preflight rejection in its Core log."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re


_LOG_TAIL = 512 * 1024
_RECENT_UPDATE_SECONDS = 10
_PREFLIGHT = (
    "prototype_chatgpt_edit", "_submit_llm_webui_transform_job",
    "_builder_llm_webui_transform_request", "_current_semantic_context", "verify_semantic_source",
)


def _failure(entry, response_id: str, updated_at: str, skill_root: Path) -> bool:
    if (entry.get("logger") != "adaos.builder.conversation"
            or entry.get("msg") != f"Builder decision needs reconciliation response_id={response_id} error_type=BuilderWorkflowError"):
        return False
    error = entry.get("exception") or {}
    if error.get("type") != "BuilderWorkflowError":
        return False
    elapsed = datetime.fromisoformat(updated_at) - datetime.fromisoformat(entry["time"])
    if not -1 <= elapsed.total_seconds() <= _RECENT_UPDATE_SECONDS:
        return False
    frames = error["frames"]
    route = [item for item in frames if item.get("function") in _PREFLIGHT]
    if tuple(item["function"] for item in route) != _PREFLIGHT:
        return False
    handler = skill_root / "handlers" / "main.py"
    sdk = Path(__file__).resolve().parents[2] / "sdk" / "builder" / "prototype.py"
    return (all(Path(item["filename"]).resolve() == handler for item in route[:-1])
            and Path(route[-1]["filename"]).resolve() == sdk)


def observe_preflight_rejections(actions: list[dict], runtime_log: Path, skill_root: Path) -> set[str]:
    """Read exact, terminal decisions whose call failed before any provider admission."""
    pending = {
        row["response_id"]: row["dispatch_updated_at"] for row in actions
        if row.get("operation") == "builder.prototype.edit" and row.get("status") == "outcome_unknown"
        and row.get("reason_code") == "inspect_builder_owner_receipt" and not row.get("attempt_id")
        and re.fullmatch(r"response\.[a-f0-9]{32}", row.get("response_id", ""))
        and row.get("dispatch_updated_at")
    }
    if not pending:
        return set()
    skill_root = skill_root.resolve()
    observed = set()
    for path in (runtime_log, runtime_log.with_name(runtime_log.name + ".1")):
        if path.is_symlink():
            continue
        try:
            with path.open("rb") as stream:
                stream.seek(0, 2)
                stream.seek(max(0, stream.tell() - _LOG_TAIL))
                tail = stream.read(_LOG_TAIL)
        except OSError:
            continue
        for line in reversed(tail.splitlines()):
            for response_id in tuple(pending):
                if response_id.encode() not in line:
                    continue
                try:
                    matched = _failure(json.loads(line), response_id, pending[response_id], skill_root)
                except (AttributeError, KeyError, OSError, TypeError, ValueError):
                    continue
                if matched:
                    observed.add(response_id)
                    del pending[response_id]
            if not pending:
                return observed
    return observed
