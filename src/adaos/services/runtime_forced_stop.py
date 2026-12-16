"""Preserve Supervisor stop witnesses until the registry commits a new epoch."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from adaos.services.artifact_pipeline.storage import atomic_write_json, read_atomic_json
from adaos.services.mutation_lock import mutation_lock


SCHEMA = "adaos.supervisor.forced_runtime_stop.v1"


def read_forced_stop_records(path: Path) -> tuple[dict[str, Any], ...]:
    try:
        document = read_atomic_json(path)
    except FileNotFoundError:
        return ()
    if not isinstance(document, dict):
        raise ValueError("forced_stop_marker_contract_invalid")
    pending = document.pop("pending", [])
    if not isinstance(pending, list):
        raise ValueError("forced_stop_marker_contract_invalid")
    records = (document, *pending)
    seen = set()
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("forced_stop_marker_contract_invalid")
        instance = record.get("runtime_instance_id")
        if (record.get("schema") != SCHEMA or not isinstance(instance, str) or not instance.strip()
                or record.get("stage") not in {"forced_terminate", "forced_kill"}
                or instance in seen):
            raise ValueError("forced_stop_marker_contract_invalid")
        seen.add(instance)
    return records


def _write_forced_stop_records(path: Path, records: list[dict[str, Any]]) -> None:
    # Keep the oldest outstanding record in the legacy top-level format.
    first, *pending = records
    atomic_write_json(path, {**first, **({"pending": pending} if pending else {})})


def record_forced_stop(path: Path, record: dict[str, Any]) -> None:
    with mutation_lock(path.with_suffix(".lock")):
        records = {item["runtime_instance_id"]: item for item in read_forced_stop_records(path)}
        records[record["runtime_instance_id"]] = record
        _write_forced_stop_records(path, list(records.values()))


def consume_forced_stop_records(
    path: Path, observed: tuple[dict[str, Any], ...], *, runtime_instance_id: str | None,
) -> None:
    """Retire the observed predecessor records after the startup commit."""
    with mutation_lock(path.with_suffix(".lock")):
        current = read_forced_stop_records(path)
        observed_by_instance = {item["runtime_instance_id"]: item for item in observed}
        # A stop can race the successor's own startup. Preserve its record
        # and any new records written since the startup observation.
        retained = [item for item in current if item["runtime_instance_id"] == runtime_instance_id
                    or item != observed_by_instance.get(item["runtime_instance_id"])]
        if len(retained) == len(current):
            return
        if retained:
            _write_forced_stop_records(path, retained)
        else:
            path.unlink(missing_ok=True)
