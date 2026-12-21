"""Reconcile current native installations written outside the prepared index."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
from threading import Event, Lock
import time

from adaos.domain.application import APPLICATION_INSTALLATION_SCHEMA, ApplicationInstallation
from adaos.services.mutation_lock import MutationLockTimeout, mutation_lock
from .registry_channel_set_watch import ChannelSetSourceWatch, is_channel_set_address
from .registry_definition_watch import (
    is_current_native_record_address, native_record_directory_entries, read_native_record_bytes,
)
from .registry_navigation import ApplicationNavigationProjection, NavigationProjectionUnavailable
from .registry_runtime_channel_watch import RuntimeChannelSourceWatch, runtime_channel_notification_address
from .store import ApplicationStore, ApplicationStoreError, application_installation_record_path


_LOG = logging.getLogger(__name__)
_MAX_NOTIFICATION_BATCH = 32


def _reconcile_installation(
    store: ApplicationStore, navigation: ApplicationNavigationProjection, path: Path, content: bytes,
    digest: str, epoch_id: str | None, cancelled: Callable[[], bool], *, owner_lock_timeout_s: float,
) -> str:
    value = ApplicationInstallation.from_mapping(json.loads(content.decode("utf-8")))
    if path != application_installation_record_path(store.state_dir, value.application_id):
        return "rejected"

    with mutation_lock(store.lock_path, timeout_s=owner_lock_timeout_s):
        if cancelled():
            return "deferred"
        verified_release = None
        if value.status == "removed":
            store.get_application(value.application_id)
        else:
            verified_release = store._verified_release_record(value.application_id, value.installed_release_digest)
            store._require_release_owner(verified_release[0])
        return navigation.apply_observed_installation(value, digest, verified_release, epoch_id=epoch_id)


@dataclass(slots=True)
class InstallationSourceWatch:
    _scope: tuple[Path, str | None] | None = None
    _entries: Generator[Path | None, None, None] | None = None
    _pending: deque[Path] = field(default_factory=deque)
    _lock: Lock = field(default_factory=Lock)

    def close(self) -> None:
        with self._lock:
            if self._entries is not None:
                self._entries.close()
                self._entries = None
            self._pending.clear()

    def _periodic_paths(
        self, scope: tuple[Path, str | None], limit: int, deadline: float, cancelled: Callable[[], bool],
    ) -> tuple[list[Path], int]:
        if scope != self._scope:
            self.close()
            self._scope = scope
        examined = 0
        with self._lock:
            if cancelled():
                return [], examined
            if not self._pending:
                if self._entries is None:
                    self._entries = native_record_directory_entries(scope[0])
                for _ in range(limit):
                    if cancelled() or examined and time.monotonic() >= deadline:
                        break
                    try:
                        entry = next(self._entries)
                    except StopIteration:
                        self._entries = None
                        break
                    examined += 1
                    if entry is not None:
                        self._pending.append(entry)
            return list(self._pending), examined

    def observe(
        self, store: ApplicationStore, *, cancelled: Callable[[], bool] = lambda: False,
        limit: int = 64, budget_s: float = 0.075, notified_paths: tuple[Path, ...] | None = None,
    ) -> dict[str, int]:
        from adaos.services.runtime_identity import runtime_shared_state_write_authorized

        counts = {"examined": 0, "source_reads": 0, "reconciled": 0, "rejected": 0, "deferred": 0}
        if cancelled() or not runtime_shared_state_write_authorized():
            return counts
        limit = max(1, min(64, limit))
        started = time.monotonic()
        navigation = store._navigation_projection()
        with navigation._read() as con:
            state = navigation._current_state(con)
            if state is None:
                return counts
            scope = (store.root / "installations", state["epoch_id"])
            if notified_paths is not None:
                paths = [path for path in notified_paths[:limit] if is_current_native_record_address(scope[0], path)]
                counts["examined"] = len(paths)
            else:
                paths, counts["examined"] = self._periodic_paths(scope, limit, started + budget_s, cancelled)
            known = {Path(row[0]): row[1] for row in con.execute("""
                SELECT s.source_path,s.content_digest FROM projection_source s
                WHERE s.source_kind='application_store_installation_record'
                  AND s.source_path IN (SELECT value FROM json_each(?))
                  AND s.validation_status='valid' AND EXISTS (
                      SELECT 1 FROM validation_report r WHERE r.source_id=s.source_id
                        AND r.validator_version=? AND r.status='valid'
                        AND r.checked_at=s.validated_at AND r.checked_digest=s.content_digest
                  )
            """, (json.dumps([str(path) for path in paths]), APPLICATION_INSTALLATION_SCHEMA))} if paths else {}

        for path in paths:
            if cancelled() or counts["source_reads"] and time.monotonic() - started >= budget_s:
                break
            if notified_paths is None:
                with self._lock:
                    if not self._pending:
                        break
                    self._pending.popleft()
            counts["source_reads"] += 1
            try:
                content = read_native_record_bytes(path)
            except FileNotFoundError:
                continue
            except OSError:
                counts["deferred"] += 1
                continue
            except ApplicationStoreError:
                counts["rejected"] += 1
                continue
            digest = "sha256:" + hashlib.sha256(content).hexdigest()
            if known.get(path) == digest:
                continue
            try:
                outcome = _reconcile_installation(
                    store, navigation, path, content, digest, scope[1], cancelled,
                    owner_lock_timeout_s=0.15 if notified_paths is not None else 0.0,
                )
            except (OSError, MutationLockTimeout, NavigationProjectionUnavailable):
                outcome = "deferred"
            except (ApplicationStoreError, KeyError, TypeError, ValueError):
                outcome = "rejected"
            if outcome in counts:
                counts[outcome] += 1
        if counts["reconciled"] or counts["rejected"] or counts["deferred"]:
            _LOG.info("Application installation source reconciliation source=%s counts=%s elapsed_ms=%.3f",
                      "notification" if notified_paths is not None else "watchdog",
                      counts, (time.monotonic() - started) * 1000)
        return counts


async def observe_application_source_notifications(store: ApplicationStore, workspace_dir: Path | None = None) -> None:
    """Wake addressed reconciliation for the native Application owners."""
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    if not runtime_shared_state_write_authorized():
        return
    try:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
    except ImportError:
        _LOG.info("Native Application source notifications unavailable")
        return

    from adaos.services.capability_binding_state.evidence import ExternalChangeMonitorStore
    from adaos.services.capability_binding_state.evidence_reviews import EvidenceReviewStore
    from adaos.services.capability_binding_state.local_state import LocalIdentityStore
    from .registry_cbs_dependencies import notify_local_cbs_identity_changes

    installations = store.root / "installations"
    channels = store.root / "channels"
    runtime_channels = store.root / "runtime_channels"
    local_identities = LocalIdentityStore.for_node(store.state_dir)
    external_dependencies = ExternalChangeMonitorStore.for_node(store.state_dir)
    evidence_reviews = EvidenceReviewStore(store.state_dir)
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    stopped = Event()
    pending: dict[Path, None] = {}
    lock = Lock()

    class ApplicationSourceChanges(FileSystemEventHandler):
        def on_any_event(self, event) -> None:
            if stopped.is_set() or event.is_directory or event.event_type not in {"created", "modified", "moved", "deleted"}:
                return
            with lock:
                for address in (event.src_path, event.dest_path):
                    if not address:
                        continue
                    path = Path(os.fsdecode(address))
                    runtime_address = runtime_channel_notification_address(runtime_channels, path)
                    cbs_address = workspace_dir is not None and local_identities.revision_file_address(path) is not None
                    provider_address = workspace_dir is not None and external_dependencies.current_file_address(path) is not None
                    evidence_address = workspace_dir is not None and evidence_reviews.current_file_address(path) is not None
                    historical_provider = (workspace_dir is not None and event.event_type != "deleted"
                                           and external_dependencies.history_file_address(path) is not None)
                    if (runtime_address is None and not cbs_address and not provider_address and not historical_provider and not evidence_address
                            and not is_channel_set_address(channels, path)
                            and (event.event_type == "deleted" or not is_current_native_record_address(installations, path))):
                        continue
                    path = runtime_address or path
                    if path in pending or len(pending) >= _MAX_NOTIFICATION_BATCH:
                        continue
                    if not pending:
                        try:
                            loop.call_soon_threadsafe(ready.set)
                        except RuntimeError:
                            return
                    pending[path] = None

    observer = Observer()
    try:
        observer.start()
    except (OSError, RuntimeError):
        observer.stop()
        if observer.is_alive():
            await asyncio.to_thread(observer.join, 1)
        _LOG.info("Native Application source notifications deferred", exc_info=True)
        return

    installation_watch = InstallationSourceWatch()
    channel_watch = ChannelSetSourceWatch()
    runtime_watch = RuntimeChannelSourceWatch()
    try:
        handler = ApplicationSourceChanges()
        watched = False
        watched_sources = [(installations, True), (channels, False), (runtime_channels, False)]
        if workspace_dir is not None:
            watched_sources.append((local_identities.root, True))
            watched_sources.append((external_dependencies.current_dir, False))
            watched_sources.append((external_dependencies.observations_dir, False))
            watched_sources.append((evidence_reviews.root, True))
        for directory, recursive in watched_sources:
            try:
                directory.mkdir(parents=True, exist_ok=True)
                observer.schedule(handler, str(directory), recursive=recursive)
            except (OSError, RuntimeError):
                _LOG.info("Native Application notifications deferred for %s", directory.name, exc_info=True)
            else:
                watched = True
        if not watched:
            return
        if workspace_dir is not None:
            try:
                await asyncio.to_thread(external_dependencies.prepare_current)
            except (OSError, ValueError):
                _LOG.info("External dependency observation preparation deferred", exc_info=True)
        while True:
            await ready.wait()
            with lock:
                paths = tuple(pending)
                pending.clear()
                ready.clear()
            for watch, addresses in (
                (installation_watch, tuple(path for path in paths if is_current_native_record_address(installations, path))),
                (channel_watch, tuple(path for path in paths if is_channel_set_address(channels, path))),
                (runtime_watch, tuple(path for path in paths if runtime_channel_notification_address(runtime_channels, path) == path)),
            ):
                if addresses:
                    try:
                        await asyncio.to_thread(watch.observe, store, cancelled=stopped.is_set, notified_paths=addresses)
                    except Exception:
                        _LOG.warning("Addressed Application source notification deferred", exc_info=True)
            if workspace_dir is not None:
                cbs_addresses = {address for path in paths if (address := local_identities.revision_file_address(path)) is not None}
                provider_addresses = {address for path in paths if (address := external_dependencies.current_file_address(path)) is not None}
                evidence_addresses = {address for path in paths if (address := evidence_reviews.current_file_address(path)) is not None}
                retained = {address for path in paths if (address := external_dependencies.history_file_address(path)) is not None}
                if retained:
                    try:
                        await asyncio.to_thread(external_dependencies.project_retained_observations, retained)
                    except (OSError, ValueError):
                        _LOG.info("External dependency observation publication deferred", exc_info=True)
                if cbs_addresses or provider_addresses or evidence_addresses:
                    try:
                        await asyncio.to_thread(notify_local_cbs_identity_changes, store.state_dir, workspace_dir,
                                                cbs_addresses, provider_addresses=provider_addresses,
                                                evidence_claim_addresses=evidence_addresses, cancelled=stopped.is_set)
                    except (OSError, sqlite3.Error, NavigationProjectionUnavailable):
                        _LOG.info("Application CBS source notification deferred", exc_info=True)
    finally:
        stopped.set()
        observer.stop()
        await asyncio.to_thread(observer.join, 1)
