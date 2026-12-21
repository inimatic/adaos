"""A current owner read may reuse only a content-identical verified decode."""
from dataclasses import replace
import os

import pytest

from adaos.domain.artifact_release import WorkspaceLock, WorkspaceSlot
from adaos.services.artifact_pipeline import workspace_observation
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.artifact_pipeline.workspace_observation import (
    WorkspaceLockObservationError, observe_workspace_lock,
)
from test_application_registry_navigation import application, release


@pytest.mark.parametrize("small_decode_budget", [1024 * 1024, 1])
def test_current_lock_read_is_content_bound_not_stat_or_ttl(tmp_path, monkeypatch, small_decode_budget):
    monkeypatch.setattr(workspace_observation, "_CACHEABLE_BYTES", small_decode_budget)
    value = release(application("host", "home"), "home", supporting=("skill:worker",))
    project = value.project_release
    lock = WorkspaceLock(
        lock_revision=1, updated_at="2026-12-08T00:00:00Z",
        slots=(WorkspaceSlot("host", project.project_id, project.version, project.release_digest),),
        components=project.components,
    )
    path = tmp_path / "workspace.lock.json"
    assert observe_workspace_lock(path) is None
    atomic_write_json(path, lock.to_dict())
    first = observe_workspace_lock(path)
    assert first.lock_digest == lock.to_dict()["lock_digest"]
    assert first.packages["skill:worker"] == project.components[1]
    assert first.project_slots[project.project_id] == lock.slots[0]
    assert observe_workspace_lock(path) is first
    with pytest.raises(TypeError):
        first.packages["skill:other"] = project.components[1]
    prior_stat = path.stat()
    # Same-length, same-mtime bytes are still a new owner observation.
    revised = replace(lock, lock_revision=2)
    atomic_write_json(path, revised.to_dict())
    os.utime(path, ns=(prior_stat.st_atime_ns, prior_stat.st_mtime_ns))
    assert path.stat().st_size == prior_stat.st_size
    second = observe_workspace_lock(path)
    assert second.revision == 2 and second.source_digest != first.source_digest
    assert second.lock_digest != first.lock_digest
    invalid = lock.to_dict()
    invalid["lock_revision"] = 3
    atomic_write_json(path, invalid)
    with pytest.raises(WorkspaceLockObservationError):
        observe_workspace_lock(path)
    path.unlink()
    assert observe_workspace_lock(path) is None
