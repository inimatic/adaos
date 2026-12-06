from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from jsonschema import Draft202012Validator

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.id_gen import new_id
from adaos.services.runtime_paths import current_state_dir


REPAIR_TASK_SCHEMA = "adaos.builder.repair_task.v1"
ACTIVE_REPAIR_STATES = {"open", "in_progress"}
WORK_ITEM_STATES = {
    "planned",
    "claimed",
    "in_progress",
    "validating",
    "published",
    "blocked",
    "failed",
    "completed",
    "superseded",
}
ACTIVE_WORK_ITEM_STATES = WORK_ITEM_STATES - {"completed", "superseded"}
WORK_ITEM_TRANSITIONS = {
    "planned": {"claimed", "blocked", "failed", "superseded"},
    "claimed": {"in_progress", "blocked", "failed", "superseded"},
    "in_progress": {"validating", "blocked", "failed", "superseded"},
    "validating": {"published", "in_progress", "blocked", "failed", "superseded"},
    "published": {"completed", "in_progress", "blocked", "failed", "superseded"},
    "blocked": {"planned", "claimed", "superseded"},
    "failed": {"claimed", "in_progress", "superseded"},
    "completed": {"in_progress", "superseded"},
    "superseded": set(),
}
TASK_EVIDENCE_SIGNAL_MAP = {
    "failed_tests": "test_failure",
    "import_errors": "import_error",
    "route_pressure": "route_pressure",
    "memory_growth": "memory_growth",
    "nlu_misses": "nlu_miss",
}
_LOCK = threading.RLock()


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _ticket_ids(source_refs: Sequence[Mapping[str, Any]]) -> list[str]:
    return sorted(
        {
            str(ref.get("ticket_id") or ref.get("id") or "").strip()
            for ref in source_refs
            if str(ref.get("type") or "").strip() in {"dev_ticket", "development_ticket"}
            and str(ref.get("ticket_id") or ref.get("id") or "").strip()
        }
    )


def _work_status_for_legacy(status: Any) -> str:
    return {
        "open": "planned",
        "in_progress": "in_progress",
        "resolved": "completed",
        "superseded": "superseded",
        "not_design_time_fixable": "blocked",
    }.get(str(status or "").strip(), "planned")


def automation_work_status(automation: Mapping[str, Any]) -> str | None:
    projection = automation.get("automation") if isinstance(automation.get("automation"), Mapping) else automation
    session = automation.get("session") if isinstance(automation.get("session"), Mapping) else {}
    task = session.get("task") if isinstance(session.get("task"), Mapping) else automation.get("task")
    task = task if isinstance(task, Mapping) else {}
    status = str(
        projection.get("status")
        or session.get("status")
        or task.get("status")
        or ""
    ).strip().lower()
    if status in {"queued", "submitted", "waiting", "pending"}:
        return "claimed"
    if status in {"running", "in_progress", "busy", "workspace_preparing"}:
        return "in_progress"
    if status in {"tests_running", "commit_ready"}:
        return "validating"
    if status == "awaiting_input" and projection.get("phase") == "trial_permission":
        return "validating"
    if status == "waiting_for_core":
        return "blocked"
    if status in {"failed", "errored", "cancelled", "expired"}:
        return "failed"
    if status in {"completed", "succeeded", "success"}:
        return "validating"
    return None


def _aggregate_codex_usage(
    session: Mapping[str, Any],
    *,
    allowed_task_ids: Sequence[str] = (),
) -> dict[str, Any]:
    current_task_id = str(session.get("current_task_id") or "").strip()
    receipts = [
        dict(item)
        for item in session.get("codex_usage_history") or []
        if isinstance(item, Mapping)
    ]
    current = session.get("codex_usage_accounting")
    if isinstance(current, Mapping):
        current_receipt = dict(current)
        if current_task_id:
            current_receipt.setdefault("task_id", current_task_id)
        receipts.append(current_receipt)
    allowed = {str(item).strip() for item in allowed_task_ids if str(item).strip()}
    if allowed:
        receipts = [
            receipt
            for receipt in receipts
            if str(receipt.get("task_id") or "").strip() in allowed
        ]
    unique: dict[str, dict[str, Any]] = {}
    for index, receipt in enumerate(receipts):
        identity = str(
            receipt.get("idempotency_key")
            or receipt.get("task_id")
            or receipt.get("root_event_id")
            or f"receipt:{index}"
        ).strip()
        unique[identity] = receipt
    usable = [
        receipt
        for receipt in unique.values()
        if any(
            isinstance(receipt.get(key), (int, float))
            for key in ("model_tokens", "total_tokens", "input_tokens", "output_tokens")
        )
    ]
    if not usable:
        return {}
    numeric_fields = (
        "model_tokens",
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "total_tokens",
    )
    aggregate: dict[str, Any] = {
        "status": "reported",
        "receipt_status": "reported",
        "attempts": sum(
            int(receipt.get("attempts"))
            if isinstance(receipt.get("attempts"), (int, float))
            else 1
            if int(receipt.get("total_tokens") or 0) > 0
            else 0
            for receipt in usable
        ),
        "receipt_count": len(usable),
        "root_event_ids": [
            str(receipt.get("root_event_id"))
            for receipt in usable
            if str(receipt.get("root_event_id") or "").strip()
        ],
    }
    for key in numeric_fields:
        eligible = [
            receipt
            for receipt in usable
            if str(receipt.get("status") or "").strip() != "not_applicable"
        ]
        values = [receipt.get(key) for receipt in eligible]
        if any(isinstance(value, (int, float)) for value in values):
            aggregate[key] = sum(
                int(value) for value in values if isinstance(value, (int, float))
            )
    billable_tokens = 0
    fresh_plus_output_tokens = 0
    for receipt in usable:
        if str(receipt.get("status") or "").strip() == "not_applicable":
            continue
        billable = receipt.get("billable_tokens")
        if not isinstance(billable, (int, float)):
            billable = (
                receipt.get("model_tokens")
                if isinstance(receipt.get("model_tokens"), (int, float))
                else receipt.get("total_tokens")
            )
        if isinstance(billable, (int, float)):
            billable_tokens += int(billable)
        input_tokens = receipt.get("input_tokens")
        cached_tokens = receipt.get("cached_input_tokens")
        output_tokens = receipt.get("output_tokens")
        if isinstance(input_tokens, (int, float)) or isinstance(output_tokens, (int, float)):
            fresh_plus_output_tokens += max(
                0,
                int(input_tokens or 0) - int(cached_tokens or 0),
            ) + int(output_tokens or 0)
    aggregate["billable_tokens"] = billable_tokens
    aggregate["fresh_plus_output_tokens"] = fresh_plus_output_tokens
    application_totals: dict[str, dict[str, Any]] = {}
    iteration_rows: list[dict[str, Any]] = []
    for receipt in usable:
        if str(receipt.get("status") or "").strip() == "not_applicable":
            continue
        application_id = str(
            receipt.get("application_id") or session.get("object_id") or ""
        ).strip()
        application_type = str(
            receipt.get("application_type") or session.get("object_type") or ""
        ).strip()
        input_tokens = int(receipt.get("input_tokens") or 0)
        cached_tokens = int(receipt.get("cached_input_tokens") or 0)
        output_tokens = int(receipt.get("output_tokens") or 0)
        billable = int(
            receipt.get("billable_tokens")
            or receipt.get("model_tokens")
            or receipt.get("total_tokens")
            or 0
        )
        values = {
            "calls": max(0, int(receipt.get("attempts") or (1 if billable else 0))),
            "fresh_input_tokens": max(0, input_tokens - cached_tokens),
            "cached_input_tokens": max(0, cached_tokens),
            "output_tokens": max(0, output_tokens),
            "reasoning_tokens": max(0, int(receipt.get("reasoning_tokens") or 0)),
            "billable_tokens": max(0, billable),
        }
        application_key = f"{application_type}:{application_id}"
        row = application_totals.setdefault(
            application_key,
            {
                "application_id": application_id or None,
                "application_type": application_type or None,
                **{key: 0 for key in values},
            },
        )
        for key, value in values.items():
            row[key] += value
        iteration_rows.append(
            {
                "application_id": application_id or None,
                "application_type": application_type or None,
                "builder_session_id": receipt.get("builder_session_id"),
                "builder_iteration": receipt.get("builder_iteration"),
                "task_id": receipt.get("task_id"),
                **values,
            }
        )
    aggregate["by_application"] = sorted(
        application_totals.values(),
        key=lambda row: (-int(row["billable_tokens"]), str(row["application_id"])),
    )[:50]
    aggregate["by_iteration"] = iteration_rows[-50:]
    accuracies = {
        str(receipt.get("accuracy") or "").strip()
        for receipt in usable
        if str(receipt.get("accuracy") or "").strip()
    }
    if accuracies:
        aggregate["accuracy"] = (
            "estimated"
            if "estimated" in accuracies
            else "provider_reported"
            if "provider_reported" in accuracies
            else sorted(accuracies)[0]
        )
    if aggregate["root_event_ids"]:
        aggregate["root_event_id"] = aggregate["root_event_ids"][-1]
    return aggregate


def _schema() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "abi" / "builder.repair_task.v1.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _fingerprint(project_id: str, signal_type: str, summary: str, context: Mapping[str, Any]) -> str:
    stable_context = {
        key: context.get(key)
        for key in ("artifact_id", "component", "capability", "route", "test", "intent")
        if context.get(key) is not None
    }
    payload = json.dumps(
        [project_id, signal_type, " ".join(summary.lower().split()), stable_context],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"repair:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


@dataclass(slots=True)
class BuilderRepairService:
    state_dir: Path | None = None

    @property
    def root(self) -> Path:
        path = Path(self.state_dir or current_state_dir()) / "builder" / "repairs"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def state_path(self) -> Path:
        return self.root / "state.json"

    @property
    def lock_path(self) -> Path:
        return self.root / ".state.lock"

    def report(
        self,
        *,
        project_id: str,
        signal_type: str,
        summary: str,
        source_refs: Sequence[Mapping[str, Any]] = (),
        context: Mapping[str, Any] | None = None,
        design_time_fixable: bool = True,
        dedup_key: str | None = None,
        supersedes: Sequence[str] = (),
    ) -> dict[str, Any]:
        project = str(project_id or "").strip()
        kind = str(signal_type or "other").strip().lower() or "other"
        text = str(summary or "").strip()
        if not project or not text:
            raise ValueError("project_id and summary are required")
        details = dict(context or {})
        key = str(dedup_key or "").strip() or _fingerprint(project, kind, text, details)
        with _LOCK, mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._read()
            for task in state["tasks"].values():
                if details.get("package_id") and task.get("package_id") == details["package_id"]:
                    return {"ok": True, "duplicate": True, "task": _clone(task)}
                if task.get("dedup_key") == key and task.get("status") in ACTIVE_REPAIR_STATES:
                    task["occurrence_count"] = int(task.get("occurrence_count") or 1) + 1
                    task["source_refs"] = self._merge_refs(task.get("source_refs") or [], source_refs)
                    task["ticket_ids"] = sorted(
                        set(task.get("ticket_ids") or []) | set(_ticket_ids(source_refs))
                    )
                    task["revision"] = int(task.get("revision") or 1) + 1
                    task["updated_at"] = _now()
                    self._append_work_timeline(
                        task,
                        event="occurrence_recorded",
                        actor="builder.repair_registry",
                        details={"occurrence_count": task["occurrence_count"]},
                    )
                    self._write(state)
                    return {"ok": True, "duplicate": True, "task": _clone(task)}
            now = _now()
            repair_id = f"repair.{new_id()}"
            task = {
                "schema": REPAIR_TASK_SCHEMA,
                "repair_id": repair_id,
                "work_item_id": repair_id,
                "project_id": project,
                "status": "open" if design_time_fixable else "not_design_time_fixable",
                "work_status": "planned" if design_time_fixable else "blocked",
                "revision": 1,
                "ticket_ids": _ticket_ids(source_refs),
                "package_id": str(details.get("package_id") or "").strip() or None,
                "timeline": [],
                "signal_type": kind if kind in {
                    "guard", "quarantine", "post_activation", "test_failure", "import_error",
                    "route_pressure", "memory_growth", "nlu_miss", "conversation_eval", "other",
                } else "other",
                "summary": text,
                "dedup_key": key,
                "occurrence_count": 1,
                "source_refs": self._merge_refs([], source_refs),
                "context": details,
                "supersedes": [str(item) for item in supersedes if str(item).strip()],
                "superseded_by": None,
                "acceptance": {
                    "capability_works": False,
                    "regression_free": False,
                    "evidence_refs": [],
                    "recorded_at": None,
                    "actor": None,
                },
                "created_at": now,
                "updated_at": now,
            }
            self._append_work_timeline(
                task,
                event="created",
                actor="builder.repair_registry",
                details={"work_status": task["work_status"]},
                recorded_at=now,
            )
            for old_id in task["supersedes"]:
                old = state["tasks"].get(old_id)
                if old and old.get("status") in ACTIVE_REPAIR_STATES:
                    old["status"] = "superseded"
                    old["work_status"] = "superseded"
                    old["superseded_by"] = repair_id
                    old["updated_at"] = now
                    old["revision"] = int(old.get("revision") or 1) + 1
                    self._append_work_timeline(
                        old,
                        event="superseded",
                        actor="builder.repair_registry",
                        details={"superseded_by": repair_id},
                        recorded_at=now,
                    )
            self._validate(task)
            state["tasks"][repair_id] = task
            self._write(state)
            return {"ok": True, "duplicate": False, "task": _clone(task)}

    def start(self, repair_id: str) -> dict[str, Any]:
        return self._set_status(repair_id, "in_progress")

    def retire_unstarted_iteration(self, iteration_id: str, package_ids: Sequence[str], *, actor: str) -> None:
        """Retire the whole unclaimed package set in one repair-store write."""
        with _LOCK, mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._read()
            wanted = set(package_ids)
            items = [task for task in state["tasks"].values() if task.get("package_id") in wanted]
            if not wanted or len(items) != len(wanted) or {task["package_id"] for task in items} != wanted:
                raise ValueError("Reconcile the missing Builder package before returning this iteration")
            changed = False
            for task in items:
                context = task["context"]
                plan = (context.get("package") or {}).get("work_plan") or {}
                if plan.get("iteration_id") != iteration_id:
                    raise ValueError("Builder package belongs to another approved iteration")
                if task["work_status"] == "superseded" and context.get("returned_iteration_id") == iteration_id:
                    continue
                if task["work_status"] != "planned" or context.get("automation") or context.get("prototype"):
                    raise ValueError("Builder already claimed this work. Review its original operation")
                self._set_work_status_locked(task, "superseded", actor=actor, reason="Publisher returned the iteration to draft")
                task["status"] = "superseded"
                context["returned_iteration_id"] = iteration_id
                self._validate(task)
                changed = True
            if changed:
                self._write(state)

    def transition_work_item(
        self,
        repair_id: str,
        *,
        status: str,
        actor: str,
        reason: str = "",
        evidence_refs: Sequence[Mapping[str, Any]] = (),
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        target = str(status or "").strip()
        if target not in WORK_ITEM_STATES:
            raise ValueError(f"unsupported Builder work item status: {target or '<missing>'}")
        actor_token = str(actor or "").strip()
        if not actor_token:
            raise ValueError("Builder work item transition requires actor identity")
        with _LOCK, mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._read()
            task = state["tasks"].get(str(repair_id))
            if not task:
                raise KeyError(repair_id)
            current = str(task.get("work_status") or _work_status_for_legacy(task.get("status"))).strip()
            revision = int(task.get("revision") or 1)
            if expected_revision is not None and int(expected_revision) != revision:
                raise ValueError("Builder work item changed since it was read")
            if current == target:
                return _clone(task)
            if target not in WORK_ITEM_TRANSITIONS.get(current, set()):
                raise ValueError(f"invalid Builder work item transition: {current} -> {target}")
            self._set_work_status_locked(
                task,
                target,
                actor=actor_token,
                reason=reason,
                evidence_refs=evidence_refs,
            )
            self._validate(task)
            self._write(state)
            return _clone(task)

    def claim(self, repair_id: str, *, actor: str, expected_revision: int | None = None) -> dict[str, Any]:
        return self.transition_work_item(
            repair_id,
            status="claimed",
            actor=actor,
            expected_revision=expected_revision,
        )

    def ingest_task_evidence(
        self,
        *,
        project_id: str,
        evidence: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Normalize runtime/evaluation evidence into bounded repair tasks."""

        created: list[dict[str, Any]] = []
        for source_key, signal_type in TASK_EVIDENCE_SIGNAL_MAP.items():
            raw_items = evidence.get(source_key)
            items = raw_items if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes, Mapping)) else [raw_items]
            for raw in items:
                if not raw:
                    continue
                item = dict(raw) if isinstance(raw, Mapping) else {"summary": str(raw)}
                summary = str(
                    item.get("summary")
                    or item.get("message")
                    or item.get("error")
                    or f"{signal_type} observed"
                ).strip()
                refs = item.get("source_refs") if isinstance(item.get("source_refs"), Sequence) else []
                result = self.report(
                    project_id=project_id,
                    signal_type=signal_type,
                    summary=summary,
                    source_refs=[dict(ref) for ref in refs if isinstance(ref, Mapping)],
                    context={
                        **{key: value for key, value in item.items() if key not in {"summary", "message", "error", "source_refs"}},
                        "evidence_category": source_key,
                    },
                    design_time_fixable=bool(item.get("design_time_fixable", True)),
                    dedup_key=str(item.get("dedup_key") or "").strip() or None,
                )
                created.append(result)
        return {
            "ok": True,
            "project_id": str(project_id),
            "reported_count": len(created),
            "reports": created,
        }

    def task_context(
        self,
        project_id: str,
        *,
        limit: int = 30,
        repair_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        selected_ids = {
            str(item).strip() for item in repair_ids or [] if str(item).strip()
        }
        active = [
            item
            for item in self.list(project_id=project_id)
            if not selected_ids or str(item.get("repair_id") or "").strip() in selected_ids
            if str(item.get("work_status") or _work_status_for_legacy(item.get("status")))
            in ACTIVE_WORK_ITEM_STATES
        ][-max(1, min(int(limit or 30), 100)):]
        return {
            "schema": "adaos.builder.repair_context.v1",
            "status": "present" if active else "missing",
            "project_id": str(project_id),
            "active_count": len(active),
            "tasks": active,
        }

    def record_acceptance(
        self,
        repair_id: str,
        *,
        capability_works: bool,
        regression_free: bool,
        evidence_refs: Sequence[Mapping[str, Any]],
        actor: str,
    ) -> dict[str, Any]:
        if not evidence_refs:
            raise ValueError("repair acceptance requires evidence_refs")
        if not actor:
            raise ValueError("repair acceptance requires actor identity")
        with _LOCK, mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._read()
            task = state["tasks"].get(str(repair_id))
            if not task:
                raise KeyError(repair_id)
            task["acceptance"] = {
                "capability_works": bool(capability_works),
                "regression_free": bool(regression_free),
                "evidence_refs": self._merge_refs([], evidence_refs),
                "recorded_at": _now(),
                "actor": str(actor),
            }
            task["status"] = "resolved" if capability_works and regression_free else "in_progress"
            self._set_work_status_locked(
                task,
                "completed" if capability_works and regression_free else "in_progress",
                actor=str(actor),
                reason="acceptance_passed" if capability_works and regression_free else "acceptance_failed",
                evidence_refs=evidence_refs,
                allow_any=True,
            )
            self._validate(task)
            self._write(state)
            return _clone(task)

    def link_automation(
        self,
        repair_id: str,
        *,
        automation: Mapping[str, Any],
        actor: str,
    ) -> dict[str, Any]:
        """Attach one Builder Automation session to this repair task."""

        if not actor:
            raise ValueError("automation link requires actor identity")
        projection = (
            automation.get("automation")
            if isinstance(automation.get("automation"), Mapping)
            else automation
        )
        session = automation.get("session") if isinstance(automation.get("session"), Mapping) else {}
        task = session.get("task") if isinstance(session.get("task"), Mapping) else {}
        if not task and isinstance(automation.get("task"), Mapping):
            task = automation["task"]
        task_id = str(
            projection.get("task_id")
            or session.get("current_task_id")
            or task.get("task_id")
            or ""
        ).strip()
        session_id = str(projection.get("session_id") or session.get("session_id") or "").strip()
        if not session_id and not task_id:
            raise ValueError("automation link requires session_id or task_id")
        status = str(projection.get("status") or session.get("status") or task.get("status") or "linked").strip()
        budget_usage = projection.get("budget_usage") if isinstance(projection.get("budget_usage"), Mapping) else {}
        observed = budget_usage.get("observed") if isinstance(budget_usage.get("observed"), Mapping) else {}
        declared = budget_usage.get("declared") if isinstance(budget_usage.get("declared"), Mapping) else {}
        usage_receipt = (
            session.get("codex_usage_accounting")
            if isinstance(session.get("codex_usage_accounting"), Mapping)
            else {}
        )
        completion_readiness = (
            session.get("completion_readiness")
            if isinstance(session.get("completion_readiness"), Mapping)
            else {}
        )
        trial = (
            completion_readiness.get("aprobation")
            if isinstance(completion_readiness.get("aprobation"), Mapping)
            else {}
        )
        link = {
            "schema": "adaos.builder.repair_automation_link.v1",
            "session_id": session_id or None,
            "task_id": task_id or None,
            "status": status or None,
            "phase": projection.get("phase"),
            "terminal": bool(projection.get("terminal")),
            "busy": bool(projection.get("busy")),
            "change_set_id": projection.get("change_set_id"),
            "change_id": projection.get("change_id"),
            "webspace_id": projection.get("webspace_id"),
            "project": projection.get("project") if isinstance(projection.get("project"), Mapping) else {},
            "result_branch": projection.get("result_branch"),
            "summary": projection.get("summary"),
            "error": projection.get("error"),
            "linked_by": str(actor),
            "linked_at": _now(),
        }
        refs = []
        if session_id:
            refs.append({"type": "builder_automation_session", "id": session_id})
        if task_id:
            refs.append({"type": "skill_factory_task", "id": task_id})
        if projection.get("change_id"):
            refs.append({"type": "builder_change", "id": str(projection.get("change_id"))})
        with _LOCK, mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._read()
            repair = state["tasks"].get(str(repair_id))
            if not repair:
                raise KeyError(repair_id)
            repair_task_ids = {
                str(ref.get("id") or "").strip()
                for ref in repair.get("source_refs") or []
                if isinstance(ref, Mapping)
                and str(ref.get("type") or "").strip() == "skill_factory_task"
                and str(ref.get("id") or "").strip()
            }
            if task_id:
                repair_task_ids.add(task_id)
            aggregate_usage = _aggregate_codex_usage(
                session,
                allowed_task_ids=sorted(repair_task_ids),
            )
            reported_usage = dict(observed) if observed else {}
            if aggregate_usage:
                for key in (
                    "model_tokens",
                    "input_tokens",
                    "cached_input_tokens",
                    "output_tokens",
                    "reasoning_tokens",
                    "total_tokens",
                    "billable_tokens",
                    "fresh_plus_output_tokens",
                    "accuracy",
                    "attempts",
                    "receipt_count",
                    "receipt_status",
                    "root_event_id",
                    "root_event_ids",
                ):
                    if aggregate_usage.get(key) is not None:
                        reported_usage[key] = aggregate_usage.get(key)
                budget_metric = str(
                    declared.get("token_budget_metric") or "model_tokens"
                ).strip()
                reported_usage["budget_metric"] = budget_metric
                reported_usage["budget_tokens"] = int(
                    aggregate_usage.get("fresh_plus_output_tokens")
                    if budget_metric == "fresh_plus_output"
                    else aggregate_usage.get("model_tokens")
                    or aggregate_usage.get("total_tokens")
                    or 0
                )
            elif usage_receipt:
                if usage_receipt.get("status"):
                    reported_usage["receipt_status"] = usage_receipt.get("status")
                if usage_receipt.get("reason"):
                    reported_usage["reason"] = usage_receipt.get("reason")
            if usage_receipt:
                link["codex_usage_accounting"] = dict(usage_receipt)
            if aggregate_usage:
                link["codex_usage_summary"] = aggregate_usage
            context = dict(repair.get("context") or {})
            context["automation"] = link
            if declared:
                context["cost_estimate"] = dict(declared)
            if reported_usage:
                context["usage"] = reported_usage
            if trial:
                context["trial"] = dict(trial)
            repair["context"] = context
            repair["source_refs"] = self._merge_refs(repair.get("source_refs") or [], refs)
            if repair.get("status") == "open":
                repair["status"] = "in_progress"
            observed_work_status = automation_work_status(automation)
            repair_is_resolved = str(repair.get("status") or "").strip() == "resolved"
            if repair_is_resolved and str(repair.get("work_status") or "").strip() != "completed":
                self._set_work_status_locked(
                    repair,
                    "completed",
                    actor=str(actor),
                    reason="preserve_resolved_repair_terminal_state",
                    allow_any=True,
                )
            repair_is_complete = repair_is_resolved
            if observed_work_status and not repair_is_complete:
                self._set_work_status_locked(
                    repair,
                    observed_work_status,
                    actor=str(actor),
                    reason=f"automation:{status or 'linked'}",
                    allow_any=True,
                )
            else:
                repair["updated_at"] = _now()
            self._validate(repair)
            self._write(state)
            return _clone(repair)

    def link_prototype(
        self,
        repair_id: str,
        *,
        prototype: Mapping[str, Any],
        actor: str,
    ) -> dict[str, Any]:
        """Attach the bounded Builder prototype stage without persisting its UI payload."""

        actor_token = str(actor or "").strip()
        if not actor_token:
            raise ValueError("prototype link requires actor identity")
        session = prototype.get("session") if isinstance(prototype.get("session"), Mapping) else {}
        patch = prototype.get("patch") if isinstance(prototype.get("patch"), Mapping) else {}
        revision = (
            prototype.get("ui_revision")
            if isinstance(prototype.get("ui_revision"), Mapping)
            else {}
        )
        llm_job = prototype.get("llm_job") if isinstance(prototype.get("llm_job"), Mapping) else {}
        pending_jobs = (
            session.get("pending_llm_jobs")
            if isinstance(session.get("pending_llm_jobs"), Mapping)
            else {}
        )
        active_jobs = [
            dict(item)
            for item in pending_jobs.values()
            if isinstance(item, Mapping)
            and str(item.get("status") or "").strip().lower()
            in {"queued", "submitted", "pending", "running", "in_progress"}
        ]
        if not llm_job and active_jobs:
            llm_job = active_jobs[-1]
        session_id = str(prototype.get("session_id") or session.get("id") or "").strip()
        change_id = str(
            patch.get("change_id")
            or dict(prototype.get("message_meta") or {}).get("change_id")
            or session.get("active_change_id")
            or ""
        ).strip()
        revision_id = str(
            revision.get("revision")
            or session.get("ui_revision")
            or patch.get("revision")
            or ""
        ).strip()
        job_id = str(
            llm_job.get("job_id")
            or llm_job.get("root_job_id")
            or llm_job.get("local_job_id")
            or ""
        ).strip()
        status = str(prototype.get("status") or "").strip().lower()
        if not status:
            status = "llm_pending" if active_jobs else "prototype_review" if revision_id else "linked"
        if not session_id and not change_id and not revision_id and not job_id:
            raise ValueError("prototype link requires a session, Change, revision, or LLM job")
        link = {
            "schema": "adaos.builder.repair_prototype_link.v1",
            "session_id": session_id or None,
            "change_id": change_id or None,
            "revision": revision_id or None,
            "status": status,
            "llm_job_id": job_id or None,
            "model_call_expected": bool(job_id)
            or status in {"llm_pending", "llm_submitting"},
            "linked_by": actor_token,
            "linked_at": _now(),
        }
        refs: list[dict[str, Any]] = []
        if change_id:
            refs.append({"type": "builder_change", "id": change_id})
        if revision_id:
            refs.append({"type": "builder_ui_revision", "id": revision_id})
        if job_id:
            refs.append({"type": "llm_job", "id": job_id})
        with _LOCK, mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._read()
            repair = state["tasks"].get(str(repair_id))
            if not repair:
                raise KeyError(repair_id)
            context = dict(repair.get("context") or {})
            previous_prototype = (
                context.get("prototype")
                if isinstance(context.get("prototype"), Mapping)
                else {}
            )
            if (
                bool(previous_prototype.get("model_call_expected"))
                or any(
                    str(item.get("type") or "").strip() == "llm_job"
                    for item in repair.get("source_refs") or []
                    if isinstance(item, Mapping)
                )
            ):
                link["model_call_expected"] = True
            context["prototype"] = {
                **dict(previous_prototype),
                **{key: value for key, value in link.items() if value is not None},
            }
            repair["context"] = context
            repair["source_refs"] = self._merge_refs(repair.get("source_refs") or [], refs)
            repair["status"] = "in_progress"
            current = str(
                repair.get("work_status") or _work_status_for_legacy(repair.get("status"))
            ).strip()
            if current in {"planned", "blocked", "failed"}:
                self._set_work_status_locked(
                    repair,
                    "claimed",
                    actor=actor_token,
                    reason=(
                        "prototype_retry"
                        if current in {"blocked", "failed"}
                        else "prototype_submission"
                    ),
                )
                current = "claimed"
            if current == "claimed":
                self._set_work_status_locked(
                    repair,
                    "in_progress",
                    actor=actor_token,
                    reason="prototype_review",
                    evidence_refs=refs,
                )
            else:
                repair["revision"] = int(repair.get("revision") or 1) + 1
                repair["updated_at"] = _now()
                self._append_work_timeline(
                    repair,
                    event="prototype_linked",
                    actor=actor_token,
                    details={"status": status},
                    evidence_refs=refs,
                    recorded_at=repair["updated_at"],
                )
            self._validate(repair)
            self._write(state)
            return _clone(repair)

    def list(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        work_status: str | None = None,
        package_id: str | None = None,
    ) -> list[dict[str, Any]]:
        state = self._read()
        tasks = [self._normalized_task(item) for item in state["tasks"].values()]
        if project_id:
            tasks = [item for item in tasks if item.get("project_id") == project_id]
        if status:
            tasks = [item for item in tasks if item.get("status") == status]
        if work_status:
            tasks = [item for item in tasks if item.get("work_status") == work_status]
        if package_id:
            tasks = [item for item in tasks if item.get("package_id") == package_id]
        return [_clone(item) for item in sorted(tasks, key=lambda item: item.get("created_at") or "")]

    def package_rollup(self, package_id: str) -> dict[str, Any]:
        token = str(package_id or "").strip()
        if not token:
            raise ValueError("package_id is required")
        items = self.list(package_id=token)
        total_tokens = 0
        fresh_tokens = 0
        for item in items:
            context = item.get("context") if isinstance(item.get("context"), Mapping) else {}
            usage = context.get("usage") if isinstance(context.get("usage"), Mapping) else {}
            input_tokens = int(usage.get("input_tokens") or 0)
            cached_tokens = int(usage.get("cached_input_tokens") or 0)
            output_tokens = int(usage.get("output_tokens") or 0)
            total_tokens += int(usage.get("total_tokens") or usage.get("model_tokens") or 0)
            fresh_tokens += max(0, input_tokens - cached_tokens) + output_tokens
        return {
            "schema": "adaos.builder.work_package_rollup.v1",
            "package_id": token,
            "work_item_count": len(items),
            "ticket_ids": sorted({ticket_id for item in items for ticket_id in item.get("ticket_ids") or []}),
            "status_counts": {
                status: sum(1 for item in items if item.get("work_status") == status)
                for status in sorted(WORK_ITEM_STATES)
                if any(item.get("work_status") == status for item in items)
            },
            "total_tokens": total_tokens,
            "fresh_plus_output_tokens": fresh_tokens,
        }

    def _set_status(self, repair_id: str, status: str) -> dict[str, Any]:
        with _LOCK, mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._read()
            task = state["tasks"].get(str(repair_id))
            if not task:
                raise KeyError(repair_id)
            if task.get("status") in {"resolved", "superseded", "not_design_time_fixable"}:
                raise ValueError(f"repair task is terminal: {task.get('status')}")
            task["status"] = status
            self._set_work_status_locked(
                task,
                "in_progress" if status == "in_progress" else _work_status_for_legacy(status),
                actor="builder.repair_registry",
                reason=f"legacy_status:{status}",
                allow_any=True,
            )
            self._validate(task)
            self._write(state)
            return _clone(task)

    def _read(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"schema": "adaos.builder.repair_state.v1", "tasks": {}}
        value = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(value, Mapping) or not isinstance(value.get("tasks"), Mapping):
            raise ValueError("Builder repair state is corrupt")
        return {"schema": "adaos.builder.repair_state.v1", "tasks": dict(value["tasks"])}

    @staticmethod
    def _normalized_task(task: Mapping[str, Any]) -> dict[str, Any]:
        item = dict(task)
        repair_id = str(item.get("repair_id") or "").strip()
        item.setdefault("work_item_id", repair_id)
        item.setdefault("work_status", _work_status_for_legacy(item.get("status")))
        item.setdefault("revision", 1)
        item.setdefault("ticket_ids", _ticket_ids(item.get("source_refs") or []))
        item.setdefault("package_id", None)
        item.setdefault("timeline", [])
        return item

    @staticmethod
    def _append_work_timeline(
        task: dict[str, Any],
        *,
        event: str,
        actor: str,
        details: Mapping[str, Any] | None = None,
        evidence_refs: Sequence[Mapping[str, Any]] = (),
        recorded_at: str | None = None,
    ) -> None:
        timeline = [dict(item) for item in task.get("timeline") or [] if isinstance(item, Mapping)]
        timeline.append(
            {
                "event": str(event),
                "actor": str(actor),
                "details": dict(details or {}),
                "evidence_refs": [dict(ref) for ref in evidence_refs if isinstance(ref, Mapping)],
                "recorded_at": recorded_at or _now(),
            }
        )
        task["timeline"] = timeline[-200:]

    @classmethod
    def _set_work_status_locked(
        cls,
        task: dict[str, Any],
        status: str,
        *,
        actor: str,
        reason: str = "",
        evidence_refs: Sequence[Mapping[str, Any]] = (),
        allow_any: bool = False,
    ) -> None:
        current = str(task.get("work_status") or _work_status_for_legacy(task.get("status"))).strip()
        target = str(status or "").strip()
        if target not in WORK_ITEM_STATES:
            raise ValueError(f"unsupported Builder work item status: {target}")
        if current == target:
            task["updated_at"] = _now()
            return
        if not allow_any and target not in WORK_ITEM_TRANSITIONS.get(current, set()):
            raise ValueError(f"invalid Builder work item transition: {current} -> {target}")
        task["work_status"] = target
        task["revision"] = int(task.get("revision") or 1) + 1
        task["updated_at"] = _now()
        cls._append_work_timeline(
            task,
            event="status_changed",
            actor=actor,
            details={"from": current, "to": target, "reason": str(reason or "").strip() or None},
            evidence_refs=evidence_refs,
            recorded_at=task["updated_at"],
        )

    def _write(self, state: Mapping[str, Any]) -> None:
        from adaos.services.builder.work_plan_events import notify_work_plan_changed

        atomic_write_json(self.state_path, dict(state))
        notify_work_plan_changed(self.root.parent.parent)

    @staticmethod
    def _merge_refs(current: Sequence[Mapping[str, Any]], incoming: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in [*current, *incoming]:
            item = dict(raw)
            key = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
            if key not in seen:
                seen.add(key)
                out.append(item)
        return out[-100:]

    @staticmethod
    def _validate(task: Mapping[str, Any]) -> None:
        errors = sorted(Draft202012Validator(_schema()).iter_errors(task), key=lambda item: list(item.path))
        if errors:
            raise ValueError(f"invalid Builder repair task: {errors[0].message}")


__all__ = [
    "ACTIVE_WORK_ITEM_STATES",
    "ACTIVE_REPAIR_STATES",
    "BuilderRepairService",
    "REPAIR_TASK_SCHEMA",
    "TASK_EVIDENCE_SIGNAL_MAP",
    "WORK_ITEM_STATES",
    "WORK_ITEM_TRANSITIONS",
]
