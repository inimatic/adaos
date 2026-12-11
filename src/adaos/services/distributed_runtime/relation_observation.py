"""Addressed membership/replica observations over native topology records."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from adaos.domain.distributed_runtime import Replica, ServiceInstance
from adaos.services.registry.owner_relation_observation import (
    OwnerRelationLayout, OwnerRelationObservationIndex, OwnerRelationObservationUnavailable,
)

if TYPE_CHECKING:
    from .store import DistributedRuntimeStore


_LOG = logging.getLogger(__name__)


class DistributedObservationUnavailable(OwnerRelationObservationUnavailable):
    pass


class ServiceInstanceObservationIndex(OwnerRelationObservationIndex[ServiceInstance]):
    def __init__(self, store: DistributedRuntimeStore):
        from .store import DistributedStoreError

        super().__init__(
            path=store.state_dir / "distributed_runtime" / "instance-observation.sqlite3",
            layout=OwnerRelationLayout("group", "instance", 1),
            lock_path=lambda: store.lock_path,
            inventory_revision=lambda: store.relation_inventory_revision("instances"),
            iter_authoritative=lambda: store.iter_authoritative_instances(),
            get_record=lambda ref: store.get_instance(ref),
            scope_of=lambda record: record.group_id,
            identity_of=lambda record: record.instance_id,
            error_type=DistributedObservationUnavailable,
            source_errors=(DistributedStoreError,),
            logger=_LOG,
        )


class ReplicaObservationIndex(OwnerRelationObservationIndex[Replica]):
    def __init__(self, store: DistributedRuntimeStore):
        from .store import DistributedStoreError

        super().__init__(
            path=store.state_dir / "distributed_runtime" / "replica-observation.sqlite3",
            layout=OwnerRelationLayout("partition", "replica", 1),
            lock_path=lambda: store.lock_path,
            inventory_revision=lambda: store.relation_inventory_revision("replicas"),
            iter_authoritative=lambda: store.iter_authoritative_replicas(),
            get_record=lambda ref: store.get_replica(ref),
            scope_of=lambda record: record.partition_id,
            identity_of=lambda record: record.replica_id,
            error_type=DistributedObservationUnavailable,
            source_errors=(DistributedStoreError,),
            logger=_LOG,
        )


def reconcile_distributed_observations(owner, *, cancelled=lambda: False) -> dict:
    """Prepare/repair on the existing owner-authorized reconciliation rail."""
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized
    from .store import DistributedRuntimeStore

    if cancelled() or not runtime_shared_state_write_authorized():
        return {"status": "deferred"}
    store = DistributedRuntimeStore(state_dir=owner.paths.state_dir())
    results = {}
    for name, index in (("instances", ServiceInstanceObservationIndex(store)),
                        ("replicas", ReplicaObservationIndex(store))):
        if cancelled():
            return {"status": "deferred", **results}
        try:
            work = index.work_state()
        except DistributedObservationUnavailable:
            work = "repair"
        results[name] = (index.rebuild(cancelled=cancelled, only_if_needed=True)
                         if work != "ready" else {"status": "ready"})
    return {"status": "ready", **results}
