from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adaos.services.runtime_paths import current_state_dir


_TASKS: dict[tuple[int, str], asyncio.Task[dict[str, Any]]] = {}
_LOCK_REGISTRY_GUARD = threading.Lock()
_APPLY_LOCKS: dict[str, threading.Lock] = {}
_STATE_LOCKS: dict[str, threading.RLock] = {}
_TERMINAL_STATUSES = frozenset({"ready", "failed", "superseded", "drifted"})
# The durable record is a current projection, not an audit log.  Transition
# events carry the long history; retaining a small diagnostic tail prevents a
# frequently switched Preview from becoming a large browser projection.
_HISTORY_LIMIT = 24


def _review_evidence(record: Mapping[str, Any], identity: Any) -> dict[str, Any] | None:
    target = record.get("exact_target")
    if not target or not isinstance(identity, Mapping):
        return None
    # Materialization normalizes separators in source_fingerprint.
    fingerprint = re.fullmatch(re.escape(target["stage"]) + r"_sha256_([0-9a-f]{64})", str(identity.get("source_fingerprint") or ""))
    if (not fingerprint or identity.get("schema") != "adaos.materialization.identity.v1"
            or identity.get("webspace_id") != record["preview_webspace_id"] or identity.get("scenario_id") != record["desired_scenario"]
            or identity.get("revision") != target["revision"]):
        return None
    return {**target, "scenario_id": record["desired_scenario"], "preview_webspace_id": record["preview_webspace_id"],
            "ui_digest": "sha256:" + fingerprint.group(1), "operation_id": record["operation_id"]}


def _source_lock(registry: dict[str, Any], source_webspace_id: str, factory: Callable[[], Any]) -> Any:
    with _LOCK_REGISTRY_GUARD:
        lock = registry.get(source_webspace_id)
        if lock is None:
            lock = factory()
            registry[source_webspace_id] = lock
        return lock


def _safe_token(value: Any) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "").strip()).strip(".-")
    return token or "default"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, OSError, ValueError):
        return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    temporary.write_text(json.dumps(dict(value), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for attempt in range(6):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 5:
                temporary.unlink(missing_ok=True)
                raise
            # Windows scanners/readers can briefly deny replace on a file that
            # has just been observed. Preserve atomicity and retry the rename.
            time.sleep(0.005 * (attempt + 1))


@dataclass(slots=True)
class BuilderPreviewReconciler:
    state_dir: Path | None = None

    @property
    def root(self) -> Path:
        return Path(self.state_dir or current_state_dir()) / "builder" / "workbench" / "runtime"

    def state_path(self, source_webspace_id: str) -> Path:
        return self.root / f"{_safe_token(source_webspace_id)}.json"

    def describe(self, source_webspace_id: str) -> dict[str, Any]:
        source = str(source_webspace_id or "").strip()
        state_lock = _source_lock(_STATE_LOCKS, source, threading.RLock)
        with state_lock:
            current = _read_json(self.state_path(source))
        if current:
            return current
        return {
            "schema": "adaos.builder.preview_runtime.v1",
            "source_webspace_id": source,
            "preview_webspace_id": None,
            "selected_project": None,
            "desired_scenario": None,
            "observed_scenario": None,
            "generation": 0,
            "operation_id": None,
            "status": "idle",
            "requested_at": None,
            "started_at": None,
            "completed_at": None,
            "updated_at": None,
            "error": None,
        }

    def request(
        self,
        *,
        source_webspace_id: str,
        preview_webspace_id: str,
        project_kind: str,
        project_id: str,
        desired_scenario: str,
        force: bool = False,
        target_stage: str | None = None,
        target_revision: str | None = None,
        recover_operation_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        source = str(source_webspace_id or "").strip()
        preview = str(preview_webspace_id or "").strip()
        desired = str(desired_scenario or "").strip()
        if not source or not preview or not desired:
            raise ValueError("source, preview and desired scenario are required")
        state_lock = _source_lock(_STATE_LOCKS, source, threading.RLock)
        with state_lock:
            current = self.describe(source)
            selected_project = {
                "kind": str(project_kind or "scenario").strip().lower() or "scenario",
                "id": str(project_id or desired).strip() or desired,
            }
            exact = None
            if target_stage or target_revision:
                if target_stage not in {"prototype", "automation"} or not str(target_revision or "").strip():
                    raise ValueError("A revision Preview requires its stage and exact revision")
                exact = {"stage": target_stage, "revision": str(target_revision).strip()}
            same_request = (
                str(current.get("preview_webspace_id") or "").strip() == preview
                and current.get("selected_project") == selected_project
                and str(current.get("desired_scenario") or "").strip() == desired
                and current.get("exact_target") == exact
            )
            if recover_operation_id and (
                not same_request
                or current.get("operation_id") != recover_operation_id
                or current.get("status") != "drifted"
                or (current.get("drift") or {}).get("reason") != "owner_materialization_identity_changed"
            ):
                raise ValueError("Exact Preview operation changed before recovery")
            if (
                not force
                and same_request
                and str(current.get("status") or "")
                in {"requested", "running", "accepted", "ready"}
            ):
                return current, True

            now = time.time()
            history = [dict(item) for item in current.get("history") or [] if isinstance(item, Mapping)]
            previous_status = str(current.get("status") or "idle")
            if int(current.get("generation") or 0) > 0:
                previous = {
                    key: current.get(key)
                    for key in (
                        "generation",
                        "operation_id",
                        "preview_webspace_id",
                        "selected_project",
                        "desired_scenario",
                        "observed_scenario",
                        "status",
                        "requested_at",
                        "started_at",
                        "completed_at",
                        "updated_at",
                        "error",
                    )
                }
                if previous_status not in _TERMINAL_STATUSES:
                    previous["status"] = "superseded"
                    previous["completed_at"] = now
                    previous["superseded_by_generation"] = int(current.get("generation") or 0) + 1
                history.append(previous)
            record = {
                **current,
                "schema": "adaos.builder.preview_runtime.v1",
                "source_webspace_id": source,
                "preview_webspace_id": preview,
                "selected_project": selected_project,
                "desired_scenario": desired,
                "exact_target": exact,
                "review_evidence": None,
                "result": None,
                "observed_scenario": None,
                "observed_version": None,
                "observed_at": None,
                "generation": int(current.get("generation") or 0) + 1,
                "operation_id": f"preview-{secrets.token_hex(8)}",
                "status": "requested",
                "requested_at": now,
                "started_at": None,
                "completed_at": None,
                "updated_at": now,
                "error": None,
                "drift": None,
                "history": history[-_HISTORY_LIMIT:],
            }
            _write_json(self.state_path(source), record)
            self._publish_transition(record, event="desired")
            return record, False

    def _update_if_current(
        self,
        source_webspace_id: str,
        generation: int,
        **changes: Any,
    ) -> tuple[dict[str, Any], bool]:
        state_lock = _source_lock(_STATE_LOCKS, source_webspace_id, threading.RLock)
        with state_lock:
            current = self.describe(source_webspace_id)
            if int(current.get("generation") or 0) != int(generation):
                return current, False
            if changes.get("status") == "accepted" and current.get("status") == "ready" and current.get("review_evidence"):
                return current, True
            current.update(changes)
            current["updated_at"] = time.time()
            _write_json(self.state_path(source_webspace_id), current)
            self._publish_transition(current, event="transition")
            return current, True

    def observe_exact_prototype_drift(
        self, source_webspace_id: str, operation_id: str, identity: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Invalidate a completed review using the owner's committed materialization identity."""
        with _source_lock(_STATE_LOCKS, source_webspace_id, threading.RLock):
            current = self.describe(source_webspace_id)
            exact = current.get("exact_target") or {}
            proof = current.get("review_evidence") or {}
            if (
                current.get("status") != "ready" or current.get("operation_id") != operation_id
                or exact.get("stage") != "prototype" or proof.get("operation_id") != operation_id
                or not proof.get("ui_digest")
                or identity.get("schema") != "adaos.materialization.identity.v1"
                or identity.get("webspace_id") != current.get("preview_webspace_id")
                or identity.get("scenario_id") != current.get("desired_scenario")
                or not identity.get("source_fingerprint")
                or _review_evidence(current, identity) == proof
            ):
                return current
            now = time.time()
            record, _ = self._update_if_current(
                source_webspace_id, current["generation"], status="drifted", review_evidence=None,
                observed_at=now, observed_version=identity.get("revision"),
                drift={"reason": "owner_materialization_identity_changed", "desired_scenario": current["desired_scenario"],
                       "observed_scenario": identity["scenario_id"], "observed_revision": identity.get("revision"),
                       "detected_at": now, "reconcile_required": True},
            )
            return record

    def fail_exact_request(self, source_webspace_id: str, operation_id: str, error: str) -> dict[str, Any]:
        """Record an explicit owner rejection without settling another generation.

        A transport timeout is not an owner rejection and never calls this.
        A previously proved same-address result is not invalidated solely by
        a refused repeat of that exact request.
        """
        source = str(source_webspace_id or "").strip()
        with _source_lock(_STATE_LOCKS, source, threading.RLock):
            current = self.describe(source)
            if (current.get("operation_id") != operation_id or not current.get("exact_target")
                    or current.get("status") in _TERMINAL_STATUSES):
                return current
            now = time.time()
            current.update(status="failed", error=str(error or "owner rejected exact Preview")[:500],
                           completed_at=now, updated_at=now, review_evidence=None)
            _write_json(self.state_path(source), current)
            self._publish_transition(current, event="transition")
            return current

    def observe(
        self,
        *,
        source_webspace_id: str,
        preview_webspace_id: str,
        observed_scenario: str | None,
        observed_version: str | None = None,
        reason: str = "runtime_observed",
        operation_id: str | None = None,
        materialization_identity: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record runtime truth without silently changing desired state."""

        source = str(source_webspace_id or "").strip()
        preview = str(preview_webspace_id or "").strip()
        observed = str(observed_scenario or "").strip() or None
        if not source or not preview:
            raise ValueError("source and preview webspace are required")
        state_lock = _source_lock(_STATE_LOCKS, source, threading.RLock)
        with state_lock:
            current = self.describe(source)
            configured_preview = str(current.get("preview_webspace_id") or "").strip()
            if configured_preview and configured_preview != preview:
                return current
            desired = str(current.get("desired_scenario") or "").strip() or None
            matches = bool(desired and observed and desired == observed)
            if matches and current.get("exact_target"):
                # A desktop reload names its scenario; it can arrive from an older
                # revision of that same scenario while the new revision is opening.
                # Only this generation's completed apply can attest the bytes.
                if operation_id != current.get("operation_id"):
                    return current
                evidence = _review_evidence(current, materialization_identity)
                if not evidence:
                    return current
                if current.get("status") == "ready" and current.get("review_evidence") == evidence:
                    return current
                current["review_evidence"] = evidence
                observed_version = evidence["revision"]
            now = time.time()
            current["observed_scenario"] = observed
            current["observed_version"] = str(observed_version or "").strip() or None
            current["observed_at"] = now
            current["updated_at"] = now
            current["error"] = None
            if matches:
                current["status"] = "ready"
                current["completed_at"] = current.get("completed_at") or now
                current["drift"] = None
            elif desired:
                current["status"] = "drifted"
                current["review_evidence"] = None
                current["drift"] = {
                    "reason": str(reason or "runtime_observed"),
                    "desired_scenario": desired,
                    "observed_scenario": observed,
                    "detected_at": now,
                    "reconcile_required": True,
                }
            _write_json(self.state_path(source), current)
            self._publish_transition(current, event="observed")
            if matches and current.get("review_evidence"):
                self._publish_observed(current)
            return current

    @staticmethod
    def _publish_transition(record: Mapping[str, Any], *, event: str) -> None:
        try:
            from adaos.domain.project_events import BUILDER_PREVIEW_TRANSITIONED
            from adaos.sdk.data.events import publish

            publish(
                BUILDER_PREVIEW_TRANSITIONED,
                {
                    "source_webspace_id": record.get("source_webspace_id"),
                    "preview_webspace_id": record.get("preview_webspace_id"),
                    "desired_scenario": record.get("desired_scenario"),
                    "observed_scenario": record.get("observed_scenario"),
                    "generation": record.get("generation"),
                    "operation_id": record.get("operation_id"),
                    "status": record.get("status"),
                    "drift": record.get("drift"),
                    "event": event,
                },
                source="builder.preview_reconciler",
            )
        except Exception:
            return

    @staticmethod
    def _publish_observed(record: Mapping[str, Any]) -> None:
        try:
            from adaos.domain.project_events import BUILDER_PREVIEW_OBSERVED
            from adaos.sdk.data.events import publish

            publish(
                BUILDER_PREVIEW_OBSERVED,
                {
                    "source_webspace_id": record.get("source_webspace_id"),
                    "preview_webspace_id": record.get("preview_webspace_id"),
                    "scenario_id": record.get("observed_scenario"),
                    "generation": record.get("generation"),
                    "operation_id": record.get("operation_id"),
                    "status": record.get("status"),
                },
                source="builder.preview_reconciler",
            )
        except Exception:
            # Reconcile remains usable in offline tools without an event bus.
            return

    async def reconcile(
        self,
        source_webspace_id: str,
        apply: Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any]]],
        *,
        wait: bool,
    ) -> dict[str, Any]:
        source = str(source_webspace_id or "").strip()
        loop = asyncio.get_running_loop()
        key = (id(loop), source)
        existing = _TASKS.get(key)
        if existing is None or existing.done():
            task = loop.create_task(self._run(source, apply), name=f"builder-preview-reconcile:{source}")
            _TASKS[key] = task

            def _cleanup(done: asyncio.Task[Any]) -> None:
                if _TASKS.get(key) is done:
                    _TASKS.pop(key, None)

            task.add_done_callback(_cleanup)
        else:
            task = existing
        if wait:
            return await asyncio.shield(task)
        current = self.describe(source)
        return {**current, "scheduled": True}

    async def _run(
        self,
        source_webspace_id: str,
        apply: Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any]]],
    ) -> dict[str, Any]:
        apply_lock = _source_lock(_APPLY_LOCKS, source_webspace_id, threading.Lock)
        acquired = False
        try:
            while not acquired:
                acquired = apply_lock.acquire(blocking=False)
                if not acquired:
                    await asyncio.sleep(0.025)
            while True:
                requested = self.describe(source_webspace_id)
                generation = int(requested.get("generation") or 0)
                desired = str(requested.get("desired_scenario") or "").strip()
                if not desired:
                    return requested
                if (
                    str(requested.get("status") or "") == "ready"
                    and str(requested.get("observed_scenario") or "").strip() == desired
                ):
                    return requested
                started, current = self._update_if_current(
                    source_webspace_id,
                    generation,
                    status="running",
                    started_at=time.time(),
                    completed_at=None,
                    error=None,
                    drift=None,
                )
                if not current:
                    continue
                try:
                    result = dict(await apply(started))
                    accepted = bool(result.get("ok", True)) and bool(result.get("accepted", True))
                    if not accepted:
                        raise RuntimeError(str(result.get("error") or "preview_materialization_rejected"))
                except BaseException as exc:
                    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                        raise
                    failed, current = self._update_if_current(
                        source_webspace_id,
                        generation,
                        status="failed",
                        completed_at=time.time(),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    if current:
                        return failed
                    continue
                if bool(result.get("background_rebuild") or result.get("scheduled")):
                    accepted_record, current = self._update_if_current(
                        source_webspace_id,
                        generation,
                        status="accepted",
                        completed_at=time.time(),
                        error=None,
                        result=result,
                        drift=None,
                    )
                    if current:
                        return accepted_record
                    continue
                target = started.get("exact_target")
                evidence = None
                if target:
                    evidence = _review_evidence(started, result.get("materialization_identity"))
                    if not evidence:
                        failed, current = self._update_if_current(source_webspace_id, generation, status="failed",
                            completed_at=time.time(), review_evidence=None, error="Reopen the selected Alpha revision to verify its Preview content")
                        if current:
                            return failed
                        continue
                ready, current = self._update_if_current(
                    source_webspace_id,
                    generation,
                    status="ready",
                    observed_scenario=desired,
                    observed_version=target["revision"] if target else result.get("version"),
                    review_evidence=evidence,
                    completed_at=time.time(),
                    error=None,
                    result=result,
                    drift=None,
                )
                if current:
                    self._publish_observed(ready)
                    return ready
        finally:
            if acquired:
                apply_lock.release()


__all__ = ["BuilderPreviewReconciler"]
