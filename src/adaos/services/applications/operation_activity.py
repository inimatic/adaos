"""Observe retained Application operations through the existing WebUI stream."""

import asyncio
from collections.abc import Mapping
import copy
import logging
from pathlib import Path
import re
import threading
import time

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.eventbus import emit

from .development import ApplicationDevelopmentCoordinator
from .store import ApplicationStore
from .transition_observation import observed_finalization_task, operation_task, operation_task_action_fields


RECEIVER = "applications.operation_activity"
_LOG = logging.getLogger(__name__)
_LOCK = threading.RLock()
_SUBSCRIPTIONS: dict[tuple[Path, str, str], set[str]] = {}
_LAST: dict[tuple[Path, str, str], str] = {}
_TASKS: dict[Path, asyncio.Task] = {}
_STAGES = ("testing", "verification", "publishing", "confirming")


def _publication_task(operation, candidate_version):
    status = operation["status"]
    stage = operation.get("stage")
    task = {"id": operation["operation_id"], "revision": operation["revision"],
            "label_key": "publication_beta" if operation["action"] == "publish_prerelease" else "publication_stable",
            "version": candidate_version, "started_at": operation["created_at"], "updated_at": operation["updated_at"],
            "status": {"planned": "queued", "applying": "running", "succeeded": "completed"}.get(status, status)}
    failure = (operation.get("result") or {}).get("error") or {}
    reason = str(operation.get("recovery_reason") or "")
    code = failure.get("code") if isinstance(failure, Mapping) else None
    if "SourceValidationEnvironmentChanged:" in reason:
        code = "CandidateTestEnvironmentChanged"
        stage = stage or "testing"
    elif "SourceValidationUnavailable:" in reason:
        code = ("CandidateTestEnvironmentChanged" if "Core or test environment changed during validation" in reason
                else "CandidateTestExecutionUnavailable")
        stage = stage or "testing"
    elif "passed Application Final Verification for publication is required" in reason:
        code = "PublicationVerificationRequired"
        stage = stage or "verification"
    if code in {"CandidateTestEnvironmentChanged", "CandidateTestExecutionUnavailable", "PublicationVerificationRequired", "TrialRuntimeNotSelected",
                "CandidateTestsFailed", "CandidateTestPlanMissing", "CandidateTestSourceUnavailable"}:
        task.update(status="failed", error_key=code)
    if stage in _STAGES or stage == "queued":
        index = _STAGES.index(stage) if stage in _STAGES else 0
        if stage in _STAGES:
            task["stage_id"] = stage
        task["progress"] = {"completed": len(_STAGES) if status == "succeeded" else index, "total": len(_STAGES)}
        task["stages"] = [{"id": name, "label": name, "status": "completed" if i < index or status == "succeeded"
            else "running" if name == stage and task["status"] == "running"
            else "failed" if i == index and task["status"] == "failed" else "pending"} for i, name in enumerate(_STAGES)]
    if stage == "testing" and operation.get("test_suite"):
        task["test_suite"] = operation["test_suite"]
    if operation.get("test_recheck_pending"):
        task["message"] = "The test environment changed. A fresh test run for this Beta is queued."
    return task


def activity_snapshot(state: Path, application_id: str, webspace_id: str, *, require_addressed: bool = False) -> dict:
    """Observe the Application's operations; Webspace identifies stream delivery only.

    Acceptance, installation, update and channel publication affect the local
    Application or its distribution, not a particular observing placement.
    Historical plans may record the origin/initial placement Webspace; that
    provenance must never hide a global operation or its recovery controls.
    """
    store = ApplicationStore(state)
    rows = []
    seen = set()
    for operation in store.list_operations(application_id, require_addressed=require_addressed):
        action = operation.plan.get("action")
        finalization = action == "promote_stable" and (operation.result.get("confirmation") or {}).get("confirmed")
        if finalization:
            label = "accept_stable"
            task = observed_finalization_task(operation, state)
            failure_code = ((operation.result.get("execution") or {}).get("failure") or {}).get("code")
            if failure_code == "CandidateTestSourceUnavailable" and operation.status == "unknown":
                task["error_key"] = "StableTestSourceRecoveryRequired"
            elif failure_code == "CandidateTestExecutionUnavailable":
                task["error_key"] = "StableChecksInterrupted"
            elif (operation.recovery_reason == "PublicationPreflightRejected" and operation.status == "failed"
                  and failure_code == "FinalizationBlocked"
                  and not (operation.result.get("execution") or {}).get("preflight_check")):
                task["error_key"] = "StablePreflightRecovered"
        elif operation.kind in {"install", "update"}:
            label = ("automatic_update" if operation.actor_ref == "service:application-auto-update"
                     else operation.kind)
            if operation.status == "planned" and label != "automatic_update":
                continue
            task = operation_task(operation.to_dict())
            if label == "automatic_update" and operation.status == "planned":
                from .auto_update import automatic_update_blockers
                if automatic_update_blockers(operation.plan):
                    task["error_key"] = "AutomaticUpdateReviewRequired"
                else:
                    task.update(status="queued")
                    task.pop("message", None)
                    task.pop("error", None)
        else:
            continue
        unresolved = finalization and operation.status in {"applying", "unknown", "reconciling"}
        if label in seen and not unresolved and task["status"] not in {"queued", "running", "input_required"}:
            continue
        seen.add(label)
        version = operation.plan.get("target_version")
        if not version and operation.plan.get("release_digest"):
            try:
                version = store.get_release(application_id, operation.plan["release_digest"]).project_release.version
            except FileNotFoundError:
                pass
        task.update(label_key=label, version=version)
        rows.append({"task": task, "next_action": None, **operation_task_action_fields(operation.to_dict())})

    from adaos.services.artifact_pipeline.candidates import CandidateStore
    candidates = CandidateStore(state / "artifact_pipeline" / "candidates")
    coordinator = ApplicationDevelopmentCoordinator(state, require_addressed=require_addressed)
    summaries = sorted(coordinator.summaries(application_id, actions=("publish_prerelease", "publish_to_registry")),
        key=lambda item: (item["created_at"], item["operation_id"]), reverse=True)
    for summary in summaries:
        action = summary["action"]
        if action not in {"publish_prerelease", "publish_to_registry"}:
            continue
        if action in seen and summary["status"] not in {"applying", "planned"}:
            continue
        operation = coordinator.get(summary["operation_id"])
        intent = operation.get("intent") or {}
        latest = action not in seen
        seen.add(action)
        version = None
        try:
            if intent.get("candidate_id"):
                version = candidates.load(intent["candidate_id"]).version
            elif intent.get("release_digest"):
                version = store.get_release(application_id, intent["release_digest"]).project_release.version
        except FileNotFoundError:
            pass
        task = _publication_task(operation, version)
        row = {"task": task}
        result = operation.get("result") or {}
        ticket = str(result.get("development_ticket_id") or "")
        actions = []
        if re.fullmatch(r"dticket\.[A-Za-z0-9_-]{1,100}", ticket):
            actions.append({"type": "open_dev_ticket", "ticket_id": ticket})
        if (latest and (operation["status"] == "unknown"
                or operation["status"] == "failed" and (operation.get("result") or {}).get("status") == "blocked")):
            actions.append({"type": "continue_publication", "operation_id": operation["operation_id"]})
        if actions:
            row["next_action"] = actions[0]
            if len(actions) > 1:
                row["next_actions"] = actions
        rows.append(row)
    rows.sort(key=lambda row: row["task"].get("updated_at", ""), reverse=True)
    return {"items": rows}


def _scope(event, owner):
    payload = getattr(event, "payload", None)
    if not isinstance(payload, Mapping) or payload.get("receiver") != RECEIVER:
        return None
    params = payload.get("params")
    application_id = str(params.get("application_id") or "") if isinstance(params, Mapping) else ""
    webspace_id = str(payload.get("webspace_id") or payload.get("workspace_id") or "desktop")
    if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) for value in (application_id, webspace_id)):
        return None
    return Path(owner.paths.state_dir()), webspace_id, application_id


def _observe_activity(owner, scope):
    state, webspace_id, application_id = scope
    from .registry_navigation import NavigationProjectionUnavailable
    authority = getattr(owner, "authority_context", None) or owner
    try:
        data = activity_snapshot(state, application_id, webspace_id,
                                 require_addressed=bool(getattr(authority, "application_registry_profile_required", False)))
    except NavigationProjectionUnavailable as exc:
        # Preserve the last observation; the next bounded worker tick will
        # publish a fresh cut once the owner has settled its obligations.
        _LOG.debug("Application activity observation deferred reason=%s", exc.reason_code)
        return None
    return data, canonical_payload_digest(data)


def _publish_activity(owner, scope, observation, *, initial=False):
    _, webspace_id, application_id = scope
    data, digest = observation
    with _LOCK:
        if not initial and (scope not in _SUBSCRIPTIONS or _LAST.get(scope) == digest):
            return
        if scope in _SUBSCRIPTIONS:
            _LAST[scope] = digest
    # WebUI may normalize the stream to the selected node. The Webspace and
    # application parameters alone do not identify its authoritative producer.
    node_id = str(getattr(getattr(owner, "config", None), "node_id", "") or "")
    emit(owner.bus, "io.out.stream.publish", {
        "receiver": RECEIVER, "data": copy.deepcopy(data), "ts": time.time(),
        "_meta": {"webspace_id": webspace_id, "node_id": node_id,
                  "params": {"application_id": application_id}},
    }, "core.applications.operation_activity")


def _send(owner, scope, *, initial=False):
    observation = _observe_activity(owner, scope)
    if observation is not None:
        _publish_activity(owner, scope, observation, initial=initial)


def _change_subscription(owner, event):
    scope = _scope(event, owner)
    if scope is None:
        return
    data = event.payload
    token = str(data.get("subscription_id") or data.get("connection_id") or "command")
    with _LOCK:
        if data.get("action") == "unsubscribed":
            subscribers = _SUBSCRIPTIONS.get(scope, set())
            subscribers.discard(token)
            if not subscribers:
                _SUBSCRIPTIONS.pop(scope, None)
                _LAST.pop(scope, None)
        else:
            _SUBSCRIPTIONS.setdefault(scope, set()).add(token)


def _read_subscriptions(owner, state: Path):
    with _LOCK:
        scopes = [scope for scope in _SUBSCRIPTIONS if scope[0] == state]
    # Application activity is an owner observation. Each subscribed Webspace
    # still has its own delivery and last-published revision for this tick.
    activities = {}
    for scope in scopes:
        application_id = scope[2]
        try:
            if application_id not in activities:
                activities[application_id] = None
                activities[application_id] = _observe_activity(owner, scope)
            if (observation := activities[application_id]) is not None:
                _publish_activity(owner, scope, observation)
        except (OSError, ValueError, RuntimeError):
            _LOG.warning("Application activity read failed application=%s", application_id, exc_info=True)


async def _observe(owner, state: Path):
    from adaos.services.operation_registry import OperationRegistry, PAGE_SIZE
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized
    from adaos.services.storage.owner_protocol import StorageOwnerUnavailable
    from adaos.services.tool_continuations import _database

    registry = None
    continuation_db = _database(owner)
    core_attempt_write = None
    last_owner_error = None
    try:
        while True:
            indexed = 0
            try:
                if registry is None:
                    registry = await asyncio.to_thread(OperationRegistry.from_context, owner)
                if runtime_shared_state_write_authorized():
                    try:
                        indexed = await asyncio.to_thread(registry.project_application_events)
                    except StorageOwnerUnavailable:
                        raise
                    except Exception:
                        _LOG.exception("Unable to index the retained Application operation journal")
                    try:
                        continuations = await asyncio.to_thread(registry.project_continuation_events, continuation_db, PAGE_SIZE)
                        indexed = max(indexed, continuations)
                    except StorageOwnerUnavailable:
                        raise
                    except Exception:
                        _LOG.exception("Unable to index the retained continuation journal")
                    try:
                        core_attempt_write, count = await asyncio.to_thread(registry.project_core_update_events, core_attempt_write)
                        indexed = max(indexed, count)
                    except StorageOwnerUnavailable:
                        raise
                    except Exception:
                        _LOG.exception("Unable to index the Supervisor update history")
                    last_owner_error = None
            except StorageOwnerUnavailable as exc:
                # A single owner outage is not three independent failures.
                # Keep unrelated activity subscribers working, and replay
                # retained projection pages on a later bounded iteration.
                if last_owner_error != str(exc):
                    _LOG.warning("Operation index temporarily unavailable: %s", exc)
                last_owner_error = str(exc)
                registry = None
                indexed = 0
            await asyncio.to_thread(_read_subscriptions, owner, state)
            await asyncio.sleep(0.1 if indexed == PAGE_SIZE else 2)
    finally:
        _TASKS.pop(state, None)


def bind_operation_activity(bus, owner):
    """Use the Core bus for a Core-owned stream, with journal reads off the event loop."""
    state = Path(owner.paths.state_dir())

    async def on_snapshot_requested(event):
        if scope := _scope(event, owner):
            await asyncio.to_thread(_send, owner, scope, initial=True)

    def on_subscription_changed(event):
        _change_subscription(owner, event)

    async def on_runtime_ready(_event):
        if state not in _TASKS or _TASKS[state].done():
            _TASKS[state] = asyncio.create_task(_observe(owner, state), name="application-activity-stream")

    bus.subscribe("webio.stream.snapshot.requested", on_snapshot_requested)
    bus.subscribe("webio.stream.subscription.changed", on_subscription_changed)
    bus.subscribe("sys.ready", on_runtime_ready)
