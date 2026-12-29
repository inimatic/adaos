"""Exact current executor observation over the existing member link.

This is a read-only physical witness for a previously resolved semantic
operation. It carries no business arguments, caller, grant, lease transfer
or authority to execute. The remote IIA acceptance protocol is a separate
boundary; this observation must never substitute for it.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
import re
import time
from typing import Any, Callable, Mapping
from uuid import uuid4

from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest
from adaos.services.subnet.rpc_errors import MemberRpcIncompatibleProtocol
from adaos.services.subnet.peer_clock import peer_time_bounds

from .operations import TopologyExecutionError


EXECUTOR_OBSERVATION_REQUEST_SCHEMA = "adaos.distributed.executor_observation_request.v1"
EXECUTOR_OBSERVATION_SCHEMA = "adaos.distributed.executor_observation.v1"
EXECUTOR_OBSERVATION_METHOD = "distributed.service.observe_executor"
EXECUTOR_OBSERVATION_PROTOCOL = "executor_observation"
EXECUTOR_OBSERVATION_PROTOCOL_VERSION = "1"
MAX_EXECUTOR_OBSERVATION_BYTES = 16 * 1024
_MAX_AGE_SECONDS = 15.0
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_PROBE_ID = re.compile(r"^probe:[0-9a-f]{32}$")
_REASONS = frozenset({
    "executor_activation_unavailable", "executor_activation_changed",
    "executor_runtime_unavailable", "executor_runtime_contract_changed",
    "executor_observation_changed", "executor_probe_expired",
    "executor_member_link_unavailable", "executor_member_protocol_incompatible", "executor_response_invalid",
    "executor_observer_not_configured", "executor_contract_unprepared",
    "executor_route_changed", "executor_route_unavailable",
})


def _bounded(value: Mapping[str, Any]) -> None:
    try:
        size = len(canonical_json_bytes(dict(value)))
    except (TypeError, ValueError, RecursionError) as exc:
        raise TopologyExecutionError("executor_observation_invalid") from exc
    if size > MAX_EXECUTOR_OBSERVATION_BYTES:
        raise TopologyExecutionError("executor_observation_invalid")


@dataclass(frozen=True, slots=True)
class ExecutorObservationRequest:
    request_id: str
    issuer_node_id: str
    target_node_id: str
    deployment_id: str
    activation_id: str
    component_ref: str
    release_digest: str
    package_digest: str
    package_version: str
    package_manifest_digest: str
    runtime_generation: int
    entry_point: str
    binding_digest: str
    policy_digest: str
    input_schema_digest: str
    output_schema_digest: str
    issued_at: float
    deadline_at: float

    def __post_init__(self) -> None:
        for name in ("issuer_node_id", "target_node_id", "deployment_id", "activation_id",
                     "component_ref", "package_version", "entry_point"):
            value = getattr(self, name)
            if not isinstance(value, str) or not 1 <= len(value) <= 500 or value != value.strip():
                raise TopologyExecutionError("executor_observation_invalid")
        for name in ("release_digest", "package_digest", "package_manifest_digest",
                     "binding_digest", "policy_digest", "input_schema_digest", "output_schema_digest"):
            if not isinstance(getattr(self, name), str) or not _DIGEST.fullmatch(getattr(self, name)):
                raise TopologyExecutionError("executor_observation_invalid")
        skill = self.component_ref.removeprefix("skill:")
        if (
            not isinstance(self.request_id, str) or not _PROBE_ID.fullmatch(self.request_id)
            or not re.fullmatch(r"skill:[a-z0-9][a-z0-9_.-]{0,127}", self.component_ref)
            or not self.entry_point.startswith(skill + ".")
            or not re.fullmatch(r"[a-z][a-z0-9_]*", self.entry_point.removeprefix(skill + "."))
            or type(self.runtime_generation) is not int or self.runtime_generation < 1
            or any(type(value) not in (int, float) or not 0 < value < 10**12 or not math.isfinite(value)
                   for value in (self.issued_at, self.deadline_at))
            or not 0 < self.deadline_at - self.issued_at <= _MAX_AGE_SECONDS
        ):
            raise TopologyExecutionError("executor_observation_invalid")
        _bounded(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {"schema": EXECUTOR_OBSERVATION_REQUEST_SCHEMA, **asdict(self)}

    @property
    def digest(self) -> str:
        return canonical_payload_digest(self.to_dict())

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ExecutorObservationRequest":
        if not isinstance(value, Mapping) or set(value) != {"schema", *cls.__dataclass_fields__}:
            raise TopologyExecutionError("executor_observation_invalid")
        if value["schema"] != EXECUTOR_OBSERVATION_REQUEST_SCHEMA:
            raise TopologyExecutionError("executor_observation_invalid")
        _bounded(value)
        return cls(**{key: value[key] for key in cls.__dataclass_fields__})

    def expired(self, now: float, *, earliest: float | None = None) -> bool:
        return now >= self.deadline_at or self.issued_at > (now if earliest is None else earliest) + 5.0

    def expired_for_receiver(self, clock: Callable[[], float] | None) -> bool:
        if clock is not None:
            return self.expired(clock())
        earliest, latest = peer_time_bounds()
        return self.expired(latest, earliest=earliest)


def build_executor_observation_request(binding, candidate, *, issuer_node_id: str,
                                       now: float | None = None) -> ExecutorObservationRequest:
    operation = binding.operation_contract
    if (binding.operation_policy is None or binding.operation_entry_point is None
            or not binding.operation_policy.to_dict()["side_effects"]):
        raise TopologyExecutionError("executor_contract_unprepared")
    if (binding.package.digest != candidate.package_digest
            or binding.project_release_digest != candidate.release_digest):
        raise TopologyExecutionError("executor_route_changed")
    issued = time.time() if now is None else now
    return ExecutorObservationRequest(
        "probe:" + uuid4().hex, issuer_node_id, candidate.node_id,
        candidate.deployment_id, candidate.activation_id, binding.package.key,
        binding.project_release_digest, binding.package.digest, binding.package.version,
        binding.package.manifest_digest, candidate.runtime_generation,
        binding.operation_entry_point, binding.binding_digest, binding.operation_policy.digest,
        canonical_payload_digest(operation["input_schema"]),
        canonical_payload_digest(operation["output_schema"]), issued, issued + 10.0,
    )


def unavailable_executor(request: ExecutorObservationRequest | None, reason: str) -> dict[str, Any]:
    if reason not in _REASONS:
        reason = "executor_response_invalid"
    return {
        "schema": EXECUTOR_OBSERVATION_SCHEMA, "state": "unavailable", "reason_code": reason,
        **({"request_digest": request.digest, "node_id": request.target_node_id} if request else {}),
        "execution_authority": False,
    }


def _runtime_witness(request: ExecutorObservationRequest, manager: Any) -> dict[str, str]:
    # Reuse the actual IIA active-slot and tool declaration laws. No tool
    # handler or compatibility distributed executor is called.
    from adaos.services.applications.invocation_execution import _active_manifest, _verify_runtime_identity
    from adaos.services.skill.tool_contract import tool_contract_from_manifest

    skill = request.component_ref.removeprefix("skill:")
    public_tool = request.entry_point.removeprefix(skill + ".")
    status, manifest = _active_manifest(manager, skill)
    slot_ref = _verify_runtime_identity(
        manager, skill, status=status, manifest=manifest, runtime_root_ref="workspace",
        version=request.package_version, package_digest=request.package_digest,
        package_manifest_digest=request.package_manifest_digest,
    )
    tools = manifest.get("tools")
    tool = tools.get(public_tool) if isinstance(tools, Mapping) else None
    if not isinstance(tool, dict) or not isinstance(tool.get("schema"), dict):
        raise TopologyExecutionError("executor_runtime_contract_changed")
    contract = tool_contract_from_manifest(manifest, public_tool)
    schema = tool["schema"]
    if (
        not contract["side_effects"]
        or canonical_payload_digest(contract) != request.policy_digest
        or not isinstance(schema.get("input"), Mapping)
        or not isinstance(schema.get("output"), Mapping)
        or canonical_payload_digest(schema["input"]) != request.input_schema_digest
        or canonical_payload_digest(schema["output"]) != request.output_schema_digest
    ):
        raise TopologyExecutionError("executor_runtime_contract_changed")
    return {"runtime_slot_ref": slot_ref, "resolved_manifest_digest": canonical_payload_digest(manifest)}


def observe_local_executor(request: ExecutorObservationRequest, *, local_node_id: str,
                           authenticated_issuer_node_id: str, store: Any, manager: Any,
                           clock: Callable[[], float] | None = None) -> dict[str, Any]:
    from adaos.domain.invocation import InvocationAdmissionError
    from adaos.services.project_deployment.activation_observation import ActivationObservationIndex

    # Transport identity comes from the actual link handshake, not request
    # fields. Local observation uses the same local node identity.
    if (request.target_node_id != local_node_id
            or request.issuer_node_id != authenticated_issuer_node_id or not local_node_id):
        raise TopologyExecutionError("executor_observation_scope_mismatch")
    if request.expired_for_receiver(clock):
        return unavailable_executor(request, "executor_probe_expired")
    try:
        cut = store.observe_activations((request.deployment_id,), limit_per_deployment=1000, require_addressed=True)
        if cut.partial or cut.unavailable or cut.cut is None:
            return unavailable_executor(request, "executor_activation_unavailable")
        candidates = [record for record in cut.records[request.deployment_id]
                      if record.node_id == local_node_id and record.component_ref == request.component_ref]
        latest = [record for record in candidates
                  if record.generation == max((item.generation for item in candidates), default=0)]
        if len(latest) != 1:
            return unavailable_executor(request, "executor_activation_unavailable")
        active = latest[0]
        if (active.activation_id != request.activation_id or active.status != "active"
                or active.release_digest != request.release_digest or active.package_digest != request.package_digest
                or active.generation != request.runtime_generation):
            return unavailable_executor(request, "executor_activation_changed")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return unavailable_executor(request, "executor_activation_unavailable")
    try:
        witness = _runtime_witness(request, manager)
        if _runtime_witness(request, manager) != witness:
            return unavailable_executor(request, "executor_observation_changed")
        if not ActivationObservationIndex(store).cut_current(cut.cut):
            return unavailable_executor(request, "executor_observation_changed")
    except TopologyExecutionError:
        return unavailable_executor(request, "executor_runtime_contract_changed")
    except InvocationAdmissionError as exc:
        return unavailable_executor(request, "executor_runtime_contract_changed" if exc.code == "binding_mismatch"
                                   else "executor_runtime_unavailable")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return unavailable_executor(request, "executor_runtime_unavailable")
    if request.expired_for_receiver(clock):
        return unavailable_executor(request, "executor_probe_expired")
    return {
        "schema": EXECUTOR_OBSERVATION_SCHEMA, "state": "ready", "request_digest": request.digest,
        "node_id": request.target_node_id, "activation_id": request.activation_id,
        "runtime_generation": request.runtime_generation, "package_digest": request.package_digest,
        "policy_digest": request.policy_digest, "input_schema_digest": request.input_schema_digest,
        "output_schema_digest": request.output_schema_digest, **witness, "execution_authority": False,
    }


def validate_executor_observation(request: ExecutorObservationRequest, value: Any,
                                  *, clock: Callable[[], float] | None = None) -> dict[str, Any]:
    if request.expired_for_receiver(clock):
        return unavailable_executor(request, "executor_probe_expired")
    if not isinstance(value, Mapping):
        return unavailable_executor(request, "executor_response_invalid")
    try:
        _bounded(value)
    except TopologyExecutionError:
        return unavailable_executor(request, "executor_response_invalid")
    common = {"schema": EXECUTOR_OBSERVATION_SCHEMA, "request_digest": request.digest,
              "node_id": request.target_node_id, "execution_authority": False}
    if any(value.get(key) != expected for key, expected in common.items()) or value.get("execution_authority") is not False:
        return unavailable_executor(request, "executor_response_invalid")
    if value.get("state") == "unavailable":
        if (set(value) != {*common, "state", "reason_code"}
                or not isinstance(value.get("reason_code"), str) or value["reason_code"] not in _REASONS):
            return unavailable_executor(request, "executor_response_invalid")
        return dict(value)
    expected = {**common, "state": "ready", "activation_id": request.activation_id,
                "runtime_generation": request.runtime_generation, "package_digest": request.package_digest,
                "policy_digest": request.policy_digest, "input_schema_digest": request.input_schema_digest,
                "output_schema_digest": request.output_schema_digest}
    if (
        set(value) != {*expected, "runtime_slot_ref", "resolved_manifest_digest"}
        or any(value.get(key) != item for key, item in expected.items())
        or type(value.get("runtime_generation")) is not int
        or not isinstance(value.get("runtime_slot_ref"), str)
        or value["runtime_slot_ref"] not in {f"slot:{request.package_version}:A", f"slot:{request.package_version}:B"}
        or not isinstance(value.get("resolved_manifest_digest"), str)
        or not _DIGEST.fullmatch(value["resolved_manifest_digest"])
    ):
        return unavailable_executor(request, "executor_response_invalid")
    return dict(value)


def observe_member_executor(rpc_call: Callable[..., Any], request: ExecutorObservationRequest,
                            *, clock: Callable[[], float] = time.time) -> dict[str, Any]:
    now = clock()
    if request.expired(now):
        return unavailable_executor(request, "executor_probe_expired")
    try:
        result = rpc_call(request.target_node_id, method=EXECUTOR_OBSERVATION_METHOD,
                          params=request.to_dict(), timeout=min(5.0, request.deadline_at - now))
    except MemberRpcIncompatibleProtocol:
        return unavailable_executor(request, "executor_member_protocol_incompatible")
    except (ConnectionError, TimeoutError, RuntimeError, OSError):
        return unavailable_executor(request, "executor_member_link_unavailable")
    return validate_executor_observation(request, result, clock=clock)
