from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Literal

from adaos.services.root.client import RootHttpClient, RootHttpError


_REFRESH_SECONDS = 15.0
_OBSERVATION_MAX_AGE_SECONDS = 3 * _REFRESH_SECONDS
_NO_ALLOCATION_REFRESH_SECONDS = 120.0

DedicatedMemberPowerState = Literal["sleeping", "waking"]


@dataclass(frozen=True, slots=True)
class _Observation:
    subnet_id: str
    member_id: str
    state: DedicatedMemberPowerState
    observed_at: float


_observation: _Observation | None = None


def _project_status(subnet_id: str, status: dict[str, Any]) -> _Observation | None:
    node = status.get("node")
    if not isinstance(node, dict) or not isinstance(member_id := node.get("member_id"), str) or not member_id:
        return None
    phase = node.get("phase")
    if not isinstance(phase, str):
        return None
    stopped = (phase == "stopped" and node.get("profile_saved") is True
               and node.get("stop_releases_vm") is True and node.get("billing_state") == "released")
    powered_off = (phase == "off" and node.get("stop_reason") == "stop"
                   and node.get("billing_state") == "allocated" and not node.get("error"))
    operation = status.get("operation")
    start_queued = isinstance(operation, dict) and operation.get("action") == "start"
    starting = node.get("action") == "start" and phase in {"queued", "allocating", "starting", "enrolling"}
    if starting or (start_queued and (stopped or powered_off)):
        state = "waking"
    elif stopped or powered_off:
        state = "sleeping"
    else:
        return None
    return _Observation(subnet_id, member_id, state, time.monotonic())


def dedicated_member_power_state(subnet_id: str, member_id: str) -> DedicatedMemberPowerState | None:
    observation = _observation
    if (observation is not None and (observation.subnet_id, observation.member_id) == (subnet_id, member_id)
            and time.monotonic() - observation.observed_at < _OBSERVATION_MAX_AGE_SECONDS):
        return observation.state
    return None


def _read_controller_status(config: Any) -> dict[str, Any] | None:
    client = RootHttpClient.from_hub_config(config)
    if client is None or not client.base_url.startswith("https://"):
        return None
    status = client.request("POST", "/v1/dedicated-cpu", json={"action": "status"}, timeout=2.0)
    if isinstance(status, dict) and status.get("ok") is True and status.get("controller_online") is True:
        return status
    return None


async def watch_dedicated_member_power(config: Any) -> None:
    """Refresh controller facts without blocking a reliability read or contacting a member."""
    global _observation
    subnet_id = str(getattr(config, "subnet_id_value", "") or "")
    if not subnet_id:
        return
    interval = _NO_ALLOCATION_REFRESH_SECONDS
    while True:
        try:
            status = await asyncio.to_thread(_read_controller_status, config)
        except (RootHttpError, OSError, ValueError):
            status = None
        if status is not None:
            _observation = _project_status(subnet_id, status)
            interval = _REFRESH_SECONDS if status.get("node") else _NO_ALLOCATION_REFRESH_SECONDS
        await asyncio.sleep(interval)
