"""Immutable identity of an admitted invocation.

This is the Application execution profile of the common invocation
spine. It does not represent a credential, a policy evaluator, or placement.
In particular, a launch context is *not* an allow decision. The actual
operation, binding and current policy must be admitted on every invocation.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
import hashlib
import math
import re
from typing import Any, Literal, Mapping, get_args

from adaos.domain.artifact_release import CanonicalJsonSizeExceeded, bounded_canonical_payload_digest, canonical_payload_digest
from adaos.domain.distributed_runtime import PARTITION_READ_ID_PATTERN
from adaos.domain.personalization_access import ScopeRef, SubjectRef


ENVELOPE_SCHEMA = "adaos.invocation.envelope.v1"
LOGICAL_TARGET_SCHEMA = "adaos.invocation.logical_target.v1"
REQUEST_SCHEMA = "adaos.invocation.request.v1"
PROJECTION_SCHEMA = "adaos.invocation.context_projection.v1"
ATTEMPT_SCHEMA = "adaos.invocation.attempt.v1"
ATTEMPT_PROJECTION_SCHEMA = "adaos.invocation.attempt_projection.v1"
READ_ONLY_SIDE_EFFECTS = frozenset({"safe", "none", "read", "read_only", "readonly"})
_CONTEXT_REF = re.compile(r"ic\.v1\.[A-Za-z0-9_-]{43}\Z")
_TOOL_REF = re.compile(r"tool:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_MAX_JSON_INPUT_BYTES = 32 * 1024 * 1024
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_COMPONENT = re.compile(r"(?:skill|scenario):[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_LAUNCHER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
FailureCode = Literal[
    "context_missing", "context_stale", "context_ambiguous",
    "authority_invalid", "not_authorized", "binding_unavailable",
    "binding_mismatch", "deadline_exceeded", "cancelled",
    "idempotency_conflict", "invalid_input", "outcome_unknown", "result_unavailable", "execution_failed",
]
FAILURE_CODES = frozenset(get_args(FailureCode))


class InvocationContractError(ValueError):
    """Malformed internal identity; never a partially admitted operation."""


class InvocationAdmissionError(RuntimeError):
    """Structured failure before accepting an invocation.

    The public detail is deliberately a reason code, not an owner path,
    credential, grant body or the identities of other candidate authorities.
    """

    def __init__(self, code: FailureCode, reason: str):
        if code not in FAILURE_CODES:
            raise InvocationContractError("invalid invocation failure class")
        self.code = code
        self.reason = _text(reason, "reason", 96)
        super().__init__(f"{code}: {self.reason}")

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "reason": self.reason}


def normalize_idempotency_key(value: str | None) -> str:
    """One local transport/address normalization, also used for observation."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    token = "".join(ch if ch.isalnum() or ch in "._:-" else "_" for ch in raw)
    if len(token) <= 180:
        return token
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"{token[:140]}.{digest[:32]}"


def valid_invocation_context_ref(value: Any) -> bool:
    return isinstance(value, str) and _CONTEXT_REF.fullmatch(value) is not None


def _text(value: str, field: str, maximum: int = 256) -> str:
    if (
        not isinstance(value, str) or not value or len(value) > maximum
        or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise InvocationContractError(f"invalid {field}")
    return value


def _optional(value: str | None, field: str, maximum: int = 256) -> None:
    if value is not None:
        _text(value, field, maximum)


def _digest(value: str, field: str) -> None:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise InvocationContractError(f"invalid {field} digest")


def _revision(value: int | None, field: str) -> None:
    if value is not None and (type(value) is not int or not 1 <= value <= 2**63 - 1):
        raise InvocationContractError(f"invalid {field} revision")


def _timestamp(value: float, field: str) -> None:
    if type(value) not in {int, float} or not math.isfinite(value) or value <= 0:
        raise InvocationContractError(f"invalid {field} timestamp")


def _wire_fields(value: Any, expected: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != expected:
        raise InvocationContractError(f"invalid {label} fields")
    return dict(value)


def _dataclass_fields(value: Any, declaration: type, label: str) -> dict[str, Any]:
    return _wire_fields(value, {item.name for item in fields(declaration)}, label)


@dataclass(frozen=True, slots=True)
class InvocationRequest:
    """Normalized untrusted local browser request, not admitted authority.

    The compatibility ToolCall supplies the actual JSON input separately.
    This bounded request binds its bytes by digest; its opaque reference
    is transport-only and deliberately excluded from repr/log projections.
    """
    operation_ref: str
    input_digest: str
    input_size_bytes: int
    invocation_context_ref: str = field(repr=False)
    webspace_id: str
    scenario_id: str | None
    projection_generation: str | None
    application_id: str | None
    application_release_digest: str | None
    request_id: str | None
    idempotency_key: str | None
    intent: Literal["read", "mutation"] | None
    deadline_at: float

    def __post_init__(self) -> None:
        if not isinstance(self.operation_ref, str) or not _TOOL_REF.fullmatch(self.operation_ref):
            raise InvocationContractError("invalid request operation")
        _digest(self.input_digest, "request input")
        if type(self.input_size_bytes) is not int or not 2 <= self.input_size_bytes <= _MAX_JSON_INPUT_BYTES:
            raise InvocationContractError("invalid request input size")
        if not valid_invocation_context_ref(self.invocation_context_ref):
            raise InvocationContractError("invalid launch reference")
        _text(self.webspace_id, "request Webspace", 200)
        for name in ("scenario_id", "projection_generation", "application_id", "request_id"):
            _optional(getattr(self, name), name, 200)
        if self.application_release_digest is not None:
            _digest(self.application_release_digest, "claimed release")
        _optional(self.idempotency_key, "request idempotency", 180)
        if self.intent not in {None, "read", "mutation"}:
            raise InvocationContractError("invalid request intent")
        _timestamp(self.deadline_at, "request deadline")

    @classmethod
    def bind(cls, *, arguments: Mapping[str, Any], **claims: Any) -> "InvocationRequest":
        try:
            input_digest, input_size_bytes = bounded_canonical_payload_digest(
                dict(arguments), maximum_bytes=_MAX_JSON_INPUT_BYTES,
            )
        except CanonicalJsonSizeExceeded as exc:
            raise InvocationContractError("request input exceeds size limit") from exc
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise InvocationContractError("request input is not canonical JSON") from exc
        return cls(input_digest=input_digest, input_size_bytes=input_size_bytes, **claims)

    def to_dict(self) -> dict[str, Any]:
        """Private transport shape; do not log or project its context ref."""
        return {"schema": REQUEST_SCHEMA, **asdict(self)}

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "InvocationRequest":
        document = _wire_fields(value, {"schema", *[item.name for item in fields(cls)]}, "request")
        if document.pop("schema") != REQUEST_SCHEMA:
            raise InvocationContractError("invalid request schema")
        return cls(**document)


@dataclass(frozen=True, slots=True)
class InvocationPrincipal:
    # Transport actor and policy subject need not be the same principal (a
    # session can act for an explicitly bound user). Neither comes from args.
    actor: SubjectRef
    subject: SubjectRef
    session_ref: str | None = None
    holder_ref: str | None = None
    device_ref: str | None = None
    device_trusted: bool = False
    session_trusted: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.actor, SubjectRef) or not isinstance(self.subject, SubjectRef):
            raise InvocationContractError("typed actor and subject required")
        _text(self.actor.ref(), "actor")
        _text(self.subject.ref(), "subject")
        _optional(self.session_ref, "session")
        _optional(self.holder_ref, "holder")
        _optional(self.device_ref, "device")
        if type(self.device_trusted) is not bool or type(self.session_trusted) is not bool:
            raise InvocationContractError("invalid principal trust flags")


def _validate_application_execution_edition(value: Any) -> None:
    for name in ("application_id", "runtime_root_ref"):
        _text(getattr(value, name), name, 200)
    for name in ("release_digest", "permission_profile_digest", "release_interface_digest"):
        _digest(getattr(value, name), name)
    if value.runtime_source not in {"stable_installation", "local_trial", "prerelease_trial"}:
        raise InvocationContractError("invalid runtime source")
    if (
        value.runtime_source == "stable_installation" and value.runtime_root_ref != "workspace"
        or value.runtime_source != "stable_installation" and not value.runtime_root_ref.startswith("trial:")
    ):
        raise InvocationContractError("runtime source/root mismatch")
    _optional(value.installation_id, "installation")
    _revision(value.installation_revision, "installation")
    if (value.installation_id is None) != (value.installation_revision is None):
        raise InvocationContractError("incomplete installation reference")
    if value.runtime_source == "stable_installation" and value.installation_id is None:
        raise InvocationContractError("Stable selection requires installation")


@dataclass(frozen=True, slots=True)
class ApplicationExecutionIdentity:
    """Exact release and selected runtime, not a component owner's identity."""
    application_id: str
    release_digest: str
    permission_profile_digest: str
    release_interface_digest: str
    webspace_id: str
    runtime_root_ref: str
    runtime_source: str
    selection_revision: int
    installation_id: str | None = None
    installation_revision: int | None = None
    placement_generation: int | None = None

    def __post_init__(self) -> None:
        _validate_application_execution_edition(self)
        _text(self.webspace_id, "webspace_id", 200)
        _revision(self.selection_revision, "selection")
        _revision(self.placement_generation, "placement generation")
        if self.selection_revision is None:
            raise InvocationContractError("exact selection required")

    @property
    def application_ref(self) -> str:
        return f"application:{self.application_id}"

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        if self.placement_generation is None:
            # Retained envelopes keep their original wire shape and digest.
            value.pop("placement_generation")
        return value

    @classmethod
    def _wire_keys(cls, value: Any) -> set[str]:
        names = {item.name for item in fields(cls)}
        if not isinstance(value, Mapping) or "placement_generation" not in value:
            names.remove("placement_generation")
        elif value["placement_generation"] is None:
            raise InvocationContractError("invalid placement generation")
        return names


@dataclass(frozen=True, slots=True)
class ApplicationEditionExecutionIdentity:
    """Exact logical provider edition, not a caller, grant or room placement."""
    application_id: str
    release_digest: str
    permission_profile_digest: str
    release_interface_digest: str
    runtime_root_ref: str
    runtime_source: str
    edition_revision: int
    installation_id: str | None = None
    installation_revision: int | None = None
    kind: Literal["selected_application_edition"] = "selected_application_edition"

    def __post_init__(self) -> None:
        _validate_application_execution_edition(self)
        _revision(self.edition_revision, "edition")
        if self.edition_revision is None or self.kind != "selected_application_edition":
            raise InvocationContractError("exact selected edition required")

    @property
    def application_ref(self) -> str:
        return f"application:{self.application_id}"


@dataclass(frozen=True, slots=True)
class InvocationOrigin:
    webspace_id: str
    scenario_id: str
    presentation_ref: str
    materialization_generation: str
    materialization_digest: str
    launch_id: str
    modal_ref: str | None = None
    launcher_ref: str | None = None
    channel: str = "web"

    def __post_init__(self) -> None:
        for name in ("webspace_id", "scenario_id", "materialization_generation", "launch_id"):
            _text(getattr(self, name), name, 200)
        if not (_COMPONENT.fullmatch(self.presentation_ref) or _LAUNCHER.fullmatch(self.presentation_ref)):
            raise InvocationContractError("invalid presentation ref")
        _digest(self.materialization_digest, "materialization")
        _optional(self.modal_ref, "modal")
        _optional(self.launcher_ref, "launcher")
        if (self.modal_ref is None) != (self.launcher_ref is None):
            raise InvocationContractError("incomplete modal launcher")
        _text(self.channel, "channel", 32)


@dataclass(frozen=True, slots=True)
class InvocationLaunch:
    """Server-side launch receipt, before any operation is authorized.

    The lookup credential is intentionally absent. The launch id can be used
    for correlation without disclosing the opaque reference that finds it.
    """
    actor: SubjectRef
    subject: SubjectRef
    session_ref: str | None
    application: ApplicationExecutionIdentity
    origin: InvocationOrigin

    def __post_init__(self) -> None:
        if not isinstance(self.actor, SubjectRef) or not isinstance(self.subject, SubjectRef):
            raise InvocationContractError("typed actor and subject required")
        _text(self.actor.ref(), "actor")
        _text(self.subject.ref(), "subject")
        _optional(self.session_ref, "session")
        if self.origin.webspace_id != self.application.webspace_id:
            raise InvocationContractError("launch scope mismatch")


@dataclass(frozen=True, slots=True)
class RuntimeClosureProviderIdentity:
    """An exact dependency delivery in the invoking release's local closure.

    A physical copy is not an Application authority or a Desktop placement.
    The witness identifies the relevant committed WorkspaceLock path, rather
    than its global revision (unrelated applications may update that lock).
    """
    consumer_application_id: str
    consumer_release_digest: str
    runtime_root_ref: str
    binding_digest: str
    kind: Literal["runtime_closure"] = "runtime_closure"

    def __post_init__(self) -> None:
        _text(self.consumer_application_id, "consumer application", 200)
        _digest(self.consumer_release_digest, "consumer release")
        _digest(self.binding_digest, "dependency binding")
        _text(self.runtime_root_ref, "runtime root", 200)
        if self.kind != "runtime_closure" or (
            self.runtime_root_ref != "workspace" and not self.runtime_root_ref.startswith("trial:")
        ):
            raise InvocationContractError("invalid runtime closure provider")


@dataclass(frozen=True, slots=True)
class ComponentBinding:
    """Resolved exact local provider. The provider does not confer authority."""
    component_ref: str
    package_digest: str
    package_version: str
    entry_point: str
    contract_digest: str
    runtime_slot_ref: str
    provider: ApplicationExecutionIdentity | ApplicationEditionExecutionIdentity | RuntimeClosureProviderIdentity
    package_manifest_digest: str
    resolved_manifest_digest: str

    def __post_init__(self) -> None:
        if not _COMPONENT.fullmatch(self.component_ref) or not self.component_ref.startswith("skill:"):
            raise InvocationContractError("invalid skill component ref")
        for name in ("package_digest", "contract_digest", "package_manifest_digest", "resolved_manifest_digest"):
            _digest(getattr(self, name), name)
        for name in ("package_version", "entry_point", "runtime_slot_ref"):
            _text(getattr(self, name), name)
        if not self.entry_point.startswith(self.component_ref.removeprefix("skill:") + "."):
            raise InvocationContractError("entry point/component mismatch")
        if not isinstance(self.provider, (ApplicationExecutionIdentity, ApplicationEditionExecutionIdentity,
                                          RuntimeClosureProviderIdentity)):
            raise InvocationContractError("invalid provider identity")

    @property
    def provider_kind(self) -> str:
        return "selected_application" if isinstance(self.provider, ApplicationExecutionIdentity) else self.provider.kind

    @property
    def provider_application_id(self) -> str | None:
        return self.provider.application_id if isinstance(self.provider, (ApplicationExecutionIdentity, ApplicationEditionExecutionIdentity)) else None

    @property
    def provider_release_digest(self) -> str | None:
        return self.provider.release_digest if isinstance(self.provider, (ApplicationExecutionIdentity, ApplicationEditionExecutionIdentity)) else None


@dataclass(frozen=True, slots=True)
class InvocationControl:
    request_id: str
    idempotency_key: str | None
    deadline_at: float | None

    def __post_init__(self) -> None:
        _text(self.request_id, "request id", 200)
        _optional(self.idempotency_key, "idempotency key", 180)
        if self.deadline_at is not None:
            _timestamp(self.deadline_at, "deadline")


@dataclass(frozen=True, slots=True)
class LogicalOperationAddress:
    """Placement-independent operation; requested group may be unresolved."""

    group_id: str | None
    capability_ref: str
    operation_id: str
    requirement_ref: str | None = None
    partition_id: str | None = None

    def __post_init__(self) -> None:
        if self.group_id is not None:
            _text(self.group_id, "logical service group", 500)
        if not re.fullmatch(r"capability:[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}",
                            _text(self.capability_ref, "logical capability", 300)):
            raise InvocationContractError("invalid logical capability")
        if not re.fullmatch(r"[a-z][a-z0-9_.-]*", _text(self.operation_id, "logical operation", 200)):
            raise InvocationContractError("invalid logical operation")
        if self.requirement_ref is not None and not re.fullmatch(
            r"requirement:[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}",
            _text(self.requirement_ref, "logical requirement", 300),
        ):
            raise InvocationContractError("invalid logical requirement")
        if self.partition_id is not None and (
            not isinstance(self.partition_id, str) or not re.fullmatch(PARTITION_READ_ID_PATTERN, self.partition_id)
        ):
            raise InvocationContractError("invalid logical partition")

    @property
    def resource_ref(self) -> str | None:
        return f"partition:{self.partition_id}" if self.partition_id is not None else None

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        if self.partition_id is None:
            result.pop("partition_id")
        return result


@dataclass(frozen=True, slots=True)
class LogicalInvocationTarget:
    """Exact private logical/physical selection retained in the envelope.

    It is an observation at admission, never a transferable route grant. The
    actual executor re-observes it under the normal Application access fence.
    """

    address: LogicalOperationAddress
    binding_digest: str
    route_digest: str
    node_ref: str
    instance_id: str
    activation_id: str
    group_revision: int
    topology_generation: int
    runtime_generation: int
    group_resolution: str | None = None

    def __post_init__(self) -> None:
        if (not isinstance(self.address, LogicalOperationAddress) or self.address.group_id is None
                or self.address.requirement_ref is None):
            raise InvocationContractError("exact logical group and requirement required")
        if self.group_resolution is not None and self.group_resolution != "unique_binding":
            raise InvocationContractError("invalid logical group resolution")
        _digest(self.binding_digest, "logical binding")
        _digest(self.route_digest, "logical route")
        if (not _text(self.node_ref, "logical node", 500).startswith("node:")
                or len(self.node_ref) == len("node:")):
            raise InvocationContractError("invalid logical node")
        _text(self.instance_id, "logical instance", 500)
        _text(self.activation_id, "logical activation", 500)
        for name in ("group_revision", "topology_generation", "runtime_generation"):
            value = getattr(self, name)
            if value is None:
                raise InvocationContractError(f"missing logical {name}")
            _revision(value, name)

    def to_dict(self) -> dict[str, Any]:
        result = {"schema": LOGICAL_TARGET_SCHEMA, **asdict(self)}
        result["address"] = self.address.to_dict()
        if self.group_resolution is None:
            result.pop("group_resolution")
        return result

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "LogicalInvocationTarget":
        expected = {"schema", *[item.name for item in fields(cls) if item.name != "group_resolution"]}
        if isinstance(value, Mapping) and "group_resolution" in value:
            if value["group_resolution"] != "unique_binding":
                raise InvocationContractError("invalid logical group resolution")
            expected.add("group_resolution")
        document = _wire_fields(value, expected, "logical target")
        if document.pop("schema") != LOGICAL_TARGET_SCHEMA:
            raise InvocationContractError("invalid logical target schema")
        address = document["address"]
        address_fields = {"group_id", "capability_ref", "operation_id", "requirement_ref"}
        if isinstance(address, Mapping) and "partition_id" in address:
            if address["partition_id"] is None:
                raise InvocationContractError("invalid logical partition")
            address_fields.add("partition_id")
        document["address"] = LogicalOperationAddress(**_wire_fields(address, address_fields, "logical operation address"))
        return cls(**document)

    def projection(self) -> dict[str, Any]:
        # No physical node, lease, activation, grants or routing witness.
        return {**self.address.to_dict(), "binding_digest": self.binding_digest,
                **({"group_resolution": self.group_resolution} if self.group_resolution is not None else {})}


@dataclass(frozen=True, slots=True)
class InvocationEnvelope:
    """Canonical admitted identity, with no arguments or mutable dicts.

    Application admission belongs to the originating authority. An exact
    member target identifies the executor and still requires its own
    authenticated acceptance.
    """
    invocation_id: str
    root_invocation_id: str
    parent_invocation_id: str | None
    created_at: float
    principal: InvocationPrincipal
    application: ApplicationExecutionIdentity
    origin: InvocationOrigin
    effective_scope: ScopeRef
    permission_id: str
    app_capability: str
    decision_digest: str
    grant_ref: str | None
    approval_ref: str | None
    binding: ComponentBinding
    input_digest: str
    effect: str
    control: InvocationControl
    admitted_by: str
    grant_revision: int | None = None
    grant_set_digest: str | None = None
    logical_target: LogicalInvocationTarget | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.principal, InvocationPrincipal)
            or not isinstance(self.application, ApplicationExecutionIdentity)
            or not isinstance(self.origin, InvocationOrigin)
            or not isinstance(self.binding, ComponentBinding)
            or not isinstance(self.control, InvocationControl)
        ):
            raise InvocationContractError("typed invocation envelope fields required")
        for name in ("invocation_id", "root_invocation_id", "admitted_by", "permission_id", "app_capability", "effect"):
            _text(getattr(self, name), name)
        for name in ("parent_invocation_id", "grant_ref", "approval_ref"):
            _optional(getattr(self, name), name)
        if self.parent_invocation_id is None:
            if self.root_invocation_id != self.invocation_id:
                raise InvocationContractError("root identity mismatch")
        elif self.parent_invocation_id == self.invocation_id or self.root_invocation_id == self.invocation_id:
            raise InvocationContractError("invalid child identity")
        _timestamp(self.created_at, "admitted at")
        _digest(self.decision_digest, "decision")
        _digest(self.input_digest, "input")
        _revision(self.grant_revision, "grant")
        if self.grant_set_digest is not None:
            _digest(self.grant_set_digest, "grant set")
        if self.grant_ref is None or self.grant_revision is None or self.grant_set_digest is None:
            raise InvocationContractError("Application grant witness required")
        if not isinstance(self.effective_scope, ScopeRef) or self.effective_scope != ScopeRef(
            "webspace", self.application.webspace_id
        ):
            raise InvocationContractError("Application scope mismatch")
        if self.origin.webspace_id != self.application.webspace_id:
            raise InvocationContractError("origin scope mismatch")
        provider = self.binding.provider
        if isinstance(provider, RuntimeClosureProviderIdentity) and (
            provider.consumer_application_id != self.application.application_id
            or provider.consumer_release_digest != self.application.release_digest
            or provider.runtime_root_ref != self.application.runtime_root_ref
        ):
            raise InvocationContractError("dependency consumer authority mismatch")
        # Logical provider identity does not carry a caller's Workspace.
        # Historical scoped provider evidence remains decodable, but its
        # placement is likewise not the invoking Application's scope.
        if self.control.deadline_at is not None and self.control.deadline_at <= self.created_at:
            raise InvocationContractError("deadline precedes admission")
        if self.logical_target is not None and (
            not isinstance(self.logical_target, LogicalInvocationTarget)
            or provider.runtime_root_ref != self.application.runtime_root_ref
            or (self.application.runtime_root_ref != "workspace"
                and (self.logical_target.address.partition_id is None or self.effect.strip().lower() not in READ_ONLY_SIDE_EFFECTS))
        ):
            raise InvocationContractError("logical target/authority mismatch")
        if self.executor_node_ref != self.admitted_by and (
            not self.admitted_by.startswith("node:") or not self.admitted_by.removeprefix("node:").strip()
        ):
            raise InvocationContractError("member invocation requires a node admission authority")

    @property
    def executor_node_ref(self) -> str:
        return self.logical_target.node_ref if self.logical_target is not None else self.admitted_by

    @property
    def executor_runtime_root_ref(self) -> str:
        # A registered Member executor owns a Workspace slot. Its caller and
        # semantic binding retain their separate Application runtime scope.
        return "workspace" if self.executor_node_ref != self.admitted_by else self.binding.provider.runtime_root_ref

    def _admission_record(self) -> dict[str, str]:
        admission = {"admitted_by": self.admitted_by}
        if self.executor_node_ref != self.admitted_by:
            admission["executor_node_ref"] = self.executor_node_ref
        return admission

    def to_dict(self) -> dict[str, Any]:
        """Private evidence profile. Public consumers use projection()."""
        binding = asdict(self.binding)
        if (isinstance(self.binding.provider, ApplicationExecutionIdentity)
                and self.binding.provider.placement_generation is None):
            binding["provider"].pop("placement_generation")
        return {
            "schema": ENVELOPE_SCHEMA,
            "invocation_id": self.invocation_id,
            "root_invocation_id": self.root_invocation_id,
            "parent_invocation_id": self.parent_invocation_id,
            "created_at": self.created_at,
            "principal": asdict(self.principal),
            "authority": {
                "kind": "application", **self.application.to_dict(),
                "effective_scope": self.effective_scope.to_dict(),
                "permission_id": self.permission_id,
                "app_capability": self.app_capability,
                "decision_digest": self.decision_digest,
                "grant_ref": self.grant_ref,
                "grant_revision": self.grant_revision,
                "grant_set_digest": self.grant_set_digest,
                "approval_ref": self.approval_ref,
            },
            "origin": asdict(self.origin),
            "target": {"operation_ref": self.binding.entry_point, "input_digest": self.input_digest,
                       "effect": self.effect},
            "binding": binding,
            "control": asdict(self.control),
            "admission": self._admission_record(),
            **({"logical_target": self.logical_target.to_dict()} if self.logical_target is not None else {}),
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "InvocationEnvelope":
        """Strict private evidence decoding; never establishes admission."""
        expected = {
            "schema", "invocation_id", "root_invocation_id", "parent_invocation_id", "created_at",
            "principal", "authority", "origin", "target", "binding", "control", "admission",
        }
        if isinstance(value, Mapping) and "logical_target" in value:
            expected.add("logical_target")
        document = _wire_fields(value, expected, "envelope")
        if document["schema"] != ENVELOPE_SCHEMA:
            raise InvocationContractError("invalid envelope schema")
        try:
            principal = _dataclass_fields(document["principal"], InvocationPrincipal, "principal")
            for name in ("actor", "subject"):
                principal[name] = SubjectRef(**_dataclass_fields(principal[name], SubjectRef, name))
            application_keys = ApplicationExecutionIdentity._wire_keys(document["authority"])
            authority = _wire_fields(document["authority"], {
                "kind", *application_keys,
                "effective_scope", "permission_id", "app_capability", "decision_digest",
                "grant_ref", "grant_revision", "grant_set_digest", "approval_ref",
            }, "authority")
            if authority["kind"] != "application":
                raise InvocationContractError("unsupported invocation authority kind")
            app = ApplicationExecutionIdentity(**{
                name: authority[name] for name in application_keys
            })
            origin = InvocationOrigin(**_dataclass_fields(document["origin"], InvocationOrigin, "origin"))
            binding = _dataclass_fields(document["binding"], ComponentBinding, "binding")
            provider = binding["provider"]
            if isinstance(provider, Mapping) and provider.get("kind") == "runtime_closure":
                binding["provider"] = RuntimeClosureProviderIdentity(**_dataclass_fields(
                    provider, RuntimeClosureProviderIdentity, "closure provider",
                ))
            elif isinstance(provider, Mapping) and provider.get("kind") == "selected_application_edition":
                binding["provider"] = ApplicationEditionExecutionIdentity(**_dataclass_fields(
                    provider, ApplicationEditionExecutionIdentity, "selected edition provider",
                ))
            else:
                binding["provider"] = ApplicationExecutionIdentity(**_wire_fields(
                    provider, ApplicationExecutionIdentity._wire_keys(provider), "selected provider",
                ))
            bound = ComponentBinding(**binding)
            target = _wire_fields(document["target"], {"operation_ref", "input_digest", "effect"}, "target")
            if target["operation_ref"] != bound.entry_point:
                raise InvocationContractError("target/binding mismatch")
            admission_fields = {"admitted_by"}
            if isinstance(document["admission"], Mapping) and "executor_node_ref" in document["admission"]:
                admission_fields.add("executor_node_ref")
            admission = _wire_fields(document["admission"], admission_fields, "admission")
            envelope = cls(
                invocation_id=document["invocation_id"], root_invocation_id=document["root_invocation_id"],
                parent_invocation_id=document["parent_invocation_id"], created_at=document["created_at"],
                principal=InvocationPrincipal(**principal), application=app, origin=origin,
                effective_scope=ScopeRef(**_dataclass_fields(authority["effective_scope"], ScopeRef, "scope")),
                permission_id=authority["permission_id"], app_capability=authority["app_capability"],
                decision_digest=authority["decision_digest"], grant_ref=authority["grant_ref"],
                approval_ref=authority["approval_ref"], binding=bound, input_digest=target["input_digest"],
                effect=target["effect"], control=InvocationControl(**_dataclass_fields(
                    document["control"], InvocationControl, "control",
                )), admitted_by=admission["admitted_by"], grant_revision=authority["grant_revision"],
                grant_set_digest=authority["grant_set_digest"],
                logical_target=(LogicalInvocationTarget.from_mapping(document["logical_target"])
                                if "logical_target" in document else None),
            )
            if admission != envelope._admission_record():
                raise InvocationContractError("admission executor/route mismatch")
            return envelope
        except InvocationContractError:
            raise
        except (TypeError, ValueError, KeyError) as exc:
            raise InvocationContractError("invalid envelope identity") from exc

    @property
    def digest(self) -> str:
        return canonical_payload_digest(self.to_dict())

    def projection(self) -> dict[str, Any]:
        """Correlation only; no subject, grants, credential or runtime path."""
        return {
            "schema": PROJECTION_SCHEMA,
            "invocation_id": self.invocation_id,
            "root_invocation_id": self.root_invocation_id,
            "parent_invocation_id": self.parent_invocation_id,
            "application_id": self.application.application_id,
            "release_digest": self.application.release_digest,
            "component_ref": self.binding.component_ref,
            "package_digest": self.binding.package_digest,
            "webspace_id": self.origin.webspace_id,
            "scenario_id": self.origin.scenario_id,
            "modal_ref": self.origin.modal_ref,
            "materialization_generation": self.origin.materialization_generation,
            **({"logical_target": self.logical_target.projection()} if self.logical_target is not None else {}),
        }


@dataclass(frozen=True, slots=True)
class InvocationAttempt:
    """One executor attempt with distinct dispatch and acceptance evidence."""
    attempt_id: str
    invocation_id: str
    ordinal: int
    node_ref: str
    runtime_root_ref: str
    started_at: float
    accepted_at: float | None = None
    finished_at: float | None = None
    outcome: str = "started"
    failure_code: str | None = None
    result_digest: str | None = None
    dispatched_at: float | None = None
    member_link_ref: str | None = None

    def __post_init__(self) -> None:
        for name in ("attempt_id", "invocation_id", "node_ref", "runtime_root_ref"):
            _text(getattr(self, name), name)
        _revision(self.ordinal, "attempt ordinal")
        if self.ordinal is None:
            raise InvocationContractError("attempt ordinal required")
        _timestamp(self.started_at, "attempt start")
        for name in ("dispatched_at", "accepted_at", "finished_at"):
            value = getattr(self, name)
            if value is not None:
                _timestamp(value, name)
                if value < self.started_at:
                    raise InvocationContractError("attempt time ordering invalid")
        if self.dispatched_at is not None and any(
            value is not None and value < self.dispatched_at for value in (self.accepted_at, self.finished_at)
        ):
            raise InvocationContractError("attempt dispatch ordering invalid")
        if (self.dispatched_at is None) != (self.member_link_ref is None) or (
            self.member_link_ref is not None and (
                not isinstance(self.member_link_ref, str)
                or not re.fullmatch(r"member-link:[a-f0-9]{32}", self.member_link_ref)
            )
        ):
            raise InvocationContractError("invalid attempt member link identity")
        if self.accepted_at is not None and self.finished_at is not None and self.accepted_at > self.finished_at:
            raise InvocationContractError("attempt acceptance ordering invalid")
        if self.outcome not in {"started", "accepted", "completed", "failed", "cancelled", "outcome_unknown"}:
            raise InvocationContractError("invalid attempt outcome")
        if self.outcome in {"accepted", "completed"} and self.accepted_at is None:
            raise InvocationContractError("attempt acceptance required")
        if self.outcome == "outcome_unknown" and self.accepted_at is None and self.dispatched_at is None:
            raise InvocationContractError("unknown outcome requires dispatch or acceptance")
        if self.outcome == "started" and self.accepted_at is not None:
            raise InvocationContractError("started attempt cannot be accepted")
        if (self.finished_at is None) != (self.outcome in {"started", "accepted"}):
            raise InvocationContractError("attempt terminal time mismatch")
        _optional(self.failure_code, "failure code", 96)
        if self.failure_code is not None and self.failure_code not in FAILURE_CODES:
            raise InvocationContractError("invalid attempt failure class")
        if self.result_digest is not None:
            _digest(self.result_digest, "result")
        if self.outcome == "completed":
            if self.result_digest is None or self.failure_code is not None:
                raise InvocationContractError("completed attempt result witness required")
        elif self.result_digest is not None:
            raise InvocationContractError("noncompleted attempt cannot have a result digest")
        if self.outcome in {"failed", "cancelled", "outcome_unknown"} and self.failure_code is None:
            raise InvocationContractError("terminal attempt failure class required")
        if self.outcome in {"started", "accepted"} and self.failure_code is not None:
            raise InvocationContractError("nonterminal attempt cannot report failure")

    def to_dict(self) -> dict[str, Any]:
        result = {"schema": ATTEMPT_SCHEMA, **asdict(self)}
        if self.dispatched_at is None:
            result.pop("dispatched_at")
            result.pop("member_link_ref")
        return result

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "InvocationAttempt":
        delivery = {"dispatched_at", "member_link_ref"}
        expected = {"schema", *[item.name for item in fields(cls) if item.name not in delivery]}
        if isinstance(value, Mapping) and delivery.intersection(value):
            if any(value.get(field) is None for field in delivery):
                raise InvocationContractError("invalid attempt member dispatch")
            expected.update(delivery)
        document = _wire_fields(value, expected, "attempt")
        if document.pop("schema") != ATTEMPT_SCHEMA:
            raise InvocationContractError("invalid attempt schema")
        return cls(**document)

    def projection(self) -> dict[str, Any]:
        return {
            "schema": ATTEMPT_PROJECTION_SCHEMA, "attempt_id": self.attempt_id,
            "invocation_id": self.invocation_id, "ordinal": self.ordinal,
            "accepted": self.accepted_at is not None, "outcome": self.outcome,
            "failure_code": self.failure_code, "result_digest": self.result_digest,
        }
