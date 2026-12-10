from __future__ import annotations

import copy
import hashlib
import json
import logging
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.builder.trial_presentation import primary_skill, review_component, review_notice_id
from adaos.services.runtime_paths import current_state_dir
from adaos.services.component_update_projection import CurrentNoticeProjection, CurrentNoticeRow


STATE_SCHEMA = "adaos.component_updates.state.v1"
NOTICE_SCHEMA = "adaos.component_update.v1"
VIEW_SCHEMA = "adaos.component_update.viewer_state.v1"
ACTIVE_NOTICE_STATES = frozenset({"active"})
CURRENT_NOTICE_STATES = frozenset({"active", "accepted"})
_log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _component_key(component_type: str, component_id: str) -> str:
    return f"{_text(component_type).lower()}:{_text(component_id)}"


def _viewer_key(actor: str, webspace_id: str) -> str:
    raw = f"{_text(actor) or 'user:local'}|{_text(webspace_id) or 'desktop'}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _notice_id(component_type: str, component_id: str, candidate_identity: str) -> str:
    raw = f"{_component_key(component_type, component_id)}|{_text(candidate_identity)}"
    return f"cupdate.{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:26]}"


def _runtime_selection_snapshot(selection: Any) -> dict[str, Any]:
    serializer = getattr(selection, "to_dict", None)
    if callable(serializer):
        return dict(serializer())
    return {
        key: getattr(selection, key)
        for key in (
            "webspace_id",
            "application_id",
            "source",
            "release_digest",
            "runtime_root_ref",
            "revision",
            "updated_at",
        )
        if hasattr(selection, key)
    }


@dataclass(slots=True)
class ComponentUpdateService:
    """Persist user-visible release notices independently from Builder sessions."""

    state_dir: Path | None = None

    @property
    def root(self) -> Path:
        path = Path(self.state_dir or current_state_dir()) / "component_updates"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def state_path(self) -> Path:
        return self.root / "state.json"

    @property
    def lock_path(self) -> Path:
        return self.root / ".state.lock"

    def record_aprobation(
        self,
        *,
        component_type: str,
        component_id: str,
        aprobation: Mapping[str, Any],
        webspace_id: str = "desktop",
        ticket_ids: list[str] | tuple[str, ...] = (),
        builder_session: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        kind = _text(component_type).lower()
        identifier = _text(component_id)
        if kind not in {"skill", "scenario"} or not identifier:
            return None
        trial = dict(aprobation.get("trial")) if isinstance(aprobation.get("trial"), Mapping) else {}
        changelog = (
            dict(aprobation.get("changelog"))
            if isinstance(aprobation.get("changelog"), Mapping)
            else {}
        )
        candidate_id = _text(trial.get("candidate_id"))
        candidate_digest = _text(trial.get("candidate_digest"))
        identity = candidate_id or candidate_digest
        if not identity:
            return None

        decision = _text(trial.get("decision")).lower()
        trial_status = _text(trial.get("status")).lower()
        failure = (
            dict(trial.get("failure"))
            if isinstance(trial.get("failure"), Mapping)
            else dict(aprobation.get("failure"))
            if isinstance(aprobation.get("failure"), Mapping)
            else {}
        )
        if trial_status == "published":
            stage = "stable"
            notice_status = "accepted"
            review_state = "accepted"
        elif trial_status in {"publication_failed", "publication_unknown"}:
            stage = "beta"
            notice_status = "active"
            review_state = trial_status
        elif decision == "accept_result" or trial_status == "reviewed":
            stage, notice_status, review_state = "beta", "active", "reviewed"
        elif decision == "accept" or trial_status == "accepted":
            stage = "beta"
            notice_status = "active"
            review_state = "publishing"
        elif trial_status in {"rejected", "rolled_back", "rollback"}:
            stage = "beta"
            notice_status = "rolled_back" if decision == "rollback" else "withdrawn"
            review_state = "rolled_back" if decision == "rollback" else "changes_requested"
        else:
            stage = "beta"
            notice_status = "active"
            review_state = "pending"

        notice_id = _notice_id(kind, identifier, identity)
        component_key = _component_key(kind, identifier)
        now = _now()
        linked_ticket_ids = list(
            dict.fromkeys(
                [
                    *[_text(item) for item in ticket_ids],
                    *[_text(item) for item in changelog.get("ticket_ids") or []],
                ]
            )
        )
        linked_ticket_ids = [item for item in linked_ticket_ids if item]
        changes = [
            _text(item)
            for item in changelog.get("changes") or []
            if _text(item)
        ][:20]
        runtime_selection = (
            dict(aprobation.get("runtime_selection"))
            if isinstance(aprobation.get("runtime_selection"), Mapping)
            else {}
        )

        with mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._read()
            notices = state["notices"]
            from adaos.services.builder.trial_reviews import record_review_source
            source_changed = record_review_source(state, builder_session, aprobation, linked_ticket_ids, state_dir=self.root.parent)
            evidence = state.get("review_sources", {}).get(candidate_id, {})
            if (stage == "beta" and notice_status == "active" and review_state in {"pending", "publishing"}
                    and evidence.get("verdict") == "accept_result"):
                review_state = "reviewed"
            if (stage == "beta" and review_state == "pending" and evidence.get("source_operation_id")
                    and evidence.get("verdict") == "revise"):
                notice_status, review_state = "withdrawn", "changes_requested"
            previous = notices.get(notice_id)
            created_at = _text((previous or {}).get("created_at")) or _text(trial.get("started_at")) or now
            revision = int((previous or {}).get("revision") or 0) + 1
            title = _text(changelog.get("title")) or f"{identifier} {stage} update"
            for previous_stage in ("alpha", "beta", "stable"):
                suffix = f" {previous_stage} update"
                if title.lower().endswith(suffix) and previous_stage != stage:
                    title = f"{title[:-len(suffix)]} {stage} update"
                    break
            published_at = (previous or {}).get("published_at")
            if stage == "stable" and not published_at:
                published_at = now
            transition = {
                "state": review_state,
                "requires_user_decision": (
                    stage == "beta" and notice_status == "active" and review_state == "pending"
                ),
                "workspace_committed": stage == "stable",
                "workspace_version": (
                    _text(trial.get("version")) or None
                    if stage == "stable"
                    else None
                ),
                "release_digest": (
                    _text(trial.get("release_digest")) or None
                    if stage == "stable"
                    else None
                ),
            }
            if failure:
                transition["failure"] = failure
            notice = {
                "schema": NOTICE_SCHEMA,
                "notice_id": notice_id,
                "component": {
                    "type": kind,
                    "id": identifier,
                    "key": component_key,
                },
                "version": _text(trial.get("version")) or None,
                "stage": stage,
                "status": notice_status,
                "review_state": review_state,
                "source_kind": _text(aprobation.get("source_kind")) or "candidate_package",
                "title": title,
                "summary": _text(changelog.get("summary")) or "An updated component is ready for review.",
                "changes": changes,
                "ticket_ids": linked_ticket_ids,
                "candidate": {
                    "id": candidate_id or None,
                    "digest": candidate_digest or None,
                    "release_digest": _text(trial.get("release_digest")) or None,
                    "workflow_generation": trial.get("workflow_generation"),
                },
                "runtime_selection": runtime_selection or None,
                "transition": transition,
                "webspace_id": _text(webspace_id) or "desktop",
                "created_at": created_at,
                "updated_at": now,
                "published_at": published_at,
                "revision": revision,
            }
            comparable = dict(notice)
            comparable.pop("updated_at", None)
            comparable.pop("revision", None)
            previous_comparable = dict(previous or {})
            previous_comparable.pop("updated_at", None)
            previous_comparable.pop("revision", None)
            if comparable == previous_comparable:
                if source_changed:
                    self._write(state)
                return copy.deepcopy(dict(previous))

            if notice_status in {"active", "accepted"}:
                for other_id, raw_other in list(notices.items()):
                    if other_id == notice_id or not isinstance(raw_other, Mapping):
                        continue
                    other = dict(raw_other)
                    if (
                        _text((other.get("component") or {}).get("key")) == component_key
                        and _text(other.get("status")) == "active"
                    ):
                        other["status"] = "superseded"
                        other["superseded_by"] = notice_id
                        other["updated_at"] = now
                        other["revision"] = int(other.get("revision") or 0) + 1
                        notices[other_id] = other
            notices[notice_id] = notice
            self._write(state)
        return copy.deepcopy(notice)

    def reconcile_builder_sessions(self, *, review_sources_only: bool = False) -> int:
        root = Path(self.state_dir or current_state_dir()) / "builder" / "automation"
        if not root.is_dir():
            return 0
        reconciled = 0
        for path in root.glob("*.json"):
            try:
                session = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(session, Mapping):
                continue
            readiness = session.get("completion_readiness")
            if not isinstance(readiness, Mapping) or not isinstance(readiness.get("aprobation"), Mapping):
                continue
            links = session.get("links") if isinstance(session.get("links"), Mapping) else {}
            ticket_ids = [
                _text(links.get("development_ticket_id")),
                *[_text(item) for item in links.get("development_ticket_ids") or []],
            ]
            if review_sources_only:
                from adaos.services.builder.trial_reviews import record_review_source
                ready = readiness["aprobation"]
                if ready.get("mode") != "immutable_candidate_trial_workspace":
                    continue
                tickets = [item for item in ticket_ids if item] + list((ready.get("changelog") or {}).get("ticket_ids") or [])
                with mutation_lock(self.lock_path, timeout_s=30):
                    state = self._read()
                    if record_review_source(state, session, ready, tickets, state_dir=self.root.parent):
                        self._write(state)
                        reconciled += 1
                continue
            notice = self.record_aprobation(
                component_type=_text(session.get("object_type")),
                component_id=_text(session.get("object_id")),
                aprobation=dict(readiness["aprobation"]),
                webspace_id=_text(session.get("webspace_id")) or "desktop",
                ticket_ids=tuple(item for item in ticket_ids if item),
                builder_session=session,
            )
            if notice:
                reconciled += 1
        return reconciled

    def trial_review(self, notice_id: str) -> dict[str, Any] | None:
        from adaos.services.builder.trial_reviews import current_review
        state = self._read()
        notice = state["notices"].get(notice_id)
        if not notice:
            return None
        source = state.get("review_sources", {}).get((notice.get("candidate") or {}).get("id"))
        return current_review(self.root.parent, notice, source) if source else None

    def trial_review_for_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        from adaos.services.builder.trial_reviews import current_review
        state = self._read()
        source = (state.get("review_sources") or {}).get(candidate_id)
        if not source:
            return None
        notice = state["notices"].get(review_notice_id(source))
        return current_review(self.root.parent, notice, source) if notice else None

    def conversation_reviews(self, application_id: str, *, reviewer_ref: str,
                             candidate_id: str | None, change_set_id: str | None) -> list[dict]:
        """Find current owner-addressed Project Trials and the active change's own Trial."""
        from adaos.services.builder.trial_reviews import current_review

        state = self._read()
        sources = state.get("review_sources") or {}
        reviews = []
        for notice in state["notices"].values():
            if (notice.get("review_state") != "pending" or notice.get("status") != "active"
                    or (notice.get("runtime_selection") or {}).get("application_id") != application_id):
                continue
            cid = (notice.get("candidate") or {}).get("id")
            source = sources.get(cid)
            if not source or notice["notice_id"] != review_notice_id(source):
                continue
            if source.get("source_operation_id"):
                if source.get("reviewer_ref") != reviewer_ref:
                    continue
            elif not change_set_id or cid != candidate_id or source.get("change_set_id") != change_set_id:
                continue
            review = current_review(self.root.parent, notice, source)
            if review:
                reviews.append(review)
        return reviews

    def trial_review_page(self, notice_id: str, *, actor: str, subnet_id: str, include_outcome: bool = False) -> dict | None:
        """Read the addressed owner's review and the same notice from one retained snapshot."""
        from adaos.services.builder.trial_reviews import current_review, review_outcome

        state = self._read()
        notice = state["notices"].get(notice_id)
        if not notice:
            return None
        source = (state.get("review_sources") or {}).get((notice.get("candidate") or {}).get("id"))
        if (not source or source["target"].get("subnet_id") != subnet_id
                or source.get("source_operation_id") and source.get("reviewer_ref") != actor):
            return None
        target = source["target"]
        if notice_id != review_notice_id(source):
            return None
        review = current_review(self.root.parent, notice, source)
        outcome = None
        if not review:
            if not include_outcome:
                return None
            outcome = review_outcome(self.root.parent, notice, source, subnet_id=subnet_id)
            if not outcome:
                return None
        projected = self._project_notice(dict(notice), state=state, actor=actor, webspace_id=target["webspace_id"],
                                         include_core_transition=False)
        result = {"review": review, "notice": projected}
        if outcome:
            projected["auto_prompt"] = False
            projected["transition"] = {**(projected.get("transition") or {}), "requires_user_decision": False}
            result["outcome"] = outcome
        return result

    def has_owner_review(self, notice_id: str, candidate_id: str) -> bool:
        source = self._read().get("review_sources", {}).get(candidate_id, {})
        return bool(source and notice_id == review_notice_id(source))

    def accept_review(self, notice_id: str, *, candidate_id: str, candidate_digest: str,
                      webspace_id: str, actor: str) -> dict[str, Any]:
        from adaos.services.builder.automation import BuilderAutomationService
        from adaos.services.builder.trial_reviews import current_review

        intent = {"notice_id": notice_id, "candidate_id": candidate_id, "candidate_digest": candidate_digest,
                  "webspace_id": webspace_id, "actor": actor}
        receipt = {"ok": True, "status": "reviewed", "candidate_id": candidate_id,
                   "candidate_digest": candidate_digest, "workspace_committed": False}
        with mutation_lock(self.lock_path, timeout_s=30):
            state = self._read()
            notice = state["notices"].get(notice_id, {})
            source = state.get("review_sources", {}).get(candidate_id, {})
            target, ref = source.get("target", {}), source.get("candidate_ref", {})
            if (ref.get("package_digest") != candidate_digest or target.get("webspace_id") != webspace_id
                    or not source or notice_id != review_notice_id(source)
                    or (notice.get("candidate") or {}).get("id") != candidate_id):
                raise ValueError("The reviewed Trial changed. Reopen its changes.")
            if source.get("source_operation_id") and actor != source.get("reviewer_ref"):
                raise ValueError("This Trial is addressed to its publisher")
            if source.get("review_intent") == intent:
                if source.get("review_receipt") == receipt:
                    return receipt
                if source.get("verdict") == "accept_result":
                    source["review_receipt"] = receipt
                    self._write(state)
                    return receipt
                if source.get("verdict"):
                    raise ValueError("A different decision has already been recorded")
            elif source.get("review_intent") or not current_review(self.root.parent, notice, source):
                raise ValueError("This Trial is no longer available for review")
            if source.get("source_operation_id") and not source.get("workflow_component"):
                source.update(review_intent=intent, verdict="accept_result", review_receipt=receipt)
                self._write(state)
                return receipt
            kind, identifier = source.get("workflow_component") or source.get("source_component") or (None, None)
            if kind not in {"skill", "scenario", "project"} or not identifier:
                raise ValueError("The review has no originating Builder change")
            source["review_intent"] = intent
            self._write(state)

        result = BuilderAutomationService.from_context().decide_aprobation(
            object_type=kind, object_id=identifier, decision="accept_result", actor=actor,
            expected_candidate_id=candidate_id, expected_candidate_digest=candidate_digest,
        )
        if any(result.get(key) != value for key, value in receipt.items()):
            raise RuntimeError("The exact Builder review receipt is unavailable")
        with mutation_lock(self.lock_path, timeout_s=30):
            state = self._read()
            source = state["review_sources"][candidate_id]
            if source.get("review_intent") != intent:
                raise ValueError("The originating review changed")
            if source.get("workflow_component"):
                source["verdict"] = "accept_result"
            source["review_receipt"] = receipt
            self._write(state)
        return receipt

    def request_checkpoint_rework(self, subject: Mapping, *, operation_id: str, change_id: str, actor: str,
                                  iteration_id: str, package_id: str) -> None:
        from adaos.services.builder.trial_reviews import current_review
        from adaos.services.builder.work_plans import TrialDecisionConflict

        intent = {**subject, "iteration_id": iteration_id, "package_id": package_id, "actor": actor}
        with mutation_lock(self.lock_path, timeout_s=30):
            state = self._read()
            source = state.get("review_sources", {}).get(subject["candidate_id"], {})
            notice = state["notices"].get(subject["notice_id"], {})
            if (not operation_id or source.get("source_operation_id") != operation_id or source.get("workflow_component")
                    or source.get("change_set_id") != change_id or source.get("reviewer_ref") != actor
                    or source["candidate_ref"]["package_digest"] != subject["package_digest"]
                    or review_notice_id(source) != subject["notice_id"]):
                raise TrialDecisionConflict("The queued iteration no longer addresses this Project Trial")
            if source.get("verdict") == "revise" and source.get("rework_intent") == intent:
                return
            if source.get("review_intent") or not notice or not current_review(self.root.parent, notice, source):
                raise TrialDecisionConflict("This Project Trial is no longer awaiting a decision")
            source.update(verdict="revise", rework_intent=intent)
            notice.update(status="withdrawn", review_state="changes_requested", updated_at=_now(), revision=notice["revision"] + 1)
            notice["transition"].update(state="changes_requested", requires_user_decision=False)
            self._write(state)

    def reconcile_trial_reviews(self, ctx, *, recover: bool = False):
        from adaos.services.builder import checkpoint_reviews
        from adaos.services.builder.trial_review_actions import reconcile
        if recover:
            self.reconcile_builder_sessions(review_sources_only=True)
        checkpoint_reviews.reconcile(self, self._read(), ctx)
        state = self._read()
        sources = state.get("review_sources") or {}
        rooms = {source["target"]["webspace_id"] for source in sources.values()
                 if not source.get("verdict") and (state["notices"].get(
                     review_notice_id(source), {}
                 ).get("source_kind") != "builder_local_trial")}
        authority = getattr(ctx, "authority_context", None) or ctx
        from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
        for room in rooms:
            try:
                self.reconcile_local_trials(room,
                    require_addressed=bool(getattr(authority, "application_registry_profile_required", False)))
            except NavigationProjectionUnavailable as exc:
                # Discovery may wait for its metadata cut; existing addressed
                # review actions retain their own independent recovery rail.
                _log.debug("Local Trial notice reconciliation deferred reason=%s", exc.reason_code)
        return reconcile(self, ctx) if sources else []

    def list_notices(
        self,
        *,
        component_type: str | None = None,
        component_id: str | None = None,
        stage: str | None = None,
        status: str | None = "active",
        actor: str = "user:local",
        webspace_id: str = "desktop",
        placement_webspace_id: str | None = None,
        unread_only: bool = False,
    ) -> list[dict[str, Any]]:
        state = self._read()
        status_token = _text(status).lower()
        current_only = status_token == "current"
        result: list[dict[str, Any]] = []
        for raw in state["notices"].values():
            if not isinstance(raw, Mapping):
                continue
            notice = dict(raw)
            if (
                placement_webspace_id is not None
                and _text(notice.get("webspace_id"))
                != _text(placement_webspace_id)
            ):
                continue
            component = notice.get("component") if isinstance(notice.get("component"), Mapping) else {}
            if component_type and _text(component.get("type")) != _text(component_type).lower():
                continue
            if component_id and _text(component.get("id")) != _text(component_id):
                continue
            if stage and _text(notice.get("stage")) != _text(stage).lower():
                continue
            notice_status = _text(notice.get("status")).lower()
            if current_only and notice_status not in CURRENT_NOTICE_STATES:
                continue
            if status and not current_only and notice_status != status_token:
                continue
            projected = self._project_notice(
                notice,
                state=state,
                actor=actor,
                webspace_id=webspace_id,
                include_core_transition=False,
            )
            if unread_only and not projected["unread"]:
                continue
            result.append(projected)
        result.sort(key=lambda item: (_text(item.get("updated_at")), _text(item.get("notice_id"))), reverse=True)
        if current_only:
            current: list[dict[str, Any]] = []
            seen_components: set[str] = set()
            for item in result:
                component = item.get("component") if isinstance(item.get("component"), Mapping) else {}
                component_key = _text(component.get("key")) or _component_key(
                    _text(component.get("type")),
                    _text(component.get("id")),
                )
                if component_key in seen_components:
                    continue
                seen_components.add(component_key)
                current.append(item)
            result = current
        # Historical notices do not contribute to the current view. Resolve
        # authoritative cutovers only after viewer filtering and deduplication.
        for notice in result:
            self._project_core_transition(notice, webspace_id=webspace_id)
        return result

    def reconcile_local_trials(self, webspace_id: str, *, application_id: str | None = None,
                               require_addressed: bool = False) -> int:
        from adaos.sdk.builder import applications, lifecycle, workflow
        from adaos.sdk.developer import projects
        from adaos.services.applications.store import ApplicationStore
        from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore
        from adaos.services.artifact_pipeline.candidates import CandidateStore, CandidateError

        store = ApplicationStore(Path(self.state_dir or current_state_dir()))
        if application_id is None:
            selections = store.list_webspace_runtime_selections(webspace_id)
        else:
            try:
                selections = (store.get_runtime_selection(webspace_id, application_id),)
            except FileNotFoundError:
                selections = ()
        if not selections:
            return 0
        publisher = applications._local_subnet_ref()
        candidates = CandidateStore(Path(self.state_dir or current_state_dir()) / 'artifact_pipeline/candidates')
        from adaos.services.applications.development import ApplicationDevelopmentCoordinator
        from adaos.services.applications.release_notes import publication_notes
        development_operations = ApplicationDevelopmentCoordinator(
            Path(self.state_dir or current_state_dir()), require_addressed=require_addressed).publication_summaries(
                application_ids=tuple(sorted({selection.application_id for selection in selections})),
                subnet_ref=publisher)
        count = 0
        for selection in selections:
            if selection.webspace_id != webspace_id or selection.source not in {"local_trial", "stable_installation"}:
                continue
            try:
                application = store.get_application(selection.application_id)
                release = store.get_release(selection.application_id, selection.release_digest)
            except FileNotFoundError:
                # A stale selection must not hide unrelated available changesets.
                continue
            if application.publisher_ref != publisher:
                continue
            entrypoints = getattr(application, "entrypoints", ())
            presentation_ref = str(
                (entrypoints[0] if entrypoints else {}).get(
                    "presentation_ref"
                )
                or ""
            )
            if not presentation_ref:
                try:
                    presentation_ref = (
                        "scenario:" + applications._primary_scenario(application)
                    )
                except ValueError:
                    continue
            component_type, _, component_id = presentation_ref.partition(":")
            if component_type not in {"skill", "scenario"} or not component_id:
                continue
            candidate_id = release.accepted_candidate_id
            state = {}
            workflow_matches = False
            candidate_digest = ""
            trial_status = ""
            # The authoring request is not release notes. Reuse the same exact
            # successful publication evidence as the Application release list.
            notes = publication_notes(
                development_operations,
                application_id=selection.application_id, publisher_ref=application.publisher_ref,
            )
            summary = notes.get(release.release_digest, "")
            candidate: Mapping[str, Any] = {}
            try:
                record = candidates.load(candidate_id)
                candidate = {key: getattr(record, key) for key in (
                    'candidate_id', 'release_digest', 'package_digest', 'status')}
            except FileNotFoundError:
                try:
                    candidate_result = projects.get_candidate(candidate_id)
                    candidate = candidate_result.get("candidate") if isinstance(candidate_result.get("candidate"), Mapping) else {}
                except (FileNotFoundError, KeyError, RuntimeError, ValueError):
                    pass
            except (CandidateError, ValueError):
                continue
            if candidate:
                if (
                    _text(candidate.get("candidate_id")) != candidate_id
                    or _text(candidate.get("release_digest")) != release.release_digest
                    or not _text(candidate.get("package_digest"))
                ):
                    continue
                candidate_digest = _text(candidate.get("package_digest"))
                candidate_status = _text(candidate.get("status")).lower()
                trial_status = {
                    "accepted": "trial",
                    "promoted": "published",
                    "rejected": "rejected",
                    "stale": "rejected",
                }.get(candidate_status, "trial")
            else:
                # Compatibility only: an old mutable Builder delivery may
                # predate independent Candidate records. Native selections
                # never expand the complete authoring graph on this read path.
                try:
                    state = workflow.get_state("scenario", component_id) if component_type == "scenario" else {}
                except FileNotFoundError:
                    continue
                delivery = state.get("delivery") or {}
                workflow_matches = (delivery.get('candidate_id') == candidate_id
                    and bool(_text(delivery.get('package_digest')))
                    and _text(delivery.get('release_digest')) in {'', release.release_digest})
                if not workflow_matches:
                    continue
                candidate_digest = _text(delivery.get('package_digest'))
                trial_status = _text(delivery.get('status'))

            # One Application channel can project the same release into many
            # rooms, while its isolated Trial has one authoritative activation
            # target. Anchor review and acceptance to that target instead of
            # whichever room happened to request the global changelog.
            notice_selection = selection
            notice_webspace_id = selection.webspace_id
            activation = TrialActivationStore(
                Path(self.state_dir or current_state_dir())
                / "artifact_pipeline/trial-activations"
            ).load(candidate_id) or {}
            activation_candidate = (
                activation.get("candidate_ref")
                if isinstance(activation.get("candidate_ref"), Mapping)
                else {}
            )
            activation_target = (
                activation.get("target")
                if isinstance(activation.get("target"), Mapping)
                else {}
            )
            if (
                not workflow_matches
                and selection.source == "local_trial"
                and not activation_candidate
            ):
                continue
            if activation_candidate:
                if (
                    _text(activation_candidate.get("candidate_id")) != candidate_id
                    or _text(activation_candidate.get("release_digest")) != release.release_digest
                    or _text(activation_candidate.get("package_digest")) != candidate_digest
                ):
                    continue
                if (activation.get("project_ref") or {}).get("kind") == "skill":
                    skill = primary_skill(activation)
                    if not skill or sum(item.get("presentation_ref") == f"skill:{skill}" for item in entrypoints) != 1:
                        continue
                    component_type, component_id = "skill", skill
                target_webspace_id = _text(activation_target.get("webspace_id"))
                if target_webspace_id and target_webspace_id != selection.webspace_id:
                    try:
                        notice_selection = store.get_runtime_selection(
                            target_webspace_id, selection.application_id
                        )
                    except FileNotFoundError:
                        continue
                    if notice_selection.release_digest != release.release_digest:
                        continue
                    notice_webspace_id = target_webspace_id

            published = selection.source == "stable_installation"
            if published:
                trial_status = "published"
            elif workflow_matches and lifecycle._published_candidate_matches(
                state.get("publication") or {}, candidate_id=candidate_id,
                candidate_digest=candidate_digest,
            ):
                # A completed publication whose derived stable projection has
                # not reconciled yet must remain visible as publishing Beta.
                trial_status = "accepted"
            notice = self.record_aprobation(component_type=component_type, component_id=component_id,
                aprobation={"source_kind": "builder_local_trial", "trial": {
                    "candidate_id": candidate_id, "candidate_digest": candidate_digest,
                    "release_digest": release.release_digest, "version": release.project_release.version,
                    "status": trial_status,
                }, "runtime_selection": _runtime_selection_snapshot(notice_selection), "changelog": {"title": application.display["title"],
                    "summary": summary or "Release notes have not been provided."}},
                webspace_id=notice_webspace_id)
            if notice:
                count += 1
        return count

    def accept_local_trial(self, notice_id: str, *, candidate_id: str, candidate_digest: str,
                           webspace_id: str, actor: str) -> dict[str, Any]:
        from adaos.sdk.builder import applications
        from adaos.services.applications.store import ApplicationStore

        notice = self._read()["notices"].get(notice_id)
        if not notice or notice.get("source_kind") != "builder_local_trial":
            raise ValueError("The local Trial notice is unavailable")
        if (notice["candidate"]["id"], notice["candidate"]["digest"]) != (candidate_id, candidate_digest):
            raise ValueError("The reviewed Candidate changed")
        store = ApplicationStore(Path(self.state_dir or current_state_dir()))
        pinned = notice.get("runtime_selection")
        if isinstance(pinned, Mapping) and _text(pinned.get("application_id")):
            application_id = _text(pinned.get("application_id"))
            target_webspace_id = (
                _text(pinned.get("webspace_id"))
                or _text(notice.get("webspace_id"))
                or webspace_id
            )
            try:
                selection = store.get_runtime_selection(target_webspace_id, application_id)
            except FileNotFoundError:
                raise ValueError("The reviewed Candidate RuntimeSelection is no longer available") from None
            expected = {
                "webspace_id": target_webspace_id,
                "application_id": application_id,
                "release_digest": _text(pinned.get("release_digest")),
                "source": _text(pinned.get("source")),
                "runtime_root_ref": _text(pinned.get("runtime_root_ref")),
                "revision": pinned.get("revision"),
            }
            observed = _runtime_selection_snapshot(selection)
            if any(
                value not in (None, "") and observed.get(key) != value
                for key, value in expected.items()
            ):
                raise ValueError("The reviewed Candidate RuntimeSelection changed; reopen its changelog")
            try:
                release = store.get_release(application_id, selection.release_digest)
            except FileNotFoundError:
                raise ValueError("The reviewed Candidate release is no longer available") from None
            if release.accepted_candidate_id != candidate_id:
                raise ValueError("The reviewed Candidate RuntimeSelection changed; reopen its changelog")
        else:
            # Compatibility for notices written before RuntimeSelection identity
            # became part of the review record. New and reconciled notices never
            # rely on this ambient lookup.
            target_webspace_id = _text(notice.get("webspace_id")) or webspace_id
            candidate_release_digest = _text((notice.get("candidate") or {}).get("release_digest"))
            matches = []
            for selection in store.list_webspace_runtime_selections(target_webspace_id):
                try:
                    release = store.get_release(selection.application_id, selection.release_digest)
                except FileNotFoundError:
                    continue
                if (
                    release.accepted_candidate_id == candidate_id
                    and (
                        not candidate_release_digest
                        or selection.release_digest == candidate_release_digest
                    )
                ):
                    matches.append(selection)
            if not matches:
                raise ValueError(
                    "The reviewed Candidate is no longer selected; reopen its changelog"
                )
            if len(matches) != 1:
                raise ValueError("The legacy Candidate notice has no unambiguous RuntimeSelection")
            selection = matches[0]
            application_id = selection.application_id
        result = applications.accept_local_trial(application_id, webspace_id=target_webspace_id,
            candidate_id=candidate_id, candidate_digest=candidate_digest, actor_ref=actor)
        self.reconcile_local_trials(target_webspace_id)
        return result

    def active_component_metadata(
        self,
        component_type: str,
        component_id: str,
        *,
        placement_webspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        notices = self.list_notices(
            component_type=component_type,
            component_id=component_id,
            status="active",
            placement_webspace_id=placement_webspace_id,
        )
        return self._component_metadata(notices)

    def current_component_metadata(
        self,
        component_type: str,
        component_id: str,
        *,
        placement_webspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the latest changeset selected for one runtime placement.

        ``webspace_id`` in :meth:`list_notices` identifies the viewer whose
        read state is projected.  Runtime materialization needs a different
        boundary: a release selected in one webspace must never annotate a
        component rendered in another.  Callers that materialize a webspace
        therefore pass ``placement_webspace_id`` explicitly.
        """
        ref = (_text(component_type).lower(), _text(component_id))
        if not all(ref):
            # Preserve the legacy wildcard behavior of this single-item API.
            return self._component_metadata(self.list_notices(
                component_type=component_type, component_id=component_id, status="current",
                placement_webspace_id=placement_webspace_id,
            ))
        return self.current_component_metadata_batch(
            (ref,), placement_webspace_id=placement_webspace_id,
        ).get(ref)

    def current_component_metadata_batch(
        self,
        component_refs: Iterable[tuple[str, str]],
        *,
        placement_webspace_id: str | None = None,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Observe addressed current notice metadata from one owner revision.

        Component metadata has no viewer filter: only the latest current
        notice per requested component contributes. The release cutover is
        still observed from its owner, not inferred from notice history.
        The prepared base relation is published by the journal owner. Live
        cutover facts are still hydrated at effect; no cached grant or new
        authority is introduced.
        """
        refs = {(_text(kind).lower(), _text(identifier)) for kind, identifier in component_refs}
        refs = {ref for ref in refs if all(ref)}
        if not refs:
            return {}

        placement = _text(placement_webspace_id)
        projection = CurrentNoticeProjection(self.root)
        revision = projection.source_revision(self.state_path)
        prepared = projection.read(
            revision, refs,
            placement_webspace_id=placement if placement_webspace_id is not None else None,
        )
        if (
            prepared is not None
            and all(_text(item.get("status")).lower() in CURRENT_NOTICE_STATES for item in prepared.values())
            and projection.source_revision(self.state_path) == revision
        ):
            # Only immutable/base notice metadata is prepared. The current
            # runtime transition and actual placement readiness still belong
            # to their own owners and are observed for the requested rows.
            for item in prepared.values():
                self._project_core_transition(item, webspace_id=placement or "desktop")
            return prepared

        # Explicit compatibility/error path. A missing, changed or damaged
        # derived snapshot is not an empty current collection. This reader
        # never repairs persistent state or publishes a new revision.
        state = self._read()
        latest: dict[tuple[str, str], Mapping[str, Any]] = {}
        orders: dict[tuple[str, str], tuple[str, str]] = {}
        for notice in state["notices"].values():
            if not isinstance(notice, Mapping):
                continue
            if placement_webspace_id is not None and _text(notice.get("webspace_id")) != placement:
                continue
            if _text(notice.get("status")).lower() not in CURRENT_NOTICE_STATES:
                continue
            component = notice.get("component")
            if not isinstance(component, Mapping):
                continue
            ref = (_text(component.get("type")), _text(component.get("id")))
            if ref not in refs:
                continue
            order = (_text(notice.get("updated_at")), _text(notice.get("notice_id")))
            if ref not in orders or order > orders[ref]:
                orders[ref] = order
                latest[ref] = notice

        return {
            ref: self._metadata_without_viewer(self._project_notice(
                # Viewer fields are removed below, but the authoritative
                # cutover's projection-ready witness must refer to the
                # actual placement, never implicitly to Home.
                dict(notice), state=state, actor="user:local", webspace_id=placement or "desktop",
            ))
            for ref, notice in latest.items()
        }

    @staticmethod
    def _metadata_without_viewer(notice: dict[str, Any]) -> dict[str, Any]:
        # The caller owns this projected copy. Viewer acknowledgements are
        # never part of the component metadata placed into a Webspace.
        notice.pop("viewer_state", None)
        notice.pop("unread", None)
        notice.pop("auto_prompt", None)
        return notice

    @staticmethod
    def _component_metadata(notices: list[dict[str, Any]]) -> dict[str, Any] | None:
        return (
            ComponentUpdateService._metadata_without_viewer(dict(notices[0]))
            if notices else None
        )

    def respond(
        self,
        notice_id: str,
        *,
        action: str,
        actor: str = "user:local",
        webspace_id: str = "desktop",
    ) -> dict[str, Any]:
        token = _text(notice_id)
        action_token = _text(action).lower()
        if action_token not in {"presented", "review_started", "dismiss_auto", "restore_auto"}:
            raise ValueError("component update action must be presented, review_started, dismiss_auto, or restore_auto")
        now = _now()
        with mutation_lock(self.lock_path, timeout_s=30.0):
            state = self._read()
            notice = state["notices"].get(token)
            if not isinstance(notice, Mapping):
                raise KeyError(token)
            viewer_key = _viewer_key(actor, webspace_id)
            view_states = state["viewer_states"]
            view = dict(view_states.get(viewer_key) or {})
            view.setdefault("schema", VIEW_SCHEMA)
            view.setdefault("actor", _text(actor) or "user:local")
            view.setdefault("webspace_id", _text(webspace_id) or "desktop")
            notices = dict(view.get("notices") or {})
            notice_view = dict(notices.get(token) or {})
            if action_token in {"presented", "dismiss_auto", "review_started"}:
                notice_view.setdefault("presented_at", now)
            elif action_token == "restore_auto":
                notice_view.pop("presented_at", None)
            if action_token == "review_started":
                notice_view.setdefault("viewed_at", now)
                notice_view.setdefault("review_started_at", now)
            notices[token] = notice_view
            view["notices"] = notices

            component = notice.get("component") if isinstance(notice.get("component"), Mapping) else {}
            preferences = dict(view.get("component_preferences") or {})
            component_key = _text(component.get("key"))
            preference = dict(preferences.get(component_key) or {})
            if action_token == "dismiss_auto":
                preference["suppress_auto_prompt"] = True
                preference["updated_at"] = now
            elif action_token == "restore_auto":
                preference["suppress_auto_prompt"] = False
                preference["updated_at"] = now
            if component_key:
                preferences[component_key] = preference
            view["component_preferences"] = preferences
            view["updated_at"] = now
            view_states[viewer_key] = view
            # Viewer acknowledgement changes do not alter the owner current
            # metadata relation (including its review sources). Preserve its
            # published revision without decoding/projecting current rows.
            self._write(state, viewer_only=True)
            projected = self._project_notice(dict(notice), state=state, actor=actor, webspace_id=webspace_id)
        return projected

    def _project_notice(
        self,
        notice: dict[str, Any],
        *,
        state: Mapping[str, Any],
        actor: str,
        webspace_id: str,
        include_core_transition: bool = True,
    ) -> dict[str, Any]:
        viewer_key = _viewer_key(actor, webspace_id)
        raw_view = (state.get("viewer_states") or {}).get(viewer_key) or {}
        notice_view = dict((raw_view.get("notices") or {}).get(_text(notice.get("notice_id"))) or {})
        component = notice.get("component") if isinstance(notice.get("component"), Mapping) else {}
        preference = dict((raw_view.get("component_preferences") or {}).get(_text(component.get("key"))) or {})
        unread = not bool(_text(notice_view.get("viewed_at")))
        notice["viewer_state"] = notice_view
        notice["unread"] = unread
        candidate = notice.get("candidate") or {}
        source = (state.get("review_sources") or {}).get(candidate.get("id"))
        if (source and notice.get("source_kind") == "builder_local_trial"
                and candidate.get("digest") == source["candidate_ref"]["package_digest"]
                and candidate.get("release_digest") == source["candidate_ref"]["release_digest"]
                and (component.get("type"), component.get("id")) == review_component(source)
                and notice.get("webspace_id") == source["target"]["webspace_id"]):
            notice["review_source"] = {key: copy.deepcopy(source[key]) for key in
                                       ("change_set_id", "changes", "ticket_ids", "changed_path_count", "tests")}
            if (source.get("verdict") == "accept_result" and notice.get("stage") == "beta"
                    and notice.get("review_state") in {"pending", "publishing", "reviewed"}):
                notice["review_state"] = "reviewed"
                notice["transition"] = {**(notice.get("transition") or {}), "state": "reviewed",
                                        "requires_user_decision": False, "workspace_committed": False}
            notice["ticket_ids"] = list(dict.fromkeys([*notice["ticket_ids"], *source["ticket_ids"]]))
            if source["changes"] and not notice["changes"]:
                notice["changes"] = list(source["changes"])
                if notice["summary"] == "Release notes have not been provided.":
                    notice["summary"] = source["changes"][0]
        # A closed batch stays available as unread history without prompting
        # again after reload. Component preferences also cover future notices.
        notice["auto_prompt"] = (
            unread
            and not bool(_text(notice_view.get("presented_at")))
            and not bool(preference.get("suppress_auto_prompt"))
        )
        if include_core_transition:
            self._project_core_transition(notice, webspace_id=webspace_id)
        return notice

    def _project_core_transition(self, notice: dict[str, Any], *, webspace_id: str) -> None:
        """Notices are history, never authority for a pending Application cutover."""
        if notice.get("source_kind") != "builder_local_trial":
            return
        application_id = _text((notice.get("runtime_selection") or {}).get("application_id"))
        candidate = notice.get("candidate") or {}
        candidate_id = _text(candidate.get("id"))
        digest = _text(candidate.get("release_digest"))
        if not application_id or not candidate_id or not digest:
            return
        from .applications.runtime_channel import ApplicationRuntimeChannel
        from .applications.runtime_transition import ApplicationRuntimeTransition
        from .applications.transition_observation import observe_transition

        runner = ApplicationRuntimeTransition(ApplicationRuntimeChannel(
            Path(self.state_dir or current_state_dir()), application_id))
        record = runner.current(f"application-stable:{application_id}:{candidate_id}")
        if not record or (record.get("intent") or {}).get("target", {}).get("release_digest") != digest:
            return
        progress = observe_transition(record)
        if progress["status"] == "cancelled":
            return
        committed = progress["status"] == "succeeded"
        notice["transition"] = {**(notice.get("transition") or {}),
            "state": "accepted" if committed else (
                "publishing" if progress["status"] == "applying" else "recovery_required"),
            "requires_user_decision": False, "workspace_committed": committed,
            "release_digest": digest, "progress": progress}
        if committed:
            notice.update(stage="stable", status="accepted", review_state="accepted")
            from .applications.materialization import request_path, _materialization_identity, live_projection_ready
            from .applications.store import ApplicationStore

            state = Path(self.state_dir or current_state_dir())
            path = request_path(state, application_id)
            materialization = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            selections = ApplicationStore(state).list_application_runtime_selections(application_id)
            rooms = sorted(set(materialization.get("webspace_ids", [])) | {s.webspace_id for s in selections})
            expected = _materialization_identity(application_id, selections, rooms,
                materialization.get("priority_webspace_ids", []))
            ready = (materialization.get("request_digest") == expected and any(
                item.get("webspace_id") == webspace_id and item.get("ok")
                for item in materialization.get("observations", [])))
            ready = ready or live_projection_ready(application_id, digest, webspace_id,
                since=progress.get("updated_at"))
            notice["transition"]["projection_ready"] = bool(ready)
            if not ready:
                notice["transition"]["state"] = "activating"

    def _read(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {
                "schema": STATE_SCHEMA,
                "notices": {},
                "viewer_states": {},
            }
        value = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(value, Mapping):
            raise ValueError("component update state is corrupt")
        notices = value.get("notices")
        viewer_states = value.get("viewer_states")
        if not isinstance(notices, Mapping) or not isinstance(viewer_states, Mapping):
            raise ValueError("component update state is corrupt")
        return {
            "schema": STATE_SCHEMA,
            "notices": dict(notices),
            "viewer_states": dict(viewer_states),
            "review_sources": dict(value.get("review_sources") or {}),
        }

    def _compile_current_metadata(self, state: Mapping[str, Any]) -> tuple[CurrentNoticeRow, ...]:
        """Prepare the latest base notice per exact component/placement.

        An unscoped legacy ambient view has its own latest relation;
        neither that nor a scoped room view includes viewer receipts.
        """
        latest: dict[tuple[str, str, str, str], Mapping[str, Any]] = {}
        orders: dict[tuple[str, str, str, str], tuple[str, str]] = {}
        for notice in (state.get("notices") or {}).values():
            if not isinstance(notice, Mapping) or _text(notice.get("status")).lower() not in CURRENT_NOTICE_STATES:
                continue
            component = notice.get("component")
            if not isinstance(component, Mapping):
                continue
            kind, identifier = _text(component.get("type")), _text(component.get("id"))
            if not kind or not identifier:
                continue
            placement = _text(notice.get("webspace_id"))
            order = (_text(notice.get("updated_at")), _text(notice.get("notice_id")))
            for key in ((kind, identifier, "all", ""), (kind, identifier, "room", placement)):
                if key not in orders or order > orders[key]:
                    orders[key] = order
                    latest[key] = notice

        encoded: dict[int, str] = {}
        review_state = {"review_sources": state.get("review_sources") or {}}
        rows = []
        for key, notice in sorted(latest.items()):
            # The same base notice can be the room's and the unscoped
            # latest value. Compile it once, not once per observer or scope.
            identity = id(notice)
            if identity not in encoded:
                base = self._metadata_without_viewer(self._project_notice(
                    dict(notice), state=review_state, actor="user:local",
                    webspace_id=_text(notice.get("webspace_id")) or "desktop",
                    include_core_transition=False,
                ))
                encoded[identity] = json.dumps(base, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            rows.append((*key, encoded[identity]))
        return tuple(rows)

    def prepare_current_metadata(self) -> bool:
        """Owner maintenance/repair, never executed by a passive reader."""
        projection = CurrentNoticeProjection(self.root)
        if not self.state_path.is_file():
            return True
        if projection.is_current(projection.source_revision(self.state_path), verify=True):
            return True
        with mutation_lock(self.lock_path, timeout_s=5.0):
            if not self.state_path.is_file():
                return True
            if projection.is_current(projection.source_revision(self.state_path), verify=True):
                return True
            self._write(self._read(), force_current_projection=True)
            return projection.is_current(projection.source_revision(self.state_path), verify=True)

    def _write(
        self, state: Mapping[str, Any], *, force_current_projection: bool = False, viewer_only: bool = False,
    ) -> None:
        projection = CurrentNoticeProjection(self.root)
        rows = ()
        revision = None
        if viewer_only:
            # Only respond() uses this path, while holding the journal lock.
            # Missing/obsolete legacy publication is still unknown and the
            # owner preparation loop, not an acknowledgement, repairs it.
            revision = projection.source_revision(self.state_path)
        else:
            try:
                rows = self._compile_current_metadata(state)
                revision = projection.revision(rows)
            except (ValueError, TypeError, KeyError, OSError, RuntimeError, AttributeError) as exc:
                # A derived metadata failure must not reject or misreport the
                # authoritative journal mutation.
                _log.warning("ComponentUpdate current metadata compilation unavailable error_type=%s", type(exc).__name__)
        # Keep the compact semantic revision at the start of the existing
        # atomic owner document. Prior readers ignore this additive field.
        payload = {"schema": STATE_SCHEMA, "current_metadata_revision": revision}
        payload.update({key: value for key, value in state.items()
                        if key not in {"schema", "current_metadata_revision"}})
        atomic_write_json(self.state_path, payload)
        if not viewer_only and revision is not None and (force_current_projection or not projection.is_current(revision)):
            try:
                projection.publish(revision, rows)
            except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as exc:
                # Source is committed; an old/missing projection cannot
                # match its revision and will fall back to the owner read.
                _log.warning("ComponentUpdate current metadata publication unavailable error_type=%s", type(exc).__name__)


__all__ = [
    "ACTIVE_NOTICE_STATES",
    "CURRENT_NOTICE_STATES",
    "ComponentUpdateService",
    "NOTICE_SCHEMA",
    "STATE_SCHEMA",
    "VIEW_SCHEMA",
]
