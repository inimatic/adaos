"""Reconcile native publisher channel changes at the affected Application address."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
import time

from adaos.services.application_registry_projection import APPLICATION_STORE_SOURCE_KIND
from adaos.services.mutation_lock import MutationLockTimeout, mutation_lock
from .registry_channel_set_sources import ChannelSetSource
from .registry_definition_watch import read_native_record_bytes
from .registry_navigation import ApplicationNavigationProjection, NavigationProjectionUnavailable
from .runtime_channel import is_runtime_channel_record_key
from .store import ApplicationStore, ApplicationStoreError


_LOG = logging.getLogger(__name__)


def is_channel_set_address(directory: Path, path: Path) -> bool:
    return path.parent == directory and path.suffix == ".json" and is_runtime_channel_record_key(path.stem)


def _reconcile_channel_set(
    store: ApplicationStore, navigation: ApplicationNavigationProjection, path: Path,
    known_application: str | None, known_digest: str | None,
    epoch_id: str | None, cancelled: Callable[[], bool], *, owner_lock_timeout_s: float,
) -> str:
    try:
        content = read_native_record_bytes(path)
    except FileNotFoundError:
        if known_application is None or known_digest is None:
            return "unchanged"
        source = None
        application_id = known_application
    else:
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        if digest == known_digest:
            return "unchanged"
        value = json.loads(content.decode("utf-8"))
        if not isinstance(value, dict):
            return "rejected"
        source = ChannelSetSource.observe(store._validate_channel_set(value, application_id=known_application), digest)
        application_id = source.application_id
        if path != store._channel_path(application_id):
            return "rejected"

    with mutation_lock(store.lock_path, timeout_s=owner_lock_timeout_s):
        if cancelled():
            return "deferred"
        store.get_application(application_id)
        releases = []
        if source is not None:
            for pointer in sorted({digest for digest in source.channels.values() if digest}):
                verified = store._verified_release_record(application_id, pointer)
                store._require_release_owner(verified[0])
                releases.append(verified)
        return navigation.apply_observed_channel_set(application_id, source, releases, epoch_id=epoch_id)


@dataclass(slots=True)
class ChannelSetSourceWatch:
    _scope: tuple[Path, str | None] | None = None
    _after_application: str = ""

    def observe(
        self, store: ApplicationStore, *, cancelled: Callable[[], bool] = lambda: False,
        limit: int = 64, budget_s: float = 0.075, notified_paths: tuple[Path, ...] | None = None,
    ) -> dict[str, int]:
        from adaos.services.runtime_identity import runtime_shared_state_write_authorized

        counts = {"source_reads": 0, "reconciled": 0, "rejected": 0, "deferred": 0}
        if cancelled() or not runtime_shared_state_write_authorized():
            return counts
        limit = max(1, min(64, limit))
        started = time.monotonic()
        navigation = store._navigation_projection()
        with navigation._read() as con:
            state = navigation._current_state(con)
            if state is None:
                return counts
            directory = store.root / "channels"
            epoch_id = state["epoch_id"]
            if notified_paths is not None:
                notified = [path for path in notified_paths[:limit] if is_channel_set_address(directory, path)]
                known = {row[0]: (row[1], row[2]) for row in con.execute("""
                    SELECT record_key,application_id,content_digest FROM application_channel_set_source
                    WHERE record_key IN (SELECT value FROM json_each(?))
                """, (json.dumps([path.stem for path in notified]),))}
                paths = [(path, *known.get(path.stem, (None, None))) for path in notified]
            else:
                scope = (directory, epoch_id)
                if scope != self._scope:
                    self._scope, self._after_application = scope, ""
                paths = [(store._channel_path(row[0]), row[0], row[1]) for row in con.execute("""
                    SELECT a.application_id,s.content_digest FROM application_index a
                    LEFT JOIN application_channel_set_source s USING(application_id)
                    WHERE a.source_kind=? AND a.validation_status='valid' AND a.application_id>?
                    ORDER BY a.application_id LIMIT ?
                """, (APPLICATION_STORE_SOURCE_KIND, self._after_application, limit))]
                if not paths:
                    self._after_application = ""

        for path, app_id, digest in paths:
            if cancelled() or counts["source_reads"] and time.monotonic() - started >= budget_s:
                break
            if notified_paths is None:
                self._after_application = app_id
            counts["source_reads"] += 1
            try:
                outcome = _reconcile_channel_set(store, navigation, path, app_id, digest, epoch_id, cancelled,
                                                 owner_lock_timeout_s=0.15 if notified_paths is not None else 0.0)
            except (OSError, MutationLockTimeout, NavigationProjectionUnavailable):
                outcome = "deferred"
            except (ApplicationStoreError, KeyError, TypeError, ValueError):
                outcome = "rejected"
            if outcome in counts:
                counts[outcome] += 1
        if counts["reconciled"] or counts["rejected"] or counts["deferred"]:
            _LOG.info("Application channel set reconciliation source=%s counts=%s elapsed_ms=%.3f",
                      "notification" if notified_paths is not None else "watchdog",
                      counts, (time.monotonic() - started) * 1000)
        return counts
