"""Publish node-owned file mounts through the qualified partition provider."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
import hashlib
import logging
from threading import RLock
from types import SimpleNamespace
from uuid import UUID

from adaos.domain.distributed_runtime import Partition, Replica, ServiceInstance
from adaos.services.distributed_runtime.authorization import DistributedPrincipal
from adaos.services.distributed_runtime.executor_observation import build_executor_observation_request
from adaos.services.distributed_runtime.logical_service import logical_service_binding
from adaos.services.distributed_runtime.runtime import DistributedRuntime, get_distributed_runtime

from .cloud_file_mounts import connect_cloud_mount
from .cloud_connections import CloudConnections
from .file_mounts import FILES_CAPABILITY, FileMountError
from .file_source_providers import CLOUD_PROVIDERS


_LOCK = RLock()
_LEASE_SECONDS = 180
_LOG = logging.getLogger(__name__)
_PRINCIPAL = DistributedPrincipal.create(
    actor_ref="core:file_sources",
    permissions={"distributed.service.register", "distributed.service.renew", "distributed.topology.manage",
                 "distributed.authority.handoff", "distributed.authority.renew", "distributed.replica.observe"},
    approvals={"authority_handoff"},
)


def _pages(list_page, **kwargs) -> Iterator:
    cursor = None
    while True:
        rows, cursor = list_page(cursor=cursor, limit=100, **kwargs)
        yield from rows
        if cursor is None:
            return


def _active(lease, now: datetime) -> bool:
    return lease.status == "active" and datetime.fromisoformat(lease.valid_until) > now


def source_display_name(value: object, *identities: str | None) -> str:
    if not isinstance(value, str):
        return ""
    name = value.strip()[:128]
    if not name or any(isinstance(identity, str) and name.casefold() == identity.casefold() for identity in identities):
        return ""
    try:
        UUID(name)
    except ValueError:
        return name
    return ""


def _mounts(runtime, *, cursor: str | None = None):
    rows, next_cursor = runtime.store.list_partitions(cursor=cursor, limit=100)
    mounts = []
    for partition in rows:
        if partition.selector.get("kind") != "mounted_root" or partition.status == "removed":
            continue
        try:
            dataset = runtime.store.get_dataset(partition.dataset_id)
        except FileNotFoundError:
            continue
        if dataset.contract == FILES_CAPABILITY:
            mounts.append(partition)
    return mounts, next_cursor


class FileSources:
    def __init__(self, runtime: DistributedRuntime, *, subnet_id: str, node_labels: dict[str, str] | None = None,
                 node_connections: dict[str, bool] | None = None):
        self.runtime = runtime
        self.store = runtime.store
        self.subnet_id = subnet_id
        self.node_id = runtime.local_node_id
        self.node_labels = node_labels or {}
        self.node_connections = node_connections or {}

    def _nodes(self) -> dict:
        return {node.node_id: node for node in self.runtime.inventory.list_nodes(self.subnet_id)
                if node.trust_state == "trusted"}

    def catalog(self, *, cursor: str | None = None) -> dict:
        nodes = self._nodes()
        mounts, next_cursor = _mounts(self.runtime, cursor=cursor)
        return {"items": [self._summary(item, nodes) for item in mounts], "next_cursor": next_cursor}

    def _summary(self, partition: Partition, nodes: dict) -> dict:
        instance = None
        status = "provider_pending"
        if partition.authority_lease_id:
            try:
                authority = self.store.get_lease(partition.authority_lease_id)
                instance = self.store.get_instance(authority.owner_instance_id)
                membership = self.store.get_lease(instance.lease_id)
                node = nodes.get(instance.node_id)
                now = self.runtime.clock()
                connected = self.node_connections.get(instance.node_id, bool(node and node.online))
                if not connected:
                    status = "node_offline"
                elif node is None or not node.online:
                    status = "provider_pending"
                elif not _active(authority, now) or not _active(membership, now):
                    status = "lease_expired"
                elif partition.status == "ready" and instance.readiness and instance.status == "ready":
                    status = "ready"
            except FileNotFoundError:
                pass
        node_id = instance.node_id if instance is not None else partition.selector.get("node_id")
        provider = partition.selector.get("provider")
        backend = CLOUD_PROVIDERS.get(provider) if isinstance(provider, str) else None
        node_label = self.node_labels.get(node_id)
        label = source_display_name(partition.selector.get("label"), node_id, partition.partition_id)
        label = label or node_label or (backend.title if backend else "")
        return {"partition_id": partition.partition_id, "resource_ref": f"partition:{partition.partition_id}",
                "label": label, "provider": backend.id if backend else "folder", "node_id": node_id,
                "node_label": node_label, "status": status,
                "available": status == "ready", "disabled": status != "ready"}

    def _active_source(self, partition_id: str) -> Partition:
        partition = self.store.get_partition(partition_id)
        dataset = self.store.get_dataset(partition.dataset_id)
        if (partition.status == "removed" or partition.selector.get("kind") != "mounted_root"
                or dataset.contract != FILES_CAPABILITY):
            raise FileMountError("file_source_partition_unavailable")
        return partition

    def rename(self, partition_id: str, label: str) -> dict:
        with _LOCK:
            partition = self._active_source(partition_id)
            name = source_display_name(label, partition.partition_id, partition.selector.get("node_id"))
            if not name:
                raise FileMountError("file_source_label_required")
            updated = self.runtime.put_partition(replace(partition, revision=partition.revision + 1,
                selector={**partition.selector, "label": name}), expected_revision=partition.revision, principal=_PRINCIPAL)
            return self._summary(updated, self._nodes())

    def disconnect(self, partition_id: str) -> None:
        with _LOCK:
            partition = self._active_source(partition_id)
            self.runtime.put_partition(replace(partition, revision=partition.revision + 1, status="removed"),
                                       expected_revision=partition.revision, principal=_PRINCIPAL)

    def _observe_provider(self, group, activation) -> None:
        service = group.logical_binding
        observer = self.runtime.logical_executor_observer
        if (service is None or observer is None or self.runtime.logical_binding_observer is None
                or activation.status != "active" or activation.release_digest != service.project_release_digest
                or activation.component_ref != service.component_ref or activation.package_digest != service.package_digest):
            raise FileMountError("file_source_provider_unavailable")
        binding = self.runtime.logical_binding_observer(
            application_ref=service.application_ref, project_release_digest=service.project_release_digest,
            capability_ref=FILES_CAPABILITY, operation_id="directory.list",
        )
        if logical_service_binding(binding) != service:
            raise FileMountError("file_source_provider_unavailable")
        candidate = SimpleNamespace(node_id=activation.node_id, activation_id=activation.activation_id,
                                    runtime_generation=activation.generation, deployment_id=activation.deployment_id,
                                    package_digest=activation.package_digest, release_digest=activation.release_digest)
        request = build_executor_observation_request(binding, candidate, issuer_node_id=self.node_id)
        if observer(request).get("state") != "ready":
            raise FileMountError("file_source_provider_unavailable")

    def _membership(self, instance, *, new: bool = False):
        now = self.runtime.clock()
        lease = None if new else self.store.get_lease(instance.lease_id)
        if lease is not None and _active(lease, now):
            if not instance.readiness or instance.status != "ready":
                raise FileMountError("file_source_provider_unavailable")
            if datetime.fromisoformat(lease.renew_by) <= now:
                instance = self.runtime.renew_instance(
                    instance.instance_id, expected_revision=instance.revision, readiness=True, status="ready",
                    health=instance.health, pressure=instance.pressure, lease_seconds=_LEASE_SECONDS, principal=_PRINCIPAL,
                )
            return instance
        return self.runtime.register_instance(
            replace(instance, readiness=True, status="ready", observed_at=now.isoformat()),
            expected_revision=0 if new else instance.revision, lease_seconds=_LEASE_SECONDS, principal=_PRINCIPAL,
        )

    def _local_provider(self):
        activations = tuple(item for item in _pages(self.runtime.deployment_store.list_activations)
                            if item.node_id == self.node_id and item.status == "active")
        candidates = []
        for group in _pages(self.store.list_groups):
            binding = group.logical_binding
            if (group.route_policy.get("resource_profile") != "external_partition_read" or binding is None
                    or binding.capability_ref != FILES_CAPABILITY or len(group.linked_datasets) != 1):
                continue
            dataset = self.store.get_dataset(group.linked_datasets[0])
            owner_node = dataset.partition_scheme.get("owner_node_id")
            if (dataset.status != "ready" or dataset.contract != FILES_CAPABILITY
                    or owner_node is not None and owner_node != self.node_id):
                continue
            for activation in activations:
                if (activation.release_digest == binding.project_release_digest and activation.component_ref == binding.component_ref
                        and activation.package_digest == binding.package_digest):
                    candidates.append((group, activation, dataset))
        assigned = [item for item in candidates if item[2].partition_scheme.get("owner_node_id") == self.node_id]
        candidates = assigned or candidates
        if len(candidates) != 1:
            raise FileMountError("file_source_provider_unavailable")
        group, activation, dataset = candidates[0]
        self._observe_provider(group, activation)
        existing = [item for item in _pages(self.store.list_instances, group_id=group.group_id)
                    if item.node_id == self.node_id and item.activation_id == activation.activation_id]
        if len(existing) > 1:
            raise FileMountError("file_source_provider_unavailable")
        if existing:
            instance = existing[0]
        else:
            digest = hashlib.sha256(f"{group.group_id}\0{self.node_id}".encode()).hexdigest()[:28]
            definition = self.store.get_definition(group.definition_id, group.definition_version)
            instance = ServiceInstance(
                instance_id=f"files-{digest}", group_id=group.group_id, node_id=self.node_id,
                activation_id=activation.activation_id, release_digest=activation.release_digest,
                component_ref=activation.component_ref, runtime_generation=activation.generation,
                protocol_version=definition.protocol_version, topology_generation=group.desired_generation,
                lease_id="registration", status="ready", readiness=True, health={}, pressure={}, capabilities=(),
                endpoints=(), observed_at=self.runtime.clock().isoformat(),
            )
        return group, dataset, self._membership(instance, new=not existing)

    def publish_cloud(self, connections: CloudConnections, provider: str, connection_id: str,
                      relative: str, label: str) -> dict:
        cloud = connections.mount(provider, connection_id)
        token = hashlib.sha256(f"{self.node_id}\0{provider}\0{connection_id}\0{relative}".encode()).hexdigest()[:32]
        partition_id = f"files-{token}"
        with _LOCK:
            group, dataset, instance = self._local_provider()
            while True:
                try:
                    partition = self.store.get_partition(partition_id)
                except FileNotFoundError:
                    partition = None
                    break
                if partition.status != "removed":
                    break
                token = hashlib.sha256(partition_id.encode()).hexdigest()[:32]
                partition_id = f"files-{token}"
            connect_cloud_mount(self.store.state_dir, partition_id, config=cloud.config, remote=cloud.remote,
                                backend=provider, root=relative, node_id=self.node_id, subnet_id=self.subnet_id,
                                account_id=cloud.account_id)
            if partition is None:
                account = connections.account_label(provider, connection_id)
                default_name = relative.rsplit("/", 1)[-1] or " · ".join(filter(None, (CLOUD_PROVIDERS[provider].title, account)))
                selected_label = source_display_name(label) or default_name
                partition = self.runtime.put_partition(Partition(
                    partition_id=partition_id, dataset_id=dataset.dataset_id, desired_replicas=1,
                    selector={"kind": "mounted_root", "label": selected_label, "provider": provider, "node_id": self.node_id},
                    topology_generation=group.desired_generation, authority_lease_id=None, authority_epoch=0,
                    checkpoint=None, status="pending",
                ), expected_revision=0, principal=_PRINCIPAL)
            if partition.dataset_id != dataset.dataset_id or partition.status == "removed":
                raise FileMountError("file_source_partition_unavailable")
            self._restore_partition(partition, instance)
            return self._summary(self.store.get_partition(partition_id), self._nodes())

    def _restore_partition(self, partition, instance) -> None:
        authority = self.store.get_lease(partition.authority_lease_id) if partition.authority_lease_id else None
        if authority is not None and authority.owner_instance_id != instance.instance_id:
            raise FileMountError("file_source_provider_changed")
        now = self.runtime.clock()
        if authority is None or not _active(authority, now):
            authority = self.runtime.handoff_authority(
                partition.partition_id, instance.instance_id, expected_partition_revision=partition.revision,
                expected_epoch=partition.authority_epoch,
                operation_id=f"mount:{partition.partition_id}:{partition.authority_epoch + 1}",
                lease_seconds=_LEASE_SECONDS, principal=_PRINCIPAL,
            )
        replicas = [row for row in _pages(self.store.list_replicas, partition_id=partition.partition_id)
                    if row.instance_id == instance.instance_id and row.role == "authority"]
        if len(replicas) > 1:
            raise FileMountError("file_source_partition_unavailable")
        if not replicas:
            self.runtime.observe_replica(Replica(
                replica_id=partition.partition_id + "-authority", partition_id=partition.partition_id,
                instance_id=instance.instance_id, node_id=instance.node_id, role="authority", lifecycle="ready",
                content_state="non_empty", authority_epoch=authority.epoch, checkpoint=partition.checkpoint,
                source_ref=f"partition:{partition.partition_id}", freshness_seconds=None, item_count=None,
                byte_count=None, observed_at=now.isoformat(),
            ), expected_revision=0, principal=_PRINCIPAL)
        elif replicas[0].authority_epoch != authority.epoch:
            current = replicas[0]
            self.runtime.observe_replica(replace(current, authority_epoch=authority.epoch, observed_at=now.isoformat(),
                                                 revision=current.revision + 1), expected_revision=current.revision,
                                         principal=_PRINCIPAL)
        current = self.store.get_partition(partition.partition_id)
        if current.status != "ready":
            self.runtime.put_partition(replace(current, status="ready", revision=current.revision + 1),
                                       expected_revision=current.revision, principal=_PRINCIPAL)

    def reconcile(self) -> None:
        """Restore only previous mount owners using fresh exact executor observations."""
        cursor = None
        nodes = self._nodes()
        observed: dict = {}
        while True:
            mounts, cursor = _mounts(self.runtime, cursor=cursor)
            for partition in mounts:
                if partition.authority_lease_id is None or partition.status not in {"ready", "moving"}:
                    continue
                try:
                    with _LOCK:
                        current = self.store.get_partition(partition.partition_id)
                        if current != partition:
                            continue
                        authority = self.store.get_lease(partition.authority_lease_id)
                        instance = self.store.get_instance(authority.owner_instance_id)
                        membership = self.store.get_lease(instance.lease_id)
                        node = nodes.get(instance.node_id)
                        now = self.runtime.clock()
                        if (node is None or not node.online or instance.status not in {"ready", "expired"}
                                or not any(datetime.fromisoformat(lease.renew_by) <= now for lease in (membership, authority))):
                            continue
                        if instance.instance_id not in observed:
                            group = self.store.get_group(instance.group_id)
                            activation = self.runtime.deployment_store.get_activation(instance.activation_id)
                            self._observe_provider(group, activation)
                            observed[instance.instance_id] = self._membership(instance)
                            self.runtime.renew_authority_leases_for_instance(instance.instance_id, principal=_PRINCIPAL)
                        self._restore_partition(partition, observed[instance.instance_id])
                except (OSError, ValueError, RuntimeError) as exc:
                    _LOG.debug("File source reconciliation deferred for %s (%s)", partition.partition_id, type(exc).__name__)
            if cursor is None:
                return


async def reconcile_file_sources(subnet_id: str) -> None:
    while True:
        try:
            sources = FileSources(get_distributed_runtime(), subnet_id=subnet_id)
            await asyncio.to_thread(sources.reconcile)
        except (OSError, ValueError, RuntimeError) as exc:
            _LOG.debug("File source reconciliation deferred (%s)", type(exc).__name__)
        await asyncio.sleep(30)
