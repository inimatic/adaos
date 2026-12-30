"""Process-local counters for commits at live access-policy owners."""

from __future__ import annotations

from threading import Lock
from typing import Literal


LivePolicyInput = Literal["membership", "session", "approval_response", "approval_grant"]
_LOCK = Lock()
_COMMITS: dict[LivePolicyInput, int] = {
    "membership": 0,
    "session": 0,
    "approval_response": 0,
    "approval_grant": 0,
}


def record_live_policy_input_commits(*inputs: LivePolicyInput) -> None:
    with _LOCK:
        for item in inputs:
            _COMMITS[item] += 1


def live_policy_input_commit_counts() -> dict[str, int]:
    with _LOCK:
        return {f"{item}_commit_total": count for item, count in _COMMITS.items()}
