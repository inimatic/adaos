"""Reconcile missed native Application definition writes in bounded passes."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
from threading import Lock
import time
from typing import TYPE_CHECKING

from adaos.domain.application import APPLICATION_SCHEMA, Application
from adaos.services.application_registry_projection import APPLICATION_STORE_SOURCE_KIND
from adaos.services.mutation_lock import MutationLockTimeout, mutation_lock
from .registry_catalog import _existing
from .registry_source_validation import ApplicationRecordFact

if TYPE_CHECKING:
    from .registry_navigation import ApplicationNavigationProjection
    from .store import ApplicationStore


_LOG = logging.getLogger(__name__)
_IDENTITY_FIELDS = ("application_id", "legacy_project_id", "publisher_ref", "kind", "owner_application_id")
_NATIVE_RECORD_KEY = re.compile(r"[0-9a-f]{64}")


def native_record_digest(path: Path) -> str | None:
    try:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def external_definition_matches(store: ApplicationStore, previous: dict | None, value: Application) -> bool:
    """Keep the original owner identity and require a new revision for an edit."""
    from .store import ApplicationStoreError

    if not isinstance(previous, dict):
        return False
    updated = value.to_dict()
    if updated != previous and not (
        type(previous.get("revision")) is int
        and value.revision > previous["revision"]
        and all(previous.get(field) == updated.get(field) for field in _IDENTITY_FIELDS)
    ):
        return False
    try:
        store._validate_application_relationships(value)
    except ApplicationStoreError:
        return False
    return True


def _reconcile_definition(store: ApplicationStore, navigation: ApplicationNavigationProjection,
                          application_id: str) -> str:
    from .registry_navigation import NavigationProjectionUnavailable

    try:
        with mutation_lock(store.lock_path, timeout_s=0.0):
            validation = navigation.current_record_validation_source(application_id, ApplicationRecordFact.DEFINITION)
            with navigation._read() as con:
                if navigation._current_state(con) is None or con.execute(
                    "SELECT 1 FROM application_navigation_intent WHERE application_id=? AND fact='definition'",
                    (application_id,),
                ).fetchone():
                    return "deferred"
                prior = validation.read(con)
                previous = (_existing(con, application_id) or {}).get("application")
            source, value = store.observe_current_record(application_id, ApplicationRecordFact.DEFINITION, validation)
            digest = source.get("content_digest")
            if value is not None and prior is not None and validation.view(prior, digest)["status"] == "current":
                return "unchanged"
            accepted = isinstance(value, Application) and external_definition_matches(store, previous, value)
            intent = navigation.begin_definition(application_id, value if accepted else None, external_observation=True)
            if accepted:
                # The filesystem writer may bypass the mutation lock.
                if native_record_digest(validation.path) != digest:
                    return "deferred"
                return "reconciled" if navigation.finish_definition(intent, value, digest) else "deferred"
            if source["status"] != "unavailable":
                navigation.record_rejected_source(validation, digest)
            return "quarantined"
    except (MutationLockTimeout, NavigationProjectionUnavailable):
        return "deferred"


def native_record_directory_entries(directory: Path) -> Generator[Path | None, None, None]:
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if _NATIVE_RECORD_KEY.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                    yield directory / entry.name / "current.json"
                else:
                    yield None
    except FileNotFoundError:
        return


def is_current_native_record_address(directory: Path, path: Path) -> bool:
    return (path.name == "current.json" and path.parent.parent == directory
            and _NATIVE_RECORD_KEY.fullmatch(path.parent.name) is not None)


def read_native_record_bytes(path: Path) -> bytes:
    from .store import ApplicationStoreError

    for candidate, expected_kind in ((path.parent, stat.S_ISDIR), (path, stat.S_ISREG)):
        info = candidate.lstat()
        if not expected_kind(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ApplicationStoreError("Application record is not a native file")
    return path.read_bytes()


def read_discovered_definition(store: ApplicationStore, path: Path) -> tuple[Application, str]:
    from .store import ApplicationStoreError, application_definition_record_path

    content = read_native_record_bytes(path)
    value = Application.from_mapping(json.loads(content.decode("utf-8")))
    if application_definition_record_path(store.state_dir, value.application_id) != path:
        raise ApplicationStoreError("Application definition path identity mismatch")
    return value, "sha256:" + hashlib.sha256(content).hexdigest()


def _discover_definition(store: ApplicationStore, navigation: ApplicationNavigationProjection, path: Path,
                         epoch_id: str | None, cancelled: Callable[[], bool]) -> str:
    from .registry_navigation import NavigationProjectionUnavailable
    from .store import ApplicationStoreError

    try:
        with mutation_lock(store.lock_path, timeout_s=0.0):
            value, digest = read_discovered_definition(store, path)
            candidates = navigation.definition_ids(legacy_project_id=value.legacy_project_id)
            if candidates is None:
                return "deferred"
            if value.application_id in candidates:
                return "known"
            if candidates:
                return "rejected"
            store._validate_application_relationships(value)
            if cancelled():
                return "deferred"
            return navigation.apply_discovered_definition(value, digest, epoch_id=epoch_id)
    except FileNotFoundError:
        return "absent"
    except (OSError, MutationLockTimeout, NavigationProjectionUnavailable):
        return "deferred"
    except (ApplicationStoreError, KeyError, TypeError, ValueError):
        return "rejected"


@dataclass(slots=True)
class DefinitionSourceWatch:
    after_application_id: str = ""
    epoch_id: str | None = None
    _discovery_scope: tuple[Path, str | None] | None = None
    _discovery_scan: Generator[Path | None, None, None] | None = None
    _discovery_pending: deque[Path] = field(default_factory=deque)
    _discovery_lock: Lock = field(default_factory=Lock)

    def close(self) -> None:
        with self._discovery_lock:
            if self._discovery_scan is not None:
                self._discovery_scan.close()
                self._discovery_scan = None
            self._discovery_pending.clear()

    def discover(self, store: ApplicationStore, *, cancelled: Callable[[], bool] = lambda: False,
                 entry_limit: int = 128, source_limit: int = 4, budget_s: float = 0.075) -> dict[str, int]:
        """Find new records left by a local writer outside the prepared index."""
        from adaos.services.runtime_identity import runtime_shared_state_write_authorized

        counts = {"examined": 0, "candidates": 0, "reconciled": 0, "rejected": 0, "deferred": 0}
        if cancelled() or not runtime_shared_state_write_authorized():
            return counts
        started = time.monotonic()
        navigation = store._navigation_projection()
        with navigation._read() as con:
            state = navigation._current_state(con)
            if state is None:
                return counts
            epoch_id = state["epoch_id"]
            directory = store.root / "definitions"
            scope = (directory, epoch_id)
            if self._discovery_scope != scope:
                self.close()
                self._discovery_scope = scope
            with self._discovery_lock:
                if cancelled():
                    return counts
                if not self._discovery_pending:
                    if self._discovery_scan is None:
                        self._discovery_scan = native_record_directory_entries(directory)
                    paths = []
                    for _ in range(max(1, min(256, entry_limit))):
                        if cancelled() or counts["examined"] and time.monotonic() - started >= budget_s:
                            break
                        try:
                            path = next(self._discovery_scan)
                        except StopIteration:
                            self._discovery_scan = None
                            break
                        counts["examined"] += 1
                        if path is not None:
                            paths.append(path)
                    if paths:
                        known = {row[0] for row in con.execute("""SELECT source_path
                            FROM projection_source INDEXED BY projection_definition_source_path
                            WHERE source_kind='application_store_definition_record'
                            AND validation_status IN ('valid','removed')
                            AND source_path IN (SELECT value FROM json_each(?))""",
                            (json.dumps([str(path) for path in paths]),))}
                        self._discovery_pending.extend(path for path in paths if str(path) not in known)
        for _ in range(max(1, min(8, source_limit))):
            if cancelled() or counts["candidates"] and time.monotonic() - started >= budget_s:
                break
            with self._discovery_lock:
                if not self._discovery_pending:
                    break
                path = self._discovery_pending.popleft()
            counts["candidates"] += 1
            outcome = _discover_definition(store, navigation, path, epoch_id, cancelled)
            if outcome in counts:
                counts[outcome] += 1
        if counts["reconciled"] or counts["rejected"]:
            _LOG.info("Application definition source discovery counts=%s elapsed_ms=%.3f",
                      counts, (time.monotonic() - started) * 1000)
        return counts

    def observe(self, store: ApplicationStore, *, cancelled: Callable[[], bool] = lambda: False,
                limit: int = 64, budget_s: float = 0.075) -> dict[str, int]:
        from adaos.services.runtime_identity import runtime_shared_state_write_authorized

        counts = {"examined": 0, "source_reads": 0, "reconciled": 0, "quarantined": 0, "deferred": 0}
        if cancelled() or not runtime_shared_state_write_authorized():
            return counts
        started = time.monotonic()
        limit = max(1, min(64, limit))
        navigation = store._navigation_projection()
        with navigation._read() as con:
            state = navigation._current_state(con)
            if state is None:
                return counts
            if state["epoch_id"] != self.epoch_id:
                self.epoch_id = state["epoch_id"]
                self.after_application_id = ""
            candidates = con.execute(
                """WITH candidates AS MATERIALIZED (
                       SELECT application_id FROM application_index
                       WHERE source_kind=? AND application_id>? AND validation_status='valid'
                       ORDER BY application_id LIMIT ?
                   )
                   SELECT c.application_id, CASE WHEN n.application_id IS NULL THEN (
                       SELECT s.content_digest
                       FROM projection_source s INDEXED BY projection_source_ref
                       JOIN validation_report r ON r.source_id=s.source_id
                       WHERE s.source_kind='application_store_definition_record'
                         AND s.source_ref='application:'||c.application_id||'/definition'
                         AND s.validation_status='valid' AND r.validator_version=?
                         AND r.status='valid' AND r.checked_at=s.validated_at AND r.checked_digest=s.content_digest
                       LIMIT 1
                   ) END AS observed_digest
                   FROM candidates c LEFT JOIN application_navigation_intent n
                     ON n.application_id=c.application_id AND n.fact='definition'
                   ORDER BY c.application_id""",
                (APPLICATION_STORE_SOURCE_KIND, self.after_application_id, limit, APPLICATION_SCHEMA),
            ).fetchall()
        for application_id, observed_digest in candidates:
            if cancelled() or counts["examined"] and time.monotonic() - started >= budget_s:
                break
            counts["examined"] += 1
            self.after_application_id = application_id
            if observed_digest is None:
                continue
            source = navigation.current_record_validation_source(application_id, ApplicationRecordFact.DEFINITION)
            counts["source_reads"] += 1
            current_digest = native_record_digest(source.path)
            if current_digest != observed_digest and not cancelled():
                outcome = _reconcile_definition(store, navigation, application_id)
                if outcome != "unchanged":
                    counts[outcome] += 1
        else:
            if len(candidates) < limit:
                self.after_application_id = ""
        if counts["reconciled"] or counts["quarantined"] or counts["deferred"]:
            _LOG.info("Application definition source reconciliation counts=%s elapsed_ms=%.3f",
                      counts, (time.monotonic() - started) * 1000)
        return counts
