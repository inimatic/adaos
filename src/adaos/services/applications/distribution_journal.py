"""The existing native Candidate distribution journal and its APREG read port.

Distribution effects still run through ApplicationDistributionService under
the ApplicationStore mutation lock. This adapter neither dispatches effects
nor selects an edition; it addresses the owner's current receipt by Candidate.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator, Mapping

from adaos.services.artifact_pipeline.storage import atomic_write_json
from .registry_owner_operations import (
    OperationSource, OwnerOperationQuery, PreparedOperationSource, observe_operation_source,
    owner_operation_summary, read_owner_operation_records, read_owner_operations,
)
from .store import ApplicationStore, _read


class DistributionOperationJournal:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.store = ApplicationStore(self.state_dir)

    @property
    def root_path(self) -> Path:
        return self.store.root / "distribution"

    @property
    def operation_directory(self) -> Path:
        return self.root_path

    @property
    def lock_path(self) -> Path:
        return self.store.lock_path

    def path(self, candidate_id: str) -> Path:
        if not candidate_id or any(not (char.isalnum() or char in "-_") for char in candidate_id):
            raise ValueError("candidate_id contains unsafe characters")
        return self.root_path / f"{candidate_id}.json"

    def get(self, operation_id: str) -> dict[str, Any]:
        path = self.path(operation_id)
        if not path.is_file():
            raise FileNotFoundError("distribution operation not found")
        value = _read(path)
        summary = owner_operation_summary("distribution", value)
        if summary["operation_id"] != operation_id:
            raise ValueError("distribution operation identity mismatch")
        return value

    def save(self, value: Mapping[str, Any]) -> None:
        """Caller holds the ApplicationStore mutation lock."""
        from adaos.services.application_registry_projection import ApplicationRegistryProjection
        path = self.path(str(value["candidate_id"]))
        projection = ApplicationRegistryProjection(self.state_dir).navigation
        intent = projection.begin_owner_operation("distribution", value)
        atomic_write_json(path, value)
        projection.finish_owner_operation(intent, "distribution", value)

    def authoritative_operation_summaries(self):
        for path in self.operation_directory.glob("*.json"):
            value = self.get(path.stem)
            yield owner_operation_summary("distribution", value)

    def observe_operation_sources(self, prepared: Mapping[str, PreparedOperationSource]) -> Iterator[OperationSource]:
        def summarize(path: Path, source: bytes) -> dict[str, Any]:
            summary = owner_operation_summary("distribution", _read(path, source=source))
            if self.path(summary["operation_id"]) != path:
                raise ValueError("distribution operation identity mismatch")
            return summary

        for path in self.operation_directory.glob("*.json"):
            yield observe_operation_source(path, prepared.get(path.stem), summarize)

    def summaries(self, application_id: str, *, require_addressed: bool = False) -> list[dict[str, Any]]:
        query = OwnerOperationQuery(application_ids=(application_id,))
        current = read_owner_operations(self.state_dir, "distribution", self, query,
                                        hydrate=False, require_addressed=require_addressed)
        if current is not None:
            return current
        # Standalone/bootstrap compatibility, never a prepared page miss.
        from .registry_navigation import record_application_inventory_fallback

        record_application_inventory_fallback(self.state_dir, "distribution_operation")
        return [summary for summary in self.authoritative_operation_summaries() if query.matches(summary)]

    def recent_history(self, application_id: str, *, limit: int,
                       require_addressed: bool = False) -> tuple[list[dict[str, Any]], int]:
        query = OwnerOperationQuery(application_ids=(application_id,), recent_limit=limit)
        current = read_owner_operation_records(self.state_dir, "distribution", self, query,
                                                hydrate=False, require_addressed=require_addressed)
        if current is not None:
            return current
        values = sorted(self.summaries(application_id),
                        key=lambda item: (item["updated_at"], item["display_operation_id"]), reverse=True)
        return values[:limit], len(values)
