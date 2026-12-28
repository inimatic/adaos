"""Publisher-owned iteration drafts, immutable approvals and Builder queue receipts."""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from adaos.domain.artifact_release import canonical_json_bytes
from adaos.services.applications.development_reports import DevelopmentReportStore
from adaos.services.applications.read_observation import observe_read
from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
from adaos.services.applications.store import ApplicationStore
from adaos.services.applications.access_management import ApplicationAccessManagementService
from adaos.services.applications.service import ApplicationService
from adaos.services.artifact_pipeline.candidates import CandidateStore
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.builder import release_basis
from adaos.services.builder import discussion
from adaos.services.builder.ticket_iteration import review_tickets
from adaos.services.builder.work_plan_events import notify_work_plan_changed
from adaos.services.builder.repair import BuilderRepairService, automation_work_status
from adaos.services.development_tickets import MAX_BUILDER_PACKAGE_TARGET_FILES, TERMINAL_TICKET_STATES, DevelopmentTicketService
from adaos.services.runtime_lifecycle import admit_runtime_work


TRACKS = ("development", "maintenance")
LANES = ("backlog", "planned", "queued", "in_progress", "in_verification", "verified")


class PlanRevisionConflict(ValueError):
    pass


class TrialDecisionConflict(ValueError):
    """The reviewed head or the owner's decision has since changed."""


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _draft() -> dict:
    return {"goal": "", "max_tokens": 0, "cards": []}


def _observed_dispatch(iteration, package):
    dispatch = package.get("dispatch") or {}
    receipt = iteration.get("trial_rework") or {}
    if (dispatch.get("reason") == "review_current_trial" and receipt.get("package_id") == package["package_id"]
            and receipt.get("status") in {"requested", "recorded"}):
        return {"status": "waiting", "reason": receipt.get("retry_reason") or
                ("trial_handoff_pending" if receipt["status"] == "requested" else "trial_handoff_complete"),
                "updated_at": receipt.get("recorded_at") or receipt["requested_at"]}
    return dispatch


def _worker_finished_with_failure(item: Mapping[str, Any]) -> bool:
    worker = (item.get("context") or {}).get("automation") or {}
    return bool(item.get("work_status") == "failed" and worker.get("status") == "failed"
                and worker.get("terminal") is True and worker.get("busy") is False
                and worker.get("session_id") and worker.get("task_id"))


def _reviewed_alpha(ticket: Mapping[str, Any]) -> dict | None:
    subject = (ticket.get("metadata") or {}).get("reviewed_alpha")
    keys = ("source_webspace_id", "preview_webspace_id", "scenario_id", "stage", "revision", "ui_digest")
    if not isinstance(subject, Mapping) or not all(isinstance(subject.get(key), str) and subject[key] for key in keys):
        return None
    if not any(ref.get("type") == "builder_alpha_preview" and all(ref.get(key) == subject[key] for key in keys)
               for ref in ticket.get("evidence_refs", ())):
        return None
    return {"id": _digest([subject[key] for key in keys]), **{key: subject[key] for key in ("stage", "revision", "ui_digest")}}


def _public_pointer(project_id: str, channel: str):
    from adaos.apps.bootstrap import get_ctx
    from adaos.services.root.service import RootDeveloperService
    ctx = get_ctx()
    owner = getattr(ctx, "authority_context", None) or ctx
    return RootDeveloperService(ctx=owner).artifact_release_repository(role="hub").get_channel(project_id, channel)


class BuilderWorkPlans:
    def __init__(self, state_dir: Path, publisher_ref: str, *, public_pointer=_public_pointer):
        self.state_dir = Path(state_dir)
        self.publisher_ref = publisher_ref
        self.applications = ApplicationStore(self.state_dir)
        self.tickets = DevelopmentTicketService(self.state_dir)
        self.repairs = BuilderRepairService(self.state_dir)
        self.public_pointer = public_pointer

    def publisher_applications(self, *, offset: int = 0, limit: int | None = None, require_addressed: bool = False):
        page = self.applications.publisher_application_page(self.publisher_ref, offset=offset, limit=limit)
        if page is not None:
            return list(page)
        if require_addressed:
            raise NavigationProjectionUnavailable("registry_profile_unprepared")
        owned = (app for app in self.applications.list_applications() if app.publisher_ref == self.publisher_ref)
        ordered = sorted(owned, key=lambda app: (app.updated_at, app.application_id), reverse=True)
        stop = None if limit is None else offset + limit
        return ordered[offset:stop]

    @observe_read("builder.planning_applications")
    def list_applications(self, *, offset: int = 0, limit: int = 100, require_addressed: bool = False) -> dict:
        """List the publisher's plan targets using only Application definitions."""
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("Invalid work plan page")
        owned = self.publisher_applications(offset=offset, limit=limit + 1, require_addressed=require_addressed)
        rows = [{"application": {"application_id": app.application_id, "legacy_project_id": app.legacy_project_id,
                                 "display": {"title": app.display.get("title") or app.application_id}}}
                for app in owned[:limit]]
        return {"applications": rows, "page": {"offset": offset, "limit": limit, "returned": len(rows),
                                               "has_more": len(owned) > limit}}

    def publisher_application(self, application_id: str):
        app = self.applications.get_application(application_id)
        if app.publisher_ref != self.publisher_ref:
            raise ValueError("only the Application publisher can manage its work plan")
        return app

    def _scope(self, application_id: str, track: str):
        if track not in TRACKS:
            raise ValueError("choose development or maintenance")
        app = self.publisher_application(application_id)
        path = self.state_dir / "builder" / "work_plans" / _digest([app.publisher_ref, app.legacy_project_id]) / f"{track}.json"
        return app, path

    def _read(self, path: Path) -> dict:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        return {"revision": 0, "draft": _draft(), "iterations": [], "receipts": {}}

    def discussion_snapshot(self, application_id: str) -> dict:
        """Same publisher/track revision as the Kanban draft, no extra project store."""
        _, path = self._scope(application_id, "development")
        state = self._read(path)
        return {"revision": state["revision"], "max_tokens": state["draft"]["max_tokens"],
                **discussion.observation(state["draft"])}

    def ticket_iteration_policy(self, project_id: str) -> dict | None:
        applications = [app for app in self.applications.list_source_applications("project", project_id)
                        if app.publisher_ref == self.publisher_ref]
        if len(applications) != 1:
            return None
        application_id = applications[0].application_id
        _, path = self._scope(application_id, "development")
        state = self._read(path)
        return {"application_id": application_id, "revision": state["revision"],
                "enabled": state.get("include_dev_tickets", True)}

    def planned_ticket_ids(self, application_id: str) -> set[str]:
        _, path = self._scope(application_id, "development")
        selected = set()
        for iteration in self._read(path)["iterations"]:
            if iteration["state"] not in {"approved", "queued", "completed"}:
                continue
            if conversation := iteration.get("conversation"):
                if (conversation.get("ticket_items")
                        and conversation["dispatch"]["status"] not in {"awaiting_change", "reconcile_change"}
                        and self._conversation_status(iteration)["status"] not in {"rejected", "superseded"}):
                    selected.update(ticket["item_ref"] for ticket in conversation.get("ticket_items", ()))
            else:
                selected.update(card["ticket_id"] for package in iteration["packages"] for card in package["cards"])
        return selected

    def record_discussion_turn(self, application_id: str, *, expected_revision: int, actor: str,
                               source_id: str, source_packet: dict, delta: list[dict]) -> dict:
        """Persist structured interpretations of a verified author turn, without dispatching work."""
        _, path = self._scope(application_id, "development")
        authorized = discussion.validate_sources(source_packet) | {source_id}
        if not actor.startswith("user:") or not source_id or len(source_id) > 180:
            raise ValueError("A verified discussion author and source are required")
        key = _digest(["discussion", actor, source_id])
        request = _digest(delta)
        with mutation_lock(path.with_suffix(".lock"), timeout_s=30):
            state = self._read(path)
            receipt = state["receipts"].get(key)
            if receipt:
                if receipt["request"] != request or receipt["revision"] != state["revision"]:
                    raise PlanRevisionConflict("The original interpretation has already been recorded; read the current draft")
            elif delta:
                if state["revision"] != expected_revision:
                    raise PlanRevisionConflict("The draft changed while the answer was prepared")
                current = discussion.observation(state["draft"])
                state["draft"]["discussion"] = discussion.apply_delta(current, delta, source_id=source_id,
                    authorized_sources=authorized | set(current["source_message_ids"]))
                state["application_id"] = application_id
                state["revision"] += 1
                state["receipts"][key] = {"action": "discussion", "request": request, "revision": state["revision"],
                                          "actor": actor, "source_message_id": source_id, "recorded_at": _now()}
                atomic_write_json(path, state)
                notify_work_plan_changed(self.state_dir)
            elif state["revision"] != expected_revision:
                raise PlanRevisionConflict("The draft changed while the answer was prepared")
            return {"revision": state["revision"], "max_tokens": state["draft"]["max_tokens"],
                    **discussion.observation(state["draft"])}

    def review_discussion_plan(self, application_id: str, reference: dict) -> dict:
        """Freeze only the selected, agreed scope and exact release basis for review."""
        app, path = self._scope(application_id, "development")
        state = self._read(path)
        current = discussion.observation(state["draft"])
        selected = [item for item in current["items"] if item["state"] == "agreed"]
        if (reference["revision"] != state["revision"] or
                reference["item_refs"] != [item["item_ref"] for item in selected] or
                reference["digest"] != discussion.digest(selected) or
                reference["max_tokens"] != state["draft"]["max_tokens"] or not selected):
            raise PlanRevisionConflict("The scope or budget changed. Review the current draft")
        if len({ref for item in selected for ref in item["source_message_ids"]}) >= 100:
            raise ValueError("Review a smaller iteration to retain every source message")
        # A reviewed plan owns an exact ticket selection. An unrelated new
        # arrival must not change its signed scope during confirmation.
        retained = reference.get("ticket_items", []) if "basis" in reference else None
        tickets = review_tickets(self, app, state, remaining_items=discussion.MAX_ITEMS - len(selected),
                                 retained=retained)
        if retained is not None and tickets != retained:
            raise PlanRevisionConflict("A selected Dev Ticket changed. Review the current draft")
        return {**reference, "items": selected, "basis": self._basis(app, "development"),
                **({"ticket_items": tickets} if tickets else {}),
                "other_draft_tickets": len(state["draft"]["cards"])}

    def reserve_discussion_plan(self, application_id: str, review: dict, *, response_id: str, actor: str,
                                target: str, change_id: str, goal: str, launch: bool) -> dict:
        """Journal the owner's decision before invoking the canonical Change.

        The iteration does not start a second repair worker. Its only executor is
        the addressed Builder Change. An interrupted handoff stays observable.
        """
        app, path = self._scope(application_id, "development")
        iteration_id = "iteration." + _digest([application_id, "discussion", response_id])[:32]
        with mutation_lock(path.parent / "dispatch.lock", timeout_s=30), mutation_lock(path.with_suffix(".lock"), timeout_s=30):
            state = self._read(path)
            existing = next((item for item in state["iterations"] if item["iteration_id"] == iteration_id), None)
            if existing:
                if existing["conversation"]["review_digest"] != _digest(review):
                    raise PlanRevisionConflict("The confirmed iteration cannot change its scope")
                return deepcopy(existing)
            if self.review_discussion_plan(application_id, review) != review:
                raise PlanRevisionConflict("The reviewed release basis changed")
            if any(self._active(item) for item in state["iterations"]):
                raise PlanRevisionConflict("Another iteration owns the development line. The next draft is retained")
            record = {"iteration_id": iteration_id, "approved_revision": state["revision"], "goal": goal[:1000],
                      "basis": review["basis"], "max_tokens": review["max_tokens"], "approved_by": actor,
                      "approved_at": _now(), "packages": [], "state": "approved", "autostart": launch,
                      "conversation": {"target": target, "change_id": change_id, "response_id": response_id,
                                       "review_digest": _digest(review), "items": deepcopy(review["items"]),
                                       **({"ticket_items": deepcopy(review["ticket_items"])} if review.get("ticket_items") else {}),
                                       "dispatch": {"status": "awaiting_change", "updated_at": _now()}}}
            state["application_id"] = application_id
            state["iterations"].append(record)
            state["revision"] += 1
            atomic_write_json(path, state)
            notify_work_plan_changed(self.state_dir)
            return deepcopy(record)

    def record_discussion_dispatch(self, application_id: str, iteration_id: str, status: str, **details):
        """Link a receipt to the one approved iteration, consuming only its reviewed draft items."""
        _, path = self._scope(application_id, "development")
        with mutation_lock(path.with_suffix(".lock"), timeout_s=30):
            state = self._read(path)
            item = next(row for row in state["iterations"] if row["iteration_id"] == iteration_id)
            conversation = item["conversation"]
            if status == "change_recorded":
                if conversation["dispatch"]["status"] not in {"awaiting_change", "reconcile_change"}:
                    return deepcopy(item)
                current = discussion.observation(state["draft"])
                approved = {row["item_ref"]: row for row in conversation["items"]}
                current["items"] = [row for row in current["items"] if approved.get(row["item_ref"]) != row]
                state["draft"]["discussion"] = current
                item["state"] = "queued" if item.get("autostart") else "approved"
            conversation["dispatch"] = {"status": status, **details, "updated_at": _now()}
            state["revision"] += 1
            atomic_write_json(path, state)
            notify_work_plan_changed(self.state_dir)
            return deepcopy(item)

    def _conversation_status(self, iteration):
        """Observe this exact Change, including an older, retained governance record."""
        record = iteration["conversation"]
        kind, _, identity = record["target"].partition(":")
        try:
            from adaos.sdk.core.authoring import development_context
            from .workflow import BuilderWorkflowService
            # Work plans are publisher authority even when their consumer is
            # an isolated Builder Trial. A Trial-local selection failure is
            # not evidence that a superseded Change still owns the line.
            with development_context("builder.work_plan.observe_change"):
                state = BuilderWorkflowService.from_context().lifecycle_state(kind, identity)
            change = state.get("change") or state.get("change_set") or {}
            if (change.get("change_set_id") or change.get("change_id")) != record["change_id"]:
                selected = (state.get("change_portfolio") or {}).get(record["change_id"]) or {}
                change = selected.get("change") or selected.get("change_set") or {}
                if not change:
                    return {"status": "awaiting_change", "exists": False, "dispatch": record["dispatch"]}
                state = selected
            phase = state.get("active_phase")
            return {"status": change.get("status") or "planned", "exists": True, "phase": phase,
                    "dispatch": record["dispatch"],
                    "candidate_id": (state.get("delivery") or {}).get("candidate_id")}
        except (OSError, ValueError, KeyError, RuntimeError):
            return {"status": "observation_unavailable", "dispatch": record["dispatch"]}

    def discussion_iteration(self, application_id: str, change_id: str) -> dict | None:
        """Observe the exact approved iteration, not the next editable draft."""
        _, path = self._scope(application_id, "development")
        return next((deepcopy(row) for row in reversed(self._read(path)["iterations"])
                     if row["state"] != "withdrawn" and row.get("conversation", {}).get("change_id") == change_id), None)

    def restore_discussion_for_implementation(self, application_id: str, *, iteration_id: str,
                                              change_id: str, attempt_id: str, review_digest: str) -> dict:
        """Retain every accepted check before the owner supersedes a failed Prototype Change.

        Existing unrelated draft requirements are never overwritten. Moving
        a check to implementation changes its execution phase, not its text or
        provenance. Starting the new iteration remains a separate decision.
        """
        _, path = self._scope(application_id, "development")
        with mutation_lock(path.parent / "dispatch.lock", timeout_s=30), mutation_lock(path.with_suffix(".lock"), timeout_s=30):
            state = self._read(path)
            item = next((row for row in state["iterations"] if row["iteration_id"] == iteration_id), None)
            record = (item or {}).get("conversation") or {}
            if (record.get("change_id") != change_id or record.get("review_digest") != review_digest
                    or (record.get("dispatch", {}).get("receipt") or {}).get("attempt_id") != attempt_id):
                raise PlanRevisionConflict("The failed iteration no longer matches the reviewed plan")
            current = discussion.observation(state["draft"])
            existing = {row["item_ref"]: row for row in current["items"]}
            restored = [{**row, "lane": "automation"} for row in record["items"]]
            if any(row["item_ref"] in existing and existing[row["item_ref"]] != row for row in restored):
                raise PlanRevisionConflict("The next draft contains revised checks. Review it before replanning")
            additions = [row for row in restored if row["item_ref"] not in existing]
            if additions:
                current["items"] = [*current["items"], *additions]
                if (len(current["items"]) > discussion.MAX_ITEMS or
                        len(json.dumps(current["items"], ensure_ascii=False).encode()) > discussion.MAX_BYTES):
                    raise PlanRevisionConflict("Review a smaller next draft before restoring this iteration")
                current["source_message_ids"] = list(dict.fromkeys([*current["source_message_ids"],
                    *(source for row in restored for source in row["source_message_ids"])]))[-100:]
                state["draft"]["discussion"] = current
                if not state["draft"]["max_tokens"]:
                    state["draft"]["max_tokens"] = item["max_tokens"]
                state["revision"] += 1
                atomic_write_json(path, state)
                notify_work_plan_changed(self.state_dir)
            return {"revision": state["revision"], "restored": len(restored)}

    def _ticket(self, app, ticket_id: str, *, resolve_target: bool = True) -> dict:
        scope = self.tickets.planning_scope(ticket_id, resolve_target=resolve_target)
        if scope["project_id"] not in {app.legacy_project_id, app.application_id} or scope["terminal"]:
            raise ValueError("the plan requires an open Dev Ticket for this Application")
        return scope

    def _basis(self, app, track: str) -> dict:
        if track == "development":
            basis = release_basis.capture(self.state_dir, app.legacy_project_id)
            return {"ref": basis["ref"], "digest": basis["digest"]}
        if app.visibility != "public":
            raise ValueError("maintenance requires a public supported Stable")
        pointer = self.public_pointer(app.legacy_project_id, "stable")
        stable = getattr(pointer, "release_digest", None)
        if not stable:
            raise ValueError("maintenance requires a public supported Stable")
        try:
            release = self.applications.get_release(app.application_id, stable)
        except FileNotFoundError as exc:
            raise ValueError("Refresh the supported public Stable before qualifying a maintenance case") from exc
        if release.publisher_ref != self.publisher_ref or release.project_release.project_id != app.legacy_project_id:
            raise ValueError("supported Stable belongs to another publisher or project")
        return {"release_digest": stable, "version": release.project_release.version, "source": release.project_release.source_ref.to_dict()}

    def _approval(self, app, track, draft, revision, actor):
        if not draft["cards"] or not draft["goal"] or not draft["max_tokens"]:
            raise ValueError("review a goal, at least one ticket and a token budget before approval")
        basis = self._basis(app, track)
        groups = []
        preconditions = {}
        files, refs, checks = set(), set(), set()
        for card in draft["cards"]:
            scope = self._ticket(app, card["ticket_id"])
            qualification = scope["qualification"]
            if not qualification["ready"]:
                missing = ", ".join(qualification["envelope_errors"] or qualification["missing_fields"])
                raise ValueError(f"Qualify {card['ticket_id']} before approval: {missing}")
            if card.get("report_id"):
                card = {**card, "outcome": qualification["acceptance_checks"][0]}
            if track == "maintenance":
                decision = card["maintenance_decision"]
                if decision["release_digest"] != basis["release_digest"]:
                    raise ValueError("supported Stable changed. Review reproduction on the new release")
                ticket = self.tickets.get_ticket(card["ticket_id"])
                case = self._reproductions(ticket or {}, basis["release_digest"]).get(decision["reproduction_ref"])
                if not case or (case.get("check_id") or case["id"]) != decision["check_id"]:
                    raise ValueError(f"Review critical impact and reproduction on the supported Stable for {card['ticket_id']}")
            for entry in qualification["source_preconditions"]:
                if preconditions.setdefault(entry["path"], entry) != entry:
                    raise ValueError(f"Tickets use different source revisions of {entry['path']}. Requalify them before approval")
            target = [scope["target"]["object_type"], scope["target"]["object_id"]]
            card_files = set(qualification["target_files"])
            card_refs = set(qualification["target_refs"])
            card_checks = {card["outcome"], *qualification["acceptance_checks"]}
            if len(card_files) > MAX_BUILDER_PACKAGE_TARGET_FILES or len(card_refs) > 20 or len(card_checks) > 24:
                raise ValueError(f"Split {card['ticket_id']} into independently verifiable tickets before approval")
            if (not groups or groups[-1]["target"] != target or len(groups[-1]["cards"]) >= 12
                    or len(files | card_files) > MAX_BUILDER_PACKAGE_TARGET_FILES
                    or len(refs | card_refs) > 20 or len(checks | card_checks) > 24):
                groups.append({"target": target, "cards": []})
                files, refs, checks = set(), set(), set()
            files.update(card_files)
            refs.update(card_refs)
            checks.update(card_checks)
            groups[-1]["cards"].append({**card, "scope_digest": _digest(scope), "checks": qualification["acceptance_checks"]})
        if draft["max_tokens"] < len(groups):
            raise ValueError("budget must cover every planned package")
        iteration_id = "iteration." + _digest([app.application_id, track, revision])[:32]
        share, extra = divmod(draft["max_tokens"], len(groups))
        packages = []
        for index, group in enumerate(groups):
            packages.append({"key": f"{iteration_id}.{index}", **group,
                             "max_tokens": share + int(index < extra), "package_id": None})
        return {"iteration_id": iteration_id, "approved_revision": revision, "goal": draft["goal"], "basis": basis,
                "max_tokens": draft["max_tokens"], "approved_by": actor, "approved_at": _now(), "packages": packages, "state": "approved"}

    def _admit_card(self, app, track, data, actor, *, report_id=None):
        scope = self._ticket(app, data["ticket_id"], resolve_target=False)
        outcome = str(data.get("outcome") or "").strip()
        if (not outcome and not report_id) or len(outcome) > 500:
            raise ValueError("give this ticket a verifiable outcome of at most 500 characters")
        card = {"ticket_id": scope["ticket_id"], "outcome": outcome}
        if report_id:
            card["report_id"] = report_id
        if track == "maintenance":
            ticket = self.tickets.get_ticket(scope["ticket_id"])
            stable = self._basis(app, track)["release_digest"]
            evidence = str(data.get("reproduction_ref") or "")
            repro = self._reproductions(ticket, stable).get(evidence)
            if data.get("release_digest") != stable or not repro:
                raise ValueError("maintenance requires critical impact and ticket reproduction evidence on the current supported Stable")
            card["maintenance_decision"] = {"release_digest": stable, "reproduction_ref": evidence, "qualified_by": actor,
                                            "check_id": str(repro.get("check_id") or evidence)}
        return card

    @staticmethod
    def _reproductions(ticket, digest):
        if ticket.get("severity") != "critical" or not digest:
            return {}
        cases = {}
        ambiguous = set()
        for ref in [*(ticket.get("evidence_refs") or []), *(ticket.get("artifact_refs") or [])]:
            if ref.get("type") != "reproduction" or ref.get("release_digest") != digest:
                continue
            case_id = ref.get("id")
            check_id = ref.get("check_id") or case_id
            if not isinstance(case_id, str) or not case_id.strip() or not isinstance(check_id, str) or not check_id.strip():
                continue
            previous = cases.get(case_id)
            if previous and (previous.get("check_id") or case_id) != check_id:
                ambiguous.add(case_id)
            cases[case_id] = ref
        return {key: value for key, value in cases.items() if key not in ambiguous}

    def _edit(self, app, track, draft, action, data, actor, *, report_id=None):
        if action == "configure":
            goal = str(data.get("goal") or "").strip()
            tokens = data.get("max_tokens")
            if not 1 <= len(goal) <= 1000 or type(tokens) is not int or tokens < 1:
                raise ValueError("set a goal and a positive integer token budget")
            draft.update(goal=goal, max_tokens=tokens)
            return
        cards = draft["cards"]
        ticket_id = str(data.get("ticket_id") or "")
        current = next((card for card in cards if card["ticket_id"] == ticket_id), None)
        if action == "add":
            if current or len(cards) >= 50:
                raise ValueError("the draft already contains this ticket or has reached 50 cards")
            if not ticket_id:
                raise ValueError("choose a Dev Ticket to add")
            card = self._admit_card(app, track, data, actor, report_id=report_id)
        else:
            if current is None:
                raise ValueError("ticket is outside this draft")
            cards.remove(current)
            if action == "remove":
                return
            card = current
        before = data.get("before_ticket_id")
        if before is None:
            cards.append(card)
            return
        for index, target in enumerate(cards):
            if target["ticket_id"] == before:
                cards.insert(index, card)
                return
        raise ValueError("destination card changed. Refresh the draft and move again")

    def _enqueue(self, app, track, path, state, iteration, actor):
        if iteration["state"] == "queued":
            return
        if self._basis(app, track) != iteration["basis"]:
            raise ValueError("source basis changed. Review a new iteration")
        if track == "maintenance":
            # The normal package writer targets DEV. Dispatch can only use the
            # checkout of the exact supported source once that writer is bound.
            raise ValueError("maintenance dispatch requires a writer bound to the approved Stable source receipt")
        for package in iteration["packages"]:
            if package["package_id"]:
                continue
            ticket_ids = [card["ticket_id"] for card in package["cards"]]
            for card in package["cards"]:
                if _digest(self._ticket(app, card["ticket_id"])) != card["scope_digest"]:
                    raise ValueError(f"Qualification changed on {card['ticket_id']}. Review a new iteration")
            prepared = self.tickets.plan_builder_package(
                ticket_ids, actor=actor, repair_service=self.repairs, idempotency_key=package["key"],
                execution_budget={"schema": "adaos.builder.execution_budget.v1", "source": "publisher_iteration",
                                  "max_tokens": package["max_tokens"], "token_budget_metric": "fresh_plus_output"},
                work_plan={"iteration_id": iteration["iteration_id"], "application_id": app.application_id,
                           "track": track, "basis": iteration["basis"], "goal": iteration["goal"],
                           "outcomes": {card["ticket_id"]: card["outcome"] for card in package["cards"]},
                           **({"reviewed_trial_repair": iteration["reviewed_trial_repair"]}
                              if iteration.get("reviewed_trial_repair") else {})},
            )
            if not prepared["ready"]:
                raise ValueError(f"Builder package needs attention: {prepared['status']}")
            package["package_id"] = prepared["package_id"]
            # Persist every acknowledgement. The same package key recovers an
            # interruption between Builder registration and this write.
            atomic_write_json(path, state)
        iteration["state"] = "queued"

    def _active(self, iteration):
        if iteration["state"] == "withdrawn":
            return False
        if iteration.get("conversation"):
            return self._conversation_status(iteration)["status"] not in {"published", "rejected", "superseded", "completed"}
        if iteration["state"] != "queued":
            return True
        for package in iteration["packages"]:
            items = self.repairs.list(package_id=package["package_id"])
            if any(item["context"].get("returned_iteration_id") == iteration["iteration_id"] for item in items):
                # The repair registry committed before the board write. The
                # same return command can finish restoring the original draft.
                return True
            if not items:
                return True
            for item in items:
                if item["work_status"] in {"completed", "superseded"}:
                    continue
                if not _worker_finished_with_failure(item):
                    return True
                worker = self._package_worker(package, item)
                if worker and (worker.get("permission_ticket_id") or
                               worker.get("model_free_recheck") and automation_work_status(worker) != "failed"):
                    return True
        return False

    def _approval_trial_predecessor(self, app, track, iterations):
        """One queued repair may be prepared while its exact Trial is reviewed.

        A conversational iteration remains the current writer until its owner
        records a review verdict. It must not prevent reviewing the *next*
        ticket plan. Bind that plan to the actual candidate; dispatch remains
        serialized and cannot start it without the addressed handoff.
        """
        active = [item for item in iterations if self._active(item)]
        if not active:
            return None
        if track == "development" and len(active) == 1 and active[0].get("conversation"):
            previous = active[0]
            observation = self._conversation_status(previous)
            candidate_id = observation.get("candidate_id")
            if observation.get("status") == "trial" and candidate_id:
                from adaos.services.component_updates import ComponentUpdateService

                review = ComponentUpdateService(self.state_dir).trial_review_for_candidate(candidate_id)
                conversation = previous["conversation"]
                ref = (review or {}).get("candidate_ref") or {}
                if (
                    review and review.get("application_id") == app.application_id
                    and review.get("change_set_id") == conversation["change_id"]
                    and ":".join(review.get("workflow_component") or ()) == conversation["target"]
                    and ref.get("candidate_id") == candidate_id
                    and ref.get("package_digest") and ref.get("release_digest")
                    and review.get("notice_id")
                ):
                    return {
                        "iteration_id": previous["iteration_id"],
                        "change_id": conversation["change_id"],
                        "subject": {"notice_id": review["notice_id"], "candidate_id": candidate_id,
                                    "package_digest": ref["package_digest"]},
                        "release_digest": ref["release_digest"],
                    }
        raise ValueError("this track already has an approved iteration. Edit the next draft or withdraw the unqueued approval")

    def _recorded_trial_repair(self, iterations, ticket_ids, basis):
        """Retain the reviewed implementation intent on an explicitly replanned repair.

        The original handoff may already have detached the rejected Trial.
        Only an iteration with its recorded exact successor basis and the same
        reviewed ticket set can carry that implementation repair forward.
        """
        for previous in reversed(iterations):
            rework = previous.get("trial_rework") or {}
            origin = previous.get("reviewed_trial_repair") or previous.get("review_predecessor")
            if (
                origin and rework.get("status") == "recorded"
                and rework.get("successor_basis") == basis
                and set(rework.get("ticket_ids") or ()) == set(ticket_ids)
            ):
                return origin
        return None

    def _package_worker(self, package, item):
        from .automation import observe_planned_task
        return observe_planned_task(self.state_dir, package["target"], package["package_id"],
                                    item["context"].get("automation") or {})

    def _return_to_draft(self, iteration, draft, actor):
        if iteration["state"] != "queued":
            raise ValueError("Select an unstarted queued iteration to return to the draft")
        if (iteration.get("trial_rework") or {}).get("status") == "requested":
            raise ValueError("The Trial decision is being recorded for this iteration")
        restored = []
        for package in iteration["packages"]:
            dispatch = package.get("dispatch") or {}
            unstarted = dispatch.get("status") in {None, "waiting"} or (
                dispatch.get("status") == "input_required" and dispatch.get("reason") == "review_changed_iteration_inputs"
            )
            if not unstarted:
                raise ValueError("Builder may have started this package. Reconcile its original operation first")
            restored.extend({key: card[key] for key in ("ticket_id", "outcome", "maintenance_decision", "report_id") if key in card}
                            for card in package["cards"])
        if len(restored) + len(draft["cards"]) > 50:
            raise ValueError("Make room in the current draft before returning its queued tickets")
        self.repairs.retire_unstarted_iteration(iteration["iteration_id"],
                                                [pkg["package_id"] for pkg in iteration["packages"]], actor=actor)
        if not draft["goal"] and not draft["max_tokens"]:
            draft.update(goal=iteration["goal"], max_tokens=iteration["max_tokens"])
        draft["cards"] = restored + draft["cards"]
        iteration.update(state="withdrawn", returned_to_draft_at=_now())

    def _bind_support(self, app, path, state, iteration):
        if iteration.get("ticket_binding") == "pending":
            self.tickets.bind_support_iteration(app.legacy_project_id, iteration)
            iteration["ticket_binding"] = "bound"
            atomic_write_json(path, state)

    def _verify_obligation(self, app, track, data, actor):
        ticket = self.tickets.get_ticket(str(data.get("ticket_id") or ""))
        obligation = (ticket or {}).get("release_obligations", {}).get(track)
        if not obligation or self.tickets.planning_scope(ticket["ticket_id"], resolve_target=False)["project_id"] not in {app.application_id, app.legacy_project_id}:
            raise ValueError("select a verification obligation on this Application and track")
        digest, report_digest = data.get("release_digest"), data.get("report_digest")
        revision = data.get("expected_ticket_revision")
        if not isinstance(digest, str) or not isinstance(report_digest, str) or type(revision) is not int or revision < 1:
            raise ValueError("review the ticket revision, exact release and its verification report")
        recorded = obligation.get("evidence") or {}
        if obligation["status"] == "verified" and recorded.get("release_digest") == digest and recorded.get("report_digest") == report_digest:
            return
        channel = "stable" if track == "maintenance" else "prerelease"
        release = self.applications.get_release(app.application_id, digest)
        if release.publisher_ref != self.publisher_ref or self.public_pointer(app.legacy_project_id, channel).release_digest != digest:
            raise ValueError("select the current release on the reviewed public channel")
        candidate = CandidateStore(self.state_dir / "artifact_pipeline" / "candidates").load(release.accepted_candidate_id)
        if (candidate.project_id != app.legacy_project_id or candidate.release_digest != digest or candidate.status != "accepted"
                or candidate.source_ref != release.project_release.source_ref):
            raise ValueError("the release requires its exact accepted Candidate and source")
        basis = obligation["basis"]
        if track == "maintenance" and (digest == basis["base"]["release_digest"] or candidate.base_release_digest != basis["base"]["release_digest"]
                                       or candidate.base_source_ref.to_dict() != basis["base"]["source"]):
            raise ValueError("the maintenance fix must descend from the qualified Stable")
        reports = ApplicationAccessManagementService(ApplicationService(self.applications))
        report = reports.read_verification_report(app.application_id, digest, "publication", report_digest)
        if (report.overall != "passed" or report.source_commit != candidate.source_ref.revision
                or report.permission_profile_digest != release.permission_profile.digest
                or not any(check.check_id == basis["check_id"] and check.result == "passed" and check.evidence for check in report.checks)):
            raise ValueError("run the ticket's exact acceptance check on this release and attach its passed verification report")
        evidence = {"release_digest": digest, "version": release.project_release.version, "candidate_id": candidate.candidate_id,
                    "report_digest": report_digest, "check_id": basis["check_id"], "source_commit": report.source_commit}
        self.tickets.record_track_verification(ticket["ticket_id"], track, evidence=evidence, actor=actor, expected_revision=revision)

    def command(self, application_id: str, track: str, *, action: str, expected_revision: int,
                idempotency_key: str, actor: str, data: Mapping[str, Any]) -> dict:
        app, path = self._scope(application_id, track)
        if not actor or not idempotency_key or len(idempotency_key) > 200 or type(expected_revision) is not int:
            raise ValueError("plan command requires actor, bounded command key and reviewed revision")
        request = _digest([action, expected_revision, dict(data)])
        key = _digest([actor, idempotency_key])
        dispatch_lock = mutation_lock(path.parent / "dispatch.lock", timeout_s=30) if action == "return_to_draft" else nullcontext()
        with dispatch_lock, mutation_lock(path.with_suffix(".lock"), timeout_s=30):
            state = self._read(path)
            state["application_id"] = application_id
            for existing in state["iterations"]:
                self._bind_support(app, path, state, existing)
            receipt = state["receipts"].get(key)
            if receipt:
                if receipt["request"] != request:
                    raise ValueError("plan command key was reused for a different request")
                return deepcopy(receipt)
            if state["revision"] != expected_revision:
                raise PlanRevisionConflict(f"Plan changed from revision {expected_revision} to {state['revision']}. Refresh the board")
            iteration = None
            if action in {"add", "add_review_findings"}:
                additions = [data]
                reports = {}
                if action == "add" and "ticket_ids" in data:
                    ids = data["ticket_ids"]
                    if (track != "development" or data.keys() - {"ticket_ids", "before_ticket_id"}
                            or not isinstance(ids, list) or not 1 <= len(ids) <= 50
                            or not all(isinstance(item, str) and 1 <= len(item) <= 180 for item in ids)
                            or len(ids) != len(set(ids))):
                        raise ValueError("Choose up to fifty distinct accepted report tickets for the development draft")
                    store = DevelopmentReportStore(self.state_dir, subnet_ref=self.publisher_ref)
                    reports = store.accepted_ticket_reports(application_id, ids)
                    additions = [{"ticket_id": ticket_id} for ticket_id in ids]
                if action == "add_review_findings":
                    additions = data.get("findings")
                    if not isinstance(additions, list) or not 1 <= len(additions) <= 50 or not data.get("review_ref"):
                        raise ValueError("Choose up to fifty findings from one Alpha review")
                active_tickets = {card["ticket_id"] for item in state["iterations"] if self._active(item)
                                  for package in item["packages"] for card in package["cards"]}
                for finding in additions:
                    if not isinstance(finding, Mapping) or not finding.get("ticket_id"):
                        raise ValueError("Choose the Dev Ticket for each finding")
                    if finding["ticket_id"] in active_tickets:
                        raise ValueError("this ticket already belongs to the active iteration on this track")
                    if action == "add_review_findings":
                        reviewed = _reviewed_alpha(self.tickets.get_ticket(finding["ticket_id"]) or {})
                        if not reviewed or reviewed["id"] != data["review_ref"]:
                            raise ValueError("Select findings from the same reviewed Alpha edition")
                    self._edit(app, track, state["draft"], "add", {**finding, "before_ticket_id": data.get("before_ticket_id")},
                               actor, report_id=reports.get(finding["ticket_id"]))
            elif action == "configure_ticket_work":
                if track != "development" or data.keys() != {"enabled"} or type(data["enabled"]) is not bool:
                    raise ValueError("Choose whether the development track includes Dev Tickets")
                state["include_dev_tickets"] = data["enabled"]
            elif action in {"configure", "remove", "move"}:
                self._edit(app, track, state["draft"], action, data, actor)
            elif action == "review_discussion":
                if track != "development" or data.get("state") not in discussion.STATES:
                    raise ValueError("Review an author requirement in the development draft")
                current = discussion.observation(state["draft"])
                item = next((row for row in current["items"] if row["item_ref"] == data.get("item_ref")), None)
                if item is None:
                    raise PlanRevisionConflict("This discussion item is no longer in the draft")
                item["state"] = data["state"]
                state["draft"]["discussion"] = current
            elif action == "approve":
                trial_predecessor = self._approval_trial_predecessor(app, track, state["iterations"])
                draft = state["draft"]
                selected = data.get("ticket_ids")
                if selected is None:
                    selected = [card["ticket_id"] for card in draft["cards"]]
                if not isinstance(selected, list) or not all(isinstance(key, str) for key in selected):
                    raise ValueError("approval requires a list of draft ticket IDs")
                chosen = set(selected)
                approved_cards = [card for card in draft["cards"] if card["ticket_id"] in chosen]
                if not chosen or len(approved_cards) != len(selected):
                    raise ValueError("select distinct tickets already in the reviewed draft")
                iteration = self._approval(app, track, {**draft, "cards": approved_cards}, expected_revision, actor)
                if trial_predecessor:
                    iteration["review_predecessor"] = trial_predecessor
                    iteration["reviewed_trial_repair"] = trial_predecessor
                elif track == "development":
                    origin = self._recorded_trial_repair(state["iterations"], selected, iteration["basis"])
                    if origin:
                        iteration["reviewed_trial_repair"] = origin
                if track == "maintenance":
                    iteration["ticket_binding"] = "pending"
                state["iterations"].append(iteration)
                state["draft"] = {**_draft(), "cards": [card for card in draft["cards"] if card["ticket_id"] not in chosen],
                                  **({"discussion": draft["discussion"]} if "discussion" in draft else {})}
            elif action == "verify_obligation":
                self._verify_obligation(app, track, data, actor)
            elif action in {"enqueue", "withdraw", "return_to_draft"}:
                iteration = next((row for row in state["iterations"] if row["iteration_id"] == data.get("iteration_id")), None)
                if iteration is None:
                    raise ValueError("select an approved iteration on this track")
                if iteration.get("conversation"):
                    raise ValueError("This iteration follows its addressed Builder Change; review or continue it in Builder")
                if action == "return_to_draft":
                    self._return_to_draft(iteration, state["draft"], actor)
                elif action == "withdraw":
                    if iteration["state"] != "approved" or any(pkg["package_id"] or self.repairs.list(
                        package_id="bpackage." + hashlib.sha256(pkg["key"].encode()).hexdigest()
                    ) for pkg in iteration["packages"]):
                        raise ValueError("withdrawal requires an approved iteration without dispatched packages")
                    iteration["state"] = "withdrawn"
                else:
                    if iteration["state"] == "withdrawn":
                        raise ValueError("iteration approval was withdrawn")
                    if "autostart" in data and type(data["autostart"]) is not bool:
                        raise ValueError("autostart must be an explicit boolean")
                    self._enqueue(app, track, path, state, iteration, actor)
                    if data.get("autostart"):
                        iteration["autostart"] = True
                        iteration["enqueued_by"] = actor
            else:
                raise ValueError("unknown plan command")
            state["revision"] += 1
            receipt = {"request": request, "action": action, "revision": state["revision"],
                       "iteration_id": iteration["iteration_id"] if iteration else None, "recorded_at": _now()}
            state["receipts"][key] = receipt
            atomic_write_json(path, state)
            if iteration:
                self._bind_support(app, path, state, iteration)
            notify_work_plan_changed(self.state_dir)
            return deepcopy(receipt)

    def dispatch_next(self, application_id: str, track: str, automation) -> dict | None:
        """Claim at most one source writer and reconcile its observable Builder acknowledgement."""
        app, path = self._scope(application_id, track)
        with mutation_lock(path.parent / "dispatch.lock", timeout_s=30):
            with mutation_lock(path.with_suffix(".lock"), timeout_s=30):
                state = self._read(path)
                pending_rework = next((row for row in state["iterations"]
                                       if (row.get("trial_rework") or {}).get("status") == "requested"), None)
                selections = [(iteration, package) for iteration in state["iterations"]
                              if iteration.get("autostart") and iteration["state"] == "queued"
                              for package in iteration["packages"]]
            if pending_rework:
                # The owner's persisted decision can outlive either process.
                return self._finish_trial_rework(path, pending_rework, automation)
            for iteration, package in selections:
                pid = package["package_id"]
                item = next(iter(self.repairs.list(package_id=pid)), None)
                if item and (item["work_status"] in {"completed", "superseded"} or _worker_finished_with_failure(item)):
                    continue
                if item is None:
                    return self._dispatch_status(path, pid, "input_required", reason="missing_builder_work_item")
                with admit_runtime_work("builder.work_plan", pid) as admitted:
                    if not admitted:
                        return None
                    return self._dispatch_package(app, track, path, iteration, package, item, automation)
        return None

    def resume_core_package(self, plan, package_id, *, task_id, actor, webspace_id, automation):
        """Resume the owner's exact queued package after its verified Core dependency."""
        app, path = self._scope(plan["application_id"], plan["track"])
        if plan["track"] != "development":
            raise ValueError("This continuation requires the development writer")
        with mutation_lock(path.parent / "dispatch.lock", timeout_s=30):
            state = self._read(path)
            row = next((item for item in state["iterations"] if item["iteration_id"] == plan["iteration_id"]), None)
            package = next((p for p in (row or {}).get("packages", []) if p["package_id"] == package_id), None)
            if not package or row["state"] != "queued":
                return {"ok": True, "started": False, "status": "iteration_no_longer_queued"}
            kind, identity = package["target"]
            session = automation.get_session(kind, identity) or {}
            if ((session.get("links") or {}).get("builder_package_id") != package_id
                    or session.get("current_task_id") != task_id or session.get("status") != "waiting_for_core"):
                return {"ok": True, "started": False, "status": "continuation_no_longer_current"}
            rework = row.get("trial_rework") or {}
            basis = rework.get("successor_basis") if rework.get("status") == "recorded" else None
            if self._basis(app, "development") != (basis or row["basis"]) or any(
                _digest(self._ticket(app, card["ticket_id"])) != card["scope_digest"] for card in package["cards"]
            ):
                return {"ok": True, "started": False, **self._dispatch_status(path, package_id, "input_required",
                        reason="review_changed_iteration_inputs", next_action="return_to_draft")}
            with admit_runtime_work("builder.work_plan", package_id) as admitted:
                if not admitted:
                    return {"ok": True, "started": False, "status": "draining"}
                return self.tickets.start_autonomous_package(
                    package_id, actor=actor, webspace_id=webspace_id, repair_service=self.repairs,
                    automation_service=automation, confirmed_technical_application_id=app.legacy_project_id,
                    _queued_iteration=row["iteration_id"])

    def _dispatch_status(self, path, pid, status, **details):
        with mutation_lock(path.with_suffix(".lock"), timeout_s=30):
            state = self._read(path)
            package = next(pkg for row in state["iterations"] for pkg in row["packages"] if pkg["package_id"] == pid)
            value = {"status": status, **details}
            existing = package.get("dispatch") or {}
            if {k: v for k, v in existing.items() if k != "updated_at"} != value:
                package["dispatch"] = {**value, "updated_at": _now()}
                atomic_write_json(path, state)
                notify_work_plan_changed(self.state_dir)
            return package["dispatch"]

    def _failed_predecessor(self, item, session, head):
        if head.get("change_set_status") != "blocked":
            return None
        links = session.get("links") or {}
        previous_id = links.get("builder_package_id")
        if not previous_id or previous_id == item["package_id"]:
            return None
        matches = self.repairs.list(project_id=item["project_id"], package_id=previous_id)
        if len(matches) != 1 or not _worker_finished_with_failure(matches[0]):
            return None
        previous = matches[0]
        prior = previous["context"]["package"]
        successor = item["context"]["package"]
        plan = prior.get("work_plan") or {}
        new_plan = successor["work_plan"]
        old_ids, new_ids = previous["ticket_ids"], item["ticket_ids"]
        if (not old_ids or old_ids[0] != new_ids[0] or not set(old_ids).issubset(new_ids)
                or prior["target"] != successor["target"] or not plan.get("iteration_id")
                or plan["iteration_id"] == new_plan["iteration_id"]
                or any(plan.get(key) != new_plan[key] for key in ("track", "application_id", "basis"))
                or any(not (plan.get("outcomes") or {}).get(tid) or
                       plan["outcomes"][tid] != new_plan["outcomes"].get(tid) for tid in old_ids)):
            return None
        worker = previous["context"]["automation"]
        if (previous["repair_id"] != links.get("builder_repair_id") or links.get("development_ticket_id") != old_ids[0]
                or worker["session_id"] != session.get("session_id") or worker["task_id"] != session.get("current_task_id")
                or worker.get("change_set_id") != head["change_set_id"] or session.get("status") != "failed"):
            return None
        return previous

    def _current_trial_review(self, app, head, session):
        target = head.get("review_trial")
        if (not target or session.get("status") != "completed" or head.get("change_set_status") != "trial"
                or (session.get("canonical_change_id") or session.get("change_set_id")) != head["change_set_id"]):
            return None
        from .automation import BuilderAutomationService
        ready = (session.get("completion_readiness") or {}).get("aprobation") or {}
        trial = ready.get("trial") or {}
        activated = (ready.get("activation") or {}).get("candidate_ref") or {}
        if (trial.get("status") != "trial" or trial.get("decision") or not trial.get("version")
                or not ready.get("webspace_id") or not BuilderAutomationService._aprobation_trial_ready(ready)):
            from adaos.services.component_updates import ComponentUpdateService
            review = ComponentUpdateService(self.state_dir).trial_review_for_candidate(target.get("candidate_id"))
            if (review and review.get("workflow_component") == [session.get("object_type"), session.get("object_id")]
                    and review.get("change_set_id") == head["change_set_id"]
                    and review.get("application_id") == app.application_id and review.get("candidate_ref") == target):
                return {**target, "notice_id": review["notice_id"], "version": review["version"],
                        "webspace_id": review["target"]["webspace_id"]}
            return None
        for field, stamp in (("candidate_id", "candidate_id"), ("package_digest", "candidate_digest"), ("release_digest", "release_digest")):
            if not target.get(field) or not target[field] == activated.get(field) == trial.get(stamp):
                return None
        review = {**target, "version": trial["version"], "webspace_id": ready["webspace_id"]}
        scenario = ((ready.get("activation") or {}).get("target") or {}).get("scenario_id")
        if scenario:
            from adaos.services.component_updates import _notice_id
            review["notice_id"] = _notice_id("scenario", scenario, target["candidate_id"])
        ticket_id = (session.get("links") or {}).get("development_ticket_id")
        if ticket_id:
            ticket = self.tickets.get_ticket(ticket_id)
            if ticket:
                scope = self.tickets.planning_scope_for_ticket(ticket, resolve_target=False)
                # Legacy component tickets keep the worker receipt instead of a Project field.
                component = f"{session.get('object_type')}:{session.get('object_id')}"
                owns_task = (not scope["project_id"] and session.get("project_ref") == f"project:{app.legacy_project_id}"
                             and (ticket.get("target_scope") or {}).get("component_ref") == component
                             and any(ref.get("type") == "skill_factory_task" and ref.get("id") == session.get("current_task_id")
                                     for ref in ticket.get("evidence_refs", ()) if ref.get("id")))
                if scope["project_id"] in {app.application_id, app.legacy_project_id} or owns_task:
                    review["ticket_id"] = ticket_id
        return review

    def request_trial_changes(self, application_id, track, *, iteration_id, notice_id, candidate_id,
                              package_digest, expected_revision, actor):
        """Bind the owner's verdict to the immutable iteration they inspected on the board."""
        from adaos.services.component_updates import ComponentUpdateService
        _, path = self._scope(application_id, track)
        with mutation_lock(path.parent / "dispatch.lock", timeout_s=30):
            subject = {"notice_id": notice_id, "candidate_id": candidate_id, "package_digest": package_digest}
            with mutation_lock(path.with_suffix(".lock"), timeout_s=30):
                state = self._read(path)
                iteration = next((row for row in state["iterations"] if row["iteration_id"] == iteration_id), None)
                if not iteration:
                    raise ValueError("The reviewed iteration is unavailable")
                receipt = iteration.get("trial_rework")
                if receipt:
                    if receipt["subject"] != subject or receipt["actor"] != actor:
                        raise ValueError("The iteration already records a different Trial decision")
                    return receipt
                else:
                    if iteration["state"] != "queued" or state["revision"] != expected_revision:
                        raise PlanRevisionConflict("The plan changed. Review the current iteration")
                    review = ComponentUpdateService(self.state_dir).trial_review(notice_id)
                    if not review or review["application_id"] != application_id or any(
                        review["candidate_ref"][key] != subject[key] for key in ("candidate_id", "package_digest")
                    ):
                        raise ValueError("This Trial is no longer awaiting review")
                    if review.get("reviewer_ref") and review["reviewer_ref"] != actor:
                        raise TrialDecisionConflict("This Trial is addressed to its publisher")
                    predecessor = iteration.get("review_predecessor") or {}
                    if predecessor and (
                        predecessor["subject"] != subject
                        or predecessor["change_id"] != review["change_set_id"]
                        or predecessor["release_digest"] != review["candidate_ref"]["release_digest"]
                    ):
                        raise PlanRevisionConflict("The reviewed predecessor Trial changed. Review the next plan again")
                    package = next((p for p in iteration["packages"] if
                        (p.get("dispatch") or {}).get("reason") == "review_current_trial"
                        and p["dispatch"].get("change_id") == review["change_set_id"]
                        and all((p["dispatch"].get("review") or {}).get(k) == v for k, v in review["candidate_ref"].items())), None)
                    if not package:
                        # Explicitly queued manual iterations have no auto-dispatch observation yet.
                        origin = review.get("source_component")
                        targets = review.get("rework_targets", ()) if review.get("source_operation_id") else ()
                        package = next((p for p in iteration["packages"] if not p.get("dispatch")
                                        and (p["target"] == origin or ":".join(p["target"]) in targets)), None)
                        if not package or track != "development":
                            raise ValueError("The chosen iteration does not follow this Trial")
                    iteration["trial_rework"] = {
                        "subject": subject, "iteration_id": iteration_id, "status": "requested", "actor": actor,
                        "requested_at": _now(), "change_id": review["change_set_id"], "package_id": package["package_id"],
                        "ticket_ids": [card["ticket_id"] for card in package["cards"]],
                    }
                    if review.get("workflow_component"):
                        iteration["trial_rework"]["workflow_component"] = review["workflow_component"]
                    elif review.get("source_operation_id"):
                        iteration["trial_rework"]["source_operation_id"] = review["source_operation_id"]
                    state["revision"] += 1
                    atomic_write_json(path, state)
        notify_work_plan_changed(self.state_dir)
        return iteration["trial_rework"]

    def _finish_trial_rework(self, path, iteration, automation):
        receipt = iteration["trial_rework"]
        with admit_runtime_work("builder.trial_rework", iteration["iteration_id"]) as admitted:
            if not admitted:
                notify_work_plan_changed(self.state_dir)
                return receipt
            return self._record_trial_handoff(path, iteration, automation)

    def _record_trial_handoff(self, path, iteration, automation):
        receipt = iteration["trial_rework"]
        package = next(p for p in iteration["packages"] if p["package_id"] == receipt["package_id"])
        kind, identifier = receipt.get("workflow_component") or package["target"]
        subject = receipt["subject"]
        try:
            if receipt.get("source_operation_id"):
                from adaos.services.component_updates import ComponentUpdateService
                ComponentUpdateService(self.state_dir).request_checkpoint_rework(subject,
                    operation_id=receipt["source_operation_id"], change_id=receipt["change_id"], actor=receipt["actor"],
                    iteration_id=iteration["iteration_id"], package_id=package["package_id"])
            else:
                automation.handoff_reviewed_trial(
                    object_type=kind, object_id=identifier, change_id=receipt["change_id"], actor=receipt["actor"],
                    candidate_id=subject["candidate_id"], package_digest=subject["package_digest"],
                    iteration_id=iteration["iteration_id"], successor_package_id=package["package_id"],
                    reason=iteration["goal"] + "\n" + "\n".join(card["ticket_id"] + " · " + card["outcome"] for card in package["cards"]),
                )
        except OSError as exc:
            # The worker may have committed the exact decision before losing the response.
            # Retain its identity across retries and expose the delay to subscribed boards.
            result = {"status": "requested", "retry_reason": "trial_handoff_retry", "error_type": type(exc).__name__}
        except TrialDecisionConflict as exc:
            result = {"status": "needs_review", "reason": str(exc), "updated_at": _now()}
        else:
            result = {"status": "recorded", "recorded_at": _now()}
            if path.stem == "development":
                try:
                    successor = release_basis.reviewed_trial_successor(self.state_dir, iteration["basis"]["ref"], subject)
                except (OSError, ValueError):
                    # Preserve the committed verdict. Dispatch will compare the original approved basis.
                    successor = None
                if successor:
                    result["successor_basis"] = successor
        with mutation_lock(path.with_suffix(".lock"), timeout_s=30):
            current = self._read(path)
            row = next(item for item in current["iterations"] if item["iteration_id"] == iteration["iteration_id"])
            receipt = row["trial_rework"]
            if all(receipt.get(key) == value for key, value in result.items()):
                return receipt
            receipt.pop("retry_reason", None)
            receipt.pop("error_type", None)
            receipt.update(result)
            current["revision"] += 1
            atomic_write_json(path, current)
        notify_work_plan_changed(self.state_dir)
        return receipt

    def _dispatch_package(self, app, track, path, iteration, package, item, automation):
        pid = package["package_id"]
        target = dict(zip(("object_type", "object_id"), package["target"], strict=True))
        context = item["context"]
        automation_link = context.get("automation") or {}
        if automation_link.get("session_id") or automation_link.get("task_id"):
            return self._dispatch_status(path, pid, "acknowledged", session_id=automation_link.get("session_id"),
                                         task_id=automation_link.get("task_id"))
        prototype = context.get("prototype") or {}
        if prototype.get("revision") or prototype.get("llm_job_id"):
            return self._dispatch_status(path, pid, "acknowledged", prototype_revision=prototype.get("revision"),
                                         prototype_job_id=prototype.get("llm_job_id"))
        observed = automation.status(**target)
        session = observed.get("session") or {}
        linked = (session.get("links") or {}).get("builder_package_id") == pid
        if linked:
            if not (item["context"].get("automation") or {}).get("task_id"):
                self.repairs.link_automation(item["repair_id"], automation=observed, actor="builder.work_plan")
            return self._dispatch_status(path, pid, "acknowledged", session_id=session.get("session_id"))
        dispatch = package.get("dispatch") or {}
        if dispatch.get("status") in {"starting", "reconciling"}:
            return self._dispatch_status(path, pid, "reconciling", reason="check_original_builder_request")
        if dispatch.get("status") == "input_required" and dispatch.get("reason") == "review_changed_iteration_inputs":
            return self._dispatch_status(path, pid, "input_required", reason="review_changed_iteration_inputs",
                                         next_action="return_to_draft")
        if dispatch.get("status") in {"acknowledged", "input_required"}:
            return dispatch
        head = automation.current_workflow_head(**target)
        predecessor = None
        planned_id = f"CH-{pid}"
        owns_plan = (head.get("change_set_id") == planned_id and head.get("state") == "automation_ready"
                     and pid in (head.get("source_message_ids") or ()))
        terminal = head.get("change_set_status") in {"published", "rejected", "superseded"}
        reviewed_predecessor = iteration.get("review_predecessor") or {}
        rework = iteration.get("trial_rework") or {}
        if reviewed_predecessor and rework.get("status") != "recorded":
            review = self._current_trial_review(app, head, session)
            subject = reviewed_predecessor["subject"]
            if (not review or head.get("change_set_id") != reviewed_predecessor["change_id"]
                    or any(review.get(key) != value for key, value in subject.items())
                    or review.get("release_digest") != reviewed_predecessor["release_digest"]):
                return self._dispatch_status(
                    path, pid, "input_required", reason="review_changed_iteration_inputs",
                    next_action="return_to_draft",
                )
            return self._dispatch_status(
                path, pid, "waiting", reason="review_current_trial",
                change_id=head["change_set_id"], review=review,
            )
        if head.get("change_set_id") and not terminal and not owns_plan:
            predecessor = self._failed_predecessor(item, session, head)
            if not predecessor:
                if review := self._current_trial_review(app, head, session):
                    return self._dispatch_status(path, pid, "waiting", reason="review_current_trial",
                                                 change_id=head["change_set_id"], review=review)
                return self._dispatch_status(path, pid, "waiting", reason="current_builder_change", change_id=head["change_set_id"])
        approved_basis = rework.get("successor_basis") if rework.get("status") == "recorded" else None
        if (self._basis(app, track) != (approved_basis or iteration["basis"]) or any(
            _digest(self._ticket(app, card["ticket_id"])) != card["scope_digest"] for card in package["cards"]
        )):
            return self._dispatch_status(path, pid, "input_required", reason="review_changed_iteration_inputs",
                                         next_action="return_to_draft")
        if predecessor:
            retired = automation.supersede_failed_planned_package(
                **target, previous_package_id=predecessor["package_id"], successor_package_id=pid,
                iteration_id=iteration["iteration_id"], failed_task_id=session["current_task_id"],
                change_set_id=head["change_set_id"], actor=iteration["enqueued_by"],
            )
            reason = "previous_attempt_superseded" if retired else "current_builder_change"
            return self._dispatch_status(path, pid, "waiting", reason=reason, change_id=head["change_set_id"])
        hints = (context.get("package") or {}).get("repair_hints") or {}
        reviewed_repair = iteration.get("reviewed_trial_repair")
        if (terminal and track == "development" and hints.get("execution_route") == "bounded_patch_agent"
                and (reviewed_repair or head.get("prototype_revision") and not head.get("prototype_accepted"))):
            if not reviewed_repair and head.get("prototype_acceptance_required") is not False:
                return self._dispatch_status(path, pid, "waiting", reason="review_current_prototype",
                                             revision=head["prototype_revision"], next_action="open_builder")
            # A completed Change can leave a working UI revision in history. Bind
            # the new writer to its own approved release before Automation checks its gates.
            basis = approved_basis or iteration["basis"]
            prepared = automation.prepare_installed_iteration(
                **target, application_id=app.application_id, basis_ref=basis["ref"], package_id=pid,
                goal=iteration["goal"], cards=package["cards"], actor=iteration["enqueued_by"],
                expected_generation=head["workflow_generation"], predecessor=head["change_set_id"],
                **({"reviewed_trial_repair": reviewed_repair} if reviewed_repair else {}),
            )
            if not prepared:
                return self._dispatch_status(path, pid, "waiting", reason="installed_release_required",
                                             next_action="review_application")
        self._dispatch_status(path, pid, "starting")
        try:
            result = self.tickets.start_autonomous_package(
                pid, actor=iteration["enqueued_by"], repair_service=self.repairs, automation_service=automation,
                confirmed_technical_application_id=app.legacy_project_id, _queued_iteration=iteration["iteration_id"],
            )
        except Exception as exc:
            # A timeout can follow worker admission. Preserve that boundary for
            # reconciliation against the original package and session.
            return self._dispatch_status(path, pid, "reconciling", reason="check_original_builder_request", error_type=type(exc).__name__)
        status = "acknowledged" if result.get("started") else "input_required"
        return self._dispatch_status(path, pid, status, reason=result.get("status") or result.get("stage") or "builder")

    def dispatch_pending(self, automation) -> None:
        root = self.state_dir / "builder" / "work_plans"
        for path in root.glob("*/*.json"):
            state = self._read(path)
            if path.stem == "development" and state.get("application_id") and any(
                row.get("conversation", {}).get("dispatch", {}).get("status") in {"awaiting_change", "reconcile_change"}
                for row in state["iterations"]
            ):
                self.reconcile_discussion_plans(state["application_id"])
            if state.get("application_id") and any(row.get("autostart") or
                    (row.get("trial_rework") or {}).get("status") == "requested" for row in state["iterations"]):
                self.dispatch_next(state["application_id"], path.stem, automation)

    def reconcile_discussion_plans(self, application_id):
        """Recover the plan/Change receipt, never resubmit an uncertain model attempt."""
        from adaos.services import conversation_store
        _, path = self._scope(application_id, "development")
        for item in self._read(path)["iterations"]:
            record = item.get("conversation")
            if not record or item["state"] == "withdrawn" or record["dispatch"]["status"] not in {
                "awaiting_change", "reconcile_change"
            }:
                continue
            observed = self._conversation_status(item)
            if observed.get("exists"):
                self.record_discussion_dispatch(application_id, item["iteration_id"], "change_recorded",
                    receipt={"status": "succeeded", "receipt_ref": "change:" + record["change_id"]})
                continue
            # Only a terminal original callback plus a checked absence of
            # this Change establishes that the retained draft can be reused.
            if observed.get("exists") is not False:
                continue
            receipt = conversation_store.get_interaction_dispatch(response_id=record["response_id"])
            if not receipt or receipt.get("status") not in {"failed", "rejected", "input_required", "outcome_unknown"}:
                continue
            with mutation_lock(path.with_suffix(".lock"), timeout_s=30):
                state = self._read(path)
                latest = next(row for row in state["iterations"] if row["iteration_id"] == item["iteration_id"])
                if (latest["conversation"]["dispatch"]["status"] not in {"awaiting_change", "reconcile_change"}
                        or self._conversation_status(latest).get("exists") is not False):
                    continue
                latest["state"] = "withdrawn"
                latest["conversation"]["dispatch"] = {"status": "not_started", "reason": "review_current_discussion",
                                                       "updated_at": _now()}
                state["revision"] += 1
                atomic_write_json(path, state)
                notify_work_plan_changed(self.state_dir)

    def compare_editions(self, application_id: str, left_digest: str, right_digest: str, check_ids: list[str]) -> dict:
        from adaos.services.builder.edition_evidence import compare_editions
        app, _ = self._scope(application_id, "development")
        return compare_editions(self.applications, app, left_digest, right_digest, check_ids)

    def read_edition_source(self, application_id: str, release_digest: str, component_ref: str, entry_name: str,
                            start_line: int, line_count: int) -> dict:
        from adaos.services.builder.edition_evidence import read_edition_source
        from adaos.services.agent_context import get_ctx
        from adaos.services.root.service import RootDeveloperService

        app, _ = self._scope(application_id, "development")
        sync = RootDeveloperService(ctx=get_ctx()).project_source_sync()
        return read_edition_source(self.applications, app, release_digest, component_ref, entry_name, start_line, line_count, sync=sync)

    def conversation_tracks(self, application_id: str) -> list[dict]:
        """Read the selected publisher's two plan journals without enumerating tickets or contacting the registry."""
        tracks = []
        for track in TRACKS:
            _, path = self._scope(application_id, track)
            state = self._read(path)
            draft = state["draft"]
            iterations = []
            for item in reversed(state["iterations"][-2:]):
                packages = []
                for package in item["packages"][:3]:
                    dispatch = _observed_dispatch(item, package)
                    review = dispatch.get("review") or {}
                    packages.append({"package_id": package.get("package_id"), "dispatch": dispatch.get("status"),
                                     "reason": dispatch.get("reason"), "waiting_for_change": dispatch.get("change_id"),
                                     "trial_version": review.get("version"), "task_id": dispatch.get("task_id")})
                iterations.append({"iteration_id": item["iteration_id"], "state": item["state"], "goal": item["goal"][:240],
                                   "autostart": bool(item.get("autostart")), "package_count": len(item["packages"]),
                                   "packages": packages,
                                   **({"conversation_change": item["conversation"]["change_id"],
                                       "conversation_status": self._conversation_status(item)["status"],
                                       "conversation_dispatch": item["conversation"]["dispatch"]["status"],
                                       "conversation_attempt_id": (item["conversation"]["dispatch"].get("receipt") or {}).get("attempt_id")}
                                      if item.get("conversation") else {})})
            tracks.append({"track": track, "revision": state["revision"], "draft_goal": draft["goal"][:240],
                           "draft_count": len(draft["cards"]), "iteration_count": len(state["iterations"]),
                           "draft_cards": [{"ticket_id": card["ticket_id"], "outcome": card["outcome"][:240]}
                                           for card in draft["cards"][:3]],
                           "iterations": iterations})
        return tracks

    def edition_tracks(self, application_id: str) -> tuple[dict, dict]:
        """Relate exact worker Changes to their approved iteration on either publisher track."""
        tracks, packages, changes = {}, {}, {}
        for track in TRACKS:
            _, path = self._scope(application_id, track)
            state = self._read(path)
            tracks[track] = {"draft_count": len(state["draft"]["cards"])}
            for iteration in state["iterations"]:
                if iteration.get("conversation"):
                    change_id = iteration["conversation"]["change_id"]
                    changes.setdefault(change_id, []).append((track, iteration["basis"]))
                for package in iteration["packages"]:
                    if package.get("package_id"):
                        packages[package["package_id"]] = (track, iteration["basis"])
        if packages:
            for item in self.repairs.list():
                position = packages.get(item.get("package_id"))
                if not position:
                    continue
                worker = (item.get("context") or {}).get("automation") or {}
                for key in ("change_id", "change_set_id"):
                    if worker.get(key) and position not in changes.get(worker[key], []):
                        changes.setdefault(worker[key], []).append(position)
        return tracks, changes

    def conversation_execution_budget(self, application_id, change_id):
        _, path = self._scope(application_id, "development")
        for item in self._read(path)["iterations"]:
            if item.get("conversation", {}).get("change_id") == change_id and item["state"] != "withdrawn":
                if item["max_tokens"]:
                    return {"schema": "adaos.builder.execution_budget.v1", "source": "publisher_iteration",
                            "max_tokens": item["max_tokens"], "token_budget_metric": "fresh_plus_output"}
                return None
        return None

    def board(self, application_id: str) -> dict:
        tracks = {}
        app, _ = self._scope(application_id, "development")
        tickets = {item["ticket_id"]: item for item in self.tickets.list_tickets(project_ids=[app.application_id, app.legacy_project_id])}
        items = {item["package_id"]: item for item in self.repairs.list(project_id=app.legacy_project_id) if item.get("package_id")}
        stable = None
        eligible = {}
        critical = [ticket for ticket in tickets.values()
                    if ticket["status"] not in TERMINAL_TICKET_STATES and ticket.get("severity") == "critical"
                    and any(ref.get("release_digest") for ref in [*ticket.get("evidence_refs", ()), *(ticket.get("artifact_refs") or ())])]
        maintenance_notice = None
        if app.visibility == "public" and critical:
            try:
                stable = self._basis(app, "maintenance")["release_digest"]
                eligible = {t["ticket_id"]: sorted(refs) for t in critical if (refs := self._reproductions(t, stable))}
            except (ValueError, KeyError, OSError, RuntimeError) as exc:
                maintenance_notice = str(exc)
        for track in TRACKS:
            _, path = self._scope(application_id, track)
            state = self._read(path)
            cards = {}
            for ticket_id, ticket in tickets.items():
                obligations = ticket.get("release_obligations") or {}
                can_add = ticket["status"] not in TERMINAL_TICKET_STATES and (track == "development" or ticket_id in eligible)
                if can_add or track in obligations:
                    cards[ticket_id] = {"lane": "backlog", "allowed_destinations": ["planned"] if can_add else []}
                    if track == "maintenance" and can_add:
                        cards[ticket_id]["maintenance_candidate"] = {"release_digest": stable, "reproduction_refs": eligible[ticket_id]}
            for iteration in state["iterations"]:
                iteration["available_actions"] = []
                if iteration["state"] == "withdrawn":
                    continue
                if iteration.get("conversation"):
                    iteration["conversation"]["observation"] = self._conversation_status(iteration)
                    continue
                can_return = (iteration.get("trial_rework") or {}).get("status") != "requested"
                partially_enqueued = False
                for package in iteration["packages"]:
                    item = items.get(package["package_id"])
                    partially_enqueued |= bool(package["package_id"])
                    dispatch = package.get("dispatch") or {}
                    if dispatch:
                        package["dispatch"] = _observed_dispatch(iteration, package)
                    can_return &= (not item or item["work_status"] == "planned") and (
                        dispatch.get("status") in {None, "waiting"} or
                        dispatch.get("status") == "input_required" and dispatch.get("reason") == "review_changed_iteration_inputs"
                    )
                    observation = {key: item[key] for key in ("work_item_id", "work_status", "updated_at", "acceptance")} if item else None
                    if observation and observation["work_status"] in {"claimed", "in_progress", "validating", "failed"}:
                        worker = self._package_worker(package, item)
                        if worker:
                            observation["worker"] = worker
                            observation["work_status"] = automation_work_status(worker) or observation["work_status"]
                            observation["updated_at"] = worker.get("updated_at") or observation["updated_at"]
                    package["work_items"] = [observation] if observation else []
                    lane = "planned"
                    if observation:
                        lane = {"planned": "queued", "claimed": "queued", "in_progress": "in_progress", "validating": "in_verification",
                                "published": "in_verification", "completed": "in_verification"}.get(observation["work_status"], "in_progress")
                    can_replan = (item and observation["work_status"] == "failed" and _worker_finished_with_failure(item)
                                  and not self._active(iteration))
                    if can_replan:
                        lane = "backlog"
                    for card in package["cards"]:
                        ticket_id = card["ticket_id"]
                        ticket = tickets.get(ticket_id)
                        eligible_track = track == "development" or ticket_id in eligible
                        destinations = ["planned"] if can_replan and ticket and ticket["status"] not in TERMINAL_TICKET_STATES and eligible_track else []
                        cards[card["ticket_id"]] = {**card, "lane": lane, "iteration_id": iteration["iteration_id"],
                                                     "work": observation, "dispatch": package.get("dispatch"), "allowed_destinations": destinations}
                        if destinations and track == "maintenance":
                            cards[ticket_id]["maintenance_candidate"] = {"release_digest": stable, "reproduction_refs": eligible[ticket_id]}
                if iteration["state"] == "approved":
                    if not partially_enqueued:
                        iteration["available_actions"].append("withdraw")
                    if track == "development":
                        iteration["available_actions"].append("enqueue")
                    else:
                        iteration["waiting_reason"] = "maintenance_writer_required"
                elif iteration["state"] == "queued":
                    if can_return:
                        iteration["available_actions"].append("return_to_draft")
                    if track == "development" and not iteration.get("autostart"):
                        iteration["available_actions"].append("enable_autostart")
            for card in state["draft"]["cards"]:
                # Dict insertion order is the reviewed rank of draft cards.
                if card.get("report_id") and card["ticket_id"] in tickets:
                    scope = self.tickets.planning_scope_for_ticket(tickets[card["ticket_id"]], resolve_target=False)
                    checks = scope["qualification"]["acceptance_checks"]
                    card["outcome"] = checks[0] if checks else ""
                cards.pop(card["ticket_id"], None)
                cards[card["ticket_id"]] = {**card, "lane": "planned", "allowed_destinations": ["planned", "backlog"]}
            rows = []
            for ticket_id, card in cards.items():
                ticket = tickets.get(ticket_id)
                if not ticket:
                    continue
                obligation = (ticket.get("release_obligations") or {}).get(track) or {}
                if obligation.get("status") == "verified" or (not ticket.get("release_obligations") and ticket["status"] == "verified"):
                    card.update(lane="verified", allowed_destinations=[])
                if reviewed := _reviewed_alpha(ticket):
                    card["reviewed_alpha"] = reviewed
                rows.append({**card, "id": ticket_id, "title": ticket["summary"], "track": track,
                             "revision": state["revision"], "ticket_revision": ticket["revision"], "ticket_status": ticket["status"],
                             "pending_action_refs": ticket.get("pending_action_refs", []), "obligation": obligation})
            if track == "development":
                def requirement_card(requirement, lane, *, iteration_id=None, editable=False):
                    return {"id": requirement["item_ref"], "source_kind": "discussion", "title": requirement["title"],
                            "track": track, "revision": state["revision"], "lane": lane,
                            "ticket_status": requirement["state"], "outcome": "\n".join(requirement["acceptance_criteria"]),
                            "allowed_destinations": ["planned", "backlog"] if editable else [],
                            **({"iteration_id": iteration_id} if iteration_id else {})}
                archived = {}
                for iteration in state["iterations"]:
                    if not iteration.get("conversation") or iteration["state"] == "withdrawn":
                        continue
                    observed = iteration["conversation"]["observation"]
                    status, phase = observed["status"], observed.get("phase")
                    if status in {"rejected", "superseded"}:
                        continue
                    lane = ("verified" if status in {"published", "completed"} else
                            "in_verification" if phase in {"trial", "publication"} else
                            "in_progress" if status in {"active", "in_progress", "running"} else
                            "queued" if iteration.get("autostart") else "planned")
                    for requirement in iteration["conversation"]["items"]:
                        archived[requirement["item_ref"]] = requirement_card(requirement, lane, iteration_id=iteration["iteration_id"])
                    for ticket_item in iteration["conversation"].get("ticket_items", ()):
                        ticket = tickets.get(ticket_item["item_ref"])
                        if ticket and ticket["revision"] == ticket_item["ticket_revision"]:
                            rows = [row for row in rows if row["id"] != ticket_item["item_ref"]]
                            rows.append({
                                **requirement_card(ticket_item, "in_verification" if lane == "verified" else lane,
                                                   iteration_id=iteration["iteration_id"]),
                                "source_kind": "dev_ticket", "ticket_id": ticket["ticket_id"],
                                "ticket_revision": ticket["revision"], "ticket_status": ticket["status"],
                            })
                for requirement in discussion.observation(state["draft"])["items"]:
                    archived[requirement["item_ref"]] = requirement_card(requirement,
                        "planned" if requirement["state"] == "agreed" else "backlog", editable=True)
                rows.extend(archived.values())
            tracks[track] = {**{key: state[key] for key in ("revision", "draft", "iterations")}, "cards": rows}
            if track == "development":
                tracks[track]["include_dev_tickets"] = state.get("include_dev_tickets", True)
            if track == "maintenance" and maintenance_notice:
                tracks[track]["admission_notice"] = maintenance_notice
        return {"schema": "adaos.builder.work_plan_board.v1", "application_id": application_id,
                "project_id": app.legacy_project_id, "lanes": list(LANES), "tracks": tracks}
