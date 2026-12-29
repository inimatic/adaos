"""Core lease observation and derived-UI recovery, independent of all apps."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import time
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

from adaos.sdk.core.decorators import subscribe
from adaos.services.agent_context import get_ctx
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.mutation_lock import MutationLockTimeout
from .lifecycle import EXPIRING_SECONDS, observe_effective_runtime_admission, timestamp, workspace_release_kind
from .lifecycle_events import LifecycleEventCut, LifecycleEvents
from .materialization import (
    MaterializationDispatch, MaterializationWakeup, materialization_request_name, reconcile_materializations,
    recover_materialization_requests, request_path, wake_reconciliation_after_navigation,
)
from .runtime_channel import runtime_channel_record_key
from .store import ApplicationStore, ApplicationStoreError

if TYPE_CHECKING:
    from .registry_catalog import LifecycleDefinitionView


_LOG = logging.getLogger(__name__)
_TASKS: dict[str, asyncio.Task] = {}
_LEASE_OBSERVATION_INTERVAL_S = 15


@dataclass(slots=True)
class LifecycleObservation:
    definitions: LifecycleDefinitionView | None = None
    journal: LifecycleEventCut | None = None
    admission_deadlines: dict[str, datetime] = field(default_factory=dict)


def observe_lifecycle_leases(
    owner, *, now: datetime | None = None, observation: LifecycleObservation | None = None,
    due_applications: tuple[str, ...] | None = None,
) -> dict:
    """Bounded metadata observation; no SDK jobs, hooks, repair or deep hashing."""
    if observation is not None:
        if due_applications is None:
            observation.admission_deadlines.clear()
        else:
            for application_id in due_applications:
                observation.admission_deadlines.pop(application_id, None)
    owner = getattr(owner, "authority_context", None) or owner
    state = Path(owner.paths.state_dir()).resolve()
    observed = now or datetime.now(timezone.utc)
    store = ApplicationStore(state)
    started = time.perf_counter()
    phases: dict[str, float] = {}
    phase_started = started
    from adaos.services.publisher_directory import PublisherDirectory
    publishers = PublisherDirectory(owner)
    grouped = {}
    applications = {}
    from .registry_navigation import NavigationProjectionUnavailable
    require_addressed = bool(getattr(owner, "application_registry_profile_required", False))

    def deferred(reason: str) -> dict:
        # A periodic observation is not the owner recovery worker. During
        # startup it must not compete with its own registry preparation by
        # walking the same inventory. Keep the last journal facts intact;
        # unavailable is not an empty current Application collection.
        _LOG.info("Application lifecycle observation deferred reason=%s", reason)
        return {"status": "deferred", "reason": reason}

    try:
        navigation = store._navigation_projection()
        if due_applications is not None:
            scope = navigation.lifecycle_deadline_scope(due_applications)
            if scope is None:
                if require_addressed:
                    return deferred("definition_profile_unprepared")
                return observe_lifecycle_leases(owner, now=observed, observation=observation)
            definitions, installed, pending_installations = scope
            due_applications = tuple(app_id for app_id in due_applications if app_id not in pending_installations)
        elif observation is None:
            definitions = navigation.lifecycle_definition_facts()
        else:
            observation.definitions = navigation.lifecycle_definition_view(observation.definitions)
            definitions = observation.definitions.facts if observation.definitions is not None else None
    except NavigationProjectionUnavailable as exc:
        if require_addressed or due_applications is not None:
            return deferred(exc.reason_code)
        definitions = None
    if definitions is None and require_addressed:
        return deferred("definition_profile_unprepared")
    try:
        latest_operations = {item['application_id']: item for item in
                             store.latest_operation_summaries(
                                 application_ids=due_applications,
                                 require_addressed=require_addressed or due_applications is not None,
                             )}
    except NavigationProjectionUnavailable as exc:
        if require_addressed or due_applications is not None:
            return deferred(exc.reason_code)
        raise
    # Standalone/legacy tooling retains an explicit compatibility read.
    # The serving observer needs prepared header facts, not every body.
    for application in definitions if definitions is not None else store.list_applications():
        grouped[application.application_id] = None
        applications[application.application_id] = application
    phases["definitions_and_operations"] = round((time.perf_counter() - phase_started) * 1000, 3)
    phase_started = time.perf_counter()
    channel_record_keys = None
    runtime_cut = None
    projected_channel_revisions = None
    pending_channel_sets = frozenset()
    if due_applications is None:
        try:
            runtime_cut = (navigation.lifecycle_runtime_cut(tuple(applications), include_publisher_channels=True)
                           if definitions is not None else None)
        except NavigationProjectionUnavailable as exc:
            if require_addressed:
                return deferred(exc.reason_code)
            runtime_cut = None
        if runtime_cut is None:
            if require_addressed:
                return deferred("installation_profile_unprepared")
            installed, pending_installations = store.list_installations(), frozenset()
        else:
            installed, pending_installations = runtime_cut.installations, runtime_cut.pending_installations
            projected_channel_revisions = runtime_cut.publisher_channel_revisions
            pending_channel_sets = runtime_cut.pending_channel_sets
            if projected_channel_revisions is None and require_addressed:
                return deferred("publisher_channel_profile_unprepared")
            channel_record_keys = {
                runtime_channel_record_key(application_id) for application_id in runtime_cut.channel_application_ids
            }
    installations = {item.application_id: item for item in installed}
    pending_applications: set[str] = set()
    if due_applications is None:
        try:
            channels, _ = store.runtime_channel_catalog_snapshot(
                include_pending=False, pending_application_ids=pending_applications, channel_record_keys=channel_record_keys,
                legacy_application_ids=runtime_cut.channel_application_ids if runtime_cut is not None else None,
            )
        except NavigationProjectionUnavailable as exc:
            return deferred(exc.reason_code)
        channel_sets = store.list_channel_sets() if projected_channel_revisions is None else None
        request_candidates = (state / "applications/materialization_requests").glob("*.json")
    else:
        channels = []
        for application_id in due_applications:
            channel = store.observe_application_runtime_channel(application_id, require_addressed=True)
            if channel.snapshot is not None:
                channels.append(channel.snapshot)
            if channel.transition_pending:
                pending_applications.add(application_id)
        channel_sets = {application_id: store.get_channels(application_id) for application_id in applications}
        request_candidates = (request_path(state, application_id) for application_id in due_applications)
    request_paths = {path.name: path for path in request_candidates}
    if runtime_cut is not None:
        for snapshot in runtime_cut.empty_channels:
            grouped[snapshot.application_id] = snapshot
    for snapshot in channels:
        if snapshot.selected_edition is not None or snapshot.application_id in grouped:
            grouped[snapshot.application_id] = snapshot
    phases["current_owner_collections"] = round((time.perf_counter() - phase_started) * 1000, 3)
    phase_started = time.perf_counter()
    observations = {}
    slot_observations = {}
    deadlines = {}
    for application_id, snapshot in grouped.items():
        if application_id in pending_installations or application_id in pending_channel_sets:
            # Keep the last journal fact until the exact owner write settles.
            continue
        selection = snapshot.selected_edition if snapshot else None
        selections = snapshot.placements if snapshot else ()
        baseline = installations.get(application_id)
        baseline_active = baseline is not None and baseline.status == "active"
        source = selection.source if selection else "stable_installation" if baseline_active else None
        release_digest = selection.release_digest if selection else baseline.installed_release_digest if baseline_active else None
        runtime_root_ref = selection.runtime_root_ref if selection else "workspace" if baseline_active else None
        application = applications.get(application_id)
        channel_set = channel_sets.get(application_id, {}) if channel_sets is not None else None
        projected_revision = projected_channel_revisions.get(application_id, 0) if projected_channel_revisions is not None else 0
        fact = {"source": source, "release_digest": release_digest, "runtime_root_ref": runtime_root_ref,
                "webspace_ids": sorted(s.webspace_id for s in selections),
                "selected_edition": selection.to_dict() if selection else None,
                "edition_revision": snapshot.edition_revision if snapshot else 0,
                "placements_revision": snapshot.placements_revision if snapshot else 0,
                "admission": "admitted", "reason": "StableInstallation", "expires_at": None}
        verified_lifecycle = None
        if release_digest and runtime_root_ref == "workspace":
            # Slot facts are live and can change under the same release. The
            # immutable label and slot addresses come from the same read.
            from .runtime_integrity import runtime_slot_observation
            try:
                verified_lifecycle, skills = store.observe_workspace_release_inputs(application_id, release_digest)
                for skill in sorted(skills - slot_observations.keys()):
                    slot_observations[skill] = runtime_slot_observation(Path(owner.paths.workspace_dir()) / "skills", skill)
                fact["runtime_generation"] = canonical_payload_digest({skill: slot_observations[skill] for skill in sorted(skills)})
            except (OSError, ValueError, KeyError):
                fact["runtime_generation"] = "unavailable"
        try:
            baseline_kind = None
            observes_baseline = (runtime_root_ref == "workspace" and baseline_active
                                 and release_digest == baseline.installed_release_digest)
            if application and channel_set is None and (observes_baseline or projected_revision is None):
                # Active Workspace admission and legacy revision formats use
                # the exact native channel even before a watcher sees a change.
                channel_set = store.get_channels(application_id)
            if observes_baseline:
                baseline_kind = workspace_release_kind(store, application_id, release_digest,
                                                       verified_lifecycle=verified_lifecycle,
                                                       channels=channel_set.get("channels", {}) if channel_set is not None and application else None)
            admission = observe_effective_runtime_admission(
                state, application_id, selection, baseline, now=observed, store=store, baseline_kind=baseline_kind,
                transition_pending=application_id in pending_applications,
            )
            # Remaining seconds is display-only, not a new event per tick.
            admission.pop("remaining_seconds", None)
            fact.update(admission)
            if observation is not None and admission["admission"] in {"admitted", "expiring"}:
                deadline = timestamp(admission["expires_at"])
                if deadline is not None:
                    if admission["admission"] == "admitted":
                        deadline -= timedelta(seconds=EXPIRING_SECONDS)
                    deadlines[application_id] = deadline
        except (ApplicationStoreError, OSError, ValueError, KeyError):
            fact.update(admission="unavailable", reason="InvalidAdmissionMetadata")
        fact["transition_pending"] = application_id in pending_applications
        fact["application_revision"] = application.revision if application else None
        if application:
            fact['publisher_display_name'] = publishers.resolve(getattr(application, 'publisher_ref', ''),
                getattr(application, 'publisher', {})).get('display_name')
        fact["channel_revision"] = (channel_set.get("revision", 0) if channel_set is not None
                                    else projected_revision) if application else None
        operation = latest_operations.get(application_id)
        if operation:
            fact['operation'] = {key: operation[key] for key in ('operation_id', 'status', 'revision')}
        fact["selections"] = [{key: getattr(item, key) for key in (
            "webspace_id", "source", "release_digest", "runtime_root_ref", "revision")}
            for item in sorted(selections, key=lambda item: item.webspace_id)]
        path = request_paths.get(materialization_request_name(application_id)) if request_paths else None
        if path is not None and path.is_file():
            materialization = json.loads(path.read_text(encoding="utf-8"))
            fact["materialization"] = materialization.get("status", "unknown")
            fact["materialization_request_digest"] = materialization.get("request_digest")
        observations[application_id] = fact
    phases["lifecycle_facts"] = round((time.perf_counter() - phase_started) * 1000, 3)
    phase_started = time.perf_counter()
    if runtime_cut is not None and (runtime_cut.empty_channels or projected_channel_revisions is not None):
        # A channel write advances this cut before it takes effect. Keep the
        # journal on a consistent generation of publisher and retirement facts.
        try:
            current = navigation.lifecycle_runtime_cut_current(runtime_cut)
        except NavigationProjectionUnavailable as exc:
            return deferred(exc.reason_code)
        if not current:
            return deferred("lifecycle_runtime_cut_changed")
    journal = LifecycleEvents(state)
    if observation is None or due_applications is not None:
        changed = journal.record_batch(observations.items(), observed_at=observed.isoformat())
        if observation is not None and changed:
            observation.journal = None
    else:
        changed, observation.journal = journal.observe_cut(
            observations, observation.journal, observed_at=observed.isoformat(),
        )
    if observation is not None:
        observation.admission_deadlines.update(deadlines)
    phases["event_batch"] = round((time.perf_counter() - phase_started) * 1000, 3)
    total_ms = (time.perf_counter() - started) * 1000
    if total_ms >= 250:
        _LOG.info("Application lifecycle observation applications=%d changed=%d prepared_definitions=%s total_ms=%.3f phases_ms=%s",
                  len(observations), changed, definitions is not None, total_ms, phases)
    return {"applications": len(observations), "changed": changed}


def prepare_navigation_projection(owner, *, cancelled=lambda: False) -> dict:
    """Prepare browser navigation independently of lifecycle and operation history."""
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    if cancelled() or not runtime_shared_state_write_authorized():
        return {"status": "deferred"}
    state = Path(owner.paths.state_dir())
    projection = ApplicationRegistryProjection(state).navigation
    if projection.interactive_navigation_readiness(require_prepared=True) == "ready":
        return {"status": "ready", "reused": True}
    result = projection.rebuild(ApplicationStore(state), cancelled=cancelled, only_if_unprepared=True)
    if result.get("status") == "ready" and not cancelled():
        wake_reconciliation_after_navigation(state)
    return result


def reconcile_navigation_projection(owner, *, cancelled=lambda: False) -> dict:
    """Prepare/recover APREG outside HTTP admission and lifecycle effects."""
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    if cancelled() or not runtime_shared_state_write_authorized():
        return {"status": "deferred"}
    state = Path(owner.paths.state_dir())
    projection = ApplicationRegistryProjection(state).navigation
    store = ApplicationStore(state)

    def prepare_owner_profiles() -> dict:
        results = {}
        for family in projection.unprepared_owner_operation_families():
            if cancelled():
                break
            try:
                results[family] = projection.rebuild_owner_operations(store, family, reuse_sources=True, cancelled=cancelled)
            except Exception as exc:
                # One damaged native journal must not make the other owner
                # unavailable or disable independent runtime recovery.
                _LOG.warning("Application native operation projection deferred family=%s", family, exc_info=True)
                results[family] = {"status": "deferred", "reason": type(exc).__name__}
        return results

    work = projection.work_state()
    if work == "unprepared":
        # Startup prepares the same catalog independently. Continue the
        # other lifecycle work while the native owner holds its barrier.
        try:
            result = projection.rebuild(
                store, cancelled=cancelled, only_if_unprepared=True, owner_lock_timeout_s=0.0,
            )
        except MutationLockTimeout:
            return {"status": "deferred", "reason": "navigation_owner_busy"}
        if result.get("status") == "ready" and not cancelled():
            # Complete the independent operation owner phase before
            # spending another reconciliation tick on unrelated work.
            # Each method retains its own authority lock/transaction.
            result = {**result, "operations": projection.rebuild_operations(store, reuse_sources=True, cancelled=cancelled)}
            result["owner_operations"] = prepare_owner_profiles()
        return result
    if work == "operations_unprepared":
        result = projection.rebuild_operations(store, reuse_sources=True, cancelled=cancelled)
        return {**result, "owner_operations": prepare_owner_profiles()}
    if work == "owner_operations_unprepared":
        # Still rotate any interrupted exact obligations even if another
        # owner cannot yet prepare its historical source.
        return {"status": "ready", "owner_operations": prepare_owner_profiles(),
                **projection.recover_pending(store, cancelled=cancelled)}
    if work == "pending":
        result = {"status": "ready", **projection.recover_pending(store, cancelled=cancelled)}
        profiles = prepare_owner_profiles()
        if profiles:
            result["owner_operations"] = profiles
        return result
    return {"status": "ready"}


async def _reconcile(owner):
    from .finalization_runtime import reconcile_finalizations
    from .promotion_reconciliation import reconcile_completed_workspace_promotions
    from .runtime_placement import reconcile_pending_workspace_placements
    from adaos.services.project_deployment.activation_observation import reconcile_activation_observation
    from adaos.services.project_deployment.catalog_observation import reconcile_deployment_catalog_observation
    from adaos.services.project_deployment.operation_observation import reconcile_operation_observation
    from adaos.services.distributed_runtime.relation_observation import reconcile_distributed_observations
    from .registry_cbs_dependencies import WorkspaceCBSDependencyWatch
    from .registry_channel_set_watch import ChannelSetSourceWatch
    from .registry_definition_watch import DefinitionSourceWatch
    from .registry_installation_watch import InstallationSourceWatch
    from .registry_runtime_channel_watch import RuntimeChannelSourceWatch

    recovered_requests = False
    navigation_stop = Event()
    loop = asyncio.get_running_loop()
    wakeup = MaterializationWakeup(Path(owner.paths.state_dir()))
    dispatch = MaterializationDispatch()
    definition_sources = DefinitionSourceWatch()
    installation_sources = InstallationSourceWatch()
    channel_sources = ChannelSetSourceWatch()
    runtime_sources = RuntimeChannelSourceWatch()
    cbs_dependencies = WorkspaceCBSDependencyWatch()
    application_store = ApplicationStore(Path(owner.paths.state_dir()))
    wakeup.register()
    try:
        while True:
            try:
                navigation = await asyncio.to_thread(reconcile_navigation_projection, owner, cancelled=navigation_stop.is_set)
            except Exception:
                # A derived registry must not disable the independent
                # lifecycle recovery rail when it needs reconstruction.
                _LOG.warning("Application navigation projection reconciliation deferred", exc_info=True)
            else:
                if isinstance(navigation, dict) and navigation.get("status") == "ready" and not navigation_stop.is_set():
                    try:
                        await asyncio.to_thread(
                            cbs_dependencies.observe, application_store.state_dir, Path(owner.paths.workspace_dir()),
                            cancelled=navigation_stop.is_set,
                        )
                    except Exception:
                        _LOG.warning("Current CBS dependency projection deferred", exc_info=True)
            try:
                await asyncio.to_thread(definition_sources.observe, application_store, cancelled=navigation_stop.is_set)
                await asyncio.to_thread(definition_sources.discover, application_store, cancelled=navigation_stop.is_set)
            except Exception:
                _LOG.warning("Application definition source reconciliation deferred", exc_info=True)
            try:
                await asyncio.to_thread(installation_sources.observe, application_store, cancelled=navigation_stop.is_set)
            except Exception:
                _LOG.warning("Application installation source reconciliation deferred", exc_info=True)
            try:
                await asyncio.to_thread(channel_sources.observe, application_store, cancelled=navigation_stop.is_set)
            except Exception:
                _LOG.warning("Application channel set reconciliation deferred", exc_info=True)
            try:
                await asyncio.to_thread(runtime_sources.observe, application_store, cancelled=navigation_stop.is_set)
            except Exception:
                _LOG.warning("Application runtime channel reconciliation deferred", exc_info=True)
            try:
                await asyncio.to_thread(reconcile_activation_observation, owner, cancelled=navigation_stop.is_set)
            except Exception:
                _LOG.warning("Deployment activation observation reconciliation deferred", exc_info=True)
            try:
                await asyncio.to_thread(reconcile_operation_observation, owner, cancelled=navigation_stop.is_set)
            except Exception:
                _LOG.warning("Deployment operation observation reconciliation deferred", exc_info=True)
            try:
                await asyncio.to_thread(reconcile_deployment_catalog_observation, owner, cancelled=navigation_stop.is_set)
            except Exception:
                _LOG.warning("Deployment catalog observation reconciliation deferred", exc_info=True)
            try:
                await asyncio.to_thread(reconcile_distributed_observations, owner, cancelled=navigation_stop.is_set)
            except Exception:
                _LOG.warning("Distributed relation observation reconciliation deferred", exc_info=True)
            try:
                await asyncio.to_thread(reconcile_completed_workspace_promotions, owner)
                await asyncio.to_thread(reconcile_finalizations, owner)
                if not recovered_requests:
                    recovered = await asyncio.to_thread(recover_materialization_requests, owner)
                    recovered_requests = recovered["status"] != "deferred"
                await reconcile_materializations(owner, dispatch=dispatch)
            except Exception:
                _LOG.warning("Core lifecycle reconciliation failed", exc_info=True)
            try:
                await asyncio.to_thread(reconcile_pending_workspace_placements, owner)
            except Exception:
                _LOG.warning("Deleted Workspace placement reconciliation failed", exc_info=True)
            next_watchdog = loop.time() + 15
            while (remaining := next_watchdog - loop.time()) > 0:
                requested = await wakeup.wait(remaining)
                if requested is None:
                    break
                if requested:
                    try:
                        await reconcile_materializations(owner, application_ids=requested, dispatch=dispatch)
                    except Exception:
                        _LOG.warning("Addressed Application materialization deferred", exc_info=True)
    finally:
        wakeup.close()
        navigation_stop.set()
        definition_sources.close()
        installation_sources.close()


async def _observe(owner):
    observation = LifecycleObservation()
    while True:
        try:
            await asyncio.to_thread(observe_lifecycle_leases, owner, observation=observation)
        except Exception:
            _LOG.warning("Core lifecycle observation failed", exc_info=True)
        watchdog = time.monotonic() + _LEASE_OBSERVATION_INTERVAL_S
        while (remaining := watchdog - time.monotonic()) > 0:
            deadline = min(observation.admission_deadlines.values(), default=None)
            delay = (deadline - datetime.now(timezone.utc)).total_seconds() if deadline is not None else remaining
            if delay >= remaining:
                await asyncio.sleep(remaining)
                break
            await asyncio.sleep(max(0.0, delay))
            now = datetime.now(timezone.utc)
            due = tuple(sorted(app_id for app_id, deadline in observation.admission_deadlines.items()
                               if deadline <= now))
            if due:
                try:
                    await asyncio.to_thread(observe_lifecycle_leases, owner, observation=observation,
                                            due_applications=due)
                except Exception:
                    _LOG.warning("Core lifecycle deadline observation failed", exc_info=True)


async def _run(owner, key: str):
    from adaos.services.application_launcher_events import observe_application_catalog_events
    from .registry_installation_watch import observe_application_source_notifications

    try:
        workspace_path = getattr(owner.paths, "workspace_dir", None)
        workspace_dir = Path(workspace_path()) if callable(workspace_path) else None
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(_observe(owner), name="application-lifecycle-observation")
            tasks.create_task(_reconcile(owner), name="application-lifecycle-reconciliation")
            tasks.create_task(_prepare_development_cbs(owner), name="application-development-cbs-preparation")
            tasks.create_task(observe_application_catalog_events(owner), name="application-catalog-observation")
            tasks.create_task(
                observe_application_source_notifications(ApplicationStore(Path(owner.paths.state_dir())), workspace_dir),
                name="application-source-notifications",
            )
    finally:
        _TASKS.pop(key, None)


async def _prepare_development_cbs(owner):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    location = getattr(owner.paths, "dev_projects_dir", None)
    if not callable(location) or not runtime_shared_state_write_authorized():
        return
    projection = ApplicationRegistryProjection(Path(owner.paths.state_dir()))
    root = Path(location())
    cancelled = Event()
    try:
        while True:
            try:
                started = time.perf_counter()
                prepared = await asyncio.to_thread(projection.prepare_development_cbs, root, cancelled=cancelled.is_set)
                if prepared:
                    _LOG.info("DEV requirement projection ready duration_ms=%.3f", (time.perf_counter() - started) * 1000)
                    return
            except Exception:
                _LOG.warning("DEV requirement projection preparation deferred", exc_info=True)
            await asyncio.sleep(15)
    finally:
        cancelled.set()


@subscribe("sys.ready")
async def on_lifecycle_runtime_ready(_event):
    owner = get_ctx()
    owner = getattr(owner, "authority_context", None) or owner
    key = str(Path(owner.paths.state_dir()).resolve())
    if key not in _TASKS or _TASKS[key].done():
        _TASKS[key] = asyncio.create_task(_run(owner, key), name="application-core-lifecycle")
    from adaos.services.publisher_directory import PublisherDirectory
    try:
        await asyncio.to_thread(PublisherDirectory(owner).refresh_local)
    except Exception:
        _LOG.warning("Publisher presentation refresh failed", exc_info=True)


@subscribe('subnet.alias.changed')
async def on_publisher_name_changed(_event):
    from adaos.services.publisher_directory import PublisherDirectory
    owner = get_ctx()
    await asyncio.to_thread(PublisherDirectory(owner).refresh_local)
    await asyncio.to_thread(observe_lifecycle_leases, owner)
