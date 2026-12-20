"""Reconcile missed edits to known native Application definition records."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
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


def definition_source_digest(path: Path) -> str | None:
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
                if definition_source_digest(validation.path) != digest:
                    return "deferred"
                return "reconciled" if navigation.finish_definition(intent, value, digest) else "deferred"
            if source["status"] != "unavailable":
                navigation.record_rejected_source(validation, digest)
            return "quarantined"
    except (MutationLockTimeout, NavigationProjectionUnavailable):
        return "deferred"


@dataclass(slots=True)
class DefinitionSourceWatch:
    after_application_id: str = ""
    epoch_id: str | None = None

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
            current_digest = definition_source_digest(source.path)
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
