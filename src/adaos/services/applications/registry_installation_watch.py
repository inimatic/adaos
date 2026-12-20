"""Reconcile current native installations written outside the prepared index."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
from threading import Lock
import time

from adaos.domain.application import APPLICATION_INSTALLATION_SCHEMA, ApplicationInstallation
from adaos.services.mutation_lock import MutationLockTimeout, mutation_lock
from .registry_definition_watch import native_record_directory_entries, read_native_record_bytes
from .registry_navigation import ApplicationNavigationProjection, NavigationProjectionUnavailable
from .store import ApplicationStore, ApplicationStoreError, application_installation_record_path


_LOG = logging.getLogger(__name__)


def _reconcile_installation(
    store: ApplicationStore, navigation: ApplicationNavigationProjection, path: Path, content: bytes,
    digest: str, epoch_id: str | None, cancelled: Callable[[], bool],
) -> str:
    value = ApplicationInstallation.from_mapping(json.loads(content.decode("utf-8")))
    if path != application_installation_record_path(store.state_dir, value.application_id):
        return "rejected"

    with mutation_lock(store.lock_path, timeout_s=0.0):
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

    def observe(
        self, store: ApplicationStore, *, cancelled: Callable[[], bool] = lambda: False,
        limit: int = 64, budget_s: float = 0.075,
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
            if scope != self._scope:
                self.close()
                self._scope = scope
            with self._lock:
                if cancelled():
                    return counts
                if not self._pending:
                    if self._entries is None:
                        self._entries = native_record_directory_entries(scope[0])
                    for _ in range(limit):
                        if cancelled() or counts["examined"] and time.monotonic() - started >= budget_s:
                            break
                        try:
                            entry = next(self._entries)
                        except StopIteration:
                            self._entries = None
                            break
                        counts["examined"] += 1
                        if entry is not None:
                            self._pending.append(entry)
                paths = list(self._pending)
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
                outcome = _reconcile_installation(store, navigation, path, content, digest, scope[1], cancelled)
            except (OSError, MutationLockTimeout, NavigationProjectionUnavailable):
                outcome = "deferred"
            except (ApplicationStoreError, KeyError, TypeError, ValueError):
                outcome = "rejected"
            if outcome in counts:
                counts[outcome] += 1
        if counts["reconciled"] or counts["rejected"] or counts["deferred"]:
            _LOG.info("Application installation source reconciliation counts=%s elapsed_ms=%.3f",
                      counts, (time.monotonic() - started) * 1000)
        return counts
