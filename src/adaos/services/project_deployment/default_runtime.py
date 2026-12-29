from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import platform
import shutil
import time
from contextvars import Context
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock, Thread
from typing import Any, Callable, Mapping

import yaml

from adaos.adapters.db import SqliteSkillRegistry
from adaos.build_info import BUILD_INFO
from adaos.domain.artifact_release import ArtifactPackageRef
from adaos.domain.distributed_runtime import (
    PARTITION_READ_PROTOCOL,
    PARTITION_READ_PROTOCOL_VERSION,
    TRIAL_PARTITION_READ_PROTOCOL,
    TRIAL_PARTITION_READ_PROTOCOL_VERSION,
)
from adaos.domain.project_deployment import NodeEndpointRecord, NodeInventoryRecord
from adaos.services.agent_context import AgentContext, get_ctx
from adaos.services.artifact_pipeline.channels import ReleaseRepository
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.artifact_pipeline.releases import ReleasePlan
from adaos.services.distributed_runtime.bootstrap import configure_distributed_runtime
from adaos.services.distributed_runtime.executor_observation import (
    EXECUTOR_OBSERVATION_METHOD,
    EXECUTOR_OBSERVATION_PROTOCOL,
    EXECUTOR_OBSERVATION_PROTOCOL_VERSION,
)
from adaos.services.eventbus import emit as bus_emit
from adaos.services.distributed_runtime import (
    MemberLinkServiceInvocationTransport,
    MemberLinkTopologyPhaseTransport,
    RoutingServiceInvocationAdapter,
    SkillToolTopologyAdapter,
    TopologyExecutionError,
    UncertainTopologyPhaseError,
    register_topology_phase_receiver,
    register_service_invocation_receiver,
)
from adaos.services.project_deployment.adapters import (
    LocalComponentDeploymentAdapter,
    RoutingComponentDeploymentAdapter,
)
from adaos.services.project_deployment.authority import (
    register_project_deployment_authority,
)
from adaos.services.project_deployment.bootstrap import configure_project_deployment_runtime
from adaos.services.project_deployment.inventory import SnapshotNodeInventoryProvider
from adaos.services.project_deployment.transport import (
    MemberLinkNodeDeploymentTransport,
    register_local_deployment_receiver,
)
from adaos.services.operational_errors import normalized_error_code
from adaos.services.skill.manager import SkillManager
from adaos.services.skill.runtime import resolve_active_version
from adaos.services.skill.runtime_migration_worker import runtime_mutation_lease


def _tokens(value: str) -> tuple[str, ...]:
    return tuple(sorted({item.strip() for item in value.split(",") if item.strip()}))


def _monotonic() -> float:
    return time.monotonic()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _call_member_runtime(
    node_id: str, *, method: str, params: dict[str, Any], timeout: float | None,
) -> Any:
    from adaos.services.subnet.link_manager import get_hub_link_manager

    executor_observation = method == EXECUTOR_OBSERVATION_METHOD
    return get_hub_link_manager().rpc_call_sync(
        node_id, method=method, params=params, timeout=timeout,
        end_to_end_timeout=executor_observation,
        reported_protocol=(EXECUTOR_OBSERVATION_PROTOCOL, EXECUTOR_OBSERVATION_PROTOCOL_VERSION)
        if executor_observation else None,
    )


def _node_config(ctx: AgentContext) -> Any:
    config = getattr(ctx, "config", None)
    if config is not None:
        return config

    from adaos.services.node_config import load_config

    config = load_config(ctx=ctx)
    object.__setattr__(ctx, "config", config)
    return config


def _labels() -> dict[str, str]:
    raw = str(os.getenv("ADAOS_DEPLOYMENT_LABELS_JSON") or "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return {str(key): str(item) for key, item in value.items()} if isinstance(value, Mapping) else {}


def _run_async_from_sync(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["result"] = asyncio.run(coro)
        except BaseException as exc:  # pragma: no cover - re-raised in caller thread
            box["error"] = exc

    thread = Thread(target=_runner, name="project-skill-handler-reload", daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("result")


def deployment_runtime_inventory_payload(ctx: AgentContext | None = None) -> dict[str, Any]:
    current = ctx or get_ctx()
    conf = _node_config(current)
    base_dir = Path(current.paths.base_dir()).resolve()
    try:
        usage = shutil.disk_usage(base_dir)
        storage_bytes = int(usage.total)
    except OSError:
        storage_bytes = 0
    cpu_count = max(1, int(os.cpu_count() or 1))
    memory_mb = 0
    try:
        import psutil

        memory_mb = int(psutil.virtual_memory().total // (1024 * 1024))
    except Exception:
        pass
    capabilities = _tokens(
        str(
            os.getenv("ADAOS_DEPLOYMENT_CAPABILITIES")
            or "project.activate,distributed.runtime,media.catalog,media.playback"
        )
    )
    base_url = str(os.getenv("ADAOS_NODE_DEPLOYMENT_URL") or "").strip().rstrip("/")
    endpoints = []
    if base_url.startswith(("http://", "https://")):
        endpoints.append(
            {
                "endpoint_id": base_url,
                "role": "deployment",
                "available": True,
                "capabilities": ["project.component.phase.v1"],
                "labels": {"base_url": base_url},
                "capacity": {"max_parallel": 1},
            }
        )
    labels = _labels()
    labels.setdefault("node.role", str(getattr(conf, "role", "") or "node"))
    return {
        "architecture": platform.machine().lower() or "unknown",
        "runtime_version": BUILD_INFO.version,
        "capabilities": list(capabilities),
        "protocols": {
            "project_activation": "1",
            "distributed_runtime": "1",
            "distributed_topology": "1",
            PARTITION_READ_PROTOCOL: PARTITION_READ_PROTOCOL_VERSION,
            TRIAL_PARTITION_READ_PROTOCOL: TRIAL_PARTITION_READ_PROTOCOL_VERSION,
            EXECUTOR_OBSERVATION_PROTOCOL: EXECUTOR_OBSERVATION_PROTOCOL_VERSION,
        },
        "labels": labels,
        "capacity": {
            "cpu_millicores": cpu_count * 1000,
            "memory_mb": memory_mb,
            "storage_bytes": storage_bytes,
        },
        "endpoints": endpoints,
    }


def local_node_inventory_record(ctx: AgentContext | None = None) -> NodeInventoryRecord:
    current = ctx or get_ctx()
    conf = _node_config(current)
    payload = deployment_runtime_inventory_payload(current)
    endpoints = tuple(
        NodeEndpointRecord.from_mapping(item) for item in payload["endpoints"]
    )
    return NodeInventoryRecord(
        node_id=str(conf.node_id),
        subnet_id=str(conf.subnet_id),
        trust_state="trusted",
        online=True,
        architecture=str(payload["architecture"]),
        runtime_version=str(payload["runtime_version"]),
        capabilities=tuple(payload["capabilities"]),
        protocols=dict(payload["protocols"]),
        labels=dict(payload["labels"]),
        capacity=dict(payload["capacity"]),
        endpoints=endpoints,
        revision=1,
    )


@dataclass(slots=True)
class CachedReleaseProvider:
    repository: ReleaseRepository
    fallback: Any = None
    package_store: ContentAddressedPackageStore | None = None
    _packages_by_digest: dict[str, ArtifactPackageRef] = field(
        default_factory=dict, init=False, repr=False
    )
    _lock: RLock = field(default_factory=RLock, init=False, repr=False)

    def get_release(self, project_id: str, release_digest: str) -> ReleasePlan:
        try:
            plan = self.repository.get_release(project_id, release_digest)
        except FileNotFoundError:
            if self.fallback is None:
                raise
            plan = self.fallback.get_release(project_id, release_digest)
            self.repository.put_release(plan)
        with self._lock:
            self._packages_by_digest.update(
                {package.digest: package for package in plan.packages}
            )
        return plan

    def fetch_package(self, package: ArtifactPackageRef) -> bytes:
        store = self.package_store
        if store is None:
            raise FileNotFoundError(f"package cache is unavailable: {package.digest}")
        try:
            return store.read(package.digest)
        except FileNotFoundError:
            if self.fallback is None:
                raise
        archive = self.fallback.fetch_package(package)
        verified = store.put(archive, expected_digest=package.digest)
        if verified.ref != package:
            raise ValueError(f"remote package identity mismatch: {package.key}")
        return store.read(package.digest)

    def read_package(self, digest: str) -> bytes:
        store = self.package_store
        if store is None:
            raise FileNotFoundError(f"package cache is unavailable: {digest}")
        try:
            return store.read(digest)
        except FileNotFoundError:
            with self._lock:
                package = self._packages_by_digest.get(str(digest))
            if package is None:
                raise
        return self.fetch_package(package)


@dataclass(slots=True)
class LazyReleaseProvider:
    factory: Callable[[], Any]
    _provider: Any = field(default=None, init=False, repr=False)
    _lock: RLock = field(default_factory=RLock, init=False, repr=False)

    def _resolve(self) -> Any:
        with self._lock:
            if self._provider is None:
                self._provider = self.factory()
            return self._provider

    def get_release(self, project_id: str, release_digest: str) -> ReleasePlan:
        return self._resolve().get_release(project_id, release_digest)

    def fetch_package(self, package: ArtifactPackageRef) -> bytes:
        return self._resolve().fetch_package(package)


def _default_release_fallback(ctx: AgentContext) -> LazyReleaseProvider:
    def create() -> Any:
        from adaos.services.root.service import RootDeveloperService

        return RootDeveloperService(ctx=ctx).artifact_release_repository(
            role="hub", config=_node_config(ctx)
        )

    return LazyReleaseProvider(create)


@dataclass(slots=True)
class AdaOSComponentLifecycleHooks:
    ctx: AgentContext

    def _reviewed_retirement_readmission(self, component_id: str, package_digest: str | None) -> bool:
        """An exact new Workspace admission may reinstall a normally removed slot.

        Security/safety quarantines and user deactivation are never cleared by
        this path. A version label alone is not an admission proof.
        """
        from adaos.services.skill.runtime_env import SkillRuntimeEnvironment
        from adaos.services.skill.manager import _is_explicit_reinstall_deactivation
        from adaos.services.artifact_pipeline.trial_activation import load_workspace_lock
        paths = getattr(self.ctx, "paths", None)
        if not package_digest or not callable(getattr(paths, "skills_dir", None)) or not callable(getattr(paths, "workspace_dir", None)):
            return False
        retired = SkillRuntimeEnvironment(skills_root=Path(paths.skills_dir()), skill_name=component_id).read_deactivation()
        if not _is_explicit_reinstall_deactivation(retired):
            return False
        lock = load_workspace_lock(Path(paths.workspace_dir()) / ".adaos/workspace.lock.json")
        return bool(lock and any(package.key == "skill:" + component_id and package.digest == package_digest
                                 for package in lock.components))

    def _skill_manager(self) -> SkillManager:
        return SkillManager(
            repo=self.ctx.skills_repo,
            registry=SqliteSkillRegistry(self.ctx.sql),
            git=self.ctx.git,
            paths=self.ctx.paths,
            bus=getattr(self.ctx, "bus", None),
            caps=self.ctx.caps,
            settings=self.ctx.settings,
        )

    def _reload_skill_handlers(
        self,
        component_id: str,
        *,
        version: str,
        slot: str,
    ) -> dict[str, Any]:
        from adaos.services.skills_loader_importlib import ImportlibSkillsLoader

        receipt = _run_async_from_sync(
            ImportlibSkillsLoader().reload_skill_handlers(
                self.ctx.paths.skills_dir(),
                component_id,
                expected_version=version,
                expected_slot=slot,
            )
        )
        result = dict(receipt or {})
        if (
            result.get("service_process_only") is True
            and result.get("reason") == "service_process_owns_handlers"
        ):
            # Activation still must converge and verify the exact service process
            # below. Only the irrelevant in-Core import step is satisfied here.
            result["ok"] = True
        return result

    def _publish_skill_activation(
        self,
        component_id: str,
        *,
        version: str,
        slot: str,
        operation_id: str,
    ) -> dict[str, Any]:
        bus = getattr(self.ctx, "bus", None)
        if bus is None:
            raise RuntimeError("project deployment event bus is unavailable")
        bus_emit(
            bus,
            "skills.activated",
            {
                "skill_name": component_id,
                "space": "default",
                "defer_webspace_rebuild": True,
                "source": "project_deployment",
                "operation_id": operation_id,
                "expected_version": version,
                "expected_slot": slot,
                # Project deployment owns service convergence below. Mark the
                # event so the API subscriber does not schedule a second restart.
                "service_convergence_owner": "project_deployment",
            },
            "project.deployment",
        )
        return {
            "emitted": True,
            "topic": "skills.activated",
            "expected_version": version,
            "expected_slot": slot,
            "service_convergence_owner": "project_deployment",
        }

    def _converge_skill_service(self, component_id: str) -> dict[str, Any]:
        """Converge service skills in the deployment authority process.

        Official CLI deployments have a process-local event bus, so they cannot
        delegate service startup to the API runtime's ``skills.activated``
        subscriber. Deployment therefore owns restart and readiness in both
        execution modes.
        """

        if not self._workspace_skill_requires_service(component_id):
            return {
                "managed": False,
                "requested": False,
                "reason": "not_a_service_skill",
            }

        from adaos.services.skill.service_supervisor import get_service_supervisor

        supervisor = get_service_supervisor()
        supervisor.ensure_discovered(force=True)
        if component_id not in supervisor.list():
            raise RuntimeError(f"service skill is not discoverable: {component_id}")
        _run_async_from_sync(supervisor.restart(component_id))
        return {
            "managed": True,
            "requested": True,
            "operation": "restart",
            "owner": "project_deployment",
        }

    def _workspace_skill_requires_service(self, component_id: str) -> bool:
        paths = getattr(self.ctx, "paths", None)
        skills_dir = getattr(paths, "skills_dir", None)
        if not callable(skills_dir):
            return False
        manifest_path = Path(skills_dir()) / component_id / "skill.yaml"
        try:
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        except Exception:
            return False
        runtime = manifest.get("runtime") if isinstance(manifest, Mapping) else None
        return isinstance(runtime, Mapping) and runtime.get("kind") == "service"

    def _service_activation_status(self, component_id: str) -> dict[str, Any]:
        if not self._workspace_skill_requires_service(component_id):
            return {
                "managed": False,
                "ready": True,
                "reason": "not_a_service_skill",
            }

        from adaos.services.skill.service_supervisor import get_service_supervisor

        supervisor = get_service_supervisor()
        # Discovery was forced before a deployment-owned restart. Readiness and
        # health polling must stay a cheap cached read: on storage-constrained
        # nodes a full workspace scan can outlive the health freshness window
        # and turn a healthy service into a false negative merely because
        # observing it took too long.
        supervisor.ensure_discovered(force=False)
        status = supervisor.status(component_id, check_health=True)
        if status is None:
            return {
                "managed": True,
                "ready": False,
                "reason": "service_not_discovered",
            }
        process_ready = bool(
            (status.get("running") and status.get("process_spec_matches"))
            or status.get("external_ready")
        )
        health_ready = (
            status.get("health_ok") is True
            and not bool(status.get("health_observation_stale"))
        )
        return {
            "managed": True,
            "ready": process_ready and health_ready,
            "running": bool(status.get("running")),
            "external_ready": bool(status.get("external_ready")),
            "external_ready_at": status.get("external_ready_at"),
            "process_spec_matches": bool(status.get("process_spec_matches")),
            "process_observed_at": status.get("process_observed_at"),
            "health_ok": status.get("health_ok"),
            "health_observed_at": status.get("health_observed_at"),
            "health_observation_stale": bool(
                status.get("health_observation_stale")
            ),
            "pid": status.get("pid"),
            "skill_root": status.get("skill_root"),
        }

    @staticmethod
    def _service_restart_observed(
        previous: Mapping[str, Any],
        observed: Mapping[str, Any],
    ) -> bool:
        if previous.get("managed") is not True:
            return True
        previous_pid = previous.get("pid")
        if previous_pid is not None:
            return bool(
                observed.get("pid") is not None
                and observed.get("pid") != previous_pid
            )
        if previous.get("external_ready") is True:
            return bool(
                observed.get("external_ready") is True
                and observed.get("external_ready_at")
                != previous.get("external_ready_at")
            )
        return previous.get("running") is not True

    def _wait_for_skill_service_ready(
        self,
        component_id: str,
        *,
        previous: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            timeout_s = float(
                os.getenv("ADAOS_PROJECT_SERVICE_ACTIVATION_TIMEOUT_S", "300")
                or "300"
            )
        except ValueError:
            timeout_s = 300.0
        timeout_s = max(5.0, min(timeout_s, 900.0))
        deadline = _monotonic() + timeout_s
        observed: dict[str, Any] = {}
        baseline = dict(previous or {})
        restart_required = bool(
            baseline.get("managed") is True
            and (
                baseline.get("running") is True
                or baseline.get("external_ready") is True
            )
        )
        while _monotonic() < deadline:
            observed = self._service_activation_status(component_id)
            restart_observed = self._service_restart_observed(baseline, observed)
            if observed.get("ready") is True and (
                not restart_required or restart_observed
            ):
                return {
                    **observed,
                    "restart_required": restart_required,
                    "restart_observed": restart_observed,
                    "timeout_s": timeout_s,
                }
            _sleep(0.1)
        raise RuntimeError(
            "service skill did not converge to the active runtime slot "
            f"skill={component_id} timeout_s={timeout_s:g} observed={observed}"
        )

    def activate(
        self,
        *,
        kind: str,
        component_id: str,
        version: str,
        package_digest: str | None = None,
        manifest_digest: str | None = None,
    ) -> Mapping[str, Any]:
        if kind == "skill":
            operation_id = f"project-deployment:{component_id}:{version}"
            with runtime_mutation_lease(
                self.ctx,
                operation_id=operation_id,
                timeout_s=900.0,
            ):
                try:
                    previous_service = self._service_activation_status(component_id)
                except Exception as exc:
                    raise RuntimeError("skill_service_baseline_failed") from exc
                try:
                    manager = self._skill_manager()
                    prepared_slot: str | None = None
                    if package_digest is not None or manifest_digest is not None:
                        readmission = {"allow_deactivated": True} if self._reviewed_retirement_readmission(component_id, package_digest) else {}
                        prepared = manager.prepare_runtime(
                            component_id,
                            version_override=version,
                            run_tests=False,
                            package_digest=package_digest,
                            package_manifest_digest=manifest_digest,
                            **readmission,
                        )
                        prepared_slot = str(prepared.slot or "").strip().upper() or None
                    activation_kwargs: dict[str, Any] = {
                        "version": version,
                        "package_digest": package_digest,
                        "package_manifest_digest": manifest_digest,
                    }
                    if prepared_slot is not None:
                        activation_kwargs["slot"] = prepared_slot
                    slot = manager.activate_runtime(component_id, **activation_kwargs)
                except Exception as exc:
                    cause_code = normalized_error_code(
                        getattr(exc, "code", None) or str(exc),
                        fallback="",
                    )
                    if cause_code.startswith("skill_runtime_"):
                        raise RuntimeError(cause_code) from exc
                    raise RuntimeError("skill_runtime_activation_failed") from exc
                try:
                    handler_reload = self._reload_skill_handlers(
                        component_id,
                        version=version,
                        slot=slot,
                    )
                    if handler_reload.get("ok") is not True:
                        reason = str(handler_reload.get("reason") or "unknown")
                        raise RuntimeError(reason)
                except Exception as exc:
                    raise RuntimeError("skill_handler_reload_failed") from exc
                try:
                    activation_event = self._publish_skill_activation(
                        component_id,
                        version=version,
                        slot=slot,
                        operation_id=operation_id,
                    )
                except Exception as exc:
                    raise RuntimeError("skill_activation_event_failed") from exc
                try:
                    service_convergence = self._converge_skill_service(component_id)
                    service = self._wait_for_skill_service_ready(
                        component_id,
                        previous=previous_service,
                    )
                except Exception as exc:
                    raise RuntimeError("skill_service_convergence_failed") from exc
            return {
                "activated": True,
                "version": version,
                "package_digest": package_digest,
                "manifest_digest": manifest_digest,
                "slot": slot,
                "handler_reload": handler_reload,
                "activation_event": activation_event,
                "service_convergence": service_convergence,
                "service": service,
            }
        if kind == "scenario":
            return {"activated": True, "version": version, "mode": "source_available"}
        raise RuntimeError(f"unsupported component kind: {kind}")

    def health(
        self,
        *,
        kind: str,
        component_id: str,
        version: str,
        package_digest: str | None = None,
        manifest_digest: str | None = None,
    ) -> Mapping[str, Any]:
        if kind == "skill":
            observed = str(resolve_active_version(component_id, ctx=self.ctx) or "")
            observed_identity = self._skill_manager().active_runtime_package_identity(
                component_id
            )
            observed_package_digest = observed_identity.get("package_digest")
            observed_manifest_digest = observed_identity.get("package_manifest_digest")
            exact_runtime = (
                (package_digest is None or observed_package_digest == package_digest)
                and (manifest_digest is None or observed_manifest_digest == manifest_digest)
            )
            service = self._service_activation_status(component_id)
            return {
                "ready": observed == version and exact_runtime and service.get("ready") is True,
                "version": observed,
                "package_digest": package_digest,
                "observed_package_digest": observed_package_digest,
                "expected_manifest_digest": manifest_digest,
                "observed_manifest_digest": observed_manifest_digest,
                "exact_runtime": exact_runtime,
                "service": service,
            }
        path = Path(self.ctx.paths.scenarios_dir()) / component_id / "scenario.yaml"
        try:
            manifest = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:
            manifest = {}
        observed = str(manifest.get("version") or "") if isinstance(manifest, Mapping) else ""
        return {"ready": observed == version, "version": observed}

    def cordon(self, *, kind: str, component_id: str) -> Mapping[str, Any]:
        return {"cordoned": True, "kind": kind, "component_id": component_id}

    def drain(self, *, kind: str, component_id: str) -> Mapping[str, Any]:
        return {"drained": True, "kind": kind, "component_id": component_id}

    def deactivate(self, *, kind: str, component_id: str) -> Mapping[str, Any]:
        if kind != "skill":
            return {"deactivated": True, "kind": kind, "component_id": component_id}
        try:
            return self._skill_manager().deactivate_runtime(
                component_id,
                reason="project_deployment_removed",
                source="project_deployment",
                status="removed",
                transient=False,
            )
        except RuntimeError as exc:
            if "no active version" not in str(exc):
                raise
            return {"deactivated": False, "already_inactive": True}


def _snapshot() -> Mapping[str, Any]:
    try:
        from adaos.services.subnet.link_manager import hub_link_manager_snapshot

        return hub_link_manager_snapshot()
    except Exception:
        return {}


def _addressed_member_snapshot(ctx: AgentContext, node_id: str) -> Mapping[str, Any] | None:
    from adaos.services.access_links import authorize_link
    from adaos.services.agent_context import use_ctx
    from adaos.services.subnet.link_manager import peek_member_deployment_snapshot

    # Reuse actual current link admission (including departure, explicit
    # denial, revocation and expiry). An already connected transport cannot
    # turn the previous handshake's allow into current route eligibility.
    with use_ctx(ctx):
        allowed, _reason = authorize_link("member", node_id)
        if not allowed:
            return None
    return peek_member_deployment_snapshot(node_id)


def _publisher(ctx: AgentContext, topic: str):
    def publish(payload: Mapping[str, Any]) -> None:
        try:
            result = ctx.bus.emit(topic, dict(payload), source="distributed.runtime", actor="system")
            if not inspect.isawaitable(result):
                return
            try:
                asyncio.get_running_loop().create_task(result)
            except RuntimeError:
                asyncio.run(result)
        except Exception:
            return

    return publish


def _application_operation_publisher(ctx: AgentContext):
    from adaos.services.application_operation_projection import APPLICATION_DASHBOARD_CHANGED_TOPIC, DASHBOARD_OPERATION_KINDS

    def publish(payload: Mapping[str, Any]) -> None:
        operation = payload["operation"]
        try:
            bus_emit(ctx.bus, "application.operation.changed", dict(payload), "distributed.runtime", actor="system")
            if operation["kind"] in DASHBOARD_OPERATION_KINDS and operation["status"] != "planned":
                # The browser needs the address of the current read. The new
                # context prevents inheriting the invocation's private fields.
                Context().run(bus_emit, ctx.bus, APPLICATION_DASHBOARD_CHANGED_TOPIC,
                              {"application_id": operation["application_id"]}, "distributed.runtime")
        except Exception:
            logging.getLogger(__name__).warning("Application operation notification failed", exc_info=True)

    return publish


_configure_lock = RLock()
_configured_key = ""
_configured_authoritative = False


def configure_default_distributed_runtimes(
    ctx: AgentContext | None = None,
    *,
    release_fallback: Any = None,
    authoritative: bool = True,
) -> dict[str, Any]:
    global _configured_authoritative, _configured_key
    current = ctx or get_ctx()
    conf = _node_config(current)
    state_dir = Path(current.paths.state_dir()).resolve()
    key = f"{state_dir}:{conf.node_id}:{conf.subnet_id}"
    with _configure_lock:
        if _configured_key == key and (not authoritative or _configured_authoritative):
            from adaos.services.project_deployment import get_project_deployment_runtime

            existing = get_project_deployment_runtime()
            register_project_deployment_authority(
                existing if _configured_authoritative else None,
                client_only=not _configured_authoritative,
            )
            return {"ok": True, "configured": False, "node_id": str(conf.node_id)}
        artifact_root = state_dir / "artifact_pipeline"
        package_store = ContentAddressedPackageStore(artifact_root / "packages")
        fallback = release_fallback
        if fallback is None:
            fallback = _default_release_fallback(current)
        releases = CachedReleaseProvider(
            ReleaseRepository(artifact_root / "release-cache"),
            fallback=fallback,
            package_store=package_store,
        )
        inventory = SnapshotNodeInventoryProvider(
            _snapshot,
            local_records=lambda: (local_node_inventory_record(current),),
            local_node_id=str(conf.node_id),
            member_provider=lambda node_id: _addressed_member_snapshot(current, node_id),
        )
        local_adapter = LocalComponentDeploymentAdapter(
            local_node_id=str(conf.node_id),
            workspace_root=Path(current.paths.workspace_dir()),
            state_root=state_dir,
            package_store=package_store,
            fetch_package=releases.fetch_package,
            hooks=AdaOSComponentLifecycleHooks(current),
        )

        remote = MemberLinkNodeDeploymentTransport(
            rpc_call=_call_member_runtime,
            package_reader=releases.read_package,
            source_node_id=str(conf.node_id),
        )
        deployment = configure_project_deployment_runtime(
            releases=releases,
            inventory=inventory,
            adapter=RoutingComponentDeploymentAdapter(
                local_node_id=str(conf.node_id),
                local=local_adapter,
                remote=remote,
            ),
            state_dir=state_dir,
            local_node_id=str(conf.node_id),
            projection_publisher=_publisher(ctx=current, topic="project.deployment.projection"),
        )
        register_project_deployment_authority(
            deployment if authoritative else None,
            client_only=not authoritative,
        )
        from adaos.services.applications.cbs_activation import NativeApplicationCBSActivationService
        binding_owner = (NativeApplicationCBSActivationService(
            state_dir=state_dir, workspace_root=Path(current.paths.workspace_dir()), package_store=package_store)
            if authoritative else None)
        distributed = configure_distributed_runtime(
            releases=releases,
            inventory=inventory,
            state_dir=state_dir,
            deployment_store=deployment.store,
            projection_publisher=_publisher(ctx=current, topic="distributed.topology.projection"),
            local_node_id=str(conf.node_id),
            logical_binding_observer=binding_owner.observe_current_binding if binding_owner is not None else None,
        )
        deployment.admission_policy = lambda desired, release_plan: (
            distributed.project_release_admission_warnings(
                release_digest=desired.release_digest,
                component_refs=(item.key for item in release_plan.release.components),
            )
        )
        from .workspace_admission import workspace_admission_warnings

        deployment.local_admission_policy = lambda plan: workspace_admission_warnings(
            Path(current.paths.workspace_dir()), plan.changes, str(conf.node_id)
        )
        deployment.recover_incomplete()

        def execute_topology_tool(
            skill_id: str,
            tool: str,
            payload: Mapping[str, Any],
        ) -> Mapping[str, Any]:
            selected_instance_id = str(payload.get("selected_instance_id") or "")
            selected = next(
                (
                    item
                    for item in (
                        payload.get("source_instance"),
                        payload.get("target_instance"),
                    )
                    if isinstance(item, Mapping)
                    and str(item.get("instance_id") or "") == selected_instance_id
                ),
                None,
            )
            if selected is None:
                raise TopologyExecutionError("topology_skill_instance_missing")
            try:
                activation = deployment.store.get_activation(
                    str(selected.get("activation_id") or "")
                )
            except FileNotFoundError as exc:
                raise TopologyExecutionError(
                    "topology_skill_activation_missing"
                ) from exc
            if (
                activation.status != "active"
                or activation.node_id != str(conf.node_id)
                or activation.component_ref != f"skill:{skill_id}"
                or activation.release_digest
                != str(selected.get("release_digest") or "")
                or activation.generation
                != int(selected.get("runtime_generation") or 0)
            ):
                raise TopologyExecutionError(
                    "topology_skill_activation_identity_mismatch"
                )
            try:
                result = AdaOSComponentLifecycleHooks(current)._skill_manager().run_tool(
                    skill_id,
                    tool,
                    payload,
                    timeout=600.0,
                    bypass_yjs_guard=True,
                )
            except TimeoutError as exc:
                raise UncertainTopologyPhaseError(
                    "topology_skill_adapter_timeout"
                ) from exc
            except (KeyError, FileNotFoundError) as exc:
                raise TopologyExecutionError(
                    "topology_skill_adapter_unavailable"
                ) from exc
            if not isinstance(result, Mapping):
                raise TopologyExecutionError("topology_skill_adapter_result_invalid")
            return result

        distributed.topology_adapter = SkillToolTopologyAdapter(
            store=distributed.store,
            local_node_id=str(conf.node_id),
            local_executor=execute_topology_tool,
            remote=MemberLinkTopologyPhaseTransport(
                rpc_call=_call_member_runtime,
            ),
        )

        def execute_service_tool(
            instance: Any,
            operation_id: str,
            arguments: Mapping[str, Any],
            timeout_seconds: float,
        ) -> Any:
            try:
                activation = deployment.store.get_activation(instance.activation_id)
            except FileNotFoundError as exc:
                raise TopologyExecutionError(
                    "service_invocation_activation_missing"
                ) from exc
            if (
                activation.status != "active"
                or activation.node_id != str(conf.node_id)
                or activation.component_ref != instance.component_ref
                or activation.release_digest != instance.release_digest
                or activation.generation != instance.runtime_generation
            ):
                raise TopologyExecutionError(
                    "service_invocation_activation_identity_mismatch"
                )
            kind, separator, skill_id = instance.component_ref.partition(":")
            if kind != "skill" or separator != ":" or not skill_id:
                raise TopologyExecutionError(
                    "service_invocation_component_not_skill"
                )
            try:
                return AdaOSComponentLifecycleHooks(current)._skill_manager().run_tool(
                    skill_id,
                    operation_id,
                    arguments,
                    timeout=timeout_seconds,
                )
            except TimeoutError as exc:
                raise UncertainTopologyPhaseError(
                    "service_invocation_skill_timeout"
                ) from exc

        remote_service = MemberLinkServiceInvocationTransport(
            rpc_call=_call_member_runtime, source_node_id=str(conf.node_id),
        )
        distributed.service_invoker = RoutingServiceInvocationAdapter(
            local_node_id=str(conf.node_id),
            local_executor=execute_service_tool,
            remote=remote_service,
        )
        from adaos.services.distributed_runtime.executor_observation import observe_local_executor

        def observe_executor(request, authenticated_issuer_node_id):
            return observe_local_executor(
                request, local_node_id=str(conf.node_id),
                authenticated_issuer_node_id=authenticated_issuer_node_id,
                store=deployment.store, manager=AdaOSComponentLifecycleHooks(current)._skill_manager(),
            )

        def observe_selected_executor(request):
            if request.target_node_id == str(conf.node_id):
                return observe_executor(request, str(conf.node_id))
            return remote_service.observe_executor(request)

        distributed.logical_executor_observer = observe_selected_executor
        register_local_deployment_receiver(local_adapter, node_id=str(conf.node_id))
        register_topology_phase_receiver(
            execute_topology_tool,
            node_id=str(conf.node_id),
        )
        register_service_invocation_receiver(
            execute_service_tool,
            node_id=str(conf.node_id),
            observer=observe_executor,
        )
        from adaos.services.applications import (
            GitStableSourcePublisher,
            create_local_application_distribution_service,
            create_local_development_report_service,
            register_application_executor,
            register_application_distribution_service_factory,
            register_application_operation_publisher,
            register_development_report_service_factory,
            register_stable_source_publisher,
        )
        from adaos.services.applications.deployment_executor import ApplicationDeploymentExecutor
        from adaos.services.root.client import RootHttpClient
        from adaos.services.root.service import RootDeveloperService
        from adaos.services.zone_hosts import zone_public_base_url

        register_application_executor(
            ApplicationDeploymentExecutor(
                runtime=deployment,
                state_dir=state_dir,
                workspace_root=Path(current.paths.workspace_dir()),
            )
        )
        register_application_operation_publisher(_application_operation_publisher(current))
        subnet_id = str(conf.subnet_id)
        subnet_ref = subnet_id if subnet_id.startswith("subnet:") else f"subnet:{subnet_id}"
        zone_id = str(getattr(conf, "zone_id", None) or "local")
        report_root_url = str(
            getattr(getattr(conf, "root_settings", None), "base_url", None)
            or getattr(current.settings, "api_base", None)
            or ""
        ).rstrip("/")
        report_cert_path = conf.hub_cert_path()
        report_key_path = conf.hub_key_path()
        report_ca_path = conf.ca_cert_path()
        report_verify: str | bool = (
            str(report_ca_path) if report_ca_path.exists() else True
        )
        report_cert = (
            (str(report_cert_path), str(report_key_path))
            if report_cert_path.exists() and report_key_path.exists()
            else None
        )
        report_root_client = (
            RootHttpClient(
                base_url=report_root_url,
                verify=report_verify,
                cert=report_cert,
            )
            if report_root_url and report_cert is not None
            else None
        )
        directory_root_url = str(
            os.getenv("ADAOS_DEVELOPMENT_REPORT_DIRECTORY_ROOT_URL") or report_root_url
        ).strip().rstrip("/")
        directory_root_client = (
            RootHttpClient(
                base_url=directory_root_url,
                verify=report_verify,
                cert=report_cert,
            )
            if directory_root_url and report_cert is not None
            else None
        )

        def report_client_for_zone(target_zone: str) -> RootHttpClient:
            if report_root_client is None or report_cert is None:
                raise RuntimeError("Root Development Report mailbox is not configured")
            if str(target_zone or "").strip().lower() == zone_id.lower():
                return report_root_client
            return RootHttpClient(
                base_url=zone_public_base_url(target_zone),
                verify=report_verify,
                cert=report_cert,
            )

        register_development_report_service_factory(
            lambda: create_local_development_report_service(
                state_dir,
                subnet_ref=subnet_ref,
                zone_id=zone_id,
                display_name=str(getattr(conf, "subnet_alias", None) or subnet_id),
                root_client=report_root_client,
                directory_client=directory_root_client,
                root_client_for_zone=report_client_for_zone,
            )
        )
        stable_repository = str(
            os.getenv(
                "ADAOS_WORKSPACE_REGISTRY_REPO",
                "https://github.com/inimatic/adaos-registry.git",
            )
        ).strip()
        stable_remote = str(os.getenv("ADAOS_WORKSPACE_REGISTRY_REMOTE", "registry")).strip()
        from adaos.services.source_policy import source_policy
        def selected_stable_source_publisher(*args, **kwargs):
            return GitStableSourcePublisher(
                RootDeveloperService(ctx=current).publish_project_candidate_source,
                repository=stable_repository,
                remote=stable_remote,
                branch=str(source_policy(current.config)["branch"]),
            )(*args, **kwargs)
        register_stable_source_publisher(selected_stable_source_publisher)

        def selected_source_key():
            policy = source_policy(current.config)
            return tuple(policy.get(field) for field in ("hub_id", "branch", "revision"))

        register_application_distribution_service_factory(
            lambda: create_local_application_distribution_service(current),
            source_key_factory=selected_source_key,
        )
        _configured_key = key
        _configured_authoritative = bool(authoritative)
        return {
            "ok": True,
            "configured": True,
            "node_id": str(conf.node_id),
            "subnet_id": str(conf.subnet_id),
            "state_dir": str(state_dir),
            "package_store": str(package_store.root),
            "deployment_runtime": type(deployment).__name__,
            "distributed_runtime": type(distributed).__name__,
        }


__all__ = [
    "AdaOSComponentLifecycleHooks",
    "CachedReleaseProvider",
    "LazyReleaseProvider",
    "configure_default_distributed_runtimes",
    "deployment_runtime_inventory_payload",
    "local_node_inventory_record",
]
