from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.services.agent_context import get_ctx, use_ctx
from adaos.services.applications.trial_runtime import NativeTrialRuntime, TrialRuntimeUnavailable
from adaos.services.policy.skill_capabilities import _profile_path
from adaos.services.skill.declarations import (
    load_runtime_skill_declarations, runtime_skill_declarations_snapshot,
)


@pytest.fixture(autouse=True)
def native_paths():
    from adaos.adapters.fs.path_provider import PathProvider

    owner = get_ctx()
    with use_ctx(replace(owner, paths=PathProvider(owner.settings))):
        yield


def test_trial_context_separates_data_and_keeps_node_authority(tmp_path):
    owner = get_ctx()
    root = tmp_path / "trials/candidate-1"
    runtime = NativeTrialRuntime(owner, "candidate-1", "sha256:" + "a" * 64, root, ())
    ctx = runtime.context()
    assert ctx.paths.workspace_dir() == root
    assert ctx.paths.skills_dir() == root / "skills"
    assert ctx.paths.state_dir().is_relative_to(root)
    assert ctx.authority_state_dir == owner.paths.state_dir()
    assert ctx.authority_context is owner
    assert _profile_path(ctx) == _profile_path(owner)
    assert ctx.kv is not owner.kv and ctx.sql is not owner.sql
    assert ctx.projections is not owner.projections
    assert ctx.skill_ctx is not owner.skill_ctx
    assert ctx.config is owner.config
    with pytest.raises(TrialRuntimeUnavailable, match="DEV"):
        ctx.paths.dev_skills_dir()
    assert get_ctx() is owner


def test_trial_declarations_do_not_replace_same_named_workspace_skill(tmp_path):
    owner = get_ctx()
    runtime = NativeTrialRuntime(owner, "candidate-1", "sha256:" + "a" * 64, tmp_path / "trial", ())
    manifest = {"data_routes": [{"route": "stream", "receiver": "workspace.books"}]}
    load_runtime_skill_declarations("same", manifest, artifact_root=tmp_path / "workspace")
    before = runtime_skill_declarations_snapshot("same")
    with use_ctx(runtime.context()):
        assert runtime_skill_declarations_snapshot("same") == {}
        load_runtime_skill_declarations("same", {}, artifact_root=tmp_path / "trial")
        assert runtime_skill_declarations_snapshot("same")["receiver_patterns"] == ()
    assert runtime_skill_declarations_snapshot("same") == before


def test_ready_manager_collapses_immutable_tree_revalidation_burst(tmp_path, monkeypatch):
    import json

    from adaos.services.applications import trial_runtime as trial_runtime_module

    source = tmp_path / "trial/skills/.runtime/example/v0.1/slots/A/src"
    source.mkdir(parents=True)
    (source / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    manifest_path = tmp_path / "trial/runtime-manifest.json"
    manifest_path.write_text(json.dumps({"source": str(source)}), encoding="utf-8")
    package = SimpleNamespace(
        kind="skill",
        artifact_id="example",
        version="0.1.0",
        digest="sha256:" + "b" * 64,
    )
    runtime = NativeTrialRuntime(
        get_ctx(),
        "candidate-1",
        "sha256:" + "a" * 64,
        tmp_path / "trial",
        (package,),
    )

    class _Manager:
        def __init__(self) -> None:
            self.status_calls = 0

        def runtime_status(self, _skill):
            self.status_calls += 1
            return {
                "ready": True,
                "version": "0.1.0",
                "resolved_manifest": str(manifest_path),
            }

    manager = _Manager()
    monkeypatch.setattr(NativeTrialRuntime, "manager", lambda _self: manager)
    monkeypatch.setattr(
        NativeTrialRuntime,
        "verified_source",
        lambda _self, *_args, **_kwargs: source,
    )
    trial_runtime_module._READY_MANAGER_CACHE.clear()
    trial_runtime_module._READY_MANAGER_VALIDATED_AT.clear()

    assert runtime.ready_manager("example") is manager
    first_status_calls = manager.status_calls
    assert runtime.ready_manager("example") is manager
    assert manager.status_calls == first_status_calls


def test_ready_manager_rebuilds_invalid_cached_runtime_without_recursive_lock(tmp_path, monkeypatch):
    import json

    from adaos.services.applications import trial_runtime as trial_runtime_module

    source = tmp_path / "trial/skills/.runtime/example/v0.1/slots/A/src"
    source.mkdir(parents=True)
    (source / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    manifest_path = tmp_path / "trial/runtime-manifest.json"
    manifest_path.write_text(json.dumps({"source": str(source)}), encoding="utf-8")
    package = SimpleNamespace(
        kind="skill",
        artifact_id="example",
        version="0.1.0",
        digest="sha256:" + "b" * 64,
    )
    runtime = NativeTrialRuntime(
        get_ctx(),
        "candidate-1",
        "sha256:" + "a" * 64,
        tmp_path / "trial",
        (package,),
    )

    class _Manager:
        def runtime_status(self, _skill):
            return {
                "ready": True,
                "version": "0.1.0",
                "resolved_manifest": str(manifest_path),
            }

    stale_manager = _Manager()
    rebuilt_manager = _Manager()
    cache_key = (str(runtime.root), runtime.release_digest, "example", package.digest)
    trial_runtime_module._READY_MANAGER_CACHE.clear()
    trial_runtime_module._READY_MANAGER_VALIDATED_AT.clear()
    trial_runtime_module._READY_MANAGER_CACHE[cache_key] = ((("stale", 0, 0, 0),), stale_manager)
    trial_runtime_module._READY_MANAGER_VALIDATED_AT[cache_key] = 0.0
    monkeypatch.setattr(NativeTrialRuntime, "manager", lambda _self: rebuilt_manager)
    monkeypatch.setattr(
        NativeTrialRuntime,
        "verified_source",
        lambda _self, *_args, **_kwargs: source,
    )

    assert runtime.ready_manager("example") is rebuilt_manager
    assert trial_runtime_module._READY_MANAGER_CACHE[cache_key][1] is rebuilt_manager


def test_unrelated_verified_manager_does_not_wait_for_slow_revalidation(tmp_path, monkeypatch):
    import json
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from adaos.services.applications import trial_runtime as module

    entered, release = Event(), Event()
    calls = []
    package = SimpleNamespace(kind='skill', artifact_id='example', version='1.0.0', digest='sha256:fixture')

    def candidate(name, *, slow):
        root = tmp_path / name
        source = root / 'skills/.runtime/example/src'
        source.mkdir(parents=True)
        (source / 'main.py').write_text('VALUE = 1\n', encoding='utf-8')
        manifest = root / 'runtime-manifest.json'
        manifest.write_text(json.dumps({'source': str(source)}), encoding='utf-8')
        runtime = NativeTrialRuntime(get_ctx(), name, f'sha256:{name}', root, (package,))

        class Manager:
            def runtime_status(self, skill):
                assert slow, 'fresh unrelated manager was unnecessarily revalidated'
                calls.append(skill)
                entered.set()
                assert release.wait(10)
                return {'ready': True, 'version': package.version, 'resolved_manifest': str(manifest)}

        manager = Manager()
        key = (str(root), runtime.release_digest, 'example', package.digest)
        return runtime, key, (module._runtime_tree_signature(source, manifest), manager), manager

    stale, stale_key, stale_entry, stale_manager = candidate('stale', slow=True)
    fresh, fresh_key, fresh_entry, fresh_manager = candidate('fresh', slow=False)
    monkeypatch.setattr(module, '_READY_MANAGER_CACHE', {stale_key: stale_entry, fresh_key: fresh_entry})
    monkeypatch.setattr(module, '_READY_MANAGER_VALIDATED_AT', {stale_key: 0.0, fresh_key: time.monotonic()})
    monkeypatch.setattr(module, '_READY_MANAGER_FLIGHTS', {})
    monkeypatch.setattr(module, '_READY_MANAGER_REVALIDATE_SECONDS', 30.0)
    monkeypatch.setattr(NativeTrialRuntime, 'manager', lambda *_: pytest.fail('verified manager rebuilt'))

    with ThreadPoolExecutor(max_workers=3) as executor:
        first = executor.submit(stale.ready_manager, 'example')
        assert entered.wait(3)
        same_key = executor.submit(stale.ready_manager, 'example')
        try:
            # The slow exact key is still validating. An independent current
            # manager is available without waiting for that source I/O.
            other = executor.submit(fresh.ready_manager, 'example')
            assert other.result(timeout=3) is fresh_manager
        finally:
            release.set()
        assert first.result(timeout=3) is stale_manager
        assert same_key.result(timeout=3) is stale_manager
    assert calls == ['example']
    assert not module._READY_MANAGER_FLIGHTS


def test_ready_manager_eviction_retains_recent_exact_keys(tmp_path, monkeypatch):
    import json
    from adaos.services.applications import trial_runtime as module

    monkeypatch.setattr(module, '_READY_MANAGER_CACHE', {})
    monkeypatch.setattr(module, '_READY_MANAGER_VALIDATED_AT', {})
    monkeypatch.setattr(module, '_READY_MANAGER_FLIGHTS', {})
    monkeypatch.setattr(module, '_READY_MANAGER_CACHE_MAX', 2)
    package = SimpleNamespace(kind='skill', artifact_id='example', version='1.0.0', digest='sha256:fixture')
    managers = {}

    def candidate(name):
        root = tmp_path / name
        source = root / 'skills/.runtime/example/src'
        source.mkdir(parents=True)
        (source / 'main.py').write_text('VALUE = 1\n', encoding='utf-8')
        manifest = root / 'runtime-manifest.json'
        manifest.write_text(json.dumps({'source': str(source)}), encoding='utf-8')
        managers[root] = SimpleNamespace(runtime_status=lambda _: {
            'ready': True, 'version': package.version, 'resolved_manifest': str(manifest)})
        runtime = NativeTrialRuntime(get_ctx(), name, f'sha256:{name}', root, (package,))
        return runtime, (str(root), runtime.release_digest, 'example', package.digest)

    first, first_key = candidate('one')
    second, second_key = candidate('two')
    third, third_key = candidate('three')
    monkeypatch.setattr(NativeTrialRuntime, 'manager', lambda runtime: managers[runtime.root])
    monkeypatch.setattr(NativeTrialRuntime, 'verified_source', lambda *_args, **_kwargs: None)
    assert first.ready_manager('example') is managers[first.root]
    assert second.ready_manager('example') is managers[second.root]
    assert first.ready_manager('example') is managers[first.root]
    assert third.ready_manager('example') is managers[third.root]
    assert set(module._READY_MANAGER_CACHE) == {first_key, third_key}
    assert second_key not in module._READY_MANAGER_VALIDATED_AT
    assert not module._READY_MANAGER_FLIGHTS


def test_production_host_uses_registered_relation_not_suffix(tmp_path, monkeypatch):
    from adaos.services.workspaces.relations import WebspaceRelationshipRegistry
    from adaos.services.workspaces import index

    registry = WebspaceRelationshipRegistry()
    rows = {"office-dev": SimpleNamespace(is_dev=False), "custom-preview": SimpleNamespace(is_dev=True),
            "orphan": SimpleNamespace(is_dev=True)}
    monkeypatch.setattr(index, "get_workspace", rows.get)
    monkeypatch.setattr(registry, "get_incoming", lambda value: (
        SimpleNamespace(source_webspace_id="office-dev") if value == "custom-preview" else None))
    assert registry.resolve_production_host("custom-preview") == "office-dev"
    assert registry.resolve_production_host("office-dev") == "office-dev"
    for value in ("orphan", "missing"):
        with pytest.raises(ValueError):
            registry.resolve_production_host(value)


def test_missing_trial_does_not_resolve_dev(tmp_path):
    with pytest.raises(TrialRuntimeUnavailable, match="missing"):
        NativeTrialRuntime.resolve(get_ctx(), "missing", "sha256:" + "a" * 64)


@pytest.fixture
def activation_record():
    from adaos.domain.artifact_release import ArtifactPackageRef, ArtifactSourceRef, ProjectRelease, WorkspaceLock
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore, trial_workspace_root

    owner = get_ctx()
    source = ArtifactSourceRef(forge="github", repository="example/application", revision="a" * 40,
                               path_scope=("skills/example/",))
    package = ArtifactPackageRef(kind="skill", artifact_id="example", version="0.1.0",
                                digest="sha256:" + "b" * 64, manifest_digest="sha256:" + "c" * 64, source_ref=source)
    release = ProjectRelease(project_id="example", version="0.1.0", source_ref=source, components=(package,)).seal()
    lock = WorkspaceLock(lock_revision=1, updated_at="2026-09-15T00:00:00+00:00", components=(package,))
    root = trial_workspace_root(owner.paths.workspace_dir(), "candidate-example").resolve()
    atomic_write_json(root / ".adaos/workspace.lock.json", lock.to_dict())
    atomic_write_json(root / ".adaos/releases" / (release.release_digest.split(":")[1] + ".json"), release.to_dict())
    store = TrialActivationStore(owner.paths.state_dir() / "artifact_pipeline/trial-activations")
    store.save({"schema": "adaos.trial.activation.v1", "status": "active", "data_mode": "empty",
                "candidate_ref": {"candidate_id": "candidate-example", "release_digest": release.release_digest},
                "runtime_binding": {"authority": "immutable_candidate", "kind": "isolated_trial_workspace",
                                    "path": str(root), "workspace_lock_digest": lock.to_dict()["lock_digest"]},
                "package_refs": [package.to_dict()]})
    return store, release, package


def test_native_runtime_requires_exact_release_and_lock(activation_record):
    store, release, package = activation_record
    runtime = NativeTrialRuntime.resolve(get_ctx(), "candidate-example", release.release_digest)
    assert runtime.packages == (package,)
    store.update("candidate-example", package_refs=[replace(package, digest="sha256:" + "d" * 64).to_dict()])
    with pytest.raises(TrialRuntimeUnavailable, match="WorkspaceLock"):
        NativeTrialRuntime.resolve(get_ctx(), "candidate-example", release.release_digest)


def test_native_trial_checks_the_recorded_workspace_against_the_current_canonical_path(activation_record, monkeypatch):
    store, release, _ = activation_record
    owner = get_ctx()
    record = store.load("candidate-example")
    binding = record["runtime_binding"]
    expected = Path(binding["path"])
    native_resolve = Path.resolve
    observed = []

    def observe_resolution(path, *args, **kwargs):
        if path == expected:
            observed.append(path)
        return native_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", observe_resolution)
    assert NativeTrialRuntime.resolve(owner, "candidate-example", release.release_digest).root == expected
    # One observation validates the canonical candidate path and the other
    # checks the independent path stored by the native activation owner.
    assert observed == [expected, expected]

    other_workspace = expected.parent / "different-candidate"
    other_workspace.mkdir()
    store.update("candidate-example", runtime_binding={**binding, "path": str(other_workspace)})
    with pytest.raises(TrialRuntimeUnavailable, match="does not match the exact Candidate"):
        NativeTrialRuntime.resolve(owner, "candidate-example", release.release_digest)


def test_native_trial_checks_current_release_manifest_once(activation_record, monkeypatch):
    from adaos.domain.artifact_release import ArtifactReleaseContractError, ProjectRelease
    from adaos.services.applications import trial_runtime
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    _, release, _ = activation_record
    document = release.to_dict()
    original_seal = ProjectRelease.seal
    sealed = []

    def observe_seal(value):
        sealed.append(value.release_digest)
        return original_seal(value)

    trial_runtime._decode_identical_trial_release.cache_clear()
    monkeypatch.setattr(ProjectRelease, "seal", observe_seal)
    owner = get_ctx()
    runtime = NativeTrialRuntime.resolve(owner, "candidate-example", release.release_digest)
    path = runtime.root / ".adaos/releases" / f"{release.release_digest.split(':')[-1]}.json"
    native_read = Path.read_bytes
    reads = []

    def observe_read(record):
        if record == path:
            reads.append(record)
        return native_read(record)

    monkeypatch.setattr(Path, "read_bytes", observe_read)
    assert NativeTrialRuntime.resolve(owner, "candidate-example", release.release_digest) == runtime
    assert sealed == [release.release_digest]
    assert reads == [path]
    atomic_write_json(path, {**document, "version": "0.2.0"})
    with pytest.raises(ArtifactReleaseContractError, match="does not match ProjectRelease content"):
        NativeTrialRuntime.resolve(owner, "candidate-example", release.release_digest)
    assert reads == [path, path]


def test_native_trial_rejects_an_activation_changed_during_admission(activation_record, monkeypatch):
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition

    store, release, _ = activation_record
    original_get = ApplicationRuntimeTransition.get

    def observe_transition(transition, operation_id):
        result = original_get(transition, operation_id)
        store.update("candidate-example", status="detaching")
        return result

    monkeypatch.setattr(ApplicationRuntimeTransition, "get", observe_transition)
    with pytest.raises(TrialRuntimeUnavailable, match="activation changed during runtime resolution"):
        NativeTrialRuntime.resolve(get_ctx(), "candidate-example", release.release_digest)


def test_native_trial_checks_migration_at_the_application_owning_its_project(activation_record, monkeypatch):
    from adaos.domain.application import Application, RuntimeSelection
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep
    from adaos.services.applications.store import ApplicationStore

    activation, release, package = activation_record
    owner = get_ctx()
    store = ApplicationStore(owner.paths.state_dir())
    application = Application(
        application_id="owned_example", legacy_project_id=release.project_id, slug="example",
        publisher_ref="subnet:fixture", display={"title": "Example"}, visibility="private",
        entrypoints=({"entrypoint_id": "example", "presentation_ref": "skill:example"},),
        publisher={"publisher_ref": "subnet:fixture", "display_name": "Fixture", "subnet_short_ref": "fixture",
                   "release_key_ref": "key:fixture", "release_key_fingerprint": package.digest,
                   "home_zone": "local", "trust_relation": "local"},
    )
    store.save_application(application, expected_revision=0)
    store.save_application(replace(application, application_id="another", legacy_project_id="another",
                                   slug="another"), expected_revision=0)
    store._navigation_projection().rebuild(store)
    monkeypatch.setattr(owner, "application_registry_profile_required", True)

    candidate = "candidate-example"
    runner = ApplicationRuntimeTransition(ApplicationRuntimeChannel(store.state_dir, application.application_id))
    operation_id = f"application-beta:{application.application_id}:{candidate}"
    contract = "sha256:" + "2" * 64
    target = RuntimeSelection(application_id=application.application_id, webspace_id="desktop", source="local_trial",
                              release_digest=release.release_digest, runtime_root_ref=f"trial:{candidate}", revision=1)
    with pytest.raises(RuntimeChannelConflict):
        runner.run(operation_id, contract_digest=contract, expected=(), target=target,
                   steps=[TransitionStep("snapshot", lambda _: {"ok": False})])
    for selected_owner in (None, application.application_id):
        with pytest.raises(TrialRuntimeUnavailable, match="migration is pending"):
            NativeTrialRuntime.resolve(owner, candidate, release.release_digest, application_id=selected_owner)

    runner.run(operation_id, contract_digest=contract, expected=(), target=target,
               steps=[TransitionStep("snapshot", lambda _: {"ok": True})])
    activation.update(candidate, data_mode="snapshot", safety_evidence={"data_transition": {
        "operation_id": operation_id, "contract_digest": contract,
    }})
    for selected_owner in (None, application.application_id):
        assert NativeTrialRuntime.resolve(
            owner, candidate, release.release_digest, application_id=selected_owner,
        ).packages == (package,)
    with pytest.raises(TrialRuntimeUnavailable, match="differs from the selected Application"):
        NativeTrialRuntime.resolve(owner, candidate, release.release_digest, application_id="another")


@pytest.mark.parametrize("change, reason", [
    ({"data_mode": "real"}, "not qualified"),
    ({"expires_at": "2000-01-01T00:00:00+00:00"}, "expired"),
    ({"status": "detaching"}, "inactive"),
    ({"status": "detached"}, "inactive"),
])
def test_native_trial_fails_closed_for_unadmitted_modes_and_lifecycle(activation_record, change, reason):
    store, release, _ = activation_record
    store.update("candidate-example", **change)
    with pytest.raises(TrialRuntimeUnavailable, match=reason):
        NativeTrialRuntime.resolve(get_ctx(), "candidate-example", release.release_digest)


def test_expired_trial_is_only_resolved_as_non_executable_data_recovery(activation_record):
    store, release, package = activation_record
    store.update("candidate-example", expires_at="2000-01-01T00:00:00+00:00")
    runtime = NativeTrialRuntime._resolve_immutable(get_ctx(), "candidate-example", release.release_digest,
        for_data_recovery=True)
    assert runtime.recovery_only and runtime.packages == (package,)
    for operation in (runtime.context, runtime.manager, lambda: runtime.ready_manager("example")):
        with pytest.raises(TrialRuntimeUnavailable, match="cannot execute"):
            operation()
    with pytest.raises(TrialRuntimeUnavailable, match="expired"):
        NativeTrialRuntime.resolve(get_ctx(), "candidate-example", release.release_digest)
    store.update("candidate-example", package_refs=[replace(package, digest="sha256:" + "d" * 64).to_dict()])
    with pytest.raises(TrialRuntimeUnavailable, match="WorkspaceLock"):
        NativeTrialRuntime._resolve_immutable(get_ctx(), "candidate-example", release.release_digest,
            for_data_recovery=True)


@pytest.mark.parametrize("stage", ["trial", "publication"])
def test_candidate_materialization_route_rejects_delivery_before_side_effects(stage):
    import asyncio
    from adaos.services.scenario.webspace_components.builder_publication import WebspaceBuilderPublicationService

    service = WebspaceBuilderPublicationService()
    with pytest.raises(ValueError, match="DEV-only"):
        asyncio.run(service.apply_revision_materialization(
            "desktop", scenario_id="example", preview_stage=stage, operations=None))
