"""Restart-reconcilable local process execution provider."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import psutil
from filelock import FileLock, Timeout

from adaos.domain.execution import (
    ExecutionAttempt,
    ExecutionContractError,
    ExecutionSpec,
    ExecutorProviderCapabilities,
)
from adaos.domain.ownership import OwnershipIsolationError, validate_owner_ref
from adaos.domain.runtime_bindings import ContentRef
from adaos.services.runtime_identity import runtime_shared_state_write_authorized


_log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _heartbeat_timeout_s() -> float:
    try:
        return max(0.2, float(os.getenv("ADAOS_EXECUTION_HEARTBEAT_TIMEOUT_S", "5") or "5"))
    except (TypeError, ValueError):
        return 5.0


def _lease_after(value: str) -> str:
    try:
        base = datetime.fromisoformat(value)
    except ValueError:
        base = datetime.now(timezone.utc)
    return (base + timedelta(seconds=_heartbeat_timeout_s())).isoformat()


def _heartbeat_stale(value: str) -> bool:
    try:
        observed = datetime.fromisoformat(value)
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return datetime.now(timezone.utc) - observed > timedelta(seconds=_heartbeat_timeout_s())


def _attempt_id(owner_ref: str, idempotency_key: str, owner_data_root: Path | None = None) -> str:
    scope = f"{os.path.normcase(str(owner_data_root))}\0" if owner_data_root is not None else ""
    digest = hashlib.sha256(f"{owner_ref}\0{scope}{idempotency_key}".encode("utf-8")).hexdigest()
    return f"attempt.{digest}"


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2), encoding="utf-8")
    _replace_file(temporary, path)


def _replace_file(source: Path, destination: Path) -> None:
    """Replace a runtime state file despite transient Windows sharing locks."""

    for attempt in range(8):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            transient = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in {5, 32, 33}
            if not transient or attempt == 7:
                raise
            time.sleep(min(0.005 * (2**attempt), 0.1))


def _load_json(path: Path) -> dict[str, Any]:
    for attempt in range(8):
        try:
            raw = path.read_text(encoding="utf-8")
            break
        except OSError as exc:
            transient = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in {5, 32, 33}
            if not transient or attempt == 7:
                raise
            time.sleep(min(0.005 * (2**attempt), 0.1))
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ExecutionContractError(f"{path.name} must contain an object")
    return payload


def _content_ref(path: Path, *, attempt: ExecutionAttempt, stream: str) -> ContentRef:
    data = path.read_bytes() if path.exists() else b""
    digest = hashlib.sha256(data).hexdigest()
    return ContentRef(
        uri=f"adaos-execution:{attempt.attempt_id}/{stream}",
        digest=f"sha256:{digest}",
        size_bytes=len(data),
        media_type="text/plain; charset=utf-8",
        owner_ref=attempt.owner_ref,
        kind="execution-log",
        metadata={"attempt_id": attempt.attempt_id, "stream": stream},
    )


def _output_ref(record: Mapping[str, Any], *, attempt: ExecutionAttempt) -> ContentRef:
    return ContentRef(
        uri=f"adaos-execution:{attempt.attempt_id}/outputs/{record['path']}",
        digest=str(record["digest"]),
        size_bytes=int(record["size_bytes"]),
        media_type="application/octet-stream",
        owner_ref=attempt.owner_ref,
        kind="execution-output",
        metadata={"attempt_id": attempt.attempt_id, "path": str(record["path"])},
    )


def _history(status: str, *, reason: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"status": status, "at": _now()}
    if reason:
        item["reason"] = reason
    return item


class LocalProcessExecutor:
    """Local reference adapter with durable attempt identity and receipts.

    It is an operational process boundary, not a hostile-code sandbox. CPU,
    memory, wall time, logs and output size are bounded by the detached worker;
    GPU, secrets, network isolation and hostile-code containment remain outside
    this adapter and fail closed when requested.
    """

    provider_id = "local-process"

    @property
    def capabilities(self) -> ExecutorProviderCapabilities:
        return ExecutorProviderCapabilities(
            provider_id=self.provider_id,
            features=(
                "idempotency",
                "cancellation",
                "restart_reconciliation",
                "stdout",
                "stderr",
                "wall_time",
                "cpu_affinity",
                "memory_limit",
                "bounded_logs",
                "declared_outputs",
                "heartbeat",
                "resource_observations",
                "preemption_resume_admission",
            ),
            hostile_isolation=False,
        )

    def __init__(self, *, state_root: Path, allowed_roots: tuple[Path, ...], bind_skill_data: bool = False) -> None:
        self._root = (Path(state_root).expanduser().resolve() / "executions" / "local").resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        roots = tuple(Path(item).expanduser().resolve() for item in allowed_roots)
        if not roots:
            raise ValueError("at least one allowed working-directory root is required")
        self._allowed_roots = roots
        self._lock = FileLock(self._root / ".attempts.lock")
        self.bind_skill_data = bind_skill_data
        self._owner_data_root: Path | None = None

    def for_owner_data(self, data_root: Path, *, allowed_roots: tuple[Path, ...]) -> "LocalProcessExecutor":
        bound = copy.copy(self)
        bound._owner_data_root = data_root.resolve()
        bound._allowed_roots = tuple(root.resolve() for root in allowed_roots)
        return bound

    def _owns_attempt_data(self, attempt_dir: Path) -> bool:
        if self._owner_data_root is None:
            return True
        try:
            runtime = _load_json(attempt_dir / "spec.json")["runtime"]
            root = runtime.get("owner_data_root") or runtime.get("environment", {}).get("ADAOS_SKILL_INTERNAL_DATA_ROOT")
            return bool(root and Path(root).resolve() == self._owner_data_root)
        except (OSError, KeyError, TypeError, ValueError):
            return False

    def _attempt_dir(self, attempt_id: str) -> Path:
        token = str(attempt_id or "").strip()
        if not token.startswith("attempt.") or len(token) != 72:
            raise ExecutionContractError("invalid local attempt id")
        target = (self._root / token).resolve()
        try:
            target.relative_to(self._root)
        except ValueError as exc:  # pragma: no cover - token guard
            raise ExecutionContractError("attempt path escaped execution state root") from exc
        return target

    def _run_attempts(self, spec: ExecutionSpec) -> list[ExecutionAttempt]:
        if not spec.run_id:
            return []
        matches: list[ExecutionAttempt] = []
        for path in self._root.glob("attempt.*/attempt.json"):
            try:
                candidate = ExecutionAttempt.from_dict(_load_json(path))
            except Exception:
                continue
            if (
                candidate.owner_ref == spec.owner_ref
                and candidate.run_id == spec.run_id
                and candidate.sample_generation == spec.sample_generation
                and self._owns_attempt_data(path.parent)
            ):
                matches.append(candidate)
        return matches

    def _validate_spec(self, spec: ExecutionSpec) -> Path:
        cwd = Path(spec.working_directory).expanduser().resolve()
        if not any(self._is_under(cwd, root) for root in self._allowed_roots):
            raise PermissionError(f"execution working directory is outside allowed roots: {cwd}")
        if spec.secret_refs:
            raise ExecutionContractError("local-process provider does not resolve secret_refs")
        if spec.resources.gpu_count:
            raise ExecutionContractError("local-process provider does not allocate GPUs")
        if spec.network.mode != "unrestricted":
            raise ExecutionContractError(
                "local-process provider cannot enforce offline or allowlist network policy"
            )
        if spec.budget.max_cost is not None:
            raise ExecutionContractError("local-process provider has no monetary cost meter")
        return cwd

    @staticmethod
    def _is_under(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    def submit(
        self,
        spec: ExecutionSpec,
        *,
        idempotency_key: str,
        runtime_environment: Mapping[str, str] | None = None,
    ) -> ExecutionAttempt:
        key = str(idempotency_key or "").strip()
        if not key:
            raise ExecutionContractError("idempotency_key must be non-empty")
        cwd = self._validate_spec(spec)
        owner_ref = validate_owner_ref(spec.owner_ref)
        with self._lock:
            attempt_id = _attempt_id(owner_ref, key, self._owner_data_root)
            if self._owner_data_root is not None:
                legacy_id = _attempt_id(owner_ref, key)
                legacy_dir = self._attempt_dir(legacy_id)
                if (legacy_dir / "attempt.json").is_file() and self._owns_attempt_data(legacy_dir):
                    attempt_id = legacy_id
            attempt_dir = self._attempt_dir(attempt_id)
            attempt_path = attempt_dir / "attempt.json"
            spec_path = attempt_dir / "spec.json"
            if attempt_path.exists():
                self._load_attempt(attempt_id, owner_ref)
                persisted_spec = _load_json(spec_path)
                if str(persisted_spec.get("digest") or "") != spec.digest:
                    raise ExecutionContractError(
                        "idempotency key is already bound to a different execution spec"
                    )
                return self.reconcile(attempt_id, owner_ref=owner_ref)

            predecessors = self._run_attempts(spec)
            if any(item.status == "unknown" for item in predecessors):
                raise ExecutionContractError(
                    "run has an unknown provider outcome; reconcile it before retry"
                )
            if any(not item.terminal for item in predecessors):
                raise ExecutionContractError("run has an active execution attempt")
            preemptions = tuple(
                item
                for item in predecessors
                if str((item.failure or {}).get("reason") or "")
                in {"preempted", "provider_preempted"}
            )
            if preemptions:
                spec.preemption.admit(
                    checkpoint=spec.checkpoint,
                    prior_preemptions=len(preemptions),
                )
            attempt_number = max((item.attempt_number for item in predecessors), default=0) + 1
            if attempt_number > spec.budget.max_attempts:
                raise ExecutionContractError("execution attempt budget exhausted")

            attempt_dir.mkdir(parents=True, exist_ok=True)
            if spec_path.exists() and _load_json(spec_path).get("digest") != spec.digest:
                raise ExecutionContractError("idempotency key is already bound to a different execution spec")
            trusted_environment = {
                str(name): str(value)
                for name, value in dict(runtime_environment or {}).items()
            }
            _atomic_json(
                spec_path,
                {
                    "digest": spec.digest,
                    "spec": spec.to_dict(),
                    "runtime": {
                        "data_owner_ref": spec.data_owner_ref,
                        "owner_data_root": str(self._owner_data_root) if self._owner_data_root is not None else None,
                        "environment": trusted_environment,
                        "launch_deadline": time.time() + 30,
                    },
                },
            )
            attempt = ExecutionAttempt(
                attempt_id=attempt_id,
                owner_ref=owner_ref,
                spec_id=spec.spec_id,
                spec_digest=spec.digest,
                provider_id=self.provider_id,
                provider_attempt_id=attempt_id,
                idempotency_key=key,
                status="submitting",
                trial_id=spec.trial_id,
                run_id=spec.run_id,
                sample_generation=spec.sample_generation,
                attempt_number=attempt_number,
                provider_binding={
                    "provider_id": self.provider_id,
                    "protocol_version": self.capabilities.protocol_version,
                    "hostile_isolation": False,
                    "data_owner_ref": spec.data_owner_ref,
                },
                status_history=(_history("accepted"), _history("submitting")),
            )
            self._write_attempt(attempt)

            worker = Path(__file__).with_name("local_worker.py").resolve()
            try:
                process = subprocess.Popen(
                    [sys.executable, str(worker), "--attempt-dir", str(attempt_dir)],
                    cwd=str(cwd),
                    env=dict(os.environ),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0),
                    start_new_session=(os.name != "nt"),
                )
            except Exception as exc:
                failed = replace(
                    attempt,
                    status="failed",
                    updated_at=_now(),
                    finished_at=_now(),
                    failure={"reason": "provider_submit_failed", "type": type(exc).__name__, "message": str(exc)},
                    status_history=(*attempt.status_history, _history("failed", reason="provider_submit_failed")),
                )
                self._write_attempt(failed)
                return failed

            try:
                process_create_time = psutil.Process(process.pid).create_time()
            except psutil.Error:
                # The worker may already have registered itself or written a receipt.
                return self.reconcile(attempt_id, owner_ref=owner_ref)

            running = replace(
                attempt,
                status="running",
                updated_at=_now(),
                started_at=_now(),
                pid=process.pid,
                process_create_time=process_create_time,
                last_heartbeat_at=_now(),
                lease_expires_at=_lease_after(_now()),
                status_history=(*attempt.status_history, _history("running")),
            )
            self._write_attempt(running)
            return running

    @staticmethod
    def _raise_owner(attempt: ExecutionAttempt, owner_ref: str) -> None:
        raise OwnershipIsolationError(
            f"attempt {attempt.attempt_id!r} belongs to {attempt.owner_ref!r}, not {owner_ref!r}"
        )

    def _write_attempt(self, attempt: ExecutionAttempt) -> None:
        _atomic_json(self._attempt_dir(attempt.attempt_id) / "attempt.json", attempt.to_dict())

    def _load_attempt(self, attempt_id: str, owner_ref: str) -> ExecutionAttempt:
        owner = validate_owner_ref(owner_ref)
        path = self._attempt_dir(attempt_id) / "attempt.json"
        if not path.exists():
            raise FileNotFoundError(f"execution attempt not found: {attempt_id}")
        attempt = ExecutionAttempt.from_dict(_load_json(path))
        if attempt.owner_ref != owner:
            self._raise_owner(attempt, owner)
        if not self._owns_attempt_data(path.parent):
            raise OwnershipIsolationError("execution attempt belongs to a different skill data scope")
        return attempt

    @staticmethod
    def _identified_process(pid: int | None, created: float | None) -> psutil.Process | None:
        if pid is None or pid <= 0 or created is None or not math.isfinite(created):
            return None
        try:
            process = psutil.Process(pid)
            if abs(process.create_time() - created) > 0.01:
                return None
            return process if process.is_running() and process.status() != psutil.STATUS_ZOMBIE else None
        except psutil.NoSuchProcess:
            return None

    @staticmethod
    def _read_process_identity(path: Path) -> tuple[int, float] | None:
        try:
            record = _load_json(path)
        except FileNotFoundError:
            return None
        return int(record["pid"]), float(record["created"])

    @classmethod
    def _payload_processes(cls, attempt_dir: Path) -> list[psutil.Process]:
        identities = []
        payload = cls._read_process_identity(attempt_dir / "payload-process.json")
        if payload is not None:
            identities.append(payload)
        for filename, field in (("heartbeat.json", "payload_processes"), ("cleanup-processes.json", "processes")):
            try:
                records = _load_json(attempt_dir / filename).get(field) or ()
            except FileNotFoundError:
                continue
            identities.extend((int(item["pid"]), float(item["created"])) for item in records)
        return [
            process for identity in dict.fromkeys(identities)
            if (process := cls._identified_process(*identity)) is not None
        ]

    def _record_receipt(
        self, attempt: ExecutionAttempt, attempt_dir: Path, receipt: dict[str, Any],
    ) -> ExecutionAttempt:
        status = str(receipt.get("status") or "unknown").strip().lower()
        if status not in {"succeeded", "failed", "cancelled"}:
            status = "unknown"
        failure = receipt.get("failure")
        history = attempt.status_history
        if not history or history[-1].get("status") != status:
            reason = str((failure or {}).get("reason") or "") or None
            history = (*history, _history(status, reason=reason))
        cancellation = attempt.cancellation
        if status == "cancelled":
            cancellation = {**(cancellation or {}), "acknowledged_at": str(receipt.get("finished_at") or _now())}
        result = replace(
            attempt,
            status=status,
            updated_at=_now(),
            started_at=str(receipt.get("started_at") or attempt.started_at or _now()),
            finished_at=str(receipt.get("finished_at") or _now()) if status != "unknown" else None,
            exit_code=receipt.get("exit_code"),
            failure=dict(failure) if failure is not None else None,
            stdout=_content_ref(attempt_dir / "stdout.log", attempt=attempt, stream="stdout"),
            stderr=_content_ref(attempt_dir / "stderr.log", attempt=attempt, stream="stderr"),
            last_heartbeat_at=str(receipt.get("last_heartbeat_at") or attempt.last_heartbeat_at or _now()),
            resource_observations=tuple(dict(item) for item in receipt.get("resource_observations") or ()),
            outputs=tuple(_output_ref(item, attempt=attempt) for item in receipt.get("outputs") or ()),
            cancellation=cancellation,
            status_history=history,
        )
        self._write_attempt(result)
        return result

    def reconcile(self, attempt_id: str, *, owner_ref: str) -> ExecutionAttempt:
        with self._lock:
            attempt = self._load_attempt(attempt_id, owner_ref)
            if attempt.terminal:
                return attempt
            if attempt.cancellation is not None:
                return self._mark_cancelling(attempt)
            attempt_dir = self._attempt_dir(attempt_id)
            previous = attempt
            executor_identity = self._read_process_identity(attempt_dir / "executor-process.json")
            worker = self._identified_process(*(executor_identity or (attempt.pid, attempt.process_create_time)))
            if attempt.pid is None and worker is not None:
                attempt = replace(attempt, pid=worker.pid, process_create_time=worker.create_time())
            receipt_path = attempt_dir / "receipt.json"
            if not receipt_path.exists() and worker is None:
                for _ in range(10):
                    time.sleep(0.02)
                    if receipt_path.exists():
                        break
            if receipt_path.exists():
                if (attempt_dir / "cleanup-processes.json").is_file() and self._attempt_processes(attempt, attempt_dir):
                    return attempt
                return self._record_receipt(attempt, attempt_dir, _load_json(receipt_path))
            if worker is not None:
                heartbeat_path = attempt_dir / "heartbeat.json"
                if heartbeat_path.exists():
                    heartbeat = _load_json(heartbeat_path)
                    heartbeat_at = str(heartbeat.get("at") or attempt.last_heartbeat_at or _now())
                    attempt = replace(
                        attempt,
                        last_heartbeat_at=heartbeat_at,
                        lease_expires_at=_lease_after(heartbeat_at),
                        resource_observations=tuple(
                            dict(item) for item in heartbeat.get("resource_observations") or ()
                        ),
                    )
                if attempt.last_heartbeat_at and _heartbeat_stale(attempt.last_heartbeat_at):
                    if attempt.status != "unknown":
                        attempt = replace(
                            attempt,
                            status="unknown",
                            updated_at=_now(),
                            failure={"reason": "heartbeat_lease_expired"},
                            status_history=(*attempt.status_history, _history("unknown", reason="heartbeat_lease_expired")),
                        )
                elif attempt.status != "running":
                    attempt = replace(
                        attempt,
                        status="running",
                        updated_at=_now(),
                        failure=None,
                        status_history=(*attempt.status_history, _history("running")),
                    )
                if attempt != previous:
                    self._write_attempt(attempt)
                return attempt
            if attempt.status != "unknown":
                unknown = replace(
                    attempt,
                    status="unknown",
                    updated_at=_now(),
                    failure={"reason": "provider_outcome_requires_reconciliation"},
                    status_history=(
                        *attempt.status_history,
                        _history("unknown", reason="provider_outcome_requires_reconciliation"),
                    ),
                )
                self._write_attempt(unknown)
                return unknown
            if executor_identity is None:
                launch_deadline = (_load_json(attempt_dir / "spec.json").get("runtime") or {}).get("launch_deadline")
                if launch_deadline is not None and time.time() < float(launch_deadline):
                    return attempt
            if self._attempt_processes(attempt, attempt_dir):
                return attempt
            lost = replace(
                attempt,
                status="lost",
                updated_at=_now(),
                finished_at=_now(),
                failure={"reason": "provider_process_missing_without_receipt"},
                stdout=_content_ref(attempt_dir / "stdout.log", attempt=attempt, stream="stdout"),
                stderr=_content_ref(attempt_dir / "stderr.log", attempt=attempt, stream="stderr"),
                status_history=(
                    *attempt.status_history,
                    _history("lost", reason="provider_process_missing_without_receipt"),
                ),
            )
            self._write_attempt(lost)
            return lost

    def _mark_cancelling(self, attempt: ExecutionAttempt) -> ExecutionAttempt:
        if attempt.status == "cancelling" and attempt.cancellation is not None:
            return attempt
        requested_at = _now()
        cancelling = replace(
            attempt,
            status="cancelling",
            updated_at=requested_at,
            cancellation=attempt.cancellation or {"requested_at": requested_at, "acknowledged_at": None},
            status_history=(*attempt.status_history, _history("cancelling")),
        )
        self._write_attempt(cancelling)
        return cancelling

    def _attempt_processes(self, attempt: ExecutionAttempt, attempt_dir: Path) -> list[psutil.Process]:
        processes = []
        executor = self._read_process_identity(attempt_dir / "executor-process.json")
        for identity in (executor, (attempt.pid, attempt.process_create_time)):
            if identity is not None and (process := self._identified_process(*identity)) is not None:
                processes.append(process)
        return [*processes, *self._payload_processes(attempt_dir)]

    def _stop_attempt_processes(self, attempt: ExecutionAttempt, attempt_dir: Path) -> bool:
        targets = {process.pid: process for process in self._attempt_processes(attempt, attempt_dir)}
        for process in tuple(targets.values()):
            try:
                for child in process.children(recursive=True):
                    targets.setdefault(child.pid, child)
            except psutil.NoSuchProcess:
                continue
        if not targets:
            return True
        # Retain descendants even if the Core exits after stopping their parent.
        records = []
        for process in targets.values():
            try:
                records.append({"pid": process.pid, "created": process.create_time()})
            except psutil.NoSuchProcess:
                continue
        _atomic_json(attempt_dir / "cleanup-processes.json", {"processes": records})
        for process in targets.values():
            try:
                process.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        psutil.wait_procs(targets.values(), timeout=1.0)
        return not self._attempt_processes(attempt, attempt_dir)

    def _finish_cancellation(self, attempt: ExecutionAttempt, attempt_dir: Path) -> ExecutionAttempt:
        try:
            stopped = self._stop_attempt_processes(attempt, attempt_dir)
        except psutil.AccessDenied:
            return attempt
        if not stopped:
            return attempt
        receipt_path = attempt_dir / "receipt.json"
        try:
            previous = _load_json(receipt_path)
        except FileNotFoundError:
            previous = {}
        if previous.get("status") == "cancelled":
            return self._record_receipt(attempt, attempt_dir, previous)
        receipt = {
            "status": "cancelled",
            "started_at": attempt.started_at,
            "finished_at": _now(),
            "exit_code": None,
            "failure": {"reason": "cancelled_by_owner"},
            "last_heartbeat_at": attempt.last_heartbeat_at,
            "resource_observations": list(attempt.resource_observations),
            "outputs": [],
        }
        _atomic_json(receipt_path, receipt)
        return self._record_receipt(attempt, attempt_dir, receipt)

    def cancel(self, attempt_id: str, *, owner_ref: str) -> ExecutionAttempt:
        with self._lock:
            attempt = self.reconcile(attempt_id, owner_ref=owner_ref)
            if attempt.terminal:
                return attempt
            cancelling = self._mark_cancelling(attempt)
            return self._finish_cancellation(cancelling, self._attempt_dir(attempt_id))

    def reconcile_registered_attempts(self) -> None:
        """Refresh local attempts and reap payloads whose registered executor has exited."""
        if not runtime_shared_state_write_authorized():
            return
        for path in self._root.glob("attempt.*/attempt.json"):
            try:
                with self._lock.acquire(timeout=0):
                    if not runtime_shared_state_write_authorized():
                        return
                    attempt_dir = self._attempt_dir(path.parent.name)
                    attempt = ExecutionAttempt.from_dict(_load_json(attempt_dir / "attempt.json"))
                    if (
                        attempt.attempt_id != path.parent.name
                        or attempt.provider_id != self.provider_id
                        or attempt.terminal
                        or not self._owns_attempt_data(attempt_dir)
                    ):
                        continue
                    attempt = self.reconcile(attempt.attempt_id, owner_ref=attempt.owner_ref)
                    if attempt.cancellation is not None and not attempt.terminal:
                        self._finish_cancellation(attempt, attempt_dir)
                    elif attempt.status == "unknown":
                        executor = self._read_process_identity(attempt_dir / "executor-process.json")
                        if (
                            executor is not None
                            and self._identified_process(*executor) is None
                            and self._stop_attempt_processes(attempt, attempt_dir)
                        ):
                            self.reconcile(attempt.attempt_id, owner_ref=attempt.owner_ref)
            except Timeout:
                return
            except FileNotFoundError:
                continue
            except (OSError, KeyError, TypeError, ValueError, psutil.Error):
                _log.warning("Could not reconcile local execution attempt %s", path.parent.name, exc_info=True)


__all__ = ["LocalProcessExecutor"]
