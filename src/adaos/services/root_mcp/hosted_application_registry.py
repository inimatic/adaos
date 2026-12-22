"""Use the hosted Root lease owner for an exact, local Application registry read."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from adaos.services.root.client import RootHttpClient, RootHttpError
from adaos.services.zone_hosts import canonical_zone_id

from .model import RootMcpResponseEnvelope, RootMcpToolContract, RootMcpToolError


HOSTED_REGISTRY_AUTH = "hosted_root_mcp_session"
HOSTED_REGISTRY_CAPABILITY = "applications.read"
HOSTED_REGISTRY_PROFILE = "ApplicationsCatalogReader"
HOSTED_REGISTRY_TOOLS = frozenset({
    "applications.observe_tool_interface",
    "applications.list_cbs_requirements",
    "applications.list_cbs_requirement_contracts",
    "applications.list_cbs_dependency_impact",
    "applications.list_package_impact",
})


class HostedRegistryRead(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_: Literal["adaos.root.mcp.registry_read.v1"] = Field(alias="schema")
    session_id: str = Field(pattern=r"^mcp_sess_[a-z0-9]{16}$")
    tool_id: str
    arguments: dict[str, Any]
    target_id: str
    subnet_id: str
    zone: str
    audience: str = Field(min_length=1, max_length=128)
    capability_profile: Literal["ApplicationsCatalogReader"]

    @property
    def actor_ref(self) -> str:
        return f"mcp_session_lease:{self.zone}:{self.session_id}"

    def scope(self) -> dict[str, Any]:
        return {"source": "root_hosted_registry", "target_id": self.target_id,
                "subnet_id": self.subnet_id, "zone": self.zone}

    def authorization(self) -> dict[str, Any]:
        return {"actor": self.actor_ref, "method": HOSTED_REGISTRY_AUTH, "verified": True,
                "mcp_session_id": self.session_id, "capabilities": [HOSTED_REGISTRY_CAPABILITY],
                "grant_source": "hosted_root_session_lease", "allowed_target_ids": [self.target_id],
                "subnet_id": self.subnet_id, "zone": self.zone, "audience": self.audience}


@dataclass(frozen=True, slots=True)
class _CurrentRead:
    client: RootHttpClient
    ticket: str
    read: HostedRegistryRead


_CURRENT_READ: ContextVar[_CurrentRead | None] = ContextVar("hosted_application_registry_read", default=None)


def _resolve(client: RootHttpClient, ticket: str) -> HostedRegistryRead:
    try:
        return HostedRegistryRead.model_validate(client.resolve_mcp_registry_read(ticket))
    except RootHttpError as exc:
        if exc.status_code in {401, 403, 410}:
            raise RootMcpToolError("forbidden", "The hosted registry read is no longer admitted.") from exc
        raise RootMcpToolError("authority_unavailable", "The hosted registry lease owner is unavailable.") from exc
    except ValidationError as exc:
        raise RootMcpToolError("authority_unavailable", "The hosted registry lease observation is invalid.") from exc
    except OSError as exc:
        raise RootMcpToolError("authority_unavailable", "The Hub registry lease credentials are unavailable.") from exc


def current_hosted_registry_authorization(
    *, actor: str, tool_id: str, scope: dict[str, Any], arguments: dict[str, Any],
) -> dict[str, Any] | None:
    bound = _CURRENT_READ.get()
    if (bound is None or bound.read.actor_ref != actor or bound.read.scope() != scope
            or bound.read.tool_id != tool_id or bound.read.arguments != arguments):
        return None
    current = _resolve(bound.client, bound.ticket)
    return current.authorization() if current == bound.read else None


def _read_contract(tool_id: str) -> RootMcpToolContract:
    from .service import get_tool_contract

    contract = get_tool_contract(tool_id)
    if (contract is None or contract.side_effects != "none" or contract.required_capability != HOSTED_REGISTRY_CAPABILITY
            or contract.metadata.get("registry_provider") != "applications"):
        raise RootMcpToolError("authority_unavailable", "The Hub registry read contract is unavailable.")
    return contract


def hosted_registry_contracts() -> list[dict[str, Any]]:
    contracts = []
    for tool_id in sorted(HOSTED_REGISTRY_TOOLS):
        contract = _read_contract(tool_id)
        contracts.append({"name": tool_id, "title": contract.title, "description": contract.summary,
                          "inputSchema": contract.input_schema,
                          "outputSchema": contract.output_schema["properties"]["result"],
                          "requiredCapabilities": [HOSTED_REGISTRY_CAPABILITY]})
    return contracts


def invoke_hosted_application_registry_read(context: Any, ticket: str) -> RootMcpResponseEnvelope:
    """Resolve the Root-owned call and use the registered MCP handler."""
    from .service import invoke_tool

    config = context.config
    local_subnet = str(getattr(config, "subnet_id_value", getattr(config, "subnet_id", "")) or "")
    zone = canonical_zone_id(str(getattr(config, "zone_id", "") or ""))
    if getattr(config, "role", None) != "hub" or not local_subnet or not zone:
        raise RootMcpToolError("authority_unavailable", "A zoned Hub authority is required for this registry read.")
    client = RootHttpClient.from_hub_config(config)
    try:
        url = urlsplit(client.base_url) if client is not None else None
    except ValueError as exc:
        raise RootMcpToolError("authority_unavailable", "The configured hosted registry lease route is invalid.") from exc
    if (client is None or not client.cert or client.verify is False or url is None
            or url.scheme != "https" or not url.hostname or url.username is not None):
        raise RootMcpToolError("authority_unavailable", "The Hub has no verified hosted registry lease route.")
    read = _resolve(client, ticket)
    if (read.subnet_id != local_subnet or read.target_id != f"hub:{local_subnet}" or read.zone != zone
            or read.tool_id not in HOSTED_REGISTRY_TOOLS):
        raise RootMcpToolError("forbidden", "The hosted registry read is outside the Hub scope.")
    contract = _read_contract(read.tool_id)
    if not Draft202012Validator(contract.input_schema).is_valid(read.arguments):
        raise RootMcpToolError("invalid_request", "The hosted registry read requires a valid exact contract address.")

    marker = _CURRENT_READ.set(_CurrentRead(client, ticket, read))
    try:
        return invoke_tool(
            read.tool_id, arguments=read.arguments, actor=read.actor_ref, auth_method=HOSTED_REGISTRY_AUTH,
            scope=read.scope(), auth_context=read.authorization(),
        )
    finally:
        _CURRENT_READ.reset(marker)
