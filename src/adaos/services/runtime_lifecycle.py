from __future__ import annotations

import asyncio
import os
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from adaos.services.runtime_work_budget import SharedWorkLease, observation_path, try_acquire_shared_work


@dataclass(slots=True)
class RuntimeLifecycleState:
    node_state: str = "ready"
    reason: str = ""
    changed_at: float = 0.0


_LOCK = threading.RLock()
_STATE = RuntimeLifecycleState(changed_at=time.time())
_IDLE = threading.Condition(_LOCK)
_ACTIVE: dict[tuple[str, str], float] = {}


@dataclass(slots=True)
class _WorkLease:
    key: tuple[str, str]
    shared: SharedWorkLease | None = None
    released: bool = False

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        try:
            if self.shared is not None:
                self.shared.release()
        finally:
            with _IDLE:
                _ACTIVE.pop(self.key, None)
                _IDLE.notify_all()


def _begin_work(owner: str, operation_id: str, *, state_dir: Path | None = None,
                require_shared: bool = False) -> _WorkLease | None:
    from adaos.services.runtime_pressure import DEFERRABLE_OWNERS, GATE

    key = (owner, operation_id)
    deferrable = owner in DEFERRABLE_OWNERS
    with _IDLE:
        admitted = _STATE.node_state == "ready" and key not in _ACTIVE
        if admitted and deferrable:
            admitted = GATE.admit(active_deferrable=sum(
                active_owner in DEFERRABLE_OWNERS for active_owner, _ in _ACTIVE
            ))
        if not admitted:
            return None
        _ACTIVE[key] = time.time()
    lease = _WorkLease(key)
    try:
        if deferrable:
            shared_root = GATE.shared_state_dir()
            local_instance = None
            if shared_root is not None:
                from adaos.services.runtime_identity import runtime_instance_id
                local_instance = runtime_instance_id()
            if shared_root is None and state_dir is not None and (
                    require_shared or observation_path(state_dir).exists()):
                shared_root = state_dir
            if shared_root is not None:
                lease.shared = try_acquire_shared_work(shared_root, expected_instance=local_instance,
                    require_supervisor=str(os.getenv("ADAOS_SUPERVISOR_ENABLED") or "").lower() in {"1", "true", "yes"})
                if lease.shared is None:
                    GATE.record_shared_deferral()
                    lease.release()
                    return None
            elif require_shared:
                lease.release()
                return None
        if not is_accepting_new_work():
            lease.release()
            return None
        return lease
    except BaseException:
        lease.release()
        raise


@contextmanager
def admit_runtime_work(owner: str, operation_id: str, *, state_dir: Path | None = None,
                       require_shared: bool = False):
    """Own one admission until the actual synchronous worker settles."""
    lease = _begin_work(owner, operation_id, state_dir=state_dir, require_shared=require_shared)
    try:
        yield lease is not None
    finally:
        if lease is not None:
            lease.release()


@asynccontextmanager
async def admit_runtime_work_async(owner: str, operation_id: str):
    from adaos.services.runtime_pressure import DEFERRABLE_OWNERS, GATE

    if owner not in DEFERRABLE_OWNERS or GATE.shared_state_dir() is None:
        with admit_runtime_work(owner, operation_id) as admitted:
            yield admitted
        return
    # Shared slot files are background I/O. Addressed and settlement work
    # never enter these files or wait for an ambient worker.
    acquiring = asyncio.create_task(asyncio.to_thread(_begin_work, owner, operation_id))
    try:
        lease = await asyncio.shield(acquiring)
    except asyncio.CancelledError:
        lease = await acquiring
        if lease is not None:
            await asyncio.to_thread(lease.release)
        raise
    try:
        yield lease is not None
    finally:
        if lease is not None:
            await asyncio.to_thread(lease.release)


def wait_for_runtime_work(timeout: float) -> bool:
    with _IDLE:
        return _IDLE.wait_for(lambda: not _ACTIVE, timeout=max(0.0, timeout))


def reset_runtime_lifecycle() -> None:
    with _LOCK:
        _STATE.node_state = "ready"
        _STATE.reason = ""
        _STATE.changed_at = time.time()


def request_drain(*, reason: str) -> RuntimeLifecycleState:
    changed = False
    with _LOCK:
        if _STATE.node_state != "draining":
            changed = True
            _STATE.node_state = "draining"
            _STATE.reason = str(reason or "admin.drain")
            _STATE.changed_at = time.time()
        state = RuntimeLifecycleState(
            node_state=_STATE.node_state,
            reason=_STATE.reason,
            changed_at=_STATE.changed_at,
        )
    if changed:
        from adaos.services.runtime_pressure import GATE
        GATE.close_shared_admission()
    return state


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
