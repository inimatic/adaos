"""One exact, read-only Application availability observation at its node."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import time
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from adaos.domain.application import RuntimeSelectionSource
from adaos.domain.node_identity import node_identity_token


NODE_AVAILABILITY_METHOD = "applications.node_availability.observe"
NODE_AVAILABILITY_SCHEMA = "adaos.application.node_availability.v1"
NODE_AVAILABILITY_RESOURCE_KIND = "application.node-availability"
NODE_AVAILABILITY_CAPABILITY = "applications.availability.read"
NODE_AVAILABILITY_TOOL = "applications.observe_node_availability"
_LIFETIME_SECONDS = 30
_CALL_TIMEOUT_SECONDS = 5

ApplicationAddressId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,127}$")]
NodeAddressId = Annotated[str, Field(min_length=1, max_length=300, pattern=r"^[A-Za-z0-9_.:@-]+$")]
SubnetAddressId = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")]
_ReleaseDigest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class NodeAvailabilityUnavailable(RuntimeError):
    pass


class NodeAvailabilityAddress(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    application_id: ApplicationAddressId
    node_id: NodeAddressId

    @property
    def resource_ref(self) -> str:
        return f"{NODE_AVAILABILITY_RESOURCE_KIND}:{self.application_id}@{node_identity_token(self.node_id)}"

    @classmethod
    def from_resource_ref(cls, value: str) -> NodeAvailabilityAddress:
        kind, _, identity = value.partition(":")
        application_id, _, node_id = identity.partition("@")
        address = cls(application_id=application_id, node_id=node_id)
        if kind != NODE_AVAILABILITY_RESOURCE_KIND or address.resource_ref != value:
            raise ValueError("invalid_application_node_address")
        return address


class NodeAvailabilityRequest(NodeAvailabilityAddress):
    subnet_id: SubnetAddressId
    issuer_node_id: NodeAddressId
    challenge: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class _InstalledRelease(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    release_digest: _ReleaseDigest
    status: Literal["planned", "installing", "active", "updating", "degraded", "removing", "removed", "failed", "unknown"]
    revision: Annotated[int, Field(ge=1)]


class _SelectedEdition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    release_digest: _ReleaseDigest
    source: RuntimeSelectionSource
    revision: Annotated[int, Field(ge=1)]


class _DeclaredDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    release_digest: _ReleaseDigest
    skills: Annotated[int, Field(ge=0)]
    scenarios: Annotated[int, Field(ge=0)]
    schema_locks: Annotated[int, Field(ge=0)]


class NodeAvailabilityFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)

    schema_id: Literal[NODE_AVAILABILITY_SCHEMA] = Field(default=NODE_AVAILABILITY_SCHEMA, alias="schema")
    application_id: ApplicationAddressId
    subnet_id: SubnetAddressId
    node_id: NodeAddressId
    observed_at: float
    expires_at: float
    installed: _InstalledRelease | None
    selected: _SelectedEdition | None
    admission: Literal["not_selected", "admitted", "expiring", "expired", "unavailable"]
    declared_delivery: _DeclaredDelivery | None


def node_availability_fact_schema() -> dict:
    schema = NodeAvailabilityFact.model_json_schema(mode="serialization")
    definitions = schema.pop("$defs")
    for field in ("installed", "selected", "declared_delivery"):
        variants = schema["properties"][field]["anyOf"]
        variants[0] = definitions[variants[0]["$ref"].rsplit("/", 1)[-1]]
    schema["required"].append("schema")
    return schema


def _read_local_fact(ctx, request: NodeAvailabilityRequest) -> NodeAvailabilityFact:
    from .lifecycle import observe_runtime_admission
    from .store import ApplicationStore

    state = Path(ctx.paths.state_dir())
    store = ApplicationStore(state)

    def observe():
        try:
            installation = store.get_installation(request.application_id)
        except FileNotFoundError:
            installation = None
        channel = store.observe_application_runtime_channel(request.application_id, require_addressed=True)
        if channel.transition_pending:
            raise NodeAvailabilityUnavailable("application_edition_changing")
        return installation, channel.snapshot.selected_edition

    try:
        installation, edition = observe()
        installed = (_InstalledRelease(release_digest=installation.installed_release_digest, status=installation.status,
                                       revision=installation.revision)
                     if installation is not None else None)
        selected = (_SelectedEdition(release_digest=edition.release_digest, source=edition.source, revision=edition.revision)
                    if edition is not None else None)
        declared_delivery = None
        delivery_address = selected or installed
        if delivery_address is not None:
            release, _ = store._verified_release_record(request.application_id, delivery_address.release_digest)
            components = release.project_release.components
            declared_delivery = _DeclaredDelivery(
                release_digest=release.release_digest,
                skills=sum(item.kind == "skill" for item in components),
                scenarios=sum(item.kind == "scenario" for item in components),
                schema_locks=len(release.project_release.schema_locks),
            )
        observed_at = time.time()
        admission = observe_runtime_admission(
            state, edition, store=store, installation=installation, transition_pending=False,
            now=datetime.fromtimestamp(observed_at, tz=timezone.utc),
        )
        # A concurrent placement-only change is irrelevant to this node fact.
        if observe() != (installation, edition):
            raise NodeAvailabilityUnavailable("application_edition_changing")
        expires_at = observed_at + _LIFETIME_SECONDS
        if admission.get("admission") in {"admitted", "expiring"} and admission.get("expires_at"):
            trial_expiry = datetime.fromisoformat(admission["expires_at"].replace("Z", "+00:00"))
            expires_at = min(expires_at, trial_expiry.timestamp())
        return NodeAvailabilityFact(
            application_id=request.application_id, subnet_id=request.subnet_id, node_id=request.node_id,
            observed_at=observed_at, expires_at=expires_at, installed=installed, selected=selected,
            admission=admission["admission"], declared_delivery=declared_delivery,
        )
    except NodeAvailabilityUnavailable:
        raise
    except (OSError, sqlite3.Error, RuntimeError, TypeError, ValueError, KeyError) as exc:
        raise NodeAvailabilityUnavailable("application_node_fact_unavailable") from exc


def observe_application_availability_for_hub(ctx, params, *, authenticated_issuer_node_id: str) -> dict:
    request = NodeAvailabilityRequest.model_validate(params)
    config = ctx.config
    if (config.role != "member" or request.subnet_id != config.subnet_id
            or request.node_id != node_identity_token(config.node_id)
            or request.issuer_node_id != node_identity_token(authenticated_issuer_node_id)):
        raise PermissionError("application_availability_scope_mismatch")
    fact = _read_local_fact(ctx, request)
    return {"challenge": request.challenge, "fact": fact.model_dump(by_alias=True)}


def _validate_member_fact(result, request: NodeAvailabilityRequest) -> NodeAvailabilityFact:
    if (not isinstance(result, dict) or set(result) != {"challenge", "fact"}
            or result["challenge"] != request.challenge or not isinstance(result["fact"], dict)
            or result["fact"].get("schema") != NODE_AVAILABILITY_SCHEMA):
        raise NodeAvailabilityUnavailable("application_availability_reply_mismatch")
    try:
        fact = NodeAvailabilityFact.model_validate(result["fact"])
    except ValidationError as exc:
        raise NodeAvailabilityUnavailable("application_availability_reply_invalid") from exc
    now = time.time()
    if (fact.application_id, fact.subnet_id, fact.node_id) != (request.application_id, request.subnet_id, request.node_id):
        raise NodeAvailabilityUnavailable("application_availability_reply_mismatch")
    if not (fact.observed_at <= now + _CALL_TIMEOUT_SECONDS and now < fact.expires_at
            and fact.observed_at < fact.expires_at <= fact.observed_at + _LIFETIME_SECONDS):
        raise NodeAvailabilityUnavailable("application_availability_reply_stale")
    delivery = fact.selected or fact.installed
    if ((delivery is None) != (fact.declared_delivery is None)
            or (delivery is not None and delivery.release_digest != fact.declared_delivery.release_digest)
            or (fact.selected is None) != (fact.admission == "not_selected")):
        raise NodeAvailabilityUnavailable("application_availability_reply_invalid")
    return fact


def observe_node_application_availability(ctx, application_id: str, node_id: str | None = None) -> NodeAvailabilityFact:
    """Use local owners or the addressed authenticated MemberLink."""
    from adaos.services.agent_context import use_ctx
    from adaos.services.subnet.link_manager import get_hub_link_manager
    from adaos.services.subnet.rpc_errors import RemoteMemberRpcError

    config = ctx.config
    local_node = node_identity_token(config.node_id)
    target_node = local_node if node_id is None else node_identity_token(node_id)
    request = NodeAvailabilityRequest(
        application_id=application_id, subnet_id=config.subnet_id, node_id=target_node,
        issuer_node_id=local_node, challenge=uuid4().hex,
    )
    if target_node == local_node:
        return _read_local_fact(ctx, request)
    if config.role != "hub":
        raise NodeAvailabilityUnavailable("application_availability_hub_required")
    try:
        links = get_hub_link_manager()
        ref = links.application_execution_link_ref(target_node)
        if ref is None:
            raise NodeAvailabilityUnavailable("application_availability_member_unavailable")
        with use_ctx(ctx):
            result = links.rpc_call_sync(
                target_node, method=NODE_AVAILABILITY_METHOD, params=request.model_dump(),
                timeout=_CALL_TIMEOUT_SECONDS, end_to_end_timeout=True, expected_link_ref=ref,
            )
    except NodeAvailabilityUnavailable:
        raise
    except RemoteMemberRpcError as exc:
        reason = ("application_availability_member_unsupported" if exc.code == "unknown_method"
                  else "application_availability_member_unavailable")
        raise NodeAvailabilityUnavailable(reason) from exc
    except (ConnectionError, OSError, TimeoutError, RuntimeError) as exc:
        raise NodeAvailabilityUnavailable("application_availability_member_unavailable") from exc
    return _validate_member_fact(result, request)
