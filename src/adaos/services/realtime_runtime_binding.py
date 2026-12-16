"""Fresh Supervisor observations, with route admission separate from transport."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

SCHEMA = "adaos.realtime.active-binding.v1"
MAX_AGE_S = 8.0


def read_runtime_binding_observation(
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
            or binding.get("transition_role") != "active"
            or not isinstance(instance, str)
            or not 0 < len(instance) <= 128
            or type(port) is not int
            or not 1 <= port <= 65535
            or binding.get("runtime_host") not in {"127.0.0.1", "localhost", "::1"}
            or type(observed) not in (int, float)
            or not 0 <= (time.time() if now is None else now) - observed <= MAX_AGE_S
        ):
            return None
        ready = binding.get("ready") is True
        serving_state = binding.get("serving_state") or ("ready" if ready else "unavailable")
        authority_state = binding.get("authority_state") or ("verified" if ready else "unverified")
        if serving_state not in {"ready", "starting", "recovering", "unavailable"}:
            return None
        if authority_state not in {"verified", "last_verified", "unverified"}:
            return None
        admitted = (
            ready and serving_state == "ready" and authority_state == "verified"
            and binding.get("shared_state_write_authorized") is True
        )
        return {
            "source": "supervisor_active_runtime",
            "runtime_instance_id": instance,
            "transition_role": "active",
            "runtime_port": port,
            "runtime_host": binding["runtime_host"],
            "observed_at": observed,
            "serving_state": serving_state,
            "authority_state": authority_state,
            "route_admitted": admitted,
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def read_active_binding(path: Path, *, now: float | None = None) -> dict[str, Any] | None:
    """Only a fresh, explicitly ready and currently verified writer may admit."""
    observation = read_runtime_binding_observation(path, now=now)
    if observation is None or not observation["route_admitted"]:
        return None
    return {k: observation[k] for k in (
        "source", "runtime_instance_id", "transition_role", "runtime_port",
        "runtime_host", "observed_at",
    )}


def confirmed_operator_stop(state: Path, node_id: str, subnet_id: str) -> bool:
    """Verify a positive full-node stop for the selected local authority."""
    try:
        with (state / "supervisor" / "operator-stop.json").open("rb") as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            return False
        stop = json.loads(raw)
        return (
            isinstance(stop, dict)
            and stop.get("schema") == "adaos.supervisor.operator_stop.v1"
            and stop.get("state") == "confirmed"
            and stop.get("base_dir") == str(state.parent.resolve())
            and stop.get("node_id") == node_id and stop.get("subnet_id") == subnet_id
            and read_active_binding(state / "supervisor" / "realtime-binding.json") is None
        )
    except (OSError, ValueError):
        return False
