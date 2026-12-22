"""Adapt the existing Root MCP capability admission to RegistryReadPort.

The context is installed by the trusted tool dispatcher *after* its ordinary
policy decision. Nothing in a tool's arguments can create this context. Root
credentials retain their external principal identity; in particular, an MCP
owner credential is not silently reinterpreted as a Personalization user.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import sqlite3
import threading
from typing import Any, Iterator

from adaos.domain.application_access import canonical_payload_digest
from adaos.domain.personalization_access import ActorContext, ScopeRef, SubjectRef
from adaos.ports.resource_registry import (
    DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS,
    DEFAULT_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_PAGE_ITEMS,
    RegistryCursorCodec,
    RegistryPolicyObservation,
    RegistryReadPort,
)
from adaos.services.applications.registry_read import (
    DEVELOPMENT_CBS_CAPABILITY, DEVELOPMENT_CBS_TOOL, OWNER_DEVELOPMENT_CBS, ApplicationRegistryReadProvider,
)
from adaos.services.applications.node_availability import NODE_AVAILABILITY_CAPABILITY, NODE_AVAILABILITY_TOOL

from .model import RootMcpToolContract, RootMcpToolError
from .policy import RootMcpPolicyDecision, evaluate_tool_access, has_capability
from .hosted_application_registry import HOSTED_REGISTRY_AUTH


@dataclass(frozen=True, slots=True)
class _Ingress:
    contract: RootMcpToolContract
    actor_ref: str
    auth_method: str
    actor: ActorContext
    arguments: dict[str, Any]
    scope: dict[str, Any]
    auth: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RegistryReaderBinding:
    provider: RegistryReadPort[dict[str, Any]]
    actor: ActorContext
    scope: ScopeRef


_INGRESS: ContextVar[_Ingress | None] = ContextVar("root_mcp_resource_registry_ingress", default=None)
_SUBNET_REPOSITORY_LOCK = threading.RLock()
_SUBNET_REPOSITORY_SQL: Any = None
_SUBNET_REPOSITORY: Any = None


def _subnet_node_repo(sql: Any) -> Any:
    """Initialize the existing owner once per active authority SQL handle."""
    global _SUBNET_REPOSITORY_SQL, _SUBNET_REPOSITORY
    from adaos.services.registry.subnet_repo import SubnetRepo

    with _SUBNET_REPOSITORY_LOCK:
        if _SUBNET_REPOSITORY_SQL is sql and _SUBNET_REPOSITORY is not None:
            return _SUBNET_REPOSITORY
        repository = SubnetRepo(sql)
        _SUBNET_REPOSITORY_SQL = sql
        _SUBNET_REPOSITORY = repository
        return repository


def _verified_principal(
    actor: str,
    method: str,
    auth: Mapping[str, Any],
    *,
    required_capability: str | None = None,
) -> ActorContext | None:
    """Map identities supplied by verified Root ingress or the local Core bridge."""
    if str(auth.get("actor") or "") != actor or str(auth.get("method") or "") != method:
        return None
    if method == "owner_token":
        identity = str(auth.get("owner_id") or "")
        valid = bool(identity and actor == f"owner:{identity}")
    elif method == "mcp_access_token":
        identity = str(auth.get("access_token_id") or "")
        valid = bool(auth.get("verified") is True and identity and actor == f"mcp_access_token:{identity}")
    elif method == "mcp_session_lease":
        identity = str(auth.get("mcp_session_id") or "")
        valid = bool(auth.get("verified") is True and identity and actor == f"mcp_session_lease:{identity}")
    elif method == HOSTED_REGISTRY_AUTH:
        session_id, zone = str(auth.get("mcp_session_id") or ""), str(auth.get("zone") or "")
        identity = f"{zone}:{session_id}"
        valid = bool(auth.get("verified") is True and zone and session_id and actor == f"mcp_session_lease:{identity}")
    elif method == "bearer":
        identity = "root"
        valid = auth.get("verified") is True and actor == "bearer:root"
    elif method == "root_token":
        # Core's token-protected local control bridge builds this context after
        # its request-authentication dependency and derives grants from the
        # allowlist or a named local profile. Do not turn the caller-supplied
        # ``skill:...`` label into a principal; bind the read to the local
        # service authority and exact capability instead.
        identity = _subnet_id(auth.get("subnet_id"))
        grants = auth.get("capabilities")
        valid = bool(
            auth.get("local_control_authenticated") is True
            and identity
            and auth.get("grant_source")
            in {"local_owner_tool_allowlist", "local_capability_profile"}
            and required_capability
            and has_capability(grants, required_capability)
        )
        if valid:
            principal = canonical_payload_digest(
                {"issuer": "core-local-root-mcp", "subnet_id": identity}
            ).split(":", 1)[-1]
            return ActorContext(
                actor=SubjectRef("service", "root_mcp_local_" + principal[:24]),
                service=SubjectRef("service", "root-mcp"),
            )
    else:
        return None
    if not valid:
        return None
    principal = canonical_payload_digest({"issuer": "root-mcp", "method": method, "identity": identity}).split(":", 1)[-1]
    return ActorContext(actor=SubjectRef("external", "root-mcp." + principal),
                        service=SubjectRef("service", "root-mcp"))


def _registry_provider(contract: RootMcpToolContract, arguments: Mapping[str, Any]) -> str | None:
    """Bind an existing read contract to exactly its capability and owner."""
    provider = str((contract.metadata or {}).get("registry_provider") or "")
    if (provider == "applications" and contract.id == NODE_AVAILABILITY_TOOL
            and contract.required_capability == NODE_AVAILABILITY_CAPABILITY):
        return provider
    if (provider == "applications" and contract.id == DEVELOPMENT_CBS_TOOL
            and contract.required_capability == DEVELOPMENT_CBS_CAPABILITY):
        return provider
    if provider == "applications" and contract.required_capability == "applications.read" and (
        contract.id in {"applications.changes", "applications.observe_federated_release", "applications.observe_cbs",
                        "applications.list_cbs_requirements", "applications.list_cbs_requirement_contracts",
                        "applications.list_package_impact",
                        "applications.list_cbs_dependency_impact", "applications.observe_tool_interface"}
        or (contract.id == "applications.list" and arguments.get("view", "summary") == "summary")
        or (contract.id == "applications.show" and arguments.get("view") == "summary")
    ):
        return provider
    if provider == "subnet_nodes" and contract.required_capability == "subnet.nodes.read" and contract.id in {
        "subnet.nodes.list", "subnet.nodes.show", "subnet.nodes.changes",
    }:
        return provider
    return None


@contextmanager
def verified_registry_ingress(
    contract: RootMcpToolContract, decision: RootMcpPolicyDecision, *,
    actor: str, auth_method: str, arguments: Mapping[str, Any],
    scope: Mapping[str, Any], auth_context: Mapping[str, Any] | None,
) -> Iterator[None]:
    bound = None
    if _registry_provider(contract, arguments) is not None and decision.allowed:
        auth = dict(auth_context or {})
        principal = _verified_principal(
            actor,
            auth_method,
            auth,
            required_capability=contract.required_capability,
        )
        if principal is not None:
            bound = _Ingress(contract, actor, auth_method, principal,
                             {k: v for k, v in arguments.items() if k != "_mcp_context"}, dict(scope), auth)
    marker = _INGRESS.set(bound)
    try:
        yield
    finally:
        _INGRESS.reset(marker)


@contextmanager
def verified_application_registry_ingress(
    contract: RootMcpToolContract, decision: RootMcpPolicyDecision, *,
    actor: str, auth_method: str, arguments: Mapping[str, Any],
    scope: Mapping[str, Any], auth_context: Mapping[str, Any] | None,
) -> Iterator[None]:
    """Compatibility name for the original Application registry ingress."""
    with verified_registry_ingress(
        contract, decision, actor=actor, auth_method=auth_method,
        arguments=arguments, scope=scope, auth_context=auth_context,
    ):
        yield


def _active_record(record: Mapping[str, Any] | None) -> bool:
    if record is None or str(record.get("status") or "").lower() != "active":
        return False
    try:
        expires = datetime.fromisoformat(str(record.get("expires_at") or ""))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    return expires > datetime.now(timezone.utc)


def _current_auth(ingress: _Ingress) -> dict[str, Any] | None:
    """Observe the existing issued credential owner, without retaining secrets."""
    auth = dict(ingress.auth)
    if ingress.auth_method == HOSTED_REGISTRY_AUTH:
        from .hosted_application_registry import current_hosted_registry_authorization

        return current_hosted_registry_authorization(
            actor=ingress.actor_ref, tool_id=ingress.contract.id, scope=ingress.scope, arguments=ingress.arguments,
        )
    if ingress.auth_method == "mcp_access_token":
        from .tokens import get_access_token_record

        record = get_access_token_record(str(auth["access_token_id"]))
        identity = "token_id"
        expected = auth["access_token_id"]
    elif ingress.auth_method == "mcp_session_lease":
        from .sessions import get_mcp_session_lease_record

        record = get_mcp_session_lease_record(str(auth["mcp_session_id"]))
        identity = "session_id"
        expected = auth["mcp_session_id"]
    else:
        # Owner/static bearer authentication is repeated at actual Root
        # ingress on every request. No raw credential is retained here.
        return auth
    if not _active_record(record) or record.get(identity) != expected:
        return None
    grants = list(record.get("capabilities") or ())
    # An empty or changed issued grant must not fall through to the broad
    # legacy default-capability compatibility rule.
    required_capability = str(ingress.contract.required_capability or "").strip()
    if not required_capability or not has_capability(grants, required_capability):
        return None
    auth.update(capabilities=grants, subnet_id=record.get("subnet_id"), zone=record.get("zone"),
                audience=record.get("audience"), allowed_target_ids=list(record.get("target_ids") or ()))
    return auth


def _subnet_id(value: Any) -> str:
    return str(value or "").strip().removeprefix("subnet:")


def _bounded_registry_limit(
    arguments: Mapping[str, Any], *, default: int, maximum: int,
) -> int:
    limit = arguments.get("limit", default)
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise RootMcpToolError(
            "invalid_request",
            f"limit must be an integer from 1 through {maximum}.",
        )
    return limit


def registry_change_batch_limit(arguments: Mapping[str, Any]) -> int:
    """Validate the common MCP change-batch limit, including its default."""
    return _bounded_registry_limit(
        arguments,
        default=DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS,
        maximum=MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    )


def registry_page_limit(arguments: Mapping[str, Any]) -> int:
    """Validate the common cut-bound MCP page limit, including its default."""
    return _bounded_registry_limit(
        arguments,
        default=DEFAULT_REGISTRY_PAGE_ITEMS,
        maximum=MAX_REGISTRY_PAGE_ITEMS,
    )


def _root_mcp_registry_scope_matches(
    ingress: _Ingress,
    expected_scope: ScopeRef,
    *,
    require_explicit_subnet: bool,
) -> bool:
    if expected_scope.kind != "subnet":
        return False
    observed = tuple(
        value for value in (
            _subnet_id(ingress.scope.get("subnet_id")),
            _subnet_id(ingress.auth.get("subnet_id")),
        ) if value
    )
    return (bool(observed) or not require_explicit_subnet) and all(
        value == expected_scope.id for value in observed
    )


def _root_mcp_registry_policy(
    ingress: _Ingress,
    actor: ActorContext,
    requested_scope: ScopeRef,
    expected_scope: ScopeRef,
    *,
    require_explicit_subnet: bool,
) -> RegistryPolicyObservation:
    if (
        not _root_mcp_registry_scope_matches(
            ingress, expected_scope, require_explicit_subnet=require_explicit_subnet,
        )
        or _INGRESS.get() is not ingress
        or actor != ingress.actor
        or requested_scope != expected_scope
    ):
        return RegistryPolicyObservation(False)
    auth = _current_auth(ingress)
    if auth is None or _subnet_id(auth.get("subnet_id")) not in ("", expected_scope.id):
        return RegistryPolicyObservation(False)
    # Managed target scopes and physical MemberLink node identities belong to
    # different owners. This profile requires a subnet-wide operator grant.
    development_cbs = ingress.contract.id == DEVELOPMENT_CBS_TOOL
    if development_cbs and ingress.scope.get("target_id") not in (None, f"hub:{expected_scope.id}"):
        return RegistryPolicyObservation(False)
    if ingress.contract.id in {NODE_AVAILABILITY_TOOL, DEVELOPMENT_CBS_TOOL} and auth.get("allowed_target_ids"):
        if ingress.auth_method != "root_token" or set(auth["allowed_target_ids"]) != {f"hub:{expected_scope.id}"}:
            return RegistryPolicyObservation(False)
    scoped_zone = str(ingress.scope.get("zone") or "")
    auth_zone = str(auth.get("zone") or "")
    if scoped_zone and auth_zone and scoped_zone != auth_zone:
        return RegistryPolicyObservation(False)
    decision = evaluate_tool_access(
        ingress.contract,
        arguments=ingress.arguments,
        actor=ingress.actor_ref,
        auth_method=ingress.auth_method,
        scope=ingress.scope,
        auth_context=auth,
    )
    if not decision.allowed:
        return RegistryPolicyObservation(False)
    visibility = canonical_payload_digest({
        "actor": ingress.actor.to_dict(), "scope": expected_scope.to_dict(),
        "request_scope": ingress.scope, "method": ingress.auth_method,
        "grant_source": decision.grant_source,
        "capabilities": sorted(decision.granted_capabilities),
        "subnet": auth.get("subnet_id"), "zone": auth.get("zone"),
        "audience": auth.get("audience"), "targets": sorted(auth.get("allowed_target_ids") or ()),
    })
    return RegistryPolicyObservation(True, f"{OWNER_DEVELOPMENT_CBS}:{visibility}" if development_cbs else visibility)


def current_application_registry_reader() -> RegistryReaderBinding | None:
    """Return a local provider only for an actual verified Root MCP ingress."""
    ingress = _INGRESS.get()
    if ingress is None or _registry_provider(ingress.contract, ingress.arguments) != "applications":
        return None
    from adaos.sdk.applications import _local_subnet_ref
    from adaos.sdk.core.errors import SdkRuntimeNotInitialized
    from adaos.services.agent_context import get_ctx
    from adaos.services.applications.node_availability import (
        NodeAvailabilityAddress, NodeAvailabilityUnavailable, observe_node_application_availability,
    )
    from .opaque_cursor import decode_opaque_cursor, decode_opaque_cursor_position, encode_opaque_cursor

    try:
        local_id = _subnet_id(_local_subnet_ref())
        scope = ScopeRef("subnet", local_id)
    except (SdkRuntimeNotInitialized, ValueError):
        return None
    node_availability = ingress.contract.id == NODE_AVAILABILITY_TOOL
    # This slice serves the local authority only. A remote/global Root
    # compatibility scope is not silently interpreted as that authority.
    def authorize(actor: ActorContext, requested_scope: ScopeRef) -> RegistryPolicyObservation:
        return _root_mcp_registry_policy(
            ingress, actor, requested_scope, scope,
            require_explicit_subnet=(ingress.auth_method == HOSTED_REGISTRY_AUTH
                                     or ingress.contract.id in {NODE_AVAILABILITY_TOOL, DEVELOPMENT_CBS_TOOL}),
        )

    def observe_node(resource_ref: str):
        from pathlib import Path
        from adaos.services.application_registry_projection import ApplicationRegistryProjection
        from adaos.services.applications.federated_node_availability import observe_signed_node_availability
        from adaos.services.applications.trusted_metadata import TrustedMetadataError

        address = NodeAvailabilityAddress(
            application_id=ingress.arguments.get("application_id"),
            node_id=ingress.arguments.get("node_id"),
            metadata_root_key_id=ingress.arguments.get("metadata_root_key_id"),
        )
        if address.resource_ref != resource_ref:
            raise NodeAvailabilityUnavailable("application_availability_scope_mismatch")
        context = get_ctx()
        owner = getattr(context, "authority_context", None) or context
        if address.metadata_root_key_id is not None:
            federation = ApplicationRegistryProjection(Path(owner.paths.state_dir())).federation
            try:
                remote = observe_signed_node_availability(federation, address.metadata_root_key_id, address)
                return remote.fact, remote.root_digest
            except TrustedMetadataError as exc:
                raise NodeAvailabilityUnavailable("signed_node_availability_trust_unavailable") from exc
        fact = observe_node_application_availability(owner, address.application_id, address.node_id)
        if (fact.application_id, fact.subnet_id, fact.node_id) != (address.application_id, scope.id, address.node_id):
            raise NodeAvailabilityUnavailable("application_availability_reply_mismatch")
        return fact, None

    provider = ApplicationRegistryReadProvider(
        authority_ref=f"subnet:{local_id}", authorize=authorize,
        cursor_codec=RegistryCursorCodec(encode_opaque_cursor, decode_opaque_cursor, decode_opaque_cursor_position),
        read_node_availability=observe_node if node_availability else None,
    )
    return RegistryReaderBinding(provider, ingress.actor, scope)


def current_subnet_node_registry_reader() -> RegistryReaderBinding | None:
    """Bind the stable node descriptor provider to a verified local MCP scope.

    This is deliberately separate from the richer SubnetDirectory inventory:
    only the durable descriptor owner is read, and a request or credential
    must name the local subnet explicitly.
    """
    ingress = _INGRESS.get()
    if ingress is None or _registry_provider(ingress.contract, ingress.arguments) != "subnet_nodes":
        return None

    from adaos.services.agent_context import get_ctx
    from .opaque_cursor import decode_opaque_cursor, decode_opaque_cursor_position, encode_opaque_cursor

    try:
        context = get_ctx()
        owner = getattr(context, "authority_context", None) or context
        config = owner.config
        subnet_value = getattr(config, "subnet_id_value", getattr(config, "subnet_id", ""))
        local_id = _subnet_id(subnet_value)
        if not local_id:
            return None
        scope = ScopeRef("subnet", local_id)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return None

    if not _root_mcp_registry_scope_matches(ingress, scope, require_explicit_subnet=True):
        from .model import RootMcpToolError

        raise RootMcpToolError("forbidden", "A matching explicit local subnet scope is required.")
    try:
        repo = _subnet_node_repo(owner.sql)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        from .model import RootMcpToolError

        raise RootMcpToolError(
            "subnet_node_registry_unavailable",
            "Subnet node descriptor owner is unavailable.",
        ) from exc

    def authorize(actor: ActorContext, requested_scope: ScopeRef) -> RegistryPolicyObservation:
        return _root_mcp_registry_policy(
            ingress, actor, requested_scope, scope, require_explicit_subnet=True,
        )

    from adaos.services.registry.subnet_node_registry_read import SubnetNodeRegistryReadProvider

    provider = SubnetNodeRegistryReadProvider(
        repo=repo,
        subnet_id=local_id,
        authorize=authorize,
        cursor_codec=RegistryCursorCodec(
            encode_opaque_cursor, decode_opaque_cursor, decode_opaque_cursor_position,
        ),
    )
    return RegistryReaderBinding(provider, ingress.actor, scope)
