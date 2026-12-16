import json
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.services.builder.catalog_file_metadata import CatalogFileMetadata, file_key, record_catalog_file_metadata
from adaos.services.builder.project_catalog import BuilderProjectCatalogService


def catalog(tmp_path, monkeypatch):
    roots = [tmp_path / name for name in ("projects", "scenarios", "skills")]
    for root in roots:
        root.mkdir()
    project, component = roots[0] / "example", roots[1] / "main"
    project.mkdir(); component.mkdir()
    (component / "prompt_state.json").write_text('{"updated_at":"2026-10-27T10:00:00Z"}', encoding="utf-8")
    row = {"id": "example", "version": "1.0.0", "components": {"owned": [{"ref": "scenario:main"}]}}
    monkeypatch.setattr(BuilderProjectCatalogService, "_project_registry", lambda *_, **__: nullcontext([(project, project / "project.yaml", row)]))
    service = BuilderProjectCatalogService(roots[2], roots[1], tmp_path / "state", roots[0], True)
    return service, project, component


def test_warmed_sql_catalog_does_not_stat_or_read_each_project_file(tmp_path, monkeypatch):
    import adaos.services.builder.project_catalog as module
    service, _, _ = catalog(tmp_path, monkeypatch)
    service.refresh_file_metadata()
    monkeypatch.setattr(module, "_prompt_summary", lambda *_: pytest.fail("interactive metadata filesystem scan"))
    original_stat = Path.stat
    def checked_stat(path, *args, **kwargs):
        assert path.name != "prompt_state.json", "interactive per-file metadata stat"
        return original_stat(path, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", checked_stat)
    row = service.list_projects(kind="project")[0]
    assert row["updated"] == "2026-10-27T10:00:00Z"
    assert row["metadata_source"] == "core_sqlite"
    assert row["metadata_status"] == "ready"
    assert CatalogFileMetadata(service.state_dir).diagnostics()["scopes"][0]["file_total"] == 2


def test_warmed_catalog_reads_only_metadata_for_the_project_and_owned_components(tmp_path, monkeypatch):
    from adaos.services.builder import catalog_file_metadata as metadata

    service, project, component = catalog(tmp_path, monkeypatch)
    service.refresh_file_metadata()
    prepared = [(project, "selected"), (component, "owned")]
    prepared.extend((service.projects_root / f"unrelated-{index}", f"unused-{index}") for index in range(32))
    CatalogFileMetadata(service.state_dir).replace_snapshot(
        service._metadata_scope(), service._metadata_roots(),
        [
            (file_key(root / "prompt_state.json"), {
                "archived": False, "updated_at": None, "builder_llm_model": model,
            }, None)
            for root, model in prepared
        ],
        started_at=time.time(),
    )
    read_models = []
    original = metadata.json.loads

    def observe(payload, *args, **kwargs):
        value = original(payload, *args, **kwargs)
        if isinstance(value, dict) and value.get("builder_llm_model"):
            read_models.append(value["builder_llm_model"])
        return value

    monkeypatch.setattr(metadata.json, "loads", observe)
    row = service.list_projects(kind="project", limit=1)[0]
    assert row["builder_llm_model"] == "selected"
    assert row["metadata_source"] == "core_sqlite"
    assert read_models == ["selected", "owned"]


def test_catalog_preparation_uses_one_source_stat_per_summary(tmp_path, monkeypatch):
    service, project, component = catalog(tmp_path, monkeypatch)
    original = Path.stat
    observed = []

    def observe_stat(path, *args, **kwargs):
        if path.name == "prompt_state.json":
            observed.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", observe_stat)
    assert service.refresh_file_metadata()["file_total"] == 2
    assert sorted(observed) == sorted([project / "prompt_state.json", component / "prompt_state.json"])


def test_sdk_write_updates_owned_activity_and_archive_without_full_revalidation(tmp_path, monkeypatch):
    service, project, component = catalog(tmp_path, monkeypatch)
    service.refresh_file_metadata()
    payload = {"updated_at": "2026-10-27T12:00:00Z", "archived": True}
    path = component / "prompt_state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    record_catalog_file_metadata(service.state_dir, path)
    assert service.list_projects(kind="project")[0]["updated"] == payload["updated_at"]
    path = project / "prompt_state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    record_catalog_file_metadata(service.state_dir, path)
    assert service.list_projects(kind="project") == []
    assert service.list_projects(kind="project", include_archived=True)[0]["archived"] is True


def test_prepared_old_snapshot_cannot_overwrite_a_concurrent_sdk_write(tmp_path, monkeypatch):
    service, _, component = catalog(tmp_path, monkeypatch)
    service.refresh_file_metadata()
    started = time.time() - 10
    path = component / "prompt_state.json"
    store = CatalogFileMetadata(service.state_dir)
    path.write_text('{"updated_at":"new","archived":true}', encoding="utf-8")
    store.update_file(path)
    store.replace_snapshot(service._metadata_scope(), service._metadata_roots(),
        [(file_key(path), {"updated_at": "old", "archived": False}, None)], started_at=started)
    records, _ = store.read(service._metadata_scope())
    assert records[file_key(path)]["updated_at"] == "new"
    assert records[file_key(path)]["archived"] is True


def test_startup_revalidation_does_not_trust_a_previous_process_snapshot_forever(tmp_path, monkeypatch):
    import adaos.services.builder.project_catalog as module
    service, _, component = catalog(tmp_path, monkeypatch)
    service.refresh_file_metadata()
    (component / "prompt_state.json").write_text('{"updated_at":"2026-10-27T13:00:00Z"}', encoding="utf-8")
    module._METADATA_READY.pop(str(service.state_dir) + ":" + service._metadata_scope())
    tasks = []
    monkeypatch.setattr(module, "_METADATA_EXECUTOR", SimpleNamespace(submit=lambda task: tasks.append(task)))
    try:
        row = service.list_projects(kind="project")[0]
        assert row["updated"] == "2026-10-27T13:00:00Z"
        assert row["metadata_source"] == "native_source"
        assert row["metadata_status"] == "source_current"
        assert len(tasks) == 1 and row["metadata_refresh_pending"] is True
    finally:
        module._METADATA_REFRESHING.discard(service._metadata_key())


def test_cold_query_reads_only_requested_sources_and_does_not_wait_for_preparation(tmp_path, monkeypatch):
    import adaos.services.builder.project_catalog as module

    service, project, component = catalog(tmp_path, monkeypatch)
    other = service.projects_root / "other"
    other.mkdir()
    rows = [
        (project, project / "project.yaml", {"id": "example", "components": {"owned": [{"ref": "scenario:main"}]}}),
        (other, other / "project.yaml", {"id": "other", "components": {"owned": []}}),
    ]
    monkeypatch.setattr(BuilderProjectCatalogService, "_project_registry", lambda *_, **__: nullcontext(rows))
    tasks, observed, preparations = [], [], []
    real_summary = module._prompt_summary
    real_prepare = BuilderProjectCatalogService._refresh_file_metadata
    def summary(root):
        observed.append(root)
        return real_summary(root)
    def prepare(self):
        preparations.append(True)
        return real_prepare(self)
    @contextmanager
    def admitted(*args, **kwargs):
        yield True
    monkeypatch.setattr("adaos.services.runtime_lifecycle.admit_runtime_work", admitted)
    monkeypatch.setattr(module, "_prompt_summary", summary)
    monkeypatch.setattr(BuilderProjectCatalogService, "_refresh_file_metadata", prepare)
    monkeypatch.setattr(module, "_METADATA_EXECUTOR", SimpleNamespace(submit=lambda task: tasks.append(task)))
    try:
        for _ in range(2):
            row = service.list_projects(kind="project", query="example")[0]
            assert row["updated"] == "2026-10-27T10:00:00Z"
            assert row["metadata_status"] == "source_current" and row["metadata_refresh_pending"]
        assert preparations == [] and len(tasks) == 1
        assert observed == [project, component, project, component]
        tasks[0]()
        assert preparations == [True]
        observed.clear()
        row = service.list_projects(kind="project", query="example")[0]
        assert row["metadata_source"] == "core_sqlite" and row["metadata_status"] == "ready"
        assert not observed
    finally:
        module._METADATA_REFRESHING.discard(service._metadata_key())


def test_explicit_refreshes_join_one_current_native_preparation(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    import adaos.services.builder.project_catalog as module

    service, _, _ = catalog(tmp_path, monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    joined = threading.Event()
    calls = []
    real_future = module.Future
    class ObservedFuture(real_future):
        def result(self, *args, **kwargs):
            joined.set()
            return super().result(*args, **kwargs)
    def prepare(self):
        calls.append(True)
        entered.set()
        assert release.wait(10)
        return {"status": "ready", "file_total": 2}
    monkeypatch.setattr(module, "Future", ObservedFuture)
    monkeypatch.setattr(BuilderProjectCatalogService, "_refresh_file_metadata", prepare)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.refresh_file_metadata)
        try:
            assert entered.wait(10)
            second = pool.submit(service.refresh_file_metadata)
            assert joined.wait(10)
            assert calls == [True]
        finally:
            release.set()
        assert first.result(timeout=10) == second.result(timeout=10)
    assert service._metadata_key() not in module._METADATA_INFLIGHT


def test_background_preparation_can_defer_without_using_stale_snapshot(tmp_path, monkeypatch):
    import adaos.services.builder.project_catalog as module

    service, _, component = catalog(tmp_path, monkeypatch)
    service.refresh_file_metadata()
    module._METADATA_READY.pop(service._metadata_key())
    (component / "prompt_state.json").write_text('{"updated_at":"2026-10-27T17:00:00Z"}', encoding="utf-8")
    tasks = []
    @contextmanager
    def denied(*args, **kwargs):
        yield False
    monkeypatch.setattr("adaos.services.runtime_lifecycle.admit_runtime_work", denied)
    monkeypatch.setattr(module, "_METADATA_EXECUTOR", SimpleNamespace(submit=lambda task: tasks.append(task)))
    monkeypatch.setattr(BuilderProjectCatalogService, "_refresh_file_metadata",
                        lambda _: pytest.fail("deferrable work passed pressure gate"))
    row = service.list_projects(kind="project")[0]
    assert row["updated"] == "2026-10-27T17:00:00Z" and len(tasks) == 1
    tasks[0]()
    assert service._metadata_key() not in module._METADATA_READY
    assert service._metadata_key() not in module._METADATA_REFRESHING
    assert service.list_projects(kind="project")[0]["updated"] == row["updated"]


def test_external_reconciliation_is_single_flight_and_explicitly_observable(tmp_path, monkeypatch):
    import adaos.services.builder.project_catalog as module
    service, _, component = catalog(tmp_path, monkeypatch)
    service.refresh_file_metadata()
    store = CatalogFileMetadata(service.state_dir)
    records, _ = store.read(service._metadata_scope())
    store.replace_snapshot(service._metadata_scope(), service._metadata_roots(),
        [(key, value, None) for key, value in records.items()], started_at=time.time()-60)
    tasks = []
    @contextmanager
    def admitted(*args, **kwargs):
        yield True
    monkeypatch.setattr("adaos.services.runtime_lifecycle.admit_runtime_work", admitted)
    monkeypatch.setattr(module, "_METADATA_EXECUTOR", SimpleNamespace(submit=lambda task: tasks.append(task)))
    try:
        assert service.list_projects(kind="project")[0]["metadata_refresh_pending"] is True
        assert service.list_projects(kind="project")[0]["metadata_status"] == "refreshing"
        assert len(tasks) == 1
        (component / "prompt_state.json").write_text('{"updated_at":"2026-10-27T14:00:00Z"}', encoding="utf-8")
        tasks[0]()
        assert service.list_projects(kind="project")[0]["updated"] == "2026-10-27T14:00:00Z"
    finally:
        module._METADATA_REFRESHING.discard(str(service.state_dir) + ":" + service._metadata_scope())


def test_metadata_update_never_indexes_unregistered_source_roots(tmp_path, monkeypatch):
    service, _, _ = catalog(tmp_path, monkeypatch)
    service.refresh_file_metadata()
    path = tmp_path / "private" / "unrelated" / "prompt_state.json"
    path.parent.mkdir(parents=True)
    path.write_text('{}', encoding="utf-8")
    store = CatalogFileMetadata(service.state_dir)
    assert store.update_file(path) == 0
    assert file_key(path) not in store.read(service._metadata_scope())[0]
