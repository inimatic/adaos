"""Recover addressed runtime channel facts committed by an older local owner."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from pathlib import Path
import sqlite3
import stat
import time

from adaos.services.application_registry_projection import APPLICATION_STORE_SOURCE_KIND
from .registry_navigation import NavigationProjectionUnavailable
from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict, is_runtime_channel_record_key
from .store import ApplicationStore


_LOG = logging.getLogger(__name__)


def runtime_channel_notification_address(directory: Path, path: Path) -> Path | None:
    if path.parent != directory:
        return None
    name = path.name.removesuffix("-wal").removesuffix("-journal")
    key = name.removesuffix(".sqlite3")
    return directory / name if name != key and is_runtime_channel_record_key(key) else None


@dataclass(slots=True)
class RuntimeChannelSourceWatch:
    _scope: tuple[Path, str | None] | None = None
    _after_application: str = ""

    def observe(
        self, store: ApplicationStore, *, cancelled: Callable[[], bool] = lambda: False,
        limit: int = 24, budget_s: float = 0.075, notified_paths: tuple[Path, ...] | None = None,
    ) -> dict[str, int]:
        from adaos.services.runtime_identity import runtime_shared_state_write_authorized

        counts = {"examined": 0, "native_reads": 0, "reconciled": 0, "rejected": 0, "deferred": 0}
        if cancelled() or not runtime_shared_state_write_authorized():
            return counts
        started = time.monotonic()
        limit = max(1, min(64, limit))
        directory = store.root / "runtime_channels"
        navigation = store._navigation_projection()
        with navigation._read() as con:
            state = navigation._current_state(con)
            if state is None:
                return counts
            if notified_paths is not None:
                paths = [(None, path) for path in notified_paths[:limit]
                         if runtime_channel_notification_address(directory, path) == path]
            else:
                scope = (directory, state["epoch_id"])
                if scope != self._scope:
                    self._scope, self._after_application = scope, ""
                paths = [(row[0], ApplicationRuntimeChannel(store.state_dir, row[0]).path) for row in con.execute("""
                    SELECT application_id FROM application_index
                    WHERE source_kind=? AND validation_status='valid' AND application_id>?
                    ORDER BY application_id LIMIT ?
                """, (APPLICATION_STORE_SOURCE_KIND, self._after_application, limit))]
                if not paths:
                    self._after_application = ""

        snapshots = {}
        transitioning = set()
        for app_id, path in paths:
            if cancelled() or counts["examined"] and time.monotonic() - started >= budget_s:
                break
            if app_id is not None:
                self._after_application = app_id
            counts["examined"] += 1
            try:
                identity = path.lstat()
                if not stat.S_ISREG(identity.st_mode) or getattr(identity, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    counts["rejected"] += 1
                    continue
                current = {}
                pending = set()
                counts["native_reads"] += 1
                ApplicationRuntimeChannel.read_catalog_snapshot(
                    store.state_dir, include_pending=False, channel_snapshots=current,
                    pending_application_ids=pending, record_keys={path.stem},
                )
                snapshots.update(current)
                transitioning.update(pending)
            except FileNotFoundError:
                continue
            except (OSError, sqlite3.Error, RuntimeChannelConflict, NavigationProjectionUnavailable):
                counts["deferred"] += 1
        attempted = False
        for app_id, outcome in navigation.runtime_channel_observation_statuses(snapshots, transitioning).items():
            if outcome == "changed":
                outcome = "deferred"
                if not cancelled() and (not attempted or time.monotonic() - started < budget_s):
                    attempted = True
                    channel = ApplicationRuntimeChannel(store.state_dir, app_id)
                    try:
                        outcome = channel.reconcile_committed_projection(cancelled=cancelled)
                    except (OSError, sqlite3.Error, RuntimeChannelConflict, NavigationProjectionUnavailable):
                        outcome = "deferred"
            if outcome in counts:
                counts[outcome] += 1
        if counts["reconciled"] or counts["rejected"] or counts["deferred"]:
            _LOG.info("Application runtime channel reconciliation source=%s counts=%s elapsed_ms=%.3f",
                      "notification" if notified_paths is not None else "watchdog",
                      counts, (time.monotonic() - started) * 1000)
        return counts
