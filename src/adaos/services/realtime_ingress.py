"""Credential-free, node-bound local realtime ingress discovery (RC1-RT1).

The HTTP discovery address is not a realtime transport address. Only a fresh
sidecar observation bound to the current active Core may advertise a different
loopback listener. This is a transport proxy, not an independent session or
document authority. An enabled sidecar is the selected owner even while its
binding is unverified; absence of a fresh observation is not a Core failover
authorization. Only explicit sidecar disablement selects the Core listener.
"""

from __future__ import annotations

import os
import time
from typing import Any


SCHEMA = "adaos.realtime.ingress.v1"
MAX_OBSERVATION_AGE_S = 6.0


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _port(value: Any) -> int | None:
    return value if type(value) is int and 0 < value <= 65535 else None


def _identity(value: Any) -> str | None:
    return (
        value
        if isinstance(value, str) and 0 < len(value) <= 128 and value.strip() == value
        else None
    )


def build_local_realtime_ingress(
    *,
    node_id: Any,
    subnet_id: Any,
    runtime: dict[str, Any],
    runtime_pid: int,
    runtime_port: int | None,
    record: dict[str, Any] | None,
    enabled: bool,
    expected_ports: dict[str, int],
    now: float,
    supervised: bool = False,
) -> dict[str, Any] | None:
    """Build a bounded discovery contract without publishing URLs or secrets."""
    node = _identity(node_id)
    subnet = _identity(subnet_id)
    instance = _identity(runtime.get("runtime_instance_id"))
    upstream_port = _port(runtime_port)
    if not node or not subnet or not instance or not upstream_port:
        return None
    if (
        runtime.get("transition_role") != "active"
        or runtime.get("shared_state_write_authorized") is not True
    ):
        return None

    def fallback(reason: str) -> dict[str, Any]:
        return {"owner": "runtime", "state": "fallback", "reason": reason, "port": None}

    def waiting(reason: str) -> dict[str, Any]:
        # Do not announce a port or epoch until independently verified. A
        # consumer may retain its previous verified carrier, or wait for the
        # observation; it must not turn temporary absence into Core ingress.
        return {"owner": "sidecar_proxy", "state": "waiting", "reason": reason, "port": None}

    result: dict[str, Any] = {
        "schema": SCHEMA,
        "node_id": node,
        "subnet_id": subnet,
        "runtime_instance_id": instance,
        "runtime_port": upstream_port,
        "sidecar_epoch": None,
        "mode": "local_loopback",
        "routes": {
            kind: fallback("sidecar_disabled") if not enabled else waiting("sidecar_binding_unverified")
            for kind in ("ws", "yws")
        },
    }
    if not enabled or not isinstance(record, dict):
        return result
    observed = record.get("ts")
    if (
        not isinstance(observed, (float, int))
        or isinstance(observed, bool)
        or not 0 <= now - observed <= MAX_OBSERVATION_AGE_S
    ):
        return result
    # The current transparent sidecar binds a local NATS client to its Core
    # process. Do not infer identity from a ready port, stale PID, or foreign
    # active/candidate runtime. A future independent ingress will supply its
    # own explicit supervised runtime binding, rather than relaxing this gate.
    bound_instance = record.get("runtime_instance_id")
    nats_binding = (
        type(record.get("local_client_pid")) is int
        and record["local_client_pid"] == runtime_pid
        and (not bound_instance or bound_instance == instance)
        and record.get("transition_role") != "candidate"
    )
    binding = _mapping(record.get("runtime_binding"))
    binding_observed = binding.get("observed_at")
    supervisor_binding = (
        binding.get("source") == "supervisor_active_runtime"
        and binding.get("runtime_instance_id") == instance
        and binding.get("transition_role") == "active"
        and _port(binding.get("runtime_port")) == upstream_port
        and isinstance(binding_observed, (int, float))
        and not isinstance(binding_observed, bool)
        and 0 <= now - binding_observed <= MAX_OBSERVATION_AGE_S
    )
    observation = _mapping(record.get("runtime_binding_observation"))
    if observation and (observation.get("route_admitted") is not True
                        or observation.get("runtime_instance_id") != instance
                        or _port(observation.get("runtime_port")) != upstream_port):
        supervisor_binding = False
    # On supervised nodes the sidecar tunnel admits using the independent
    # active-writer binding. A connected NATS client cannot overrule the
    # Supervisor's recovering, stopped, expired or unverified observation.
    if not (supervisor_binding if supervised else nats_binding):
        return result
    if (
        type(record.get("pid")) is not int
        or record["pid"] <= 0
        or record["pid"] == runtime_pid
    ):
        return result
    epoch = _identity(record.get("transport_epoch")) or _identity(
        _mapping(record.get("lifecycle_report")).get("source_epoch")
    )
    if not epoch:
        return result
    contract = _mapping(record.get("route_tunnel_contract"))
    for kind in ("ws", "yws"):
        entry = _mapping(contract.get(kind))
        listener = _mapping(entry.get("listener"))
        upstream = _mapping(entry.get("upstream"))
        port = _port(listener.get("port"))
        if (
            entry.get("current_owner") == "sidecar"
            and entry.get("handoff_ready") is True
            and entry.get("listener_ready") is True
            and entry.get("delegation_mode") == "local_ws_proxy"
            and listener.get("host") == "127.0.0.1"
            and upstream.get("host") == "127.0.0.1"
            and _port(upstream.get("port")) == upstream_port
            and port is not None
            and port == expected_ports.get(kind)
            and port != upstream_port
            and port != expected_ports.get("yws" if kind == "ws" else "ws")
        ):
            result["routes"][kind] = {
                "owner": "sidecar_proxy",
                "state": "ready",
                "reason": "verified_runtime_binding",
                "port": port,
            }
        else:
            result["routes"][kind] = waiting("sidecar_route_unverified")
    if any(route["state"] == "ready" for route in result["routes"].values()):
        result["sidecar_epoch"] = epoch
    return result


def current_local_realtime_ingress(
    *, identity: dict[str, Any], runtime: dict[str, Any], runtime_port: int | None
) -> dict[str, Any] | None:
    """Project only cached sidecar evidence; never wait on a filesystem worker."""
    from adaos.services.env_policy import env_bool
    from adaos.services.realtime_sidecar import (
        _route_tunnel_listener_port,
        realtime_sidecar_diag_cache_snapshot,
        realtime_sidecar_enabled,
    )

    # The caller has already resolved the node identity. Do not enter a
    # configuration/AgentContext lookup merely to guess an absent role.
    enabled = realtime_sidecar_enabled(role=str(identity.get("role") or "unknown"))
    record = (
        realtime_sidecar_diag_cache_snapshot(
            max_age_s=1.0, allow_sync_refresh=False,
        ).get("record")
        if enabled
        else None
    )
    return build_local_realtime_ingress(
        node_id=identity.get("node_id"),
        subnet_id=identity.get("subnet_id"),
        runtime=runtime,
        runtime_pid=os.getpid(),
        runtime_port=runtime_port,
        record=record,
        enabled=enabled,
        expected_ports={
            kind: _route_tunnel_listener_port(kind) for kind in ("ws", "yws")
        },
        now=time.time(),
        supervised=env_bool("ADAOS_SUPERVISOR_ENABLED"),
    )


async def discover_local_realtime_ingress(
    *, request: Any, identity: dict[str, Any], runtime: dict[str, Any]
) -> dict[str, Any] | None:
    # Discovery is explicitly requested by the loopback client, not every
    # liveness probe. The cache owns its dedicated single-flight refresh.
    # Scheduling this read on the default executor used to lose perfectly
    # valid bindings whenever unrelated skill/Builder work occupied that pool.
    scope = getattr(request, "scope", {}) or {}
    client = scope.get("client")
    server = scope.get("server")
    if not client or client[0] not in {"127.0.0.1", "::1"}:
        return None
    port = _port(runtime.get("runtime_port")) or (
        _port(server[1]) if server and len(server) > 1 else None
    )
    try:
        return current_local_realtime_ingress(
            identity=identity,
            runtime=runtime,
            runtime_port=port,
        )
    except (OSError, RuntimeError, ValueError):
        return None
