"""Small process-entry observation for Supervisor recovery, before HTTP exists.

This is not runtime authority or a liveness lease. A phase marker never
extends the absolute startup deadline, nor admits traffic to a writer.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any

_SCHEMA = "adaos.runtime.boot-progress.v1"
_PHASES = {"entrypoint", "context", "api_start", "boot_sequence", "ready", "failed", "cancelled"}


def publish_runtime_boot_phase(phase: str) -> None:
    instance = str(os.getenv("ADAOS_RUNTIME_INSTANCE_ID") or "").strip()
    base = str(os.getenv("ADAOS_BASE_DIR") or "").strip()
    role = str(os.getenv("ADAOS_RUNTIME_TRANSITION_ROLE") or "active").strip().lower()
    if (not instance or not base or phase not in _PHASES or role not in {"active", "candidate"}
            or str(os.getenv("ADAOS_SUPERVISOR_ENABLED") or "").lower() not in {"1", "true", "yes", "on"}):
        return
    path = Path(base).expanduser() / "state" / "supervisor" / f"boot-progress-{role}.json"
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps({
            "schema": _SCHEMA, "runtime_instance_id": instance, "transition_role": role,
            "pid": os.getpid(), "phase": phase, "observed_at": time.time(),
        }), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        # The supervisor still knows when the process was launched. This
        # diagnostic write must never make boot depend on its state volume.
        pass
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def read_runtime_boot_progress(state_dir: Path, *, instance: str | None,
                               role: str = "active", start_at: float | None) -> dict[str, Any] | None:
    if not instance or start_at is None or role not in {"active", "candidate"}:
        return None
    try:
        with (state_dir / "supervisor" / f"boot-progress-{role}.json").open("rb") as handle:
            raw = handle.read(4097)
        if len(raw) > 4096:
            return None
        value = json.loads(raw)
        observed = value.get("observed_at")
        if (value.get("schema") != _SCHEMA or value.get("runtime_instance_id") != instance
                or value.get("transition_role") != role or value.get("phase") not in _PHASES
                or type(observed) not in (int, float) or not start_at - 2 <= observed <= time.time() + 1):
            return None
        return {k: value[k] for k in ("phase", "observed_at", "pid")}
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return None
