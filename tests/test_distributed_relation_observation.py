"""The existing distributed file owners use the shared addressed relation kernel."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from adaos.domain.distributed_runtime import Replica
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.distributed_runtime import store as store_module
from adaos.services.distributed_runtime.relation_observation import (
    DistributedObservationUnavailable, GroupBindingObservationIndex, ReplicaObservationIndex, ServiceInstanceObservationIndex,
    reconcile_distributed_observations,
)
from adaos.services.distributed_runtime.runtime import DistributedRuntimeError
from test_distributed_runtime_service import (
    _NOW, _derived_topology, _principal, _register_both, _runtime,
)


GROUP = "media-library-home"
PARTITION = "media-catalog:root-a"
SECOND = "media-catalog:root-b"


def fail_scan(*_args, **_kwargs):
    pytest.fail("prepared relation must not scan unrelated owner inventory")


@pytest.fixture
def topology(tmp_path):
    runtime, clock, release = _runtime(tmp_path)
    _register_both(runtime, release)
    _derived_topology(runtime)
    partition = runtime.store.get_partition(PARTITION)
    runtime.put_partition(replace(partition, partition_id=SECOND, selector={"root_id": "root-b"}),
                          expected_revision=0, principal=_principal())
    for number, partition_id in enumerate((PARTITION, SECOND)):
        runtime.observe_replica(Replica(
            replica_id=f"catalog-{number}", partition_id=partition_id,
            instance_id="media-agent-node-a", node_id="node-a", role="derived",
            lifecycle="ready", content_state="non_empty", authority_epoch=0,
            checkpoint=f"fixture:{number}", source_ref=None, freshness_seconds=1,
            item_count=7, byte_count=70, observed_at=_NOW.isoformat(),
        ), expected_revision=0, principal=_principal())
    return runtime, clock


def test_addressed_instances_and_replicas_use_current_exact_refs_and_scope_cuts(topology, monkeypatch):
    runtime, _ = topology
    store = runtime.store
    first = store.get_instance("media-agent-node-a")
    second = store.get_instance("media-agent-node-b")
    replica = store.get_replica("catalog-0")
    for n in range(12):
        store.put_instance(replace(first, instance_id=f"other-instance-{n}", group_id=f"other-{n}"), expected_revision=0)
        store.put_replica(replace(replica, replica_id=f"other-replica-{n}", partition_id=f"other-{n}"), expected_revision=0)
    assert store.observe_instances((GROUP,)).profile == "legacy_unprepared"
    with pytest.raises(DistributedObservationUnavailable, match="instance_observation_unprepared"):
        store.observe_instances((GROUP,), require_addressed=True)
    instances = ServiceInstanceObservationIndex(store)
    replicas = ReplicaObservationIndex(store)
    assert instances.rebuild()["instance_refs"] == 14
    assert replicas.rebuild()["replica_refs"] == 14
    monkeypatch.setattr(store, "iter_authoritative_instances", fail_scan)
    monkeypatch.setattr(store, "iter_authoritative_replicas", fail_scan)
    members = store.observe_instances((GROUP, "absent"), require_addressed=True)
    assert members.records == {GROUP: (first, second), "absent": ()}
    copies = store.observe_replicas((PARTITION, SECOND), require_addressed=True)
    assert copies.records[PARTITION] == (replica,)
    assert not members.partial and not copies.partial and members.cut and copies.cut
    partial = store.observe_instances((GROUP,), limit_per_group=1)
    assert partial.partial == {GROUP} and partial.cut is None
    # Canonical unrelated writes maintain the watermark without
    # invalidating the addressed membership cut.
    store.put_instance(replace(first, instance_id="new-unrelated", group_id="elsewhere"), expected_revision=0)
    store.put_replica(replace(replica, replica_id="new-unrelated", partition_id="elsewhere"), expected_revision=0)
    assert instances.cut_current(members.cut) and replicas.cut_current(copies.cut)
    updated = store.put_instance(replace(first, revision=2, readiness=False, status="draining"), expected_revision=1)
    copy = store.put_replica(replace(replica, revision=2, checkpoint="current"), expected_revision=1)
    assert not instances.cut_current(members.cut) and not replicas.cut_current(copies.cut)
    assert store.observe_instances((GROUP,)).records[GROUP] == (updated, second)
    assert store.observe_replicas((PARTITION,)).records[PARTITION] == (copy,)


@pytest.mark.parametrize("kind", ["instance", "replica"])
@pytest.mark.parametrize("failure", ["before_owner", "after_owner", "legacy_writer"])
def test_relation_recovery_never_certifies_incomplete_membership(topology, monkeypatch, kind, failure):
    runtime, _ = topology
    store = runtime.store
    if kind == "instance":
        index = ServiceInstanceObservationIndex(store)
        scope = GROUP
        record = replace(store.get_instance("media-agent-node-a"), instance_id="new-instance")
        get, put, observe = store.get_instance, store.put_instance, store.observe_instances
    else:
        index = ReplicaObservationIndex(store)
        scope = PARTITION
        record = replace(store.get_replica("catalog-0"), replica_id="new-replica")
        get, put, observe = store.get_replica, store.put_replica, store.observe_replicas
    identity = index.identity_of(record)
    index.rebuild()
    if failure == "before_owner":
        with monkeypatch.context() as guard:
            def fail_write(*_args, **_kwargs):
                raise OSError("fixture before owner commit")
            guard.setattr(store_module, "atomic_write_json", fail_write)
            with pytest.raises(OSError):
                put(record, expected_revision=0)
        with pytest.raises(FileNotFoundError):
            get(identity)
    elif failure == "after_owner":
        with index._write() as connection:
            connection.execute(f"CREATE TRIGGER fixture_fail BEFORE INSERT ON {index.layout.ref_table} "
                               "BEGIN SELECT RAISE(ABORT,'fixture'); END")
        assert put(record, expected_revision=0) == record
        assert get(identity) == record
        with index._write() as connection:
            connection.execute("DROP TRIGGER fixture_fail")
    else:
        # The preceding writer version didn't maintain this relation.
        atomic_write_json(store._path(kind + "s", identity), record.to_dict())
    assert index.work_state() == "repair"
    with monkeypatch.context() as guard:
        guard.setattr(store, f"iter_authoritative_{kind}s", fail_scan)
        with pytest.raises(DistributedObservationUnavailable):
            observe((scope,), require_addressed=True)
    index.rebuild()
    actual = observe((scope,), require_addressed=True)
    assert not actual.partial and not actual.unavailable
    assert (record in actual.records[scope]) == (failure != "before_owner")


def test_prepared_route_preserves_exact_result_and_rechecks_at_actual_writer(topology, monkeypatch):
    runtime, clock = topology
    store = runtime.store
    def route():
        return runtime.resolve_route("media-catalog", (PARTITION, SECOND),
            auth_scope="media.read", principal=_principal())
    legacy = route()
    index = ReplicaObservationIndex(store)
    index.rebuild()
    monkeypatch.setattr(store, "iter_authoritative_replicas", fail_scan)
    exact = store.get_replica
    records = []
    def get(identity):
        records.append(identity)
        return exact(identity)
    monkeypatch.setattr(store, "get_replica", get)
    assert route() == legacy
    # One hydration and one current native route-writer witness per
    # selected replica, no directory scan or unrelated relation.
    assert records == ["catalog-0", "catalog-1", "catalog-0", "catalog-1"]

    existing = store.list_routes()[0]
    clock.advance(1)
    original_put = store.put_route
    def mutate_then_admit(route, **options):
        record = exact("catalog-0")
        store.put_replica(replace(record, revision=2, checkpoint="changed"), expected_revision=1)
        return original_put(route, **options)
    monkeypatch.setattr(store, "put_route", mutate_then_admit)
    with pytest.raises(DistributedRuntimeError, match="route_owner_changed"):
        route()
    assert store.list_routes()[0] == existing


def test_prepared_partial_relation_is_not_partial_business_route(topology):
    runtime, _ = topology
    store = runtime.store
    index = ReplicaObservationIndex(store)
    index.rebuild()
    unrelated = replace(store.get_replica("catalog-0"), replica_id="unrelated", partition_id="unrelated")
    with mutation_lock(store.lock_path, timeout_s=3):
        token = index.begin(unrelated.partition_id)
        assert token
        atomic_write_json(store._path("replicas", unrelated.replica_id), unrelated.to_dict())
        read = store.observe_replicas((PARTITION,), require_addressed=True)
        assert read.partial == {PARTITION} and read.cut is None
        with pytest.raises(DistributedRuntimeError, match="replica_observation_incomplete"):
            runtime.resolve_route("media-catalog", (PARTITION,), auth_scope="media.read",
                                  allow_partial=True, principal=_principal())
        assert store.list_routes()[0] == ()
        index.finish(token, unrelated)
    assert runtime.resolve_route("media-catalog", (PARTITION,), auth_scope="media.read",
                                 principal=_principal()).partial is False


def test_existing_reconciliation_prepares_both_owner_relations_once(topology, monkeypatch):
    runtime, _ = topology
    store = runtime.store
    from adaos.services import runtime_identity

    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: store.state_dir))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: False)
    assert reconcile_distributed_observations(owner) == {"status": "deferred"}
    assert not ServiceInstanceObservationIndex(store).path.exists()
    assert not ReplicaObservationIndex(store).path.exists()
    assert not GroupBindingObservationIndex(store).path.exists()
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    result = reconcile_distributed_observations(owner)
    assert result["instances"]["instance_refs"] == 2 and result["replicas"]["replica_refs"] == 2
    assert result["group_bindings"]["group_refs"] == 1
    monkeypatch.setattr(type(store), "iter_authoritative_instances", fail_scan)
    monkeypatch.setattr(type(store), "iter_authoritative_replicas", fail_scan)
    monkeypatch.setattr(type(store), "iter_authoritative_groups", fail_scan)
    assert reconcile_distributed_observations(owner) == {
        "status": "ready", "instances": {"status": "ready"}, "replicas": {"status": "ready"},
        "group_bindings": {"status": "ready"}}
