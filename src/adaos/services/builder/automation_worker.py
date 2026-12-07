"""Durable process entry point for one persisted Builder Automation session."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Callable, Sequence

from adaos.apps.bootstrap import init_ctx
from adaos.services.agent_context import get_ctx
from adaos.services.builder.automation import BuilderAutomationService, _now_iso
from adaos.services.builder.worker_identity import worker_core_identity, worker_runtime_identity
from adaos.services.runtime_lifecycle import admit_runtime_work
from adaos.services.settings import Settings


_QUEUE_STATUSES = {"starting", "queued"}
_TERMINAL_STATUSES = {"completed", "failed", "cancelled", "expired", "waiting_for_core"}


def _settled_result(service: BuilderAutomationService, session: dict) -> dict:
    # Pure status/projection reads cannot perform this responsibility. Keep it
    # on the already admitted per-session worker, including startup recovery.
    if session.get('status') == 'completed':
        return dict(service.settle_worker_session(session))
    return dict(session)


def _session_token(session_id: str) -> str:
    return "".join(
        char if char.isalnum() or char in {"-", "_", "."} else "_"
        for char in str(session_id or "")
    ).strip("._") or "automation"


def _worker_root_from_environment(session_id: str) -> Path | None:
    base_dir = str(os.getenv("ADAOS_BASE_DIR") or "").strip()
    if not base_dir:
        return None
    return (
        Path(base_dir).resolve()
        / "state"
        / "builder"
        / "automation_workers"
        / _session_token(session_id)
    )


def _write_worker_handshake(
    worker_root: Path,
    session_id: str,
    *,
    status: str,
) -> None:
    identity = worker_core_identity()
    expected = str(os.getenv('ADAOS_BUILDER_WORKER_CORE_IDENTITY') or '').strip()
    if expected and json.loads(expected) != identity:
        raise RuntimeError('automation worker Core identity mismatch before initialization')
    worker_root.mkdir(parents=True, exist_ok=True)
    (worker_root / "ready.json").write_text(
        json.dumps(
            {
                "schema": "adaos.builder.automation_worker_ready.v1",
                "session_id": str(session_id),
                "status": status,
                "pid": os.getpid(),
                "core_identity": identity,
                "runtime_identity": worker_runtime_identity(),
                "recorded_at": _now_iso(),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _run_until_settled(
    service: BuilderAutomationService,
    session_id: str,
    *,
    poll_interval_seconds: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Keep a per-session worker alive while its submitted task is queued.

    A local dev node admits one task at a time.  A second durable worker used
    to call ``run_once`` and exit immediately when that node was occupied,
    leaving its own task queued without an executor.  Retrying only the exact
    session task preserves FIFO-independent targeting while avoiding a custom
    queue or a second execution path.
    """

    while True:
        session = service._find_session_by_id(str(session_id))
        status = str((session or {}).get("status") or "").strip().lower()
        if status in _TERMINAL_STATUSES:
            return _settled_result(service, dict(session or {}))
        if status in _QUEUE_STATUSES:
            # The actual detached worker, not its launcher, owns the shared
            # slot through task execution and Builder's finalization. A
            # replacement Core observes the same kernel-held slot.
            state_dir = getattr(service, "state_dir", None)
            require_shared = str(os.getenv("ADAOS_SUPERVISOR_ENABLED") or "").lower() in {"1", "true", "yes"}
            with admit_runtime_work("builder.detached_execution", str(session_id),
                                    state_dir=Path(state_dir) if state_dir is not None else None,
                                    require_shared=require_shared) as admitted:
                if admitted:
                    service._run_worker(str(session_id))
            if not admitted:
                sleep(max(0.05, float(poll_interval_seconds)))
                continue
            session = service._find_session_by_id(str(session_id))
            status = str((session or {}).get("status") or "").strip().lower()
            if status in _TERMINAL_STATUSES:
                return _settled_result(service, dict(session or {}))
        if not session:
            raise RuntimeError(f"automation session not found: {session_id}")
        sleep(max(0.05, float(poll_interval_seconds)))


def _recover_validated_session(service: BuilderAutomationService, session_id: str) -> dict:
    session = service._find_session_by_id(session_id)
    if not session:
        raise ValueError("automation_session_not_found")
    result = service.recover_validated_result(object_type=session["object_type"], object_id=session["object_id"])
    return dict(result.get("session") or {})


def run(session_id: str, *, recovery_only: bool = False) -> int:
    worker_root = _worker_root_from_environment(session_id)
    if worker_root is not None:
        _write_worker_handshake(worker_root, session_id, status="booting")
    try:
        init_ctx(Settings.from_sources())
        ctx = get_ctx()
        service = BuilderAutomationService.from_context(background=False)
        worker_root = (
            Path(ctx.paths.state_dir())
            / "builder"
            / "automation_workers"
            / _session_token(session_id)
        )
        _write_worker_handshake(worker_root, session_id, status="ready")
        result_path = worker_root / "result.json"
        session = (_recover_validated_session(service, str(session_id)) if recovery_only
                   else _run_until_settled(service, str(session_id)))
        payload = {
            "schema": "adaos.builder.automation_worker_result.v1",
            "session_id": str(session_id),
            "status": str((session or {}).get("status") or "finished"),
            "task_id": (session or {}).get("current_task_id"),
            "finished_at": _now_iso(),
        }
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 0 if payload["status"] in {"completed", "waiting_for_core"} else 1
    except Exception as exc:
        worker_root = worker_root or _worker_root_from_environment(session_id)
        if worker_root is None:
            raise
        result_path = worker_root / "result.json"
        payload = {
            "schema": "adaos.builder.automation_worker_result.v1",
            "session_id": str(session_id),
            "status": "worker_failed",
            "error": f"{type(exc).__name__}: {exc}",
            "finished_at": _now_iso(),
        }
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one persisted Builder Automation worker.")
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--recover-validated-result", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    return run(str(args.session_id), recovery_only=args.recover_validated_result)


if __name__ == "__main__":
    raise SystemExit(main())
