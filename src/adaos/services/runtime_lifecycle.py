from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass(slots=True)
class RuntimeLifecycleState:
    node_state: str = "ready"
    reason: str = ""
    changed_at: float = 0.0


_LOCK = threading.RLock()
_STATE = RuntimeLifecycleState(changed_at=time.time())
_IDLE = threading.Condition(_LOCK)
_ACTIVE: dict[tuple[str, str], float] = {}


@contextmanager
def admit_runtime_work(owner: str, operation_id: str):
    """Reserve one in-process worker while its durable owner advances the journal."""
    key = (owner, operation_id)
    with _IDLE:
        admitted = _STATE.node_state == "ready" and key not in _ACTIVE
        if admitted:
            from adaos.services.runtime_pressure import DEFERRABLE_OWNERS, GATE
            if owner in DEFERRABLE_OWNERS:
                admitted = GATE.admit(active_deferrable=sum(
                    active_owner in DEFERRABLE_OWNERS for active_owner, _ in _ACTIVE
                ))
        if admitted:
            _ACTIVE[key] = time.time()
    try:
        yield admitted
    finally:
        if admitted:
            with _IDLE:
                _ACTIVE.pop(key)
                _IDLE.notify_all()


def wait_for_runtime_work(timeout: float) -> bool:
    with _IDLE:
        return _IDLE.wait_for(lambda: not _ACTIVE, timeout=max(0.0, timeout))


def reset_runtime_lifecycle() -> None:
    with _LOCK:
        _STATE.node_state = "ready"
        _STATE.reason = ""
        _STATE.changed_at = time.time()


def request_drain(*, reason: str) -> RuntimeLifecycleState:
    with _LOCK:
        if _STATE.node_state != "draining":
            _STATE.node_state = "draining"
            _STATE.reason = str(reason or "admin.drain")
            _STATE.changed_at = time.time()
        return RuntimeLifecycleState(
            node_state=_STATE.node_state,
            reason=_STATE.reason,
            changed_at=_STATE.changed_at,
        )


def runtime_lifecycle_snapshot() -> dict[str, object]:
    from adaos.services.runtime_pressure import GATE
    with _LOCK:
        return {
            "node_state": _STATE.node_state,
            "reason": _STATE.reason,
            "changed_at": _STATE.changed_at,
            "draining": _STATE.node_state == "draining",
            "accepting_new_work": _STATE.node_state == "ready",
            "resource_admission": GATE.snapshot(),
            "active_work": [{"owner": owner, "operation_id": operation_id, "started_at": started_at}
                            for (owner, operation_id), started_at in sorted(_ACTIVE.items())],
        }


def runtime_node_state() -> str:
    with _LOCK:
        return _STATE.node_state


def is_draining() -> bool:
    return runtime_node_state() == "draining"


def is_accepting_new_work() -> bool:
    return not is_draining()
