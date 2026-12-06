"""Budget contract shared by autonomous builders and independent validators."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


DEFAULT_PACKAGED_PYTEST_WALL_SECONDS = 60
MAX_PACKAGED_PYTEST_WALL_SECONDS = 300
MAX_PRESERVED_PYTEST_WALL_SECONDS = 900
EXECUTION_TO_PYTEST_BUDGET_DIVISOR = 60


def preserved_test_wall_limit(execution_budget: Mapping[str, Any] | None) -> int:
    """Return the ceiling for a model-free rerun of already qualified source."""
    budget = execution_budget or {}
    if "max_wall_seconds" in budget:
        return int(budget["max_wall_seconds"] or 0)
    if (budget.get("schema") == "adaos.builder.execution_budget.v1"
            and budget.get("source") == "publisher_iteration"
            and type(budget.get("max_tokens")) is int and budget["max_tokens"] > 0):
        # A publisher plan can authorize tokens alone. Bound its deterministic
        # rerun by the ordinary platform suite ceiling without granting model time.
        return MAX_PACKAGED_PYTEST_WALL_SECONDS
    return 0


def derive_validation_budget(
    execution_budget: Mapping[str, Any] | None,
    *,
    source: str = "platform_default",
) -> dict[str, Any]:
    """Derive one immutable package-test allowance from execution authority."""

    max_wall_seconds: int | None = None
    if isinstance(execution_budget, Mapping):
        try:
            observed = int(execution_budget.get("max_wall_seconds") or 0)
        except (TypeError, ValueError):
            observed = 0
        if observed > 0:
            max_wall_seconds = observed
    timeout_seconds = DEFAULT_PACKAGED_PYTEST_WALL_SECONDS
    if max_wall_seconds is not None:
        scaled = (
            max_wall_seconds + EXECUTION_TO_PYTEST_BUDGET_DIVISOR - 1
        ) // EXECUTION_TO_PYTEST_BUDGET_DIVISOR
        timeout_seconds = max(timeout_seconds, scaled)
    timeout_seconds = min(MAX_PACKAGED_PYTEST_WALL_SECONDS, timeout_seconds)
    return {
        "schema": "adaos.builder.validation_budget.v1",
        "packaged_pytest_wall_seconds": timeout_seconds,
        "source": source if max_wall_seconds is not None else "platform_default",
        "execution_max_wall_seconds": max_wall_seconds,
    }


def normalize_validation_budget(value: Mapping[str, Any], *, operator_revalidation: bool = False) -> dict[str, Any]:
    """Validate the compact handoff form without accepting caller expansion."""

    if str(value.get("schema") or "") != "adaos.builder.validation_budget.v1":
        raise ValueError("validation budget schema is invalid")
    try:
        timeout_seconds = int(value.get("packaged_pytest_wall_seconds") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("validation budget timeout is invalid") from exc
    limit = MAX_PRESERVED_PYTEST_WALL_SECONDS if operator_revalidation else MAX_PACKAGED_PYTEST_WALL_SECONDS
    if not 1 <= timeout_seconds <= limit:
        raise ValueError("validation budget timeout is outside platform bounds")
    max_wall = value.get("execution_max_wall_seconds")
    if max_wall is not None:
        try:
            max_wall = int(max_wall)
        except (TypeError, ValueError) as exc:
            raise ValueError("validation budget execution authority is invalid") from exc
        if max_wall <= 0:
            raise ValueError("validation budget execution authority is invalid")
    return {
        "schema": "adaos.builder.validation_budget.v1",
        "packaged_pytest_wall_seconds": timeout_seconds,
        "source": str(value.get("source") or "platform_default"),
        "execution_max_wall_seconds": max_wall,
    }


__all__ = [
    "DEFAULT_PACKAGED_PYTEST_WALL_SECONDS",
    "EXECUTION_TO_PYTEST_BUDGET_DIVISOR",
    "MAX_PACKAGED_PYTEST_WALL_SECONDS",
    "MAX_PRESERVED_PYTEST_WALL_SECONDS",
    "derive_validation_budget",
    "normalize_validation_budget",
    "preserved_test_wall_limit",
]
