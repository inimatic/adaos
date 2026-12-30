"""Rebuildable Core work queue for derived Application UI materialization."""
from __future__ import annotations

import asyncio
import json
from uuid import uuid4
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from adaos.domain.application import utc_now
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from .runtime_channel import is_runtime_channel_record_key, runtime_channel_record_key
from .store import ApplicationStore


_WAKEUPS: dict[Path, MaterializationWakeup] = {}
_MAX_ADDRESS_BATCH = 32


class MaterializationWakeup:
    """Wake lifecycle reconciliation for committed navigation and UI work."""

    def __init__(self, state: Path) -> None:
        self.state = Path(state).absolute()
        self._loop = asyncio.get_running_loop()
        self._event = asyncio.Event()
        self._lock = Lock()
        self._pending: set[str] = set()
        self._navigation_ready = False

    def register(self) -> None:
        _WAKEUPS[self.state] = self

    def close(self) -> None:
        if _WAKEUPS.get(self.state) is self:
            _WAKEUPS.pop(self.state, None)

    def notify(self, application_id: str) -> None:
        with self._lock:
            if len(self._pending) >= _MAX_ADDRESS_BATCH:
                return  # The periodic pass owns work outside this hint batch.
            if not self._pending:
                try:
                    self._loop.call_soon_threadsafe(self._event.set)
                except RuntimeError:  # The runtime can retire after the durable write.
                    return
            self._pending.add(application_id)

    def notify_navigation_ready(self) -> None:
        def wake() -> None:
            self._navigation_ready = True
            self._event.set()

        try:
            self._loop.call_soon_threadsafe(wake)
        except RuntimeError:
            return

    async def wait(self, timeout: float) -> set[str] | None:
        try:
            await asyncio.wait_for(self._event.wait(), timeout=timeout)
        except TimeoutError:
            return None
        with self._lock:
            if self._navigation_ready:
                # Resume the full pass while retaining any addressed UI work.
                self._navigation_ready = False
                if not self._pending:
                    self._event.clear()
                return None
            pending, self._pending = self._pending, set()
            self._event.clear()
        return pending


def wake_reconciliation_after_navigation(state: Path) -> None:
    if (wakeup := _WAKEUPS.get(state.absolute())) is not None:
        wakeup.notify_navigation_ready()


@dataclass(slots=True)
class MaterializationDispatch:
    sequence: int = 0
    priority_streak: int = 0


def live_projection_ready(application_id: str, release_digest: str, webspace_id: str, *, since: str | None) -> bool:
    """Core-validated applied generation can precede background queue receipts.

    This reads bounded Core metadata, never a browser-supplied release claim or
    a YDoc/HTTP snapshot. Require a generation published after the cutover.
    """
    from adaos.services.yjs.projection_convergence import snapshot

    if not since:
        return False
    boundary = datetime.fromisoformat(since.replace('Z', '+00:00'))
    if boundary.tzinfo is None:
        return False
    current = snapshot(webspace_id)
    identity = current.get('identity') or {}
    return bool(current.get('state') == 'applied'
        and identity.get('application_id') == application_id
        and identity.get('application_release_digest') == release_digest
        and float(current.get('published_at') or 0) >= boundary.timestamp())


def materialization_request_name(application_id: str) -> str:
    return runtime_channel_record_key(application_id) + ".json"


def request_path(state: Path, application_id: str) -> Path:
    return Path(state) / "applications/materialization_requests" / materialization_request_name(application_id)


def request_materialization(owner: Any, application_id: str, *, webspace_ids=()) -> dict:
    authority = getattr(owner, "authority_context", None) or owner
    state = Path(authority.paths.state_dir())
    snapshot = ApplicationStore(state).read_application_runtime_channel(application_id)
    receipt = _record_materialization_request(state, application_id, snapshot.placements, webspace_ids,
                                              selected_edition=snapshot.selected_edition)
    if receipt.get("pending") and (wakeup := _WAKEUPS.get(state.absolute())) is not None:
        wakeup.notify(application_id)
    return receipt


def _materialization_identity(application_id: str, selections, rooms, priority, *, selected_edition=None) -> str:
    payload = {"application_id": application_id,
               "selections": [s.to_dict() for s in sorted(selections, key=lambda item: item.webspace_id)],
               "webspace_ids": rooms}
    if not selections and selected_edition is not None:
        # Existing placed receipts already carry the exact edition through
        # their real placement revisions. Preserve those identities across
        # migration. A selected-but-unplaced channel needs its own witness.
        payload["selected_edition"] = selected_edition.to_dict()
    # Preserve pre-priority request identities: deploying a scheduling hint
    # must not invalidate and rebuild every completed Application projection.
    if priority:
        payload["priority_webspace_ids"] = priority
    return canonical_payload_digest(payload)


def _room_materialization_witnesses(application_id, selections, rooms, *, selected_edition=None):
    """An edition change affects its rooms; an unrelated placement does not."""
    edition = selected_edition.to_dict() if selected_edition is not None else None
    by_room = {item.webspace_id: item.to_dict() for item in selections}
    return {
        room: canonical_payload_digest({
            "application_id": application_id, "webspace_id": room,
            "selected_edition": edition, "placement": by_room.get(room),
        }) for room in rooms
    }


def _record_materialization_request(state: Path, application_id: str, selections, webspace_ids, *,
                                    retained_webspace_ids=(), expected_request_digest: str | None = None,
                                    preserve_priority: bool = False, selected_edition=None) -> dict:
    priority = sorted(set(webspace_ids))
    explicit_rooms = set(priority) if not preserve_priority and expected_request_digest is None else set()
    path = request_path(state, application_id)
    with mutation_lock(path.with_suffix(".lock")):
        prior = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if expected_request_digest is not None and prior.get("request_digest") != expected_request_digest:
            return {"status": "superseded"}
        if preserve_priority:
            # A startup/catalog recovery must not replace an addressed
            # request or make it wait as ambient work.
            priority = sorted(set(priority) | set(prior.get("priority_webspace_ids", ())))
            retained_webspace_ids = set(retained_webspace_ids) | set(prior.get("webspace_ids", ()))
        rooms = sorted(set(priority) | set(retained_webspace_ids) | {s.webspace_id for s in selections})
        identity = _materialization_identity(application_id, selections, rooms, priority, selected_edition=selected_edition)
        witnesses = _room_materialization_witnesses(application_id, selections, rooms, selected_edition=selected_edition)
        witness_digest = canonical_payload_digest(witnesses)
        if prior.get("request_digest") == identity and prior.get("status") in {"pending", "completed"}:
            if prior.get("room_witnesses") != witnesses or prior.get("room_witnesses_digest") != witness_digest:
                # The unchanged full request digest qualifies this native
                # cut even for an older receipt without per-room witnesses.
                atomic_write_json(path, {**prior, "room_witnesses": witnesses,
                                        "room_witnesses_digest": witness_digest})
            return {"ok": prior["status"] == "completed", "pending": prior["status"] != "completed",
                    "status": "refreshed" if prior["status"] == "completed" else "refresh_pending",
                    "request_digest": identity, "webspace_ids": rooms}
        requested_at = utc_now()
        # A background catalog reconciliation preserves the time a user or
        # lifecycle operation actually requested this priority room.
        priority_at = requested_at
        if expected_request_digest is not None or (preserve_priority and prior):
            priority_at = prior.get("priority_requested_at") or prior["requested_at"]
        old_witnesses = prior.get("room_witnesses")
        if (not isinstance(old_witnesses, dict)
                or prior.get("room_witnesses_digest") != canonical_payload_digest(old_witnesses)):
            old_witnesses = {}
        retained = [
            item for item in prior.get("observations", ())
            if isinstance(item, dict) and item.get("webspace_id") in witnesses
            and item["webspace_id"] not in explicit_rooms
            and old_witnesses.get(item["webspace_id"]) == witnesses[item["webspace_id"]]
        ]
        complete = bool(rooms) and {
            item["webspace_id"] for item in retained if item.get("ok") is True
        } == set(rooms)
        atomic_write_json(path, {"schema": "adaos.application.materialization_request.v1",
            "application_id": application_id, "request_digest": identity, "webspace_ids": rooms,
            "priority_webspace_ids": priority,
            "room_witnesses": witnesses, "room_witnesses_digest": witness_digest,
            "observations": retained,
            **({"priority_requested_at": priority_at} if priority else {}),
            "last_dispatch": int(prior.get("last_dispatch") or 0),
            "priority_streak": int(prior.get("priority_streak") or 0),
            "status": "completed" if complete else "pending", "requested_at": requested_at, "attempts": 0})
    return {"ok": complete, "pending": not complete, "status": "refreshed" if complete else "refresh_pending",
            "request_digest": identity, "webspace_ids": rooms}


def recover_materialization_requests(owner: Any, *, application_ids: set[str] | None = None) -> dict:
    """Recover missing/changed stable selection receipts through one queue.

    Serving updates supply their affected Applications. Startup takes its
    candidate scope from the prepared registry. A completed identical request
    stays complete. The bounded scheduler rebuilds rooms from current navigation.
    """
    owner = getattr(owner, "authority_context", None) or owner
    if application_ids is not None and not application_ids:
        return {"status": "not_required", "requests": []}
    from adaos.services.workspaces.index import deleted_workspace_ids
    from .registry_navigation import NavigationProjectionUnavailable
    from .runtime_channel import RuntimeChannelConflict

    retired = deleted_workspace_ids()
    state = Path(owner.paths.state_dir())
    store = ApplicationStore(state)
    recovery_scope = None
    deferred = False
    if getattr(owner, "application_registry_profile_required", False):
        if application_ids is None:
            navigation = store._navigation_projection()
            deleted = tuple(sorted(retired))
            try:
                recovery_scope = navigation.workspace_materialization_recovery_scope(deleted)
            except NavigationProjectionUnavailable as exc:
                return {"status": "deferred", "reason": exc.reason_code, "requests": []}
            if recovery_scope is None:
                return {"status": "deferred", "reason": "registry_profile_unprepared", "requests": []}
            application_ids = set(recovery_scope[0])
            deferred = bool(recovery_scope[1])
        channels = []
        for app_id in sorted(application_ids):
            try:
                channels.append(store.read_application_runtime_channel(app_id, require_addressed=True))
            except (NavigationProjectionUnavailable, RuntimeChannelConflict):
                if recovery_scope is None:
                    raise
                deferred = True
        if recovery_scope is not None:
            try:
                current_scope = navigation.workspace_materialization_recovery_scope(deleted)
            except NavigationProjectionUnavailable as exc:
                return {"status": "deferred", "reason": exc.reason_code, "requests": []}
            if current_scope != recovery_scope:
                return {"status": "deferred", "reason": "registry_materialization_scope_changed", "requests": []}
    else:
        channels, _ = store.runtime_channel_catalog_snapshot(include_pending=False)
    selected = {}
    for snapshot in channels:
        app_id = snapshot.application_id
        if application_ids is not None and app_id not in application_ids:
            continue
        edition = snapshot.selected_edition
        if (edition is not None and edition.source == "stable_installation" and edition.runtime_root_ref == "workspace"
                and any(item.webspace_id not in retired for item in snapshot.placements)):
            selected[app_id] = snapshot
    requests = [
        {"application_id": app_id, **_record_materialization_request(
            state, app_id, selected[app_id].placements, (), preserve_priority=True,
            selected_edition=selected[app_id].selected_edition)}
        for app_id in sorted(selected)
    ]
    if deferred:
        return {"status": "deferred", "reason": "registry_materialization_scope_pending", "requests": requests}
    return {"status": "queued" if any(item["pending"] for item in requests)
            else "receipts_current" if requests else "not_required", "requests": requests}


@dataclass(slots=True)
class _ProjectionRequest:
    path: Path
    record: dict
    priority: set[str]
    observations: dict[str, dict]
    priority_requested_at: float
    last_served_at: float
    last_dispatch: int


def _prepare_materialization_work(state: Path, limit: int, room_limit: int, now: datetime, *, allow_ambient: bool = True,
                                  application_ids: set[str] | None = None, dispatch: MaterializationDispatch | None = None):
    """One metadata snapshot per tick; no filesystem work on the Yjs owner."""
    from .registry_navigation import NavigationProjectionUnavailable
    from .runtime_channel import RuntimeChannelConflict

    scoped = application_ids is not None
    if scoped:
        paths = sorted(request_path(state, identity) for identity in application_ids)
    else:
        paths = sorted((state / "applications/materialization_requests").glob("*.json"))
    if not paths:
        return []
    store = ApplicationStore(state)
    grouped = {}
    keys = None
    if not scoped:
        # Both durable owners address the Application by the same SHA-256 key.
        # Historical filenames outside that format retain the legacy inventory.
        stems = {path.stem for path in paths}
        if all(is_runtime_channel_record_key(stem) for stem in stems):
            keys = stems
        channels, _ = store.runtime_channel_catalog_snapshot(
            include_pending=False, channel_record_keys=keys,
        )
        grouped = {snapshot.application_id: snapshot for snapshot in channels}
    due = []
    now_ts = now.timestamp()
    dispatch = dispatch if dispatch is not None else MaterializationDispatch()
    sequence, priority_streak = dispatch.sequence, dispatch.priority_streak
    revised = 0
    for path in paths:
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        if int(request.get("last_dispatch") or 0) > sequence:
            sequence = request["last_dispatch"]
            priority_streak = int(request.get("priority_streak") or 0)
        application_id = request["application_id"]
        addressed = (scoped or keys is not None) and materialization_request_name(application_id) == path.name
        if scoped and (request.get("status") == "completed" or not addressed):
            continue
        if scoped or (keys is not None and not addressed):
            try:
                snapshot = store.read_application_runtime_channel(application_id, require_addressed=scoped)
            except (NavigationProjectionUnavailable, RuntimeChannelConflict):
                continue
        else:
            snapshot = grouped.get(application_id)
        selections = snapshot.placements if snapshot else ()
        edition = snapshot.selected_edition if snapshot else None
        rooms = sorted(set(request["webspace_ids"]) | {s.webspace_id for s in selections})
        expected = _materialization_identity(request["application_id"], selections, rooms,
                                             request.get("priority_webspace_ids", []), selected_edition=edition)
        witnesses = request.get("room_witnesses")
        if (request.get("request_digest") != expected or not isinstance(witnesses, dict)
                or set(witnesses) != set(rooms) or not request.get("room_witnesses_digest")):
            if revised >= limit:
                continue
            saved = _record_materialization_request(state, request["application_id"], selections,
                request.get("priority_webspace_ids", []), retained_webspace_ids=rooms,
                expected_request_digest=request["request_digest"], selected_edition=edition)
            if saved["status"] == "superseded":
                continue
            request = json.loads(path.read_text(encoding="utf-8"))
            revised += 1
        if request.get("status") == "completed":
            continue
        priority = set(request.get("priority_webspace_ids", []))
        previous = {item["webspace_id"]: item for item in request.get("observations", [])}
        observations = {room: previous.get(room, {"webspace_id": room, "ok": False, "reason": "queued"})
                        for room in sorted(rooms, key=lambda room: (room not in priority, room))}
        requested = datetime.fromisoformat(request.get("priority_requested_at") or request["requested_at"]).timestamp()
        observed = datetime.fromisoformat(request.get("observed_at") or request["requested_at"]).timestamp()
        entry = _ProjectionRequest(path, request, priority, observations, requested, observed,
                                   int(request.get("last_dispatch") or 0))
        for room, observation in observations.items():
            retry = observation.get("next_retry_at")
            ready_at = datetime.fromisoformat(retry).timestamp() if retry else requested
            if (not observation["ok"] and (not retry or ready_at <= now_ts)
                    and (room in priority or (allow_ambient and not scoped))):
                due.append((entry, room, ready_at))
        if all(item["ok"] for item in observations.values()):
            due.append((entry, None, requested))

    # The checkpoint lives with each request and survives replacement and
    # process restarts. After three addressed dispatches the oldest eligible
    # work gets a turn, including when a tick has capacity for a single room.
    work = []
    chosen_apps = set()

    def priority_order(item):
        entry, room, ready_at = item
        is_retry = bool(entry.observations[room].get("failure_count"))
        return (entry.path in chosen_apps, is_retry, -entry.priority_requested_at,
                entry.last_dispatch, ready_at, entry.path, room)

    def fair_order(item):
        entry, room, ready_at = item
        return entry.last_served_at, entry.last_dispatch, ready_at, entry.path, room or ""

    for _ in range(room_limit):
        if not due or (scoped and priority_streak >= 3):
            break
        priority_rooms = [item for item in due if item[1] in item[0].priority]
        if priority_rooms and priority_streak < 3:
            # A new addressed selection gets a slot before retrying previously
            # attempted rooms. Give other addressed applications a turn too.
            chosen = min(priority_rooms, key=priority_order)
            addressed = True
        else:
            chosen = min(due, key=fair_order)
            addressed = scoped
        entry, room, _ready_at = chosen
        if entry.path not in chosen_apps and len(chosen_apps) >= limit:
            break
        sequence += 1
        priority_streak = priority_streak + 1 if addressed else 0
        due.remove(chosen)
        work.append((entry, room, sequence, priority_streak))
        chosen_apps.add(entry.path)
        entry.last_served_at = now_ts
        entry.last_dispatch = sequence
    dispatch.sequence, dispatch.priority_streak = sequence, priority_streak
    return work


def _record_materialization_observations(path: Path, request_digest: str, observations: list[dict], *,
                                        dispatch: int, priority_streak: int, advance_attempt: bool) -> str | None:
    with mutation_lock(path.with_suffix(".lock")):
        current = json.loads(path.read_text(encoding="utf-8"))
        if current.get("request_digest") != request_digest:
            return None
        done = all(item["ok"] for item in observations)
        if dispatch > int(current.get("last_dispatch") or 0):
            current.update(last_dispatch=dispatch, priority_streak=priority_streak)
        current.update(status="completed" if done else "pending", observed_at=utc_now(),
                       attempts=int(current.get("attempts") or 0) + int(advance_attempt), observations=observations)
        atomic_write_json(path, current)
    return current["status"]


async def _already_materialized_generation(room: str, requested_at: str, navigation: dict) -> str | None:
    """Settle a lifecycle obligation through an ordinary Open of the same cut."""
    from adaos.services.runtime_executor import run_runtime_interactive
    from adaos.services.scenario.webspace_runtime import (
        _resolve_projection_refresh_space, _scenario_switch_materialization_identity,
    )
    from adaos.services.yjs.projection_convergence import (
        navigation_selector_persistence, retained_projection_contract, runtime_refresh_basis,
        runtime_refresh_status_write_async, snapshot,
    )

    scenario = navigation["scenario_id"]
    if not scenario:
        return None
    published = snapshot(room)
    retained = retained_projection_contract(room, scenario)
    if (retained is None or retained["generation"] != navigation["generation"]
            or published.get("generation") != retained["generation"]):
        return None
    selector = None
    if published.get("state") != "applied":
        # A committed selector and its exact resolver publication can settle
        # Core's refresh before any browser acknowledges applying the frame.
        request_id = retained.get("navigation_id")
        if not request_id or request_id != navigation["navigation_fence"]:
            return None
        selector = navigation_selector_persistence(room, request_id)
        if not selector or selector["state"] != "ready" or selector["scenario_id"] != scenario:
            return None
    identity = retained["identity"]
    # Lifecycle refreshes reconcile the current room, including a different
    # Application opened after this request. Compare that whole owner's cut.
    if not identity.get("application_id") or not identity.get("runtime_authority_digest"):
        return None
    requested = datetime.fromisoformat(requested_at.replace("Z", "+00:00"))
    if requested.tzinfo is None or float(published.get("published_at") or 0) < requested.timestamp():
        return None

    def observe_inputs():
        return _scenario_switch_materialization_identity(
            webspace_id=room, scenario_id=scenario, source_mode=_resolve_projection_refresh_space(room),
            require_addressed=True,
        )

    try:
        current_identity = await run_runtime_interactive(observe_inputs)
    except (OSError, RuntimeError, ValueError):
        return None
    if current_identity != identity:
        return None
    async with runtime_refresh_status_write_async(room, navigation["navigation_fence"]) as current:
        if (current and runtime_refresh_basis(room) == navigation
                and retained_projection_contract(room, scenario) == retained
                and (selector is None or navigation_selector_persistence(room, selector["request_id"]) == selector)):
            return retained["generation"]
    return None


async def reconcile_materializations(owner: Any, *, limit: int = 8, room_limit: int = 4,
                                    now: datetime | None = None, application_ids: set[str] | None = None,
                                    dispatch: MaterializationDispatch | None = None) -> list[dict]:
    """Refresh current selected authority; never replay migrations or publications."""
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.runtime_lifecycle import admit_runtime_work_async, runtime_lifecycle_snapshot
    from adaos.services.runtime_pressure import DEFERRABLE_OWNERS
    from adaos.services.scenario.webspace_runtime import rebuild_webspace_from_sources
    from adaos.services.workspaces.index import WorkspaceDeletedError
    from adaos.services.yjs.projection_convergence import runtime_refresh_basis

    owner = getattr(owner, "authority_context", None) or owner
    state = Path(owner.paths.state_dir())
    results = {}
    observed = now or datetime.now(timezone.utc)
    lifecycle = runtime_lifecycle_snapshot()
    admission = lifecycle["resource_admission"]
    active_deferrable = sum(item["owner"] in DEFERRABLE_OWNERS for item in lifecycle["active_work"])
    allow_ambient = admission["state"] == "not_observed" or (
        admission["state"] == "normal" and active_deferrable < admission["deferrable_active_limit"]
    )
    work = await asyncio.to_thread(_prepare_materialization_work, state, max(1, min(limit, 32)),
                                   max(1, min(room_limit, 32)), observed, allow_ambient=allow_ambient,
                                   application_ids=application_ids, dispatch=dispatch)
    obsolete = set()
    for entry, room, sequence, streak in work:
        if entry.path in obsolete:
            continue
        request = entry.record
        application_id = request["application_id"]
        # Addressed rooms remain on the admitted realtime path. Ambient
        # projection/replay leaves its durable request untouched while the
        # resource admission gate is protecting that path.
        work_class = (
            "applications.materialization_settlement" if room is None
            else "applications.materialization_addressed" if room in entry.priority
            else "applications.materialization_background"
        )
        async with admit_runtime_work_async(work_class, request["request_digest"] + ":" + str(room or "")) as admitted:
            if not admitted:
                continue
            if room is not None:
                failures = int(entry.observations[room].get("failure_count") or 0)
                try:
                    navigation = runtime_refresh_basis(room)
                    if navigation["ready"]:
                        notices = await asyncio.to_thread(lambda: ComponentUpdateService(state_dir=state).reconcile_local_trials(
                            room, application_id=application_id, require_addressed=application_ids is not None))
                        if runtime_refresh_basis(room) != navigation:
                            observation = {"webspace_id": room, "ok": False, "reason": "refresh_basis_changed"}
                        else:
                            generation = None
                            if notices == 0:
                                generation = await _already_materialized_generation(room, request["requested_at"], navigation)
                            if generation is not None:
                                observation = {"webspace_id": room, "ok": True, "retained_generation": generation}
                            else:
                                result = await rebuild_webspace_from_sources(room, action="runtime_selection_refresh",
                                    source_of_truth="application_core_lifecycle", reseed_from_scenario=False,
                                    scenario_id=navigation["scenario_id"],
                                    scenario_resolution="active_projection" if navigation["scenario_id"] else None,
                                    request_id="refresh:" + uuid4().hex, refresh_basis=navigation)
                                observation = {"webspace_id": room, "ok": bool(result.get("ok"))
                                               and result.get("accepted") is not False}
                                if not observation["ok"]:
                                    observation["reason"] = str(result.get("error") or "runtime_refresh_unqualified")[:120]
                    else:
                        observation = {"webspace_id": room, "ok": False, "reason": navigation["reason"]}
                except WorkspaceDeletedError:
                    # A retirement after request creation wins. It is a
                    # terminal observation, not an endless background retry.
                    observation = {"webspace_id": room, "ok": True, "skipped": True,
                                   "reason": "workspace_deleted"}
                except Exception as exc:
                    observation = {"webspace_id": room, "ok": False, "reason": type(exc).__name__}
                if not observation['ok']:
                    delay = min((5 if room in entry.priority else 30) * 2 ** min(failures, 6), 300)
                    observation.update(failure_count=failures + 1,
                        next_retry_at=(observed + timedelta(seconds=delay)).isoformat())
                entry.observations[room] = observation
            status = await asyncio.to_thread(_record_materialization_observations, entry.path, request["request_digest"],
                list(entry.observations.values()), dispatch=sequence, priority_streak=streak,
                advance_attempt=room is not None and application_id not in results)
            if status is None:
                obsolete.add(entry.path)
                results.pop(application_id, None)
            else:
                results[application_id] = {"application_id": application_id, "status": status}
    return list(results.values())
