from __future__ import annotations

from adaos.services.scenario.webspace_components import MaterializedWebspaceDiskCache


def test_materialized_disk_cache_owns_storage_and_invalidation(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_WEBSPACE_MATERIALIZATION_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("ADAOS_WEBSPACE_MATERIALIZATION_DISK_CACHE_LIMIT", "2")
    cache = MaterializedWebspaceDiskCache()

    first, second = {"webspace_id": "desktop"}, {"webspace_id": "research"}
    assert cache.store_record("first", {"identity": first, "cache_mode": "payload_only"}) is True
    assert cache.store_record("second", {"identity": second, "cache_mode": "payload_only"}) is True
    assert cache.load_record("first", identity=first, cache_mode="payload_only") == {
        "schema": cache.schema,
        "cache_key": "first",
        "identity": first,
        "cache_mode": "payload_only",
    }
    assert cache.load_record("first", identity=second, cache_mode="payload_only") is None
    assert cache.load_record("first", identity=first, cache_mode="fresh_doc") is None

    removed = cache.discard_records(
        lambda record: record.get("identity", {}).get("webspace_id") == "desktop"
    )

    assert removed == 1
    assert cache.load_record("first", identity=first, cache_mode="payload_only") is None
    assert cache.load_record("second", identity=second, cache_mode="payload_only") is not None


def test_disk_cache_refuses_old_shared_release_catalog(tmp_path, monkeypatch) -> None:
    from adaos.services.applications.presentation import shared_workspace_launcher_catalog

    monkeypatch.setenv("ADAOS_WEBSPACE_MATERIALIZATION_CACHE_DIR", str(tmp_path))
    cache = MaterializedWebspaceDiskCache()
    identity = {"webspace_id": "desktop"}
    legacy = {
        "applicationLaunchers": "principal",
        "apps": [{"id": "layout:home:scenario:beta", "application_id": "beta",
                  "application_release_digest": "sha256:" + "b" * 64}],
    }
    record = {"identity": identity, "cache_mode": "payload_only", "materialized_payload": {
        "source_mode": "workspace", "catalog": legacy,
    }}
    assert cache.store_record("legacy", record)
    assert cache.load_record("legacy", identity=identity, cache_mode="payload_only") is None
    record["materialized_payload"]["catalog"] = shared_workspace_launcher_catalog(legacy)
    assert cache.store_record("current", record)
    assert cache.load_record("current", identity=identity, cache_mode="payload_only") is not None


def test_disk_cache_cannot_relabel_stale_application_payload(tmp_path, monkeypatch) -> None:
    from adaos.services.scenario.webspace_runtime import canonical_materialization_identity

    monkeypatch.setenv("ADAOS_WEBSPACE_MATERIALIZATION_CACHE_DIR", str(tmp_path))
    cache = MaterializedWebspaceDiskCache()
    identity = canonical_materialization_identity(webspace_id="desktop", scenario_id="editor", application_id="app",
        application_release_digest="sha256:" + "a" * 64)
    application = {"id": "app", "release_digest": identity["application_release_digest"]}
    payload = {"webspace_id": "desktop", "scenario_id": "editor", "metadata": {
        "materialization": {"identity": identity}, "application": application}}
    record = {"identity": identity, "cache_mode": "payload_only", "materialized_payload": payload}
    assert cache.store_record("exact", record)
    assert cache.load_record("exact", identity=identity, cache_mode="payload_only") is not None
    application["release_digest"] = "sha256:" + "b" * 64
    assert cache.store_record("mixed", record)
    assert cache.load_record("mixed", identity=identity, cache_mode="payload_only") is None


def test_disk_cache_same_release_cannot_relabel_another_runtime_authority(tmp_path, monkeypatch):
    from adaos.services.scenario.webspace_runtime import canonical_materialization_identity

    monkeypatch.setenv("ADAOS_WEBSPACE_MATERIALIZATION_CACHE_DIR", str(tmp_path))
    cache = MaterializedWebspaceDiskCache()
    identity = canonical_materialization_identity(webspace_id="desktop", scenario_id="editor", application_id="app",
        application_release_digest="sha256:" + "a" * 64, runtime_authority_digest="sha256:" + "b" * 64)
    actual = dict(identity)
    payload = {"webspace_id": "desktop", "scenario_id": "editor", "metadata": {
        "materialization": {"identity": actual},
        "application": {"id": "app", "release_digest": identity["application_release_digest"]}}}
    record = {"identity": identity, "cache_mode": "payload_only", "materialized_payload": payload}
    assert cache.store_record("exact", record)
    assert cache.load_record("exact", identity=identity, cache_mode="payload_only") is not None
    actual["runtime_authority_digest"] = "sha256:" + "c" * 64
    assert cache.store_record("old-runtime", record)
    assert cache.load_record("old-runtime", identity=identity, cache_mode="payload_only") is None
    del actual["runtime_authority_digest"]
    assert cache.store_record("unbound-runtime", record)
    assert cache.load_record("unbound-runtime", identity=identity, cache_mode="payload_only") is None
