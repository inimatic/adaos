"""Owner-local observation tests; no runtime, network or device mutation."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from adaos.domain.project_deployment import (
    ComponentActivation, ComponentPlacementPolicy, DeploymentOperation, ProjectDeployment,
)
from adaos.sdk import applications as sdk
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.project_deployment import store as deployment_store
from adaos.services.project_deployment.activation_observation import (
    ActivationObservationIndex, ActivationObservationUnavailable,
    reconcile_activation_observation,
)
from adaos.services.project_deployment.authorization import DeploymentPrincipal
from adaos.services.project_deployment.catalog_observation import (
    DeploymentCatalogObservationIndex, reconcile_deployment_catalog_observation,
)
from adaos.services.project_deployment.operation_observation import (
    OperationObservationIndex, reconcile_operation_observation,
)
from adaos.services.project_deployment.projections import build_project_deployment_projection
from adaos.services.project_deployment.runtime import ProjectDeploymentRuntime
from adaos.services.project_deployment.store import ProjectDeploymentStore


NOW = "2026-12-08T12:00:00Z"
RELEASE = "sha256:" + "a" * 64
PACKAGE = "sha256:" + "b" * 64


def activation(identity, application="sample", *, node="node-a", generation=1, status="active"):
    return ComponentActivation(
        activation_id=identity, deployment_id=f"application-deployment:{application}",
        component_ref="skill:sample", node_id=node, release_digest=RELEASE,
        package_digest=PACKAGE, generation=generation, status=status,
        created_at=NOW, updated_at=NOW,
    )


def desired(application):
    return ProjectDeployment(
        deployment_id=f"application-deployment:{application}", project_ref=f"project:{application}",
        release_digest=RELEASE, subnet_id="home", revision=1, status="planned",
        placements=(ComponentPlacementPolicy(component_ref="skill:sample", mode="all_matching",
                                               min_instances=1, max_instances=4),),
        created_at=NOW, updated_at=NOW,
    )


def fail_scan(*_args, **_kwargs):
    pytest.fail("addressed observation scanned unrelated deployment inventory")


@pytest.fixture
def observed(tmp_path):
    store = ProjectDeploymentStore(state_dir=tmp_path)
    first = store.put_activation(activation("first"))
    second = store.put_activation(activation("second", node="node-b"))
    for number in range(12):
        store.put_activation(activation(f"unrelated-{number}", "other", generation=number + 1))
    index = ActivationObservationIndex(store)
    assert index.rebuild() == {"status": "ready", "activation_refs": 14}
    return store, index, first, second


def test_prepared_observation_reads_only_requested_refs_and_distinguishes_partial(observed, monkeypatch):
    store, index, first, second = observed
    monkeypatch.setattr(store, "iter_authoritative_activations", fail_scan)
    exact = store.get_activation
    reads = []

    def get(identity):
        reads.append(identity)
        return exact(identity)

    monkeypatch.setattr(store, "get_activation", get)
    page = store.observe_activations((first.deployment_id, "absent"))
    assert page.profile == "addressed"
    assert page.records == {first.deployment_id: (first, second), "absent": ()}
    assert reads == ["first", "second"] and not page.partial and not page.unavailable
    reads.clear()
    page = store.observe_activations((first.deployment_id,), limit_per_deployment=1)
    assert page.records[first.deployment_id] == (first,)
    assert page.partial == {first.deployment_id} and reads == ["first"]
    assert index.work_state() == "ready"


def test_removal_observation_uses_exact_live_packages_and_updates_membership(observed, monkeypatch):
    store, _, first, second = observed
    shared = replace(activation("matching", "another"), component_ref="skill:reviewed")
    store.put_activation(shared)
    store.put_activation(replace(shared, activation_id="inactive", status="inactive"))
    store.put_activation(replace(shared, activation_id="different-package", package_digest=RELEASE))
    store.put_activation(replace(shared, activation_id="different-component", component_ref="skill:other"))
    monkeypatch.setattr(store, "iter_authoritative_activations", fail_scan)
    read = store.get_activation
    reads = []

    def observe(identity):
        reads.append(identity)
        return read(identity)

    monkeypatch.setattr(store, "get_activation", observe)
    scope = {"retained_components": ("skill:sample",), "removable_packages": {shared.component_ref: PACKAGE}, "limit": 4}
    assert store.observe_removal_activations(first.deployment_id, **scope) == (shared,)
    assert reads == ["matching"]
    store.put_activation(replace(shared, status="removed"))
    assert store.observe_removal_activations(first.deployment_id, **scope) == ()
    assert reads == ["matching"]
    owned = store.observe_removal_activations(first.deployment_id, retained_components=(), removable_packages={}, limit=2)
    assert tuple(sorted(owned, key=lambda record: record.activation_id)) == (first, second)


def test_removal_observation_withholds_a_changed_cross_deployment_package_cut(observed, monkeypatch):
    store, _, first, _ = observed
    shared = replace(activation("matching", "another"), component_ref="skill:reviewed")
    original = store.get_activation

    def read_and_add_match(identity):
        result = original(identity)
        if identity == first.activation_id:
            store.put_activation(shared)
        return result

    scope = {"retained_components": (), "removable_packages": {shared.component_ref: PACKAGE}, "limit": 4}
    with monkeypatch.context() as patch:
        patch.setattr(store, "get_activation", read_and_add_match)
        assert store.observe_removal_activations(first.deployment_id, **scope) is None
    assert shared in store.observe_removal_activations(first.deployment_id, **scope)


def test_activation_target_uses_retired_generation_and_live_predecessors_only(observed, monkeypatch):
    store, _, first, second = observed
    newest_generation = 2 ** 80
    retired = replace(activation("retired", "older", generation=newest_generation), status="inactive")
    older = replace(activation("older", "older", generation=9), package_digest=RELEASE)
    store.put_activation(retired)
    store.put_activation(older)
    monkeypatch.setattr(store, "iter_authoritative_activations", fail_scan)
    native_record = store.get_activation
    reads = []

    def get_exact(identity):
        reads.append(identity)
        return native_record(identity)

    monkeypatch.setattr(store, "get_activation", get_exact)
    target = store.observe_activation_target(first.node_id, first.component_ref, replacement_package=PACKAGE)
    assert target.generation == newest_generation
    assert target.superseded == (older,)
    assert sorted(reads) == ["older", "retired"]
    assert store.observe_activation_target(second.node_id, second.component_ref).generation == second.generation
    assert reads[-1] == second.activation_id
    assert store.observe_activation_target(first.node_id, "skill:absent").generation == 0
    assert len(reads) == 3


def test_deployment_projection_and_planning_use_only_addressed_activation_records(observed, monkeypatch):
    store, _, first, second = observed
    for application in ("sample", "empty"):
        store.save_deployment(desired(application), expected_revision=0, actor_ref="fixture", reason="fixture")
    for application in ("sample", "other"):
        store.create_operation(DeploymentOperation(
            operation_id=f"operation.{application}", deployment_id=desired(application).deployment_id,
            plan_digest=RELEASE, kind="apply", state="succeeded", expected_revision=1,
            idempotency_key=f"fixture-{application}", created_at=NOW, updated_at=NOW,
        ))
    exact = store.get_activation
    operations = store._iter_current_operations
    activation_reads, operation_passes = [], []

    def get(identity):
        activation_reads.append(identity)
        return exact(identity)

    def observe_operations():
        operation_passes.append(True)
        yield from operations()

    monkeypatch.setattr(store, "get_activation", get)
    monkeypatch.setattr(store, "iter_authoritative_activations", fail_scan)
    monkeypatch.setattr(store, "_iter_current_operations", observe_operations)
    result = build_project_deployment_projection(store)
    rows = {item["deployment_id"]: item["observed"] for item in result["items"]}
    assert rows[first.deployment_id]["activation_total"] == 2
    assert rows[first.deployment_id]["latest_operation"]["operation_id"] == "operation.sample"
    assert rows[desired("empty").deployment_id]["latest_operation"] is None
    assert activation_reads == ["first", "second"] and operation_passes == [True]

    assert OperationObservationIndex(store).rebuild()["operation_refs"] == 2
    operation_passes.clear()
    exact_operation = store.get_operation
    operation_reads = []

    def get_operation(identity):
        operation_reads.append(identity)
        return exact_operation(identity)

    monkeypatch.setattr(store, "get_operation", get_operation)
    assert build_project_deployment_projection(store) == result
    assert operation_reads == ["operation.sample"] and operation_passes == []

    activation_reads.clear()
    page = store.observe_activation_pages((first.deployment_id,), limit_per_deployment=1)
    assert page.records[first.deployment_id] == (first,) and page.partial == {first.deployment_id}
    assert activation_reads == ["first", "second"]
    assert ProjectDeploymentRuntime._all_activations(SimpleNamespace(store=store), first.deployment_id) == (first, second)


def test_scoped_inspection_resumes_both_current_pages_without_rebuilding(tmp_path, monkeypatch):
    store = ProjectDeploymentStore(state_dir=tmp_path)
    index = OperationObservationIndex(store)
    assert index.rebuild()["operation_refs"] == 0
    requested = desired("sample")
    deployment_id = requested.deployment_id
    store.save_deployment(requested, expected_revision=0, actor_ref="fixture", reason="fixture")
    first_activation = store.put_activation(activation("first"))
    second_activation = store.put_activation(activation("second", node="node-b"))
    store.put_activation(activation("unrelated", "other"))
    assert ActivationObservationIndex(store).rebuild()["activation_refs"] == 3
    first = store.create_operation(DeploymentOperation(
        operation_id="operation.1", deployment_id=deployment_id, plan_digest=RELEASE,
        kind="apply", state="accepted", expected_revision=1,
        idempotency_key="first", created_at=NOW, updated_at=NOW,
    ))
    second = store.create_operation(replace(first, operation_id="operation.2", idempotency_key="second"))
    assert index.work_state() == "ready"
    generation = index.diagnostics()["generation"]
    updated = store.update_operation(replace(first, state="running"), expected_state="accepted")
    assert index.diagnostics()["generation"] == generation
    monkeypatch.setattr(store, "_iter_current_operations", fail_scan)
    monkeypatch.setattr(store, "iter_authoritative_activations", fail_scan)
    page = store.observe_operation_pages((deployment_id, "missing"), limit_per_deployment=1)
    assert page["missing"] == ((), None)
    operations, cursor = page[deployment_id]
    principal = DeploymentPrincipal.create(actor_ref="skill:fixture", permissions=("project.deployment.inspect",))
    runtime = SimpleNamespace(store=store)
    initial = ProjectDeploymentRuntime.inspect(runtime, deployment_id, principal=principal, limit=1)
    assert initial.activations == (first_activation,) and initial.activation_cursor
    assert initial.operations == operations == (updated,)
    assert initial.operation_cursor == cursor and cursor
    latest = store.update_operation(replace(second, state="running"), expected_state="accepted")
    continued = ProjectDeploymentRuntime.inspect(
        runtime, deployment_id, principal=principal, limit=1,
        activation_cursor=initial.activation_cursor, operation_cursor=initial.operation_cursor,
    )
    assert continued.activations == (second_activation,) and continued.activation_cursor is None
    assert continued.operations == (latest,) and continued.operation_cursor is None


def test_interrupted_operation_index_update_preserves_native_result_and_is_repaired(tmp_path, monkeypatch):
    from adaos.services import runtime_identity

    store = ProjectDeploymentStore(state_dir=tmp_path)
    index = OperationObservationIndex(store)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    assert reconcile_operation_observation(owner)["status"] == "ready"
    operation = DeploymentOperation(
        operation_id="operation.interrupted", deployment_id=desired("sample").deployment_id,
        plan_digest=RELEASE, kind="apply", state="accepted", expected_revision=1,
        idempotency_key="interrupted", created_at=NOW, updated_at=NOW,
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(OperationObservationIndex, "finish", lambda *_args, **_kwargs: None)
        assert store.create_operation(operation) == operation
    assert index.work_state() == "repair"
    assert store.list_operations(deployment_id=operation.deployment_id) == ((operation,), None)
    assert reconcile_operation_observation(owner) == {"status": "ready", "operation_refs": 1}
    monkeypatch.setattr(store, "_iter_current_operations", fail_scan)
    assert store.list_operations(deployment_id=operation.deployment_id) == ((operation,), None)


def test_desired_catalog_pages_use_current_revisions_without_inventory_reads(tmp_path, monkeypatch):
    store = ProjectDeploymentStore(state_dir=tmp_path)
    index = DeploymentCatalogObservationIndex(store)
    assert index.rebuild()["deployment_refs"] == 0
    for application in ("first", "second", "third"):
        store.save_deployment(desired(application), expected_revision=0, actor_ref="fixture", reason="fixture")
    generation = index.diagnostics()["generation"]
    updated = replace(desired("second"), revision=2, release_digest=PACKAGE)
    store.save_deployment(updated, expected_revision=1, actor_ref="fixture", reason="fixture")
    assert index.diagnostics()["generation"] == generation
    monkeypatch.setattr(store, "_iter_current_deployments", fail_scan)
    principal = DeploymentPrincipal.create(actor_ref="skill:fixture", permissions=("project.deployment.inspect",))
    runtime = SimpleNamespace(store=store)
    first, cursor = ProjectDeploymentRuntime.list_deployments(runtime, principal=principal, limit=1)
    assert first == (desired("first"),) and cursor
    second, continuation = ProjectDeploymentRuntime.list_deployments(
        runtime, principal=principal, cursor=cursor, limit=1,
    )
    assert second == (updated,) and continuation
    projection = build_project_deployment_projection(store, cursor=cursor, limit=1)
    assert projection["next_cursor"] == continuation
    assert projection["items"][0]["desired"]["release_digest"] == updated.release_digest


def test_catalog_recovers_interrupted_new_deployment_membership(tmp_path, monkeypatch):
    from adaos.services import runtime_identity

    store = ProjectDeploymentStore(state_dir=tmp_path)
    index = DeploymentCatalogObservationIndex(store)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    assert reconcile_deployment_catalog_observation(owner)["status"] == "ready"
    target = desired("interrupted")
    with monkeypatch.context() as scoped:
        scoped.setattr(DeploymentCatalogObservationIndex, "finish", lambda *_args, **_kwargs: None)
        store.save_deployment(target, expected_revision=0, actor_ref="fixture", reason="fixture")
    assert index.work_state() == "repair"
    assert store.list_deployments() == ((target,), None)
    assert reconcile_deployment_catalog_observation(owner) == {"status": "ready", "deployment_refs": 1}
    monkeypatch.setattr(store, "_iter_current_deployments", fail_scan)
    assert store.list_deployments() == ((target,), None)


def test_mutations_update_addressed_relation_without_rebuilding(observed, monkeypatch):
    store, index, first, second = observed
    monkeypatch.setattr(store, "iter_authoritative_activations", fail_scan)
    third = store.put_activation(activation("third", node="node-c"))
    updated = store.put_activation(replace(first, status="inactive"))
    assert index.work_state() == "ready"
    page = store.observe_activations((first.deployment_id,))
    assert page.records[first.deployment_id] == (updated, second, third)
    assert not page.partial and not page.unavailable


def test_failed_pre_effect_obligation_is_not_mistaken_for_current(observed, monkeypatch):
    store, index, first, second = observed
    third = activation("third")

    def fail_write(*_args, **_kwargs):
        raise OSError("synthetic before authority commit")

    with monkeypatch.context() as patch:
        patch.setattr(deployment_store, "atomic_write_json", fail_write)
        with pytest.raises(OSError):
            store.put_activation(third)
        with pytest.raises(FileNotFoundError):
            store.get_activation(third.activation_id)
        patch.setattr(store, "iter_authoritative_activations", fail_scan)
        assert index.work_state() == "repair"
        with pytest.raises(ActivationObservationUnavailable):
            store.observe_activations((first.deployment_id,))
    index.rebuild()
    assert store.observe_activations((first.deployment_id,)).records[first.deployment_id] == (first, second)


def test_failed_projection_commit_preserves_authoritative_effect_and_pending_repair(observed, monkeypatch):
    store, index, first, second = observed
    third = activation("third")
    # Fail the package reference after the primary insert and native file commit.
    with index._write() as connection:
        connection.execute("""CREATE TRIGGER fixture_fail BEFORE INSERT ON activation_target_ref
            BEGIN SELECT RAISE(ABORT,'fixture'); END""")
    assert store.put_activation(third) == third
    assert store.get_activation(third.activation_id) == third
    assert index.work_state() == "repair"
    with monkeypatch.context() as patch:
        patch.setattr(store, "iter_authoritative_activations", fail_scan)
        with pytest.raises(ActivationObservationUnavailable):
            store.observe_activations((third.deployment_id,))
    with index._write() as connection:
        assert not connection.execute("SELECT 1 FROM activation_ref WHERE activation_id=?", (third.activation_id,)).fetchone()
        connection.execute("DROP TRIGGER fixture_fail")
    index.rebuild()
    assert store.observe_activations((third.deployment_id,)).records[third.deployment_id] == (first, second, third)


def test_external_atomic_replacement_invalidates_prepared_inventory(observed, monkeypatch):
    store, index, first, second = observed
    third = activation("third")
    atomic_write_json(store.root / "activations" / f"{deployment_store._token(third.activation_id)}.json", third.to_dict())
    assert index.work_state() == "repair"
    with monkeypatch.context() as patch:
        patch.setattr(store, "iter_authoritative_activations", fail_scan)
        with pytest.raises(ActivationObservationUnavailable):
            store.observe_activations((third.deployment_id,))
    index.rebuild()
    assert store.observe_activations((third.deployment_id,)).records[third.deployment_id] == (first, second, third)


def test_cut_changing_during_exact_source_hydration_is_unavailable(observed, monkeypatch):
    store, index, first, second = observed
    get = store.get_activation
    changed = False

    def get_and_change(identity):
        nonlocal changed
        result = get(identity)
        if not changed:
            changed = True
            store.put_activation(replace(second, status="inactive"))
        return result

    monkeypatch.setattr(store, "get_activation", get_and_change)
    with pytest.raises(ActivationObservationUnavailable, match="changed"):
        store.observe_activations((first.deployment_id,))
    assert index.work_state() == "ready"


def test_unrelated_committed_activation_does_not_discard_the_addressed_cut(observed, monkeypatch):
    store, index, first, second = observed
    get = store.get_activation
    changed = False

    def get_and_change_unrelated(identity):
        nonlocal changed
        result = get(identity)
        if not changed:
            changed = True
            store.put_activation(activation("unrelated-new", "other"))
        return result

    monkeypatch.setattr(store, "get_activation", get_and_change_unrelated)
    monkeypatch.setattr(store, "iter_authoritative_activations", fail_scan)
    assert store.observe_activations((first.deployment_id,)).records[first.deployment_id] == (first, second)
    assert index.work_state() == "ready"


def test_unrelated_inflight_watermark_keeps_exact_observations_but_not_readiness(observed, monkeypatch):
    from adaos.services.artifact_pipeline.storage import mutation_lock

    store, index, first, second = observed
    other = activation("unrelated-inflight", "other")
    with mutation_lock(store.lock_path, timeout_s=3.0):
        token = index.begin(other.deployment_id)
        assert token
        atomic_write_json(store.root / "activations" / f"{deployment_store._token(other.activation_id)}.json", other.to_dict())
        monkeypatch.setattr(store, "iter_authoritative_activations", fail_scan)
        batch = store.observe_activations((first.deployment_id,))
        assert batch.records[first.deployment_id] == (first, second)
        assert batch.partial == {first.deployment_id}
        with pytest.raises(ActivationObservationUnavailable):
            store.observe_activations((other.deployment_id,))
        index.finish(token, other)
    assert index.work_state() == "ready"
    assert not store.observe_activations((first.deployment_id,)).partial


def test_unprepared_compatibility_batch_scans_once_and_remains_explicit(tmp_path, monkeypatch):
    store = ProjectDeploymentStore(state_dir=tmp_path)
    first = store.put_activation(activation("first"))
    second = store.put_activation(activation("second", "other"))
    original = store.iter_authoritative_activations
    scans = []

    def scan():
        scans.append(True)
        return original()

    monkeypatch.setattr(store, "iter_authoritative_activations", scan)
    batch = store.observe_activations((first.deployment_id, second.deployment_id))
    assert batch.profile == "legacy_unprepared" and scans == [True]
    assert batch.records == {first.deployment_id: (first,), second.deployment_id: (second,)}
    assert not ActivationObservationIndex(store).path.exists()


@pytest.mark.parametrize("previous_version", [2, 3])
def test_previous_profile_remains_addressed_until_target_references_are_prepared(tmp_path, monkeypatch, previous_version):
    import sqlite3

    store = ProjectDeploymentStore(state_dir=tmp_path)
    first = store.put_activation(activation("first"))
    index = ActivationObservationIndex(store)
    # Exact previous persisted schema and owner watermark, not a new
    # prepared projection built by the shared implementation.
    stamp = store.activation_inventory_revision()
    with sqlite3.connect(index.path) as connection:
        connection.executescript("""
            CREATE TABLE observation_state(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                version INTEGER NOT NULL, ready INTEGER NOT NULL,
                generation INTEGER NOT NULL, mtime_ns INTEGER, ctime_ns INTEGER,
                pending_token TEXT, pending_deployment_id TEXT, epoch_id TEXT
            );
            CREATE TABLE activation_ref(
                deployment_id TEXT NOT NULL, activation_id TEXT NOT NULL,
                PRIMARY KEY(deployment_id, activation_id)
            );
            CREATE TABLE deployment_cut(deployment_id TEXT PRIMARY KEY, generation INTEGER NOT NULL);
        """)
        connection.execute("INSERT INTO observation_state VALUES(1,?,1,9,?,?,NULL,NULL,'retained-epoch')", (previous_version, *stamp))
        connection.execute("INSERT INTO activation_ref VALUES(?,?)", (first.deployment_id, first.activation_id))
        connection.execute("INSERT INTO deployment_cut VALUES(?,3)", (first.deployment_id,))
        if previous_version == 3:
            connection.execute("""CREATE TABLE activation_removal_ref(
                deployment_id TEXT NOT NULL, activation_id TEXT NOT NULL,
                component_ref TEXT NOT NULL, package_digest TEXT NOT NULL,
                PRIMARY KEY(deployment_id, activation_id)
            )""")
            connection.execute("INSERT INTO activation_removal_ref VALUES(?,?,?,?)",
                               (first.deployment_id, first.activation_id, first.component_ref, first.package_digest))
    with monkeypatch.context() as patch:
        patch.setattr(store, "iter_authoritative_activations", fail_scan)
        assert index.work_state() == "unprepared"
        assert store.observe_activations((first.deployment_id,), require_addressed=True).records[first.deployment_id] == (first,)
        assert store.observe_removal_activations(first.deployment_id, retained_components=(), removable_packages={}, limit=2) is None
        assert index.diagnostics()["generation"] == 9
        changed = store.put_activation(replace(first, status="inactive"))
        assert store.observe_activations((first.deployment_id,), require_addressed=True).records[first.deployment_id] == (changed,)
    with sqlite3.connect(index.path) as connection:
        assert connection.execute("SELECT version,epoch_id FROM observation_state").fetchone() == (previous_version, "retained-epoch")

    read_native = store.iter_authoritative_activations

    def observe_during_prepare():
        observed = store.observe_activations((first.deployment_id,), require_addressed=True)
        assert observed.records[first.deployment_id] == (changed,)
        yield from read_native()

    monkeypatch.setattr(store, "iter_authoritative_activations", observe_during_prepare)
    assert index.rebuild()["status"] == "ready"
    assert store.observe_removal_activations(first.deployment_id, retained_components=(), removable_packages={}, limit=2) == ()
    with sqlite3.connect(index.path) as connection:
        assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='activation_removal_ref'").fetchone() is None


def test_existing_reconciliation_rail_prepares_once_and_obeys_owner_write_admission(tmp_path, monkeypatch):
    from adaos.services import runtime_identity

    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    store = ProjectDeploymentStore(state_dir=tmp_path)
    index = ActivationObservationIndex(store)
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: False)
    assert reconcile_activation_observation(owner) == {"status": "deferred"}
    assert not index.path.exists()
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    assert reconcile_activation_observation(owner)["status"] == "ready"
    assert index.work_state() == "ready"
    monkeypatch.setattr(ProjectDeploymentStore, "iter_authoritative_activations", fail_scan)
    assert reconcile_activation_observation(owner) == {"status": "ready"}


def test_background_repair_rechecks_after_owner_lock_and_can_resume_initial_schema(tmp_path, monkeypatch):
    from adaos.services import runtime_identity
    import sqlite3

    store = ProjectDeploymentStore(state_dir=tmp_path)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    index = ActivationObservationIndex(store)
    index.path.parent.mkdir(parents=True)
    # Simulate a process ending after SQLite file creation before its schema.
    with sqlite3.connect(index.path):
        pass
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    assert reconcile_activation_observation(owner)["status"] == "ready"
    assert index.work_state() == "ready"
    # A background tick saw a pending mutation, but the owner committed it
    # before the repair could acquire the lock. Do not rebuild current refs.
    states = iter(("repair", "ready"))
    monkeypatch.setattr(ActivationObservationIndex, "work_state", lambda self: next(states))
    monkeypatch.setattr(ProjectDeploymentStore, "iter_authoritative_activations", fail_scan)
    assert reconcile_activation_observation(owner) == {"status": "ready"}


def test_sdk_placement_batch_uses_exact_desired_ids_and_never_inventories_absent_apps(observed, tmp_path, monkeypatch):
    store, _, first, second = observed
    store.save_deployment(desired("sample"), expected_revision=0, actor_ref="fixture", reason="fixture")
    monkeypatch.setattr(sdk, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(ProjectDeploymentStore, "list_deployments", fail_scan)
    monkeypatch.setattr(ProjectDeploymentStore, "iter_authoritative_activations", fail_scan)
    get_desired = ProjectDeploymentStore.get_deployment
    get_activation = ProjectDeploymentStore.get_activation
    desired_reads, activation_reads = [], []

    def get(self, identity):
        desired_reads.append(identity)
        return get_desired(self, identity)

    def get_observed(self, identity):
        activation_reads.append(identity)
        return get_activation(self, identity)

    monkeypatch.setattr(ProjectDeploymentStore, "get_deployment", get)
    monkeypatch.setattr(ProjectDeploymentStore, "get_activation", get_observed)
    result = sdk._execution_placement_index(("missing", "sample"))
    assert desired_reads == ["application-deployment:missing", "application-deployment:sample"]
    assert activation_reads == [first.activation_id, second.activation_id]
    assert result["missing"]["status"] == "not_materialized"
    assert result["sample"]["observed_node_ids"] == ["node-a", "node-b"]
    assert not result["sample"]["partial"]
    with monkeypatch.context() as patch:
        patch.setattr(ProjectDeploymentStore, "observe_activations", fail_scan)
        assert sdk._execution_placement_index(("missing",))["missing"]["status"] == "not_materialized"


def test_sdk_does_not_turn_unavailable_placement_into_absent_or_ready(observed, tmp_path, monkeypatch):
    store, index, first, _ = observed
    store.save_deployment(desired("sample"), expected_revision=0, actor_ref="fixture", reason="fixture")
    monkeypatch.setattr(sdk, "_state_dir", lambda: tmp_path)
    with index._write() as connection:
        connection.execute("UPDATE observation_state SET ready=-1 WHERE singleton=1")
    monkeypatch.setattr(ProjectDeploymentStore, "iter_authoritative_activations", fail_scan)
    result = sdk._execution_placement_index(("missing", "sample"))
    assert result["missing"]["status"] == "not_materialized"
    assert result["sample"]["status"] == "unavailable" and result["sample"]["partial"]
    assert result["sample"]["revision"] == 1 and result["sample"]["desired"]
    assert sdk._execution_placement_read_model("sample", store=store)["status"] == "unavailable"


def test_placement_observations_preserve_exact_release_and_activation_identity():
    old = replace(activation("old"), release_digest="sha256:" + "c" * 64)
    current = activation("current", node="node-b")
    target = desired("sample")
    status = sdk._execution_placement_payload(target, (old,), partial=False)
    assert status["observed_active_count"] == 1 and status["observed_ready_component_count"] == 0
    status = sdk._execution_placement_payload(target, (old, current), partial=False)
    assert status["observed_ready_component_count"] == 1
    rows = sdk._application_placement_rows({"execution_placement": status})
    assert rows[0]["activation_id"] == "old" and rows[0]["sync_status"] == "degraded"
    assert rows[1]["activation_id"] == "current" and rows[1]["sync_status"] == "synced"
    assert rows[1]["release_digest"] == RELEASE


def test_partial_observation_is_not_evidence_of_missing_runtime_instance():
    target = replace(desired("sample"), placements=(ComponentPlacementPolicy(
        component_ref="skill:sample", mode="selected_nodes", selected_node_ids=("node-a", "node-b"),
        min_instances=2, max_instances=2),))
    status = sdk._execution_placement_payload(target, (activation("first"),), partial=True)
    rows = sdk._application_placement_rows({"execution_placement": status})
    assert rows[0]["sync_status"] == "synced"
    assert rows[1]["node_id"] == "node-b" and rows[1]["sync_status"] == "unknown"
    from adaos.services.applications.conditions import application_condition_projection

    condition = application_condition_projection({"application": {"application_id": "sample", "revision": 1},
        "installed": True, "execution_placement": status, "installation": {"revision": 1, "status": "active"}})
    ready = next(item for item in condition["conditions"] if item["type"] == "Ready")
    assert ready["status"] == "Unknown" and ready["reason"] == "PlacementObservationPartial"
