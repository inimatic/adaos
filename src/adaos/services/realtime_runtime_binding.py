"""Fresh, bounded Supervisor observation of the actual admitted Core writer."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

SCHEMA = "adaos.realtime.active-binding.v1"
MAX_AGE_S = 8.0


def read_active_binding(
    path: Path, *, now: float | None = None
) -> dict[str, Any] | None:
    try:
        with path.open("rb") as handle:
            raw = handle.read(8193)
        if len(raw) > 8192:
            return None
        binding = json.loads(raw)
        observed = binding.get("observed_at")
        port = binding.get("runtime_port")
        instance = binding.get("runtime_instance_id")
        if (
            binding.get("schema") != SCHEMA
            or binding.get("ready") is not True
            or binding.get("transition_role") != "active"
            or binding.get("shared_state_write_authorized") is not True
            or not isinstance(instance, str)
            or not 0 < len(instance) <= 128
            or type(port) is not int
            or not 1 <= port <= 65535
            or binding.get("runtime_host") not in {"127.0.0.1", "localhost", "::1"}
            or type(observed) not in (int, float)
            or not 0 <= (time.time() if now is None else now) - observed <= MAX_AGE_S
        ):
            return None
        return {
            "source": "supervisor_active_runtime",
            "runtime_instance_id": instance,
            "transition_role": "active",
            "runtime_port": port,
            "runtime_host": binding["runtime_host"],
            "observed_at": observed,
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return None
