from __future__ import annotations

import hashlib
import json
import os
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping, Sequence

from .client import RootMcpClient, RootMcpClientConfig
from .model import RootMcpToolContract
from .tokens import DEFAULT_ACCESS_TOKEN_CAPABILITIES


DEFAULT_CODEX_TARGET_CAPABILITIES: list[str] = [
    *DEFAULT_ACCESS_TOKEN_CAPABILITIES,
    "hub.get_operational_surface",
    "hub.get_status",
    "hub.get_runtime_summary",
    "hub.get_activity_log",
    "hub.get_capability_usage_summary",
    "hub.get_logs",
    "hub.run_healthchecks",
    "development.read.ticket_artifacts",
    "development.write.tickets",
    "development.write.feedback",
    "development.write.source_recovery",
]


def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _normalize_text(value: Any) -> str | None:
    token = str(value or "").strip()
    return token or None


def _normalize_unique(items: list[str] | None) -> list[str]:
    out: list[str] = []
    for item in items or []:
        token = str(item or "").strip()
        if token and token not in out:
            out.append(token)
    return out


def _resolve_mcp_dir(base_dir: str | Path) -> Path:
    root = Path(base_dir)
    if root.name == "mcp" and root.parent.name == ".adaos":
        return root
    return root / ".adaos" / "mcp"


def _default_log_scope(value: Any) -> str:
    return _normalize_text(value) or "subnet_active"


def _json_text(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


_MODEL_TEXT_FORMATS = {"json", "min_json", "jsonl", "toon"}
_COMPACT_MODEL_TEXT_TOOLS = {
    "companion_context_get",
    "companion_action_preview",
    "companion_activity_list",
    "foundation",
    "get_builder_context",
    "get_architecture_catalog",
    "get_sdk_metadata",
    "search_descriptors",
    "get_descriptor_item",
    "search_context",
    "get_context_capsule",
    "get_named_entity_registry",
    "get_nlu_authoring_context",
    "context_resolve",
    "context_plan",
    "context_compile",
    "context_inspect",
    "list_dev_tickets",
    "get_dev_ticket",
    "get_core_dev_ticket_backlog",
    "list_dev_ticket_events",
}


# These are compatibility names, not another capability vocabulary. Each
# resolves to the existing canonical Root contract; the small direct-route
# group below has no RootMcpToolContract and uses the actual HTTP admission
# capability(s). Keep the alias schemas/argument adapters for old clients.
_COMPANION_ALIASES = {
    "companion_context_get": "companion.context.get",
    "companion_action_preview": "companion.action.preview",
    "companion_action_execute": "companion.action.execute",
    "companion_activity_list": "companion.activity.list",
    "companion_capability_request_capture": "companion.capability_request.capture",
}
_ROOT_CONTRACT_ALIASES = {
    **_COMPANION_ALIASES,
    "foundation": "development.describe_foundation",
    "get_builder_context": "builder.get_context",
    "list_dev_tickets": "dev_ticket.list",
    "get_dev_ticket": "dev_ticket.show",
    "get_core_dev_ticket_backlog": "dev_ticket.core_backlog",
    "list_dev_ticket_events": "dev_ticket.events",
    "create_dev_ticket": "dev_ticket.create",
    "operate_dev_ticket": "dev_ticket.operate",
    "list_dev_ticket_artifacts": "dev_ticket.artifacts",
    "get_dev_ticket_artifact": "dev_ticket.get_artifact",
    "context_resolve": "context.resolve",
    "context_plan": "context.plan",
    "context_compile": "context.compile",
    "context_inspect": "context.inspect",
    "context_record_receipt": "context.record_receipt",
    "context_propose_memory": "context.propose_memory",
    "get_architecture_catalog": "adaos_dev.get_architecture_catalog",
    "get_sdk_metadata": "adaos_dev.get_sdk_metadata",
    "search_descriptors": "development.search_descriptors",
    "get_descriptor_item": "development.get_descriptor_item",
    "search_context": "context.search",
    "get_context_capsule": "context.get_capsule",
    "get_template_catalog": "adaos_dev.get_template_catalog",
    "get_public_skill_registry": "adaos_dev.get_public_skill_registry",
    "get_public_scenario_registry": "adaos_dev.get_public_scenario_registry",
    "get_named_entity_registry": "adaos_dev.get_named_entity_registry",
    "get_nlu_authoring_context": "nlu_authoring.get_context",
    "check_nlu_phrase": "nlu_authoring.check_phrase",
    "get_nlu_trace": "nlu_authoring.get_trace",
    "get_nlu_dialog_context": "nlu_authoring.get_dialog_context",
    "get_nlu_recent_failures": "nlu_authoring.get_recent_failures",
    "lookup_desktop_registry": "desktop.registry.lookup",
    "describe_skill_nlu": "skill.describe_nlu",
    "describe_scenario_nlu": "scenario.describe_nlu",
    "describe_sdk_surface": "sdk.describe_surface",
    "list_nlu_templates": "nlu_authoring.list_templates",
    "list_nlu_training_targets": "nlu_authoring.list_training_targets",
    "preview_nlu_template_patch": "nlu_authoring.preview_template_patch",
    "preview_desktop_action": "desktop.preview_action",
    "add_device_alias": "nlu_authoring.add_device_alias",
    "remove_device_alias": "nlu_authoring.remove_device_alias",
    "deprecate_device_alias": "nlu_authoring.deprecate_device_alias",
    "get_profileops_status": "hub.memory.get_status",
    "list_profileops_sessions": "hub.memory.list_sessions",
    "get_profileops_session": "hub.memory.get_session",
    "list_profileops_incidents": "hub.memory.list_incidents",
    "list_profileops_artifacts": "hub.memory.list_artifacts",
    "get_profileops_artifact": "hub.memory.get_artifact",
    "start_profileops_session": "hub.memory.start_profile",
    "stop_profileops_session": "hub.memory.stop_profile",
    "retry_profileops_session": "hub.memory.retry_profile",
    "publish_profileops_session": "hub.memory.publish_profile",
    "list_managed_targets": "operations.list_managed_targets",
    "get_managed_target": "operations.get_managed_target",
    "get_operational_surface": "hub.get_operational_surface",
    "get_status": "hub.get_status",
    "get_runtime_summary": "hub.get_runtime_summary",
    "get_activity_log": "hub.get_activity_log",
    "get_capability_usage_summary": "hub.get_capability_usage_summary",
    "get_logs": "hub.get_logs",
    "run_healthchecks": "hub.run_healthchecks",
}
_DIRECT_ROUTE_CAPABILITIES = {
    **dict.fromkeys(("recent_audit", "get_yjs_load_mark_history", "get_yjs_logs", "get_skill_logs",
                     "get_adaos_logs", "get_events_logs"), ("audit.read",)),
    "get_subnet_info": ("operations.read.targets",),
    "get_subnet_analysis_health": ("operations.read.targets", "audit.read"),
    "get_subnet_timeline": ("operations.read.targets", "audit.read"),
    "get_subnet_diagnostics": ("operations.read.targets",),
}

# Existing bounded provider reads, not a generic bridge to Root mutations.
# Use their canonical IDs and already-published input/output schemas instead
# of inventing more compatibility aliases.
_NATIVE_REGISTRY_READ_CONTRACTS = frozenset({
    "applications.list", "applications.show", "applications.changes",
    "applications.observe_federated_release", "applications.observe_cbs", "applications.list_cbs_requirements",
    "applications.list_cbs_requirement_contracts",
    "applications.observe_tool_interface",
    "applications.observe_node_availability",
    "applications.list_package_impact",
    "applications.list_cbs_dependency_impact",
    "subnet.nodes.list", "subnet.nodes.show", "subnet.nodes.changes",
})


@dataclass(frozen=True, slots=True)
class CurrentBridgeCatalog:
    aliases: frozenset[str]
    registry_reads: tuple[RootMcpToolContract, ...]


def current_bridge_tool_names(visible_contract_ids: set[str], allows_direct: Callable[[str], bool]) -> set[str]:
    """Project existing JSON-RPC aliases from the admitted descriptive view."""
    required = {cap for requirements in _DIRECT_ROUTE_CAPABILITIES.values() for cap in requirements}
    allowed = {cap for cap in required if allows_direct(cap)}
    return (
        {alias for alias, contract in _ROOT_CONTRACT_ALIASES.items() if contract in visible_contract_ids}
        | {alias for alias, caps in _DIRECT_ROUTE_CAPABILITIES.items() if set(caps) <= allowed}
    )


def current_bridge_catalog(contracts: Sequence[RootMcpToolContract],
                           allows_direct: Callable[[str], bool]) -> CurrentBridgeCatalog:
    return CurrentBridgeCatalog(
        frozenset(current_bridge_tool_names({contract.id for contract in contracts}, allows_direct)),
        tuple(contract for contract in contracts
              if contract.id in _NATIVE_REGISTRY_READ_CONTRACTS
              and contract.side_effects == "none"
              and contract.availability.value == "enabled"
              and isinstance(contract.metadata.get("registry_read_profile"), Mapping)),
    )


def _native_registry_definition(contract: RootMcpToolContract) -> dict[str, Any]:
    # structuredContent is the existing Root HTTP envelope, except for the
    # bridge's explicit existing output limit condition.
    output_limited = {
        "type": "object",
        "properties": {"schema": {"const": "adaos.mcp.output_limited.v1"},
                       "status": {"const": "output_limited"},
                       "output_bytes": {"type": "integer"}, "limit_bytes": {"type": "integer"},
                       "digest": {"type": "string"}, "guidance": {"type": "string"}},
        "required": ["schema", "status", "output_bytes", "limit_bytes", "digest", "guidance"],
        "additionalProperties": False,
    }
    envelope = {
        "type": "object", "properties": {"ok": {"type": "boolean"}, "scope": {"type": "object"},
                                          "response": deepcopy(contract.output_schema)},
        "required": ["ok", "scope", "response"], "additionalProperties": False,
    }
    return {"name": contract.id, "description": contract.summary,
            "inputSchema": deepcopy(contract.input_schema),
            "outputSchema": {"type": "object", "oneOf": [envelope, output_limited]},
            "annotations": {"readOnlyHint": True, "destructiveHint": False}}


def _min_json_text(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _jsonl_text(payload: Any) -> str:
    rows: list[str] = []

    def visit(value: Any, path: str) -> None:
        if isinstance(value, Mapping):
            for key in sorted(value):
                visit(value[key], f"{path}.{key}" if path else str(key))
            return
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            for index, item in enumerate(value):
                visit(item, f"{path}[{index}]")
            if not value:
                rows.append(_min_json_text({"path": path, "value": []}))
            return
        rows.append(_min_json_text({"path": path or "$", "value": value}))

    visit(payload, "")
    return "\n".join(rows)


def _toon_text(payload: Any) -> str:
    rows: list[str] = ["path\tvalue"]

    def scalar(value: Any) -> str:
        if isinstance(value, str):
            return value.replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")
        return _min_json_text(value)

    def visit(value: Any, path: str) -> None:
        if isinstance(value, Mapping):
            if not value:
                rows.append(f"{path or '$'}\t{{}}")
            for key in sorted(value):
                visit(value[key], f"{path}.{key}" if path else str(key))
            return
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            if not value:
                rows.append(f"{path or '$'}\t[]")
            for index, item in enumerate(value):
                visit(item, f"{path}[{index}]")
            return
        rows.append(f"{path or '$'}\t{scalar(value)}")

    visit(payload, "")
    return "\n".join(rows)


@dataclass(slots=True)
class CodexBridgeProfile:
    root_url: str
    target_id: str | None = None
    subnet_id: str | None = None
    zone: str | None = None
    bootstrap_mode: str = "mcp_session_lease"
    session_id: str | None = None
    task_id: str | None = None
    task_scopes: list[str] = field(default_factory=list)
    context_query: str | None = None
    capability_profile: str | None = None
    access_token: str | None = None
    access_token_file: str | None = None
    server_name: str = "adaos-test-hub"
    audience: str = "codex-vscode"
    generated_at: str | None = None
    capabilities: list[str] = field(default_factory=lambda: list(DEFAULT_CODEX_TARGET_CAPABILITIES))
    enabled_tools: list[str] | None = None

    def resolved_access_token(self) -> str:
        direct = _normalize_text(self.access_token)
        if direct:
            return direct
        env_name = _normalize_text(os.getenv("ADAOS_MCP_ACCESS_TOKEN_ENV"))
        if env_name:
            token = _normalize_text(os.getenv(env_name))
            if token:
                return token
        path = _normalize_text(self.access_token_file)
        if path:
            try:
                token = Path(path).read_text(encoding="utf-8").strip()
            except Exception as exc:  # pragma: no cover - file errors depend on host
                raise RuntimeError(f"failed to read Root MCP access token from {path}: {exc}") from exc
            if token:
                return token
        raise RuntimeError("Root MCP access token is missing; re-run 'adaos dev root mcp prepare-codex'")

    def client_config(self) -> RootMcpClientConfig:
        return RootMcpClientConfig(
            root_url=str(self.root_url),
            subnet_id=self.subnet_id,
            zone=self.zone,
            access_token=self.resolved_access_token(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_name": self.server_name,
            "root_url": self.root_url,
            "target_id": self.target_id,
            "subnet_id": self.subnet_id,
            "zone": self.zone,
            "bootstrap_mode": self.bootstrap_mode,
            "session_id": self.session_id,
            "context_query": self.context_query,
            "capability_profile": self.capability_profile,
            "access_token_file": self.access_token_file,
            "audience": self.audience,
            "generated_at": self.generated_at or _iso_now(),
            "capabilities": list(self.capabilities),
            "enabled_tools": (
                list(self.enabled_tools)
                if self.enabled_tools is not None
                else None
            ),
        }


def default_profile_paths(base_dir: str | Path, server_name: str) -> tuple[Path, Path]:
    token = str(server_name or "adaos-test-hub").strip() or "adaos-test-hub"
    safe_name = token.replace(":", "-").replace("/", "-").replace("\\", "-").replace(" ", "-")
    root = _resolve_mcp_dir(base_dir)
    return root / f"{safe_name}.profile.json", root / f"{safe_name}.token"


def load_codex_bridge_profile(
    path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> CodexBridgeProfile:
    environment = dict(env or os.environ)
    profile_path = _normalize_text(path) or _normalize_text(environment.get("ADAOS_MCP_PROFILE"))
    payload: dict[str, Any] = {}
    if profile_path:
        resolved = Path(profile_path)
        try:
            payload = json.loads(resolved.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(f"failed to read Codex MCP profile {resolved}: {exc}") from exc
    root_url = _normalize_text(payload.get("root_url")) or _normalize_text(environment.get("ADAOS_MCP_ROOT_URL"))
    if not root_url:
        raise RuntimeError("Root MCP bridge requires root_url; set ADAOS_MCP_PROFILE or ADAOS_MCP_ROOT_URL")
    return CodexBridgeProfile(
        root_url=root_url,
        target_id=_normalize_text(payload.get("target_id")) or _normalize_text(environment.get("ADAOS_MCP_TARGET_ID")),
        subnet_id=_normalize_text(payload.get("subnet_id")) or _normalize_text(environment.get("ADAOS_MCP_SUBNET_ID")),
        zone=_normalize_text(payload.get("zone")) or _normalize_text(environment.get("ADAOS_MCP_ZONE")),
        bootstrap_mode=_normalize_text(payload.get("bootstrap_mode")) or "mcp_session_lease",
        session_id=_normalize_text(payload.get("session_id")) or _normalize_text(environment.get("ADAOS_MCP_SESSION_ID")),
        context_query=_normalize_text(payload.get("context_query")) or _normalize_text(environment.get("ADAOS_MCP_CONTEXT_QUERY")),
        capability_profile=_normalize_text(payload.get("capability_profile")) or _normalize_text(environment.get("ADAOS_MCP_CAPABILITY_PROFILE")),
        access_token=_normalize_text(payload.get("access_token")) or _normalize_text(environment.get("ADAOS_MCP_ACCESS_TOKEN")),
        access_token_file=_normalize_text(payload.get("access_token_file")) or _normalize_text(environment.get("ADAOS_MCP_ACCESS_TOKEN_FILE")),
        server_name=_normalize_text(payload.get("server_name")) or "adaos-test-hub",
        audience=_normalize_text(payload.get("audience")) or "codex-vscode",
        generated_at=_normalize_text(payload.get("generated_at")),
        capabilities=_normalize_unique(list(payload.get("capabilities") or [])) or list(DEFAULT_CODEX_TARGET_CAPABILITIES),
        enabled_tools=(
            _normalize_unique(list(payload.get("enabled_tools") or []))
            if "enabled_tools" in payload
            else None
        ),
    )


def write_codex_bridge_profile(
    *,
    profile_path: str | Path,
    token_path: str | Path,
    profile: CodexBridgeProfile,
    access_token: str,
) -> tuple[Path, Path]:
    profile_file = Path(profile_path)
    token_file = Path(token_path)
    profile_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(str(access_token).strip() + "\n", encoding="utf-8")
    stored = CodexBridgeProfile(
        root_url=profile.root_url,
        target_id=profile.target_id,
        subnet_id=profile.subnet_id,
        zone=profile.zone,
        bootstrap_mode=profile.bootstrap_mode,
        session_id=profile.session_id,
        context_query=profile.context_query,
        capability_profile=profile.capability_profile,
        access_token_file=str(token_file),
        server_name=profile.server_name,
        audience=profile.audience,
        generated_at=profile.generated_at or _iso_now(),
        capabilities=_normalize_unique(profile.capabilities) or list(DEFAULT_CODEX_TARGET_CAPABILITIES),
        enabled_tools=(
            _normalize_unique(profile.enabled_tools)
            if profile.enabled_tools is not None
            else None
        ),
    )
    profile_file.write_text(_json_text(stored.to_dict()) + "\n", encoding="utf-8")
    return profile_file, token_file


def build_codex_stdio_command(
    *,
    server_name: str,
    python_executable: str,
    profile_path: str | Path,
) -> list[str]:
    return [
        "codex",
        "mcp",
        "add",
        str(server_name or "adaos-test-hub").strip() or "adaos-test-hub",
        "--env",
        f"ADAOS_MCP_PROFILE={Path(profile_path)}",
        "--",
        str(python_executable),
        "-m",
        "adaos",
        "dev",
        "root",
        "mcp",
        "serve",
    ]


def _tool_text(
    payload: Any,
    *,
    error: bool = False,
    model_text_format: str = "json",
    model_payload: Any | None = None,
) -> dict[str, Any]:
    output_format = str(model_text_format or "json").strip().lower()
    if output_format not in _MODEL_TEXT_FORMATS:
        raise ValueError(f"unsupported model_text_format: {output_format}")
    canonical_text = _json_text(payload)
    projected_payload = payload if model_payload is None else model_payload
    # Select the requested projection *before* materializing it. Computing
    # JSONL and TOON just to discard them was proportional to every nested
    # owner field even for the common min_json/JSON response.
    formatters = {"json": _json_text, "min_json": _min_json_text,
                  "jsonl": _jsonl_text, "toon": _toon_text}
    text = (canonical_text if output_format == "json" and model_payload is None else
            formatters[output_format](projected_payload))
    try:
        configured_output_bytes = int(
            os.getenv("ADAOS_MCP_MODEL_OUTPUT_MAX_BYTES", "65536") or "65536"
        )
    except ValueError:
        configured_output_bytes = 65536
    max_output_bytes = max(4096, configured_output_bytes)
    text_bytes = text.encode("utf-8")
    canonical_bytes = canonical_text.encode("utf-8")
    if len(text_bytes) > max_output_bytes:
        limited = {
            "schema": "adaos.mcp.output_limited.v1",
            "status": "output_limited",
            "output_bytes": len(text_bytes),
            "limit_bytes": max_output_bytes,
            "digest": f"sha256:{hashlib.sha256(canonical_bytes).hexdigest()}",
            "guidance": "Narrow the query, request a smaller top-k page, or continue with the returned cursor.",
        }
        projected_payload = limited
        text = _min_json_text(limited)
        text_bytes = text.encode("utf-8")
        output_limited = True
    else:
        output_limited = False
    response = {
        "content": [{"type": "text", "text": text}],
        "structuredContent": projected_payload if output_limited else payload,
        "_meta": {
            "adaos/modelProjection": {
                "canonical_format": "json",
                "model_text_format": output_format,
                "bytes": len(text_bytes),
                "token_estimate": max(1, (len(text_bytes) + 3) // 4),
                "canonical_token_estimate": max(1, (len(canonical_text.encode("utf-8")) + 3) // 4),
                "output_limited": output_limited,
                "limit_bytes": max_output_bytes,
            }
        },
    }
    if error:
        response["isError"] = True
    return response


def _descriptor_model_payload(payload: Mapping[str, Any], key: str) -> dict[str, Any]:
    """Keep the canonical Root response but expose only the useful model slice."""

    response = payload.get("response") if isinstance(payload.get("response"), Mapping) else {}
    result = response.get("result") if isinstance(response.get("result"), Mapping) else {}
    selected = result.get(key) if key in result else payload.get(key)
    return {key: selected} if selected is not None else dict(payload)


def _task_foundation_model_payload(
    payload: Mapping[str, Any],
    *,
    enabled_tools: Sequence[str] | None,
) -> dict[str, Any]:
    """Project the Root bootstrap without replaying every registry descriptor."""

    foundation = payload.get("foundation") if isinstance(payload.get("foundation"), Mapping) else {}
    scope = payload.get("scope") if isinstance(payload.get("scope"), Mapping) else {}
    return {
        "foundation": {
            "id": foundation.get("id"),
            "status": foundation.get("status"),
            "build": foundation.get("build"),
            "preferred_descriptive_surface": foundation.get(
                "preferred_descriptive_surface"
            ),
        },
        "scope": dict(scope),
        "enabled_tools": _normalize_unique(list(enabled_tools or [])),
        "guidance": (
            "Use search_descriptors for task-relevant discovery and "
            "get_descriptor_item for one exact contract."
        ),
    }


class CodexRootMcpBridge:
    def __init__(self, profile: CodexBridgeProfile, *,
                 current_tool_visibility: Callable[[], CurrentBridgeCatalog] | None = None):
        self.profile = profile
        # Only verified serving ingress supplies this live observer. An
        # offline stdio profile remains the existing compatibility catalog.
        self._current_tool_visibility = current_tool_visibility

    def _client(self) -> RootMcpClient:
        return RootMcpClient(self.profile.client_config())

    def _effective_target_id(self, arguments: Mapping[str, Any] | None) -> str:
        requested_target_id = _normalize_text((arguments or {}).get("target_id"))
        if (
            requested_target_id
            and self.profile.target_id
            and requested_target_id != self.profile.target_id
        ):
            raise ValueError("target_id is outside this bridge binding")
        target_id = requested_target_id or self.profile.target_id
        if not target_id:
            raise ValueError("target_id is required for this bridge call")
        return target_id

    def instructions(self) -> str:
        bootstrap = "MCP Session Lease" if self.profile.bootstrap_mode == "mcp_session_lease" else "bounded access token"
        target = self.profile.target_id
        target_guidance = (f"The configured target is {target}. " if target else
                           "No target is preselected; supply its exact target_id for target-addressed tools. ")
        if self.profile.task_id:
            allowed = ", ".join(self.profile.enabled_tools or []) or "no tools"
            return (
                "This MCP server is a task-scoped AdaOS Root route. "
                "It uses a short-lived Builder lease. "
                + target_guidance
                + f"Use the current advertised subset of the task profile ({allowed}); for target validation prefer "
                "get_managed_target when it is available. Do not attempt tools outside "
                "the task scope and do not inspect bearer credentials. Use search_descriptors "
                "for compact task-relevant discovery, then get_descriptor_item for one exact "
                "contract. Do not request a full descriptor set when an item drill-down is available."
            )
        return (
            "This MCP server is a compatibility bridge to AdaOS Root MCP. "
            + f"It uses a {bootstrap}. " + target_guidance +
            "For descriptive AdaOS programming context, prefer get_builder_context first, then drill into "
            "search_descriptors and get_descriptor_item; use the specialized architecture, SDK, template, NLU, named "
            "entity registry, and public registry summaries from AdaOSDevPlane/NLUAuthoringPlane. "
            "For operational context, prefer get_status, get_runtime_summary, and get_operational_surface "
            "before requesting logs or healthchecks."
        )

    def resource_definitions(self) -> list[dict[str, Any]]:
        task_id = _normalize_text(self.profile.task_id)
        if not task_id:
            return []
        return [
            {
                "uri": f"adaos://builder/tasks/{task_id}/context",
                "name": "AdaOS Builder task context",
                "description": "Bounded task identity, scopes, and Root MCP capabilities for this Builder run.",
                "mimeType": "application/json",
            }
        ]

    def read_resource(self, uri: str) -> dict[str, Any]:
        task_id = _normalize_text(self.profile.task_id)
        expected_uri = f"adaos://builder/tasks/{task_id}/context" if task_id else ""
        if not expected_uri or str(uri or "").strip() != expected_uri:
            raise KeyError(uri)
        payload = {
            "schema": "adaos.builder.task_mcp_context.v1",
            "task_id": task_id,
            "task_scopes": _normalize_unique(self.profile.task_scopes),
            "capabilities": _normalize_unique(self.profile.capabilities),
            "authority": "bounded_read_and_staging_validation",
            "secrets_included": False,
        }
        return {
            "contents": [
                {
                    "uri": expected_uri,
                    "mimeType": "application/json",
                    "text": _json_text(payload),
                }
            ]
        }

    def tool_definitions(self) -> list[dict[str, Any]]:
        target_optional = self.profile.target_id is not None
        target_properties = {"target_id": {"type": "string", "description": (
            "Managed target id. Defaults to the exact configured target." if target_optional else
            "Exact managed target id; no target is preselected.")}}
        target_required = [] if target_optional else ["target_id"]
        definitions = [
            {
                "name": "companion_context_get",
                "description": "Read the current Companion Context Frame with active scenario, semantic UI inventory, published affordances, and context digest.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "webspace_id": {"type": "string", "default": "desktop"},
                        "include_live": {"type": "boolean", "default": True},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "companion_action_preview",
                "description": "Validate one allowlisted Companion operation against the current context without executing it.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "request_id": {"type": "string"},
                        "operation": {"type": "string"},
                        "params": {"type": "object"},
                        "webspace_id": {"type": "string", "default": "desktop"},
                        "context_digest": {"type": "string"},
                        "utterance": {"type": "string"},
                    },
                    "required": ["operation"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "companion_action_execute",
                "description": "Execute one allowlisted context-guarded Companion operation and return its durable receipt.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "request_id": {"type": "string"},
                        "operation": {"type": "string"},
                        "params": {"type": "object"},
                        "webspace_id": {"type": "string", "default": "desktop"},
                        "context_digest": {"type": "string"},
                        "utterance": {"type": "string"},
                    },
                    "required": ["operation"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "companion_activity_list",
                "description": "Read recent redacted Companion action receipts.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "webspace_id": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "companion_capability_request_capture",
                "description": "Record an unmet user request as a deduplicated local AdaOS Dev Ticket.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string"},
                        "desired_outcome": {"type": "string"},
                        "capability_id": {"type": "string"},
                        "utterance": {"type": "string"},
                        "webspace_id": {"type": "string"},
                        "companion_id": {"type": "string"},
                        "context_digest": {"type": "string"},
                        "severity": {"type": "string", "enum": ["info", "low", "medium", "high"]},
                    },
                    "required": ["summary"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "foundation",
                "description": "Read the AdaOS Root MCP foundation snapshot used by this bridge.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "get_builder_context",
                "description": "Read the compact Builder context bundle with descriptor provenance, NLU context, named entities, and read-only authoring boundaries.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "level": {"type": "string", "enum": ["mini", "std", "rich"], "default": "mini"},
                        "request_locale": {"type": "string", "description": "Optional active request locale, such as ru or en-US."},
                        "preferred_locales": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional ordered locale preferences for label selection.",
                        },
                        "include_live": {"type": "boolean", "default": True, "description": "Include live runtime state when available."},
                        "include_hints": {"type": "boolean", "default": True, "description": "Include developer-authored skill/scenario hints."},
                        "include_payloads": {
                            "type": "boolean",
                            "default": False,
                            "description": "Include descriptor payloads for trusted local debugging. Defaults to compact metadata only.",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_dev_tickets",
                "description": "List relevant open or historical Dev Tickets by lifecycle, component, text, and update time.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string"},
                        "status_group": {"type": "string"},
                        "target_id": {"type": "string"},
                        "kind": {"type": "string"},
                        "owner_area": {"type": "string"},
                        "component_ref": {"type": "string"},
                        "search": {"type": "string"},
                        "updated_since": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_dev_ticket",
                "description": "Read one Dev Ticket with evidence, relations, comments, and linked Builder work.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"ticket_id": {"type": "string"}},
                    "required": ["ticket_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_core_dev_ticket_backlog",
                "description": "Read the ranked Core Dev Ticket backlog by impact, affected scope, release target, and verification state.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "component_ref": {"type": "string"},
                        "impact": {"type": "string"},
                        "status_group": {"type": "string"},
                        "affected_project_id": {"type": "string"},
                        "affected_subnet_id": {"type": "string"},
                        "release_target": {"type": "string"},
                        "verification_state": {"type": "string"},
                        "search": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_dev_ticket_events",
                "description": "Read a relevant Dev Ticket initial snapshot and durable lifecycle changes after an optional cursor.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "after": {"type": "string"},
                        "updated_since": {"type": "string"},
                        "ticket_id": {"type": "string"},
                        "owner_area": {"type": "string"},
                        "project_id": {"type": "string"},
                        "scenario_id": {"type": "string"},
                        "skill_id": {"type": "string"},
                        "modal_id": {"type": "string"},
                        "component": {"type": "string"},
                        "component_ref": {"type": "string"},
                        "kind": {"type": "string"},
                        "search": {"type": "string"},
                        "status_group": {"type": "string"},
                        "include_snapshot": {"type": "boolean", "default": True},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 100},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "create_dev_ticket",
                "description": "Create or deduplicate a scoped Dev Ticket instead of leaving a documentation TODO.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string"},
                        "kind": {"type": "string"},
                        "target_scope": {"type": "object"},
                        "owner_area": {"type": "string"},
                        "component_ref": {"type": "string"},
                        "severity": {"type": "string"},
                        "blocking": {"type": "boolean"},
                        "actor": {"type": "string"},
                        "evidence_refs": {"type": "array", "items": {"type": "object"}},
                        "metadata": {"type": "object"},
                    },
                    "required": ["summary"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "operate_dev_ticket",
                "description": "Claim, comment, relate, deduplicate, resolve, verify, close, reopen, or transition an owned Core Dev Ticket.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "ticket_id": {"type": "string"},
                        "operation": {
                            "type": "string",
                            "enum": ["claim", "start", "comment", "defer", "resolve", "verify", "close", "reopen", "duplicate", "related", "external_draft", "core_transition"],
                        },
                        "actor": {"type": "string"},
                        "payload": {"type": "object"},
                        "evidence_refs": {"type": "array", "items": {"type": "object"}},
                        "expected_revision": {"type": "integer", "minimum": 1},
                    },
                    "required": ["ticket_id", "operation"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_dev_ticket_artifacts",
                "description": "List governed screenshot and evidence artifacts attached to a Dev Ticket.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"ticket_id": {"type": "string"}},
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_dev_ticket_artifact",
                "description": "Resolve a Dev Ticket artifact id to its governed manifest and local content location.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"artifact_id": {"type": "string"}},
                    "required": ["artifact_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "context_resolve",
                "description": "Resolve a governed typed context graph for exact subjects, purpose, audience, policy, and as-of time.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "subject_refs": {"type": "array", "items": {"type": "string"}},
                        "scope_ref": {"type": "string"},
                        "purpose": {"type": "string"},
                        "audience": {"type": "string"},
                        "branch": {"type": "string"},
                        "as_of": {"type": "string"},
                        "policy": {"type": "object"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "context_plan",
                "description": "Select the minimal deterministic context working set under an explicit token budget.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "resolution": {"type": "object"},
                        "resolution_ref": {"type": "string"},
                        "token_budget": {"type": "integer", "minimum": 1},
                        "model_profile": {"type": "object"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "context_compile",
                "description": "Compile a Context Plan into a provider-neutral packet and selected model-text layout.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "plan": {"type": "object"},
                        "plan_id": {"type": "string"},
                        "plan_ref": {"type": "string"},
                        "base_packet_ref": {"type": "string"},
                        "output_format": {"type": "string", "enum": sorted(_MODEL_TEXT_FORMATS)},
                        "role_authority": {"type": "object"},
                        "output_contract": {"type": "object"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "context_inspect",
                "description": "Inspect context selection, access decisions, cache, token usage, and validation receipts for an agent run.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"run_ref": {"type": "string"}},
                    "required": ["run_ref"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "context_record_receipt",
                "description": "Record immutable context attribution and validation evidence for the current bounded agent run.",
                "inputSchema": {"type": "object", "additionalProperties": True},
            },
            {
                "name": "context_propose_memory",
                "description": "Propose unpromoted memory from run evidence; this does not qualify or promote it.",
                "inputSchema": {"type": "object", "additionalProperties": True},
            },
            {
                "name": "get_architecture_catalog",
                "description": "Read a bounded typed neighborhood from the AdaOS architecture graph. Prefer a query or root component instead of enumerating the catalog.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "roots": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
                        "depth": {"type": "integer", "minimum": 0, "maximum": 3, "default": 1},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 24, "default": 12},
                        "cursor": {"type": "string"},
                        "if_none_match": {"type": "string"},
                        "since_digest": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_sdk_metadata",
                "description": "Read AdaOS SDK export metadata through the AdaOSDevPlane descriptive surface.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "level": {
                            "type": "string",
                            "enum": (
                                ["mini"]
                                if self.profile.task_id
                                else ["mini", "std", "rich"]
                            ),
                            "default": "mini" if self.profile.task_id else "std",
                        },
                        "query": {
                            "type": "string",
                            "description": "Optional SDK concept query. A task-scoped server defaults it from the bounded task request.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 24 if self.profile.task_id else 64,
                            "default": 12,
                        },
                        "cursor": {"type": "string"},
                        "purpose": {
                            "type": "string",
                            "enum": ["authoring", "migration"],
                            "default": "authoring",
                            "description": "Deprecated SDK members are visible only to an explicit migration request.",
                        },
                        "consumer": {
                            "type": "string",
                            "enum": ["builder", "migration", "diagnostics"],
                            "default": "builder",
                            "description": "Select the bounded field mask for this consumer.",
                        },
                        "if_none_match": {"type": "string"},
                        "since_digest": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "search_descriptors",
                "description": "Search compact authoritative headers across AdaOS descriptor sets. Use this before reading a descriptor payload.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Concept query. A task-scoped server defaults it from the bounded task request.",
                        },
                        "descriptor_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 8 if self.profile.task_id else 16,
                        },
                        "kinds": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 8 if self.profile.task_id else 16,
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 6 if self.profile.task_id else 64,
                            "default": 4 if self.profile.task_id else 12,
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 1000000,
                            "default": 0,
                            "description": "Continue from next_offset returned by the previous page.",
                        },
                        "cursor": {
                            "type": "string",
                            "description": "Opaque cursor returned by the previous search page.",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_descriptor_item",
                "description": "Read one exact descriptor item selected by search_descriptors.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "descriptor_id": {"type": "string"},
                        "item_id": {"type": "string"},
                        "expected_source_digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                        "level": {
                            "type": "string",
                            "enum": ["std"] if self.profile.task_id else ["mini", "std", "rich"],
                            "default": "std",
                        },
                        "purpose": {"type": "string", "enum": ["authoring", "migration"], "default": "authoring"},
                    },
                    "required": ["descriptor_id", "item_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "search_context",
                "description": "Search compact governed context capsule headers. Use this before reading one capsule.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Context query. A task-scoped server defaults it from the bounded task request.",
                        },
                        "subject_ref": {"type": "string"},
                        "kind": {"type": "string"},
                        "trust_class": {"type": "string"},
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 6 if self.profile.task_id else 64,
                            "default": 4 if self.profile.task_id else 12,
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_context_capsule",
                "description": "Read one exact governed context capsule selected by search_context.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"capsule_id": {"type": "string"}},
                    "required": ["capsule_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_template_catalog",
                "description": "Read the root-curated skill and scenario template catalog through AdaOSDevPlane.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "get_public_skill_registry",
                "description": "Read one bounded page of the compact public skill index. Use get_descriptor_item for schemas, examples, and documentation.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 24, "default": 12},
                        "cursor": {"type": "string"},
                        "if_none_match": {"type": "string"},
                        "since_digest": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_public_scenario_registry",
                "description": "Read one bounded page of the compact public scenario index.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 24, "default": 12},
                        "cursor": {"type": "string"},
                        "if_none_match": {"type": "string"},
                        "since_digest": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_named_entity_registry",
                "description": "Read the compact canonical named-entity registry through AdaOSDevPlane.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "kind": {"type": "string", "description": "Optional entity kind filter, such as device.browser or skill."},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 64, "default": 20, "description": "Maximum entities in this page."},
                        "offset": {"type": "integer", "minimum": 0, "maximum": 1000000, "default": 0, "description": "Continue from next_offset returned by the previous page."},
                        "include_conflicts": {"type": "boolean", "default": False, "description": "Include the conflict diagnostic set; leave false for ordinary lookup."},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_nlu_authoring_context",
                "description": "Read NLUAuthoringPlane context with named entities, contextual action surface, runtime/process state, developer hints, locale hints, and read-only authoring boundaries.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "kind": {"type": "string", "description": "Optional entity kind filter, such as device.browser or skill."},
                        "request_locale": {"type": "string", "description": "Optional active request locale, such as ru or en-US."},
                        "preferred_locales": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional ordered locale preferences for label selection.",
                        },
                        "include_live": {"type": "boolean", "default": True, "description": "Include live runtime state when available."},
                        "include_hints": {"type": "boolean", "default": True, "description": "Include developer-authored skill/scenario hints."},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "check_nlu_phrase",
                "description": "Run a side-effect-free NLU Teacher phrase probe through NLUAuthoringPlane.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "Phrase to check."},
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "use_rasa": {"type": "boolean", "default": True, "description": "Allow Rasa fallback during the probe."},
                        "emit_trace": {"type": "boolean", "default": False, "description": "Persist NLU trace stages while probing."},
                        "request_locale": {"type": "string", "description": "Optional active request locale, such as ru or en-US."},
                        "preferred_locales": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional ordered locale preferences for label selection.",
                        },
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_nlu_trace",
                "description": "Read NLU trace and Teacher evidence for a request or candidate.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "request_id": {"type": "string", "description": "Optional Teacher/NLU request id filter."},
                        "candidate_id": {"type": "string", "description": "Optional Teacher candidate id filter."},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 80},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_nlu_dialog_context",
                "description": "Read correction-aware NLU Teacher dialog/thread context.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "request_id": {"type": "string", "description": "Optional Teacher/NLU request id filter."},
                        "candidate_id": {"type": "string", "description": "Optional Teacher candidate id filter."},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_nlu_recent_failures",
                "description": "Read recent NLU misses and Teacher skip/teachable classification.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "lookup_desktop_registry",
                "description": "Read desktop lookup tables for apps, modals, scenarios, webspaces, skills, and nodes.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "include_live": {"type": "boolean", "default": True, "description": "Include live YJS overlay when available."},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "describe_skill_nlu",
                "description": "Read a skill's NLU intents, regex rules, event surface, and LLM policy.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "skill_id": {"type": "string", "description": "Skill id/folder name."},
                    },
                    "required": ["skill_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "describe_scenario_nlu",
                "description": "Read a scenario's NLU intents and regex rules.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "scenario_id": {"type": "string", "description": "Scenario id/folder name."},
                    },
                    "required": ["scenario_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "describe_sdk_surface",
                "description": "Read descriptive SDK/function-call boundaries for NLU Teacher planning; this does not allow direct SDK calls.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "level": {"type": "string", "enum": ["mini", "std", "rich"], "default": "std"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_nlu_templates",
                "description": "Read NLU examples, regex rules, and route templates with stable fingerprints.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "owner_type": {"type": "string", "enum": ["skill", "scenario", "system_action"]},
                        "owner_id": {"type": "string", "description": "Optional owner id/folder/action id filter."},
                        "include_system_actions": {"type": "boolean", "default": True},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_nlu_training_targets",
                "description": "Read skill, scenario, and system-action surfaces available for NLU Teacher placement decisions.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "include_system_actions": {"type": "boolean", "default": True},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "preview_nlu_template_patch",
                "description": "Dry-run an NLU Teacher template/training patch and return validation gates without mutation.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "operation": {"type": "string", "enum": ["add_regex_rule", "save_example"]},
                        "target": {
                            "type": "object",
                            "properties": {"type": {"type": "string"}, "id": {"type": "string"}},
                            "additionalProperties": True,
                        },
                        "intent": {"type": "string"},
                        "text": {"type": "string", "description": "Source utterance/example text."},
                        "pattern": {"type": "string", "description": "Python regex for add_regex_rule."},
                        "slots": {"type": "object", "additionalProperties": True},
                        "base_fingerprint": {"type": "string", "description": "Optional target fingerprint for stale-write protection."},
                    },
                    "required": ["operation", "target", "intent"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "preview_desktop_action",
                "description": "Dry-run a desktop/system action and return would-dispatch payload without dispatching.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string", "description": "Optional managed target id. Defaults from the Root MCP bearer scope."},
                        "webspace_id": {"type": "string", "description": "Webspace id. Defaults to desktop."},
                        "action_id": {"type": "string", "description": "System action id, such as host.desktop.modal.open."},
                        "intent": {"type": "string", "description": "Optional NLU intent linked to a system action."},
                        "host_action": {"type": "string", "description": "Optional host event name, such as desktop.modal.open."},
                        "params": {"type": "object", "additionalProperties": True},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "add_device_alias",
                "description": "Add a governed alias for a browser/member device through NLUAuthoringPlane. Requires a write-capable Root MCP session.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "device_ref": {"type": "string", "description": "Canonical device ref, such as browser:<id> or member:<node_id>."},
                        "alias": {"type": "string", "description": "Human phrase to register as an alias."},
                        "locale": {"type": "string", "description": "Optional alias locale, such as en or ru."},
                        "actor": {"type": "string", "description": "Optional actor metadata for audit/event payloads."},
                        "base_fingerprint": {"type": "string", "description": "Optional entity fingerprint from get_named_entity_registry for stale-write protection."},
                        "dry_run": {"type": "boolean", "default": False, "description": "When true, return the governed proposal without mutating state."},
                    },
                    "required": ["device_ref", "alias"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "remove_device_alias",
                "description": "Remove a governed alias for a browser/member device through NLUAuthoringPlane. Requires a write-capable Root MCP session.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "device_ref": {"type": "string", "description": "Canonical device ref, such as browser:<id> or member:<node_id>."},
                        "alias": {"type": "string", "description": "Human phrase to remove from aliases."},
                        "locale": {"type": "string", "description": "Optional alias locale, such as en or ru."},
                        "actor": {"type": "string", "description": "Optional actor metadata for audit/event payloads."},
                        "base_fingerprint": {"type": "string", "description": "Optional entity fingerprint from get_named_entity_registry for stale-write protection."},
                        "dry_run": {"type": "boolean", "default": False, "description": "When true, return the governed proposal without mutating state."},
                    },
                    "required": ["device_ref", "alias"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "deprecate_device_alias",
                "description": "Mark a governed alias as deprecated for a browser/member device through NLUAuthoringPlane. Requires a write-capable Root MCP session.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "device_ref": {"type": "string", "description": "Canonical device ref, such as browser:<id> or member:<node_id>."},
                        "alias": {"type": "string", "description": "Human phrase to deprecate as an alias."},
                        "locale": {"type": "string", "description": "Optional alias locale, such as en or ru."},
                        "actor": {"type": "string", "description": "Optional actor metadata for audit/event payloads."},
                        "base_fingerprint": {"type": "string", "description": "Optional entity fingerprint from get_named_entity_registry for stale-write protection."},
                        "dry_run": {"type": "boolean", "default": False, "description": "When true, return the governed proposal without mutating state."},
                    },
                    "required": ["device_ref", "alias"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_profileops_status",
                "description": "Read root-published profiler status and latest session summary for the managed target.",
                "inputSchema": {"type": "object", "properties": target_properties, "required": target_required, "additionalProperties": False},
            },
            {
                "name": "list_profileops_sessions",
                "description": "List root-published profiler sessions for the managed target.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        **target_properties,
                        "state": {"type": "string"},
                        "suspected_only": {"type": "boolean", "default": False},
                    },
                    "required": target_required,
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_profileops_session",
                "description": "Read one root-published profiler session for the managed target.",
                "inputSchema": {
                    "type": "object",
                    "properties": {**target_properties, "session_id": {"type": "string"}},
                    "required": [*target_required, "session_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_profileops_incidents",
                "description": "List suspected profiler incidents for the managed target.",
                "inputSchema": {"type": "object", "properties": target_properties, "required": target_required, "additionalProperties": False},
            },
            {
                "name": "list_profileops_artifacts",
                "description": "List root-published profiler artifacts for a profiler session.",
                "inputSchema": {
                    "type": "object",
                    "properties": {**target_properties, "session_id": {"type": "string"}},
                    "required": [*target_required, "session_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_profileops_artifact",
                "description": "Read one root-published profiler artifact for a profiler session.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        **target_properties,
                        "session_id": {"type": "string"},
                        "artifact_id": {"type": "string"},
                        "offset": {"type": "integer", "minimum": 0, "default": 0},
                        "max_bytes": {"type": "integer", "minimum": 1, "default": 262144},
                    },
                    "required": [*target_required, "session_id", "artifact_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "start_profileops_session",
                "description": "Start a supervisor-owned profiler session through the bounded ProfileOps control surface.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        **target_properties,
                        "profile_mode": {"type": "string", "default": "sampled_profile"},
                        "reason": {"type": "string"},
                        "trigger_source": {"type": "string", "default": "root_mcp"},
                    },
                    "required": target_required,
                    "additionalProperties": False,
                },
            },
            {
                "name": "stop_profileops_session",
                "description": "Stop a supervisor-owned profiler session through the bounded ProfileOps control surface.",
                "inputSchema": {
                    "type": "object",
                    "properties": {**target_properties, "session_id": {"type": "string"}, "reason": {"type": "string"}},
                    "required": [*target_required, "session_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "retry_profileops_session",
                "description": "Retry a supervisor-owned profiler session through the bounded ProfileOps control surface.",
                "inputSchema": {
                    "type": "object",
                    "properties": {**target_properties, "session_id": {"type": "string"}, "reason": {"type": "string"}},
                    "required": [*target_required, "session_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "publish_profileops_session",
                "description": "Publish a supervisor-owned profiler session to root through the bounded ProfileOps control surface.",
                "inputSchema": {
                    "type": "object",
                    "properties": {**target_properties, "session_id": {"type": "string"}, "reason": {"type": "string"}},
                    "required": [*target_required, "session_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_managed_targets",
                "description": "List managed targets visible to the current Root MCP token scope.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "environment": {"type": "string", "description": "Optional environment filter such as test."},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_managed_target",
                "description": "Describe the configured managed target or another accessible target.",
                "inputSchema": {
                    "type": "object",
                    "properties": target_properties,
                    "required": target_required,
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_operational_surface",
                "description": "Inspect the published infra_access_skill surface, token management, and WebUI hints.",
                "inputSchema": {
                    "type": "object",
                    "properties": target_properties,
                    "required": target_required,
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_status",
                "description": "Read the current hub status, route, root-control, and deployment state.",
                "inputSchema": {
                    "type": "object",
                    "properties": target_properties,
                    "required": target_required,
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_runtime_summary",
                "description": "Read the current runtime summary published for the managed hub.",
                "inputSchema": {
                    "type": "object",
                    "properties": target_properties,
                    "required": target_required,
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_activity_log",
                "description": "Read the audit-derived recent activity view for the target. For richer operational history, prefer get_subnet_timeline.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        **target_properties,
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                        "errors_only": {"type": "boolean", "default": False},
                    },
                    "required": target_required,
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_capability_usage_summary",
                "description": "Read aggregated capability-usage counters for the target.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        **target_properties,
                        "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200},
                    },
                    "required": target_required,
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_logs",
                "description": "Read bounded logs through infra_access_skill when the target exposes local_process execution.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        **target_properties,
                        "tail": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200},
                    },
                    "required": target_required,
                    "additionalProperties": False,
                },
            },
            {
                "name": "run_healthchecks",
                "description": "Run bounded healthchecks through infra_access_skill when the target exposes local_process execution.",
                "inputSchema": {
                    "type": "object",
                    "properties": target_properties,
                    "required": target_required,
                    "additionalProperties": False,
                },
            },
            {
                "name": "recent_audit",
                "description": "Read recent Root MCP audit events for this bridge scope.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                        "tool_id": {"type": "string"},
                        "trace_id": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_yjs_load_mark_history",
                "description": "Read queryable YJS load-mark history captured beside adaos.log.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 100},
                        "webspace_id": {"type": "string"},
                        "kind": {"type": "string", "enum": ["owner", "root"]},
                        "bucket_id": {"type": "string"},
                        "display_contains": {"type": "string"},
                        "status": {"type": "string"},
                        "last_source": {"type": "string"},
                        "since_ts": {"type": "number"},
                        "until_ts": {"type": "number"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_yjs_logs",
                "description": "Read bounded YJS log tails. Defaults to aggregated logs from active subnet nodes unless scope=root_local is requested, and returns explicit provenance and health for the selected log path.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
                        "lines": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
                        "contains": {"type": "string"},
                        "query": {"type": "string", "maxLength": 512, "description": "Case-insensitive bounded content search."},
                        "cursor": {"type": "string", "description": "Opaque cursor returned by the previous content-search page."},
                        "page_size": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                        "file": {"type": "string"},
                        "scope": {"type": "string", "enum": ["root_local", "subnet_active"], "default": "subnet_active"},
                        "include_hub": {"type": "boolean", "default": True},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_skill_logs",
                "description": "Read bounded skill log tails, including service stdout/stderr, in-process runtime logs, and browser UI runtime diagnostics. Defaults to aggregated logs from active subnet nodes unless scope=root_local is requested, and returns explicit provenance and health for the selected log path.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
                        "lines": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
                        "skill": {"type": "string"},
                        "contains": {"type": "string"},
                        "query": {"type": "string", "maxLength": 512, "description": "Case-insensitive bounded content search."},
                        "cursor": {"type": "string", "description": "Opaque cursor returned by the previous content-search page."},
                        "page_size": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                        "file": {"type": "string"},
                        "scope": {"type": "string", "enum": ["root_local", "subnet_active"], "default": "subnet_active"},
                        "include_hub": {"type": "boolean", "default": True},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_adaos_logs",
                "description": "Read bounded adaos.log tails. Defaults to aggregated logs from active subnet nodes unless scope=root_local is requested, and returns explicit provenance and health for the selected log path.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
                        "lines": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
                        "contains": {"type": "string"},
                        "query": {"type": "string", "maxLength": 512, "description": "Case-insensitive bounded content search."},
                        "cursor": {"type": "string", "description": "Opaque cursor returned by the previous content-search page."},
                        "page_size": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                        "file": {"type": "string"},
                        "scope": {"type": "string", "enum": ["root_local", "subnet_active"], "default": "subnet_active"},
                        "include_hub": {"type": "boolean", "default": True},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_events_logs",
                "description": "Read bounded events.log tails. Defaults to aggregated logs from active subnet nodes unless scope=root_local is requested, and returns explicit provenance and health for the selected log path.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
                        "lines": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
                        "contains": {"type": "string"},
                        "query": {"type": "string", "maxLength": 512, "description": "Case-insensitive bounded content search."},
                        "cursor": {"type": "string", "description": "Opaque cursor returned by the previous content-search page."},
                        "page_size": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                        "file": {"type": "string"},
                        "scope": {"type": "string", "enum": ["root_local", "subnet_active"], "default": "subnet_active"},
                        "include_hub": {"type": "boolean", "default": True},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_subnet_info",
                "description": "Read the currently scoped root-known subnet information and visible sessions.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_subnet_analysis_health",
                "description": "Assess which subnet analysis channels are currently trustworthy, including control-report freshness, session freshness, and optional subnet-active log probes.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string"},
                        "probe_logs": {"type": "boolean", "default": True},
                        "lines": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
                        "include_hub": {"type": "boolean", "default": True},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_subnet_timeline",
                "description": "Read the typed subnet operational timeline derived from Root MCP audit and report-ingest events, with current control-report references attached.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 300, "default": 100},
                        "include_control_reports": {"type": "boolean", "default": True},
                        "include_profile_ops": {"type": "boolean", "default": True},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_subnet_diagnostics",
                "description": "Read typed route, backlog, ack, YJS, and memory-profile diagnostics for the current subnet from Root MCP projections.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_id": {"type": "string"},
                        "session_limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                    },
                    "additionalProperties": False,
                },
            },
        ]
        format_property = {
            "type": "string",
            "enum": sorted(_MODEL_TEXT_FORMATS),
            "default": "json",
            "description": "Optional model-facing text projection; structuredContent remains canonical JSON.",
        }
        for definition in definitions:
            if definition.get("name") in _COMPACT_MODEL_TEXT_TOOLS:
                tool_format_property = dict(format_property)
                if self.profile.task_id and definition.get("name") in {
                    "foundation",
                    "get_builder_context",
                    "get_sdk_metadata",
                    "search_descriptors",
                    "get_descriptor_item",
                }:
                    tool_format_property["enum"] = ["min_json"]
                    tool_format_property["default"] = "min_json"
                definition["inputSchema"].setdefault("properties", {})["model_text_format"] = tool_format_property
        enabled = set(self.profile.enabled_tools) if self.profile.enabled_tools is not None else None
        if self._current_tool_visibility is not None:
            current = self._current_tool_visibility()
            native = current.registry_reads
            definitions.extend(_native_registry_definition(contract) for contract in native)
            current_names = set(current.aliases) | {contract.id for contract in native}
            enabled = current_names if enabled is None else enabled & current_names
        return definitions if enabled is None else [item for item in definitions if item["name"] in enabled]

    def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        client = self._client()
        tool = str(name or "").strip()
        if (
            self.profile.enabled_tools is not None
            and tool not in set(self.profile.enabled_tools)
        ):
            raise PermissionError(f"MCP tool is outside this bridge profile: {tool}")
        if self._current_tool_visibility is not None and tool in _NATIVE_REGISTRY_READ_CONTRACTS:
            # Direct known-ID read. No rediscovery, synthesized grant, or
            # generic tool dispatch: Root checks the exact existing contract.
            payload = client.call(tool, arguments=args)
            return _tool_text(payload, error=not bool(payload.get("ok")), model_text_format="min_json")
        model_text_format = str(args.get("model_text_format") or "json").strip().lower()
        if tool in _COMPANION_ALIASES:
            return _tool_text(
                client.call(
                    _COMPANION_ALIASES[tool],
                    arguments={
                        key: value
                        for key, value in args.items()
                        if key != "model_text_format"
                    },
                ),
                model_text_format=model_text_format,
            )
        if tool == "foundation":
            payload = client.foundation()
            task_scoped = bool(self.profile.task_id)
            return _tool_text(
                payload,
                model_text_format="min_json" if task_scoped else model_text_format,
                model_payload=(
                    _task_foundation_model_payload(
                        payload,
                        enabled_tools=self.profile.enabled_tools,
                    )
                    if task_scoped
                    else None
                ),
            )
        if tool == "get_builder_context":
            raw_locales = args.get("preferred_locales")
            preferred_locales = _normalize_unique(raw_locales if isinstance(raw_locales, list) else None)
            task_scoped = bool(self.profile.task_id)
            payload = client.get_builder_context(
                webspace_id=_normalize_text(args.get("webspace_id")),
                level=str(args.get("level") or "mini"),
                request_locale=_normalize_text(args.get("request_locale")),
                preferred_locales=preferred_locales,
                include_live=bool(args.get("include_live", True)),
                include_hints=bool(args.get("include_hints", True)),
                include_payloads=bool(args.get("include_payloads", False)),
            )
            return _tool_text(
                payload,
                model_text_format="min_json" if task_scoped else model_text_format,
                model_payload=(
                    _descriptor_model_payload(payload, "builder_context")
                    if task_scoped
                    else None
                ),
            )
        if tool == "list_dev_tickets":
            return _tool_text(
                client.list_dev_tickets(**{key: value for key, value in args.items() if key != "model_text_format"}),
                model_text_format=model_text_format,
            )
        if tool == "get_dev_ticket":
            return _tool_text(
                client.get_dev_ticket(str(args.get("ticket_id") or "")),
                model_text_format=model_text_format,
            )
        if tool == "get_core_dev_ticket_backlog":
            return _tool_text(
                client.get_core_dev_ticket_backlog(
                    **{key: value for key, value in args.items() if key != "model_text_format"}
                ),
                model_text_format=model_text_format,
            )
        if tool == "list_dev_ticket_events":
            return _tool_text(
                client.list_dev_ticket_events(**{key: value for key, value in args.items() if key != "model_text_format"}),
                model_text_format=model_text_format,
            )
        if tool == "create_dev_ticket":
            return _tool_text(client.create_dev_ticket(args))
        if tool == "operate_dev_ticket":
            raw_refs = args.get("evidence_refs")
            evidence_refs = [item for item in raw_refs if isinstance(item, Mapping)] if isinstance(raw_refs, list) else []
            return _tool_text(
                client.operate_dev_ticket(
                    str(args.get("ticket_id") or ""),
                    str(args.get("operation") or ""),
                    actor=_normalize_text(args.get("actor")),
                    payload=args.get("payload") if isinstance(args.get("payload"), Mapping) else {},
                    evidence_refs=evidence_refs,
                    expected_revision=(
                        int(args["expected_revision"])
                        if args.get("expected_revision") is not None
                        else None
                    ),
                )
            )
        if tool == "list_dev_ticket_artifacts":
            return _tool_text(client.list_dev_ticket_artifacts(_normalize_text(args.get("ticket_id"))))
        if tool == "get_dev_ticket_artifact":
            return _tool_text(client.get_dev_ticket_artifact(str(args.get("artifact_id") or "")))
        if tool == "context_resolve":
            return _tool_text(
                client.resolve_context({key: value for key, value in args.items() if key != "model_text_format"}),
                model_text_format=model_text_format,
            )
        if tool == "context_plan":
            return _tool_text(
                client.plan_context({key: value for key, value in args.items() if key != "model_text_format"}),
                model_text_format=model_text_format,
            )
        if tool == "context_compile":
            return _tool_text(
                client.compile_context({key: value for key, value in args.items() if key != "model_text_format"}),
                model_text_format=model_text_format,
            )
        if tool == "context_inspect":
            return _tool_text(
                client.inspect_context(str(args.get("run_ref") or "")),
                model_text_format=model_text_format,
            )
        if tool == "context_record_receipt":
            return _tool_text(client.record_context_receipt(args))
        if tool == "context_propose_memory":
            return _tool_text(client.propose_context_memory(args))
        if tool == "get_architecture_catalog":
            return _tool_text(
                client.get_adaos_dev_architecture_catalog(
                    query=_normalize_text(args.get("query")) or _normalize_text(self.profile.context_query),
                    roots=_normalize_unique(args.get("roots") if isinstance(args.get("roots"), list) else None),
                    depth=max(0, min(int(args.get("depth") or 1), 3)),
                    limit=max(1, min(int(args.get("limit") or 12), 24)),
                    cursor=_normalize_text(args.get("cursor")),
                    if_none_match=_normalize_text(args.get("if_none_match")),
                    since_digest=_normalize_text(args.get("since_digest")),
                ),
                model_text_format=model_text_format,
            )
        if tool == "get_sdk_metadata":
            task_scoped = bool(self.profile.task_id)
            return _tool_text(
                client.get_adaos_dev_sdk_metadata(
                    level=(
                        "mini"
                        if task_scoped
                        else str(args.get("level") or "std")
                    ),
                    query=(
                        _normalize_text(args.get("query"))
                        or _normalize_text(self.profile.context_query)
                    ),
                    limit=max(
                        1,
                        min(
                            int(args.get("limit") or 12),
                            24 if task_scoped else 64,
                        ),
                    ),
                    cursor=_normalize_text(args.get("cursor")),
                    purpose=(
                        "authoring"
                        if task_scoped
                        else str(args.get("purpose") or "authoring")
                    ),
                    consumer=(
                        "builder"
                        if task_scoped
                        else str(args.get("consumer") or "builder")
                    ),
                    if_none_match=_normalize_text(args.get("if_none_match")),
                    since_digest=_normalize_text(args.get("since_digest")),
                ),
                model_text_format="min_json" if task_scoped else model_text_format,
            )
        if tool == "search_descriptors":
            task_scoped = bool(self.profile.task_id)
            query = _normalize_text(args.get("query")) or _normalize_text(self.profile.context_query)
            if not query:
                raise ValueError("descriptor search query is required")
            raw_descriptor_ids = args.get("descriptor_ids")
            raw_kinds = args.get("kinds")
            payload = client.search_descriptors(
                query,
                descriptor_ids=_normalize_unique(
                    raw_descriptor_ids if isinstance(raw_descriptor_ids, list) else None
                ),
                kinds=_normalize_unique(raw_kinds if isinstance(raw_kinds, list) else None),
                limit=max(
                    1,
                    min(
                        int(args.get("limit") or (4 if task_scoped else 12)),
                        6 if task_scoped else 64,
                    ),
                ),
                cursor=_normalize_text(args.get("cursor")),
            )
            return _tool_text(
                payload,
                model_text_format="min_json" if task_scoped else model_text_format,
                model_payload=(
                    _descriptor_model_payload(payload, "search")
                    if task_scoped
                    else None
                ),
            )
        if tool == "get_descriptor_item":
            task_scoped = bool(self.profile.task_id)
            payload = client.get_descriptor_item(
                str(args.get("descriptor_id") or ""),
                str(args.get("item_id") or ""),
                level="std" if task_scoped else str(args.get("level") or "std"),
                purpose=(
                    "authoring"
                    if task_scoped
                    else str(args.get("purpose") or "authoring")
                ),
                consumer=(
                    "builder"
                    if task_scoped
                    else str(args.get("consumer") or "builder")
                ),
                **({"expected_source_digest": args["expected_source_digest"]}
                   if args.get("expected_source_digest") is not None else {}),
            )
            return _tool_text(
                payload,
                model_text_format="min_json" if task_scoped else model_text_format,
                model_payload=(
                    _descriptor_model_payload(payload, "descriptor_item")
                    if task_scoped
                    else None
                ),
            )
        if tool == "search_context":
            task_scoped = bool(self.profile.task_id)
            query = _normalize_text(args.get("query")) or _normalize_text(
                self.profile.context_query
            )
            if not query:
                raise ValueError("context search query is required")
            payload = client.search_context_capsules(
                query,
                subject_ref=_normalize_text(args.get("subject_ref")),
                kind=_normalize_text(args.get("kind")),
                trust_class=_normalize_text(args.get("trust_class")),
                limit=max(
                    1,
                    min(
                        int(args.get("limit") or (4 if task_scoped else 12)),
                        6 if task_scoped else 64,
                    ),
                ),
                offset=max(0, min(int(args.get("offset") or 0), 1_000_000)),
            )
            return _tool_text(
                payload,
                model_text_format="min_json" if task_scoped else model_text_format,
            )
        if tool == "get_context_capsule":
            payload = client.get_context_capsule(
                str(args.get("capsule_id") or "")
            )
            return _tool_text(
                payload,
                model_text_format="min_json" if self.profile.task_id else model_text_format,
            )
        if tool == "get_template_catalog":
            return _tool_text(client.get_adaos_dev_template_catalog())
        if tool == "get_public_skill_registry":
            return _tool_text(
                client.get_adaos_dev_public_skill_registry(
                    query=_normalize_text(args.get("query")) or _normalize_text(self.profile.context_query),
                    limit=max(1, min(int(args.get("limit") or 12), 24)),
                    cursor=_normalize_text(args.get("cursor")),
                    if_none_match=_normalize_text(args.get("if_none_match")),
                    since_digest=_normalize_text(args.get("since_digest")),
                )
            )
        if tool == "get_public_scenario_registry":
            return _tool_text(
                client.get_adaos_dev_public_scenario_registry(
                    query=_normalize_text(args.get("query")) or _normalize_text(self.profile.context_query),
                    limit=max(1, min(int(args.get("limit") or 12), 24)),
                    cursor=_normalize_text(args.get("cursor")),
                    if_none_match=_normalize_text(args.get("if_none_match")),
                    since_digest=_normalize_text(args.get("since_digest")),
                )
            )
        if tool == "get_named_entity_registry":
            return _tool_text(
                client.get_adaos_dev_named_entity_registry(
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    kind=_normalize_text(args.get("kind")),
                    limit=max(1, min(int(args.get("limit") or 20), 64)),
                    offset=max(0, min(int(args.get("offset") or 0), 1_000_000)),
                    include_conflicts=bool(args.get("include_conflicts", False)),
                ),
                model_text_format=model_text_format,
            )
        if tool == "get_nlu_authoring_context":
            raw_locales = args.get("preferred_locales")
            preferred_locales = _normalize_unique(raw_locales if isinstance(raw_locales, list) else None)
            return _tool_text(
                client.get_nlu_authoring_context(
                    target_id=_normalize_text(args.get("target_id")),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    kind=_normalize_text(args.get("kind")),
                    request_locale=_normalize_text(args.get("request_locale")),
                    preferred_locales=preferred_locales,
                    include_live=bool(args.get("include_live", True)),
                    include_hints=bool(args.get("include_hints", True)),
                ),
                model_text_format=model_text_format,
            )
        if tool == "check_nlu_phrase":
            raw_locales = args.get("preferred_locales")
            preferred_locales = _normalize_unique(raw_locales if isinstance(raw_locales, list) else None)
            return _tool_text(
                client.check_nlu_authoring_phrase(
                    str(args.get("text") or ""),
                    target_id=_normalize_text(args.get("target_id")),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    use_rasa=bool(args.get("use_rasa", True)),
                    emit_trace=bool(args.get("emit_trace", False)),
                    request_locale=_normalize_text(args.get("request_locale")),
                    preferred_locales=preferred_locales,
                )
            )
        if tool == "get_nlu_trace":
            return _tool_text(
                client.get_nlu_authoring_trace(
                    target_id=_normalize_text(args.get("target_id")),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    request_id=_normalize_text(args.get("request_id")),
                    candidate_id=_normalize_text(args.get("candidate_id")),
                    limit=int(args.get("limit") or 80),
                )
            )
        if tool == "get_nlu_dialog_context":
            return _tool_text(
                client.get_nlu_authoring_dialog_context(
                    target_id=_normalize_text(args.get("target_id")),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    request_id=_normalize_text(args.get("request_id")),
                    candidate_id=_normalize_text(args.get("candidate_id")),
                    limit=int(args.get("limit") or 25),
                )
            )
        if tool == "get_nlu_recent_failures":
            return _tool_text(
                client.get_nlu_authoring_recent_failures(
                    target_id=_normalize_text(args.get("target_id")),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    limit=int(args.get("limit") or 50),
                )
            )
        if tool == "lookup_desktop_registry":
            return _tool_text(
                client.get_desktop_registry_lookup(
                    target_id=_normalize_text(args.get("target_id")),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    include_live=bool(args.get("include_live", True)),
                )
            )
        if tool == "describe_skill_nlu":
            return _tool_text(
                client.describe_skill_nlu(
                    str(args.get("skill_id") or ""),
                    target_id=_normalize_text(args.get("target_id")),
                )
            )
        if tool == "describe_scenario_nlu":
            return _tool_text(
                client.describe_scenario_nlu(
                    str(args.get("scenario_id") or ""),
                    target_id=_normalize_text(args.get("target_id")),
                )
            )
        if tool == "describe_sdk_surface":
            return _tool_text(
                client.describe_sdk_surface(
                    target_id=_normalize_text(args.get("target_id")),
                    level=str(args.get("level") or "std"),
                )
            )
        if tool == "list_nlu_templates":
            return _tool_text(
                client.list_nlu_authoring_templates(
                    target_id=_normalize_text(args.get("target_id")),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    owner_type=_normalize_text(args.get("owner_type")),
                    owner_id=_normalize_text(args.get("owner_id")),
                    include_system_actions=bool(args.get("include_system_actions", True)),
                )
            )
        if tool == "list_nlu_training_targets":
            return _tool_text(
                client.list_nlu_authoring_training_targets(
                    target_id=_normalize_text(args.get("target_id")),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    include_system_actions=bool(args.get("include_system_actions", True)),
                )
            )
        if tool == "preview_nlu_template_patch":
            target = args.get("target") if isinstance(args.get("target"), Mapping) else {}
            slots = args.get("slots") if isinstance(args.get("slots"), Mapping) else {}
            return _tool_text(
                client.preview_nlu_authoring_template_patch(
                    target_id=_normalize_text(args.get("target_id")),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    operation=str(args.get("operation") or ""),
                    target=target,
                    intent=str(args.get("intent") or ""),
                    text=_normalize_text(args.get("text")),
                    pattern=_normalize_text(args.get("pattern")),
                    slots=slots,
                    base_fingerprint=_normalize_text(args.get("base_fingerprint")),
                )
            )
        if tool == "preview_desktop_action":
            params = args.get("params") if isinstance(args.get("params"), Mapping) else {}
            return _tool_text(
                client.preview_desktop_action(
                    target_id=_normalize_text(args.get("target_id")),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    action_id=_normalize_text(args.get("action_id")),
                    intent=_normalize_text(args.get("intent")),
                    host_action=_normalize_text(args.get("host_action")),
                    params=params,
                )
            )
        if tool == "add_device_alias":
            return _tool_text(
                client.add_nlu_authoring_device_alias(
                    device_ref=str(args.get("device_ref") or ""),
                    alias=str(args.get("alias") or ""),
                    locale=_normalize_text(args.get("locale")),
                    actor=_normalize_text(args.get("actor")),
                    base_fingerprint=_normalize_text(args.get("base_fingerprint")),
                    dry_run=bool(args.get("dry_run")),
                )
            )
        if tool == "remove_device_alias":
            return _tool_text(
                client.remove_nlu_authoring_device_alias(
                    device_ref=str(args.get("device_ref") or ""),
                    alias=str(args.get("alias") or ""),
                    locale=_normalize_text(args.get("locale")),
                    actor=_normalize_text(args.get("actor")),
                    base_fingerprint=_normalize_text(args.get("base_fingerprint")),
                    dry_run=bool(args.get("dry_run")),
                )
            )
        if tool == "deprecate_device_alias":
            return _tool_text(
                client.deprecate_nlu_authoring_device_alias(
                    device_ref=str(args.get("device_ref") or ""),
                    alias=str(args.get("alias") or ""),
                    locale=_normalize_text(args.get("locale")),
                    actor=_normalize_text(args.get("actor")),
                    base_fingerprint=_normalize_text(args.get("base_fingerprint")),
                    dry_run=bool(args.get("dry_run")),
                )
            )
        if tool == "get_profileops_status":
            return _tool_text(client.get_profileops_status(self._effective_target_id(args)))
        if tool == "list_profileops_sessions":
            return _tool_text(
                client.list_profileops_sessions(
                    self._effective_target_id(args),
                    state=_normalize_text(args.get("state")),
                    suspected_only=bool(args.get("suspected_only")),
                )
            )
        if tool == "get_profileops_session":
            return _tool_text(client.get_profileops_session(self._effective_target_id(args), str(args.get("session_id") or "")))
        if tool == "list_profileops_incidents":
            return _tool_text(client.list_profileops_incidents(self._effective_target_id(args)))
        if tool == "list_profileops_artifacts":
            return _tool_text(client.list_profileops_artifacts(self._effective_target_id(args), str(args.get("session_id") or "")))
        if tool == "get_profileops_artifact":
            return _tool_text(
                client.get_profileops_artifact(
                    self._effective_target_id(args),
                    str(args.get("session_id") or ""),
                    str(args.get("artifact_id") or ""),
                    offset=int(args.get("offset") or 0),
                    max_bytes=int(args.get("max_bytes") or 256 * 1024),
                )
            )
        if tool == "start_profileops_session":
            return _tool_text(
                client.start_profileops_session(
                    self._effective_target_id(args),
                    profile_mode=str(args.get("profile_mode") or "sampled_profile"),
                    reason=str(args.get("reason") or "root_mcp.memory.start"),
                    trigger_source=str(args.get("trigger_source") or "root_mcp"),
                )
            )
        if tool == "stop_profileops_session":
            return _tool_text(
                client.stop_profileops_session(
                    self._effective_target_id(args),
                    str(args.get("session_id") or ""),
                    reason=str(args.get("reason") or "root_mcp.memory.stop"),
                )
            )
        if tool == "retry_profileops_session":
            return _tool_text(
                client.retry_profileops_session(
                    self._effective_target_id(args),
                    str(args.get("session_id") or ""),
                    reason=str(args.get("reason") or "root_mcp.memory.retry"),
                )
            )
        if tool == "publish_profileops_session":
            return _tool_text(
                client.publish_profileops_session(
                    self._effective_target_id(args),
                    str(args.get("session_id") or ""),
                    reason=str(args.get("reason") or "root_mcp.memory.publish"),
                )
            )
        if tool == "list_managed_targets":
            return _tool_text(client.list_managed_targets(environment=_normalize_text(args.get("environment"))))
        if tool == "get_managed_target":
            return _tool_text(client.get_managed_target(self._effective_target_id(args)))
        if tool == "get_operational_surface":
            return _tool_text(client.get_operational_surface(self._effective_target_id(args)))
        if tool == "get_status":
            return _tool_text(client.get_target_status(self._effective_target_id(args)))
        if tool == "get_runtime_summary":
            return _tool_text(client.get_target_runtime_summary(self._effective_target_id(args)))
        if tool == "get_activity_log":
            return _tool_text(
                client.get_target_activity_log(
                    self._effective_target_id(args),
                    limit=int(args.get("limit") or 50),
                    errors_only=bool(args.get("errors_only")),
                )
            )
        if tool == "get_capability_usage_summary":
            return _tool_text(
                client.get_target_capability_usage_summary(
                    self._effective_target_id(args),
                    limit=int(args.get("limit") or 200),
                )
            )
        if tool == "get_logs":
            return _tool_text(
                client.get_target_logs(
                    self._effective_target_id(args),
                    tail=int(args.get("tail") or 200),
                )
            )
        if tool == "run_healthchecks":
            return _tool_text(client.run_target_healthchecks(self._effective_target_id(args)))
        if tool == "recent_audit":
            return _tool_text(
                client.recent_audit(
                    limit=int(args.get("limit") or 50),
                    tool_id=_normalize_text(args.get("tool_id")),
                    trace_id=_normalize_text(args.get("trace_id")),
                    target_id=self.profile.target_id,
                    subnet_id=self.profile.subnet_id,
                )
            )
        if tool == "get_yjs_load_mark_history":
            return _tool_text(
                client.get_yjs_load_mark_history(
                    limit=int(args.get("limit") or 100),
                    webspace_id=_normalize_text(args.get("webspace_id")),
                    kind=_normalize_text(args.get("kind")),
                    bucket_id=_normalize_text(args.get("bucket_id")),
                    display_contains=_normalize_text(args.get("display_contains")),
                    status=_normalize_text(args.get("status")),
                    last_source=_normalize_text(args.get("last_source")),
                    since_ts=float(args["since_ts"]) if args.get("since_ts") is not None else None,
                    until_ts=float(args["until_ts"]) if args.get("until_ts") is not None else None,
                )
            )
        if tool == "get_yjs_logs":
            return _tool_text(
                client.get_yjs_logs(
                    limit=int(args.get("limit") or 5),
                    lines=int(args.get("lines") or 200),
                    contains=_normalize_text(args.get("contains")),
                    query=_normalize_text(args.get("query")),
                    cursor=_normalize_text(args.get("cursor")),
                    page_size=int(args.get("page_size") or 50),
                    file=_normalize_text(args.get("file")),
                    scope=_default_log_scope(args.get("scope")),
                    include_hub=bool(args["include_hub"]) if "include_hub" in args else None,
                )
            )
        if tool == "get_skill_logs":
            return _tool_text(
                client.get_skill_logs(
                    limit=int(args.get("limit") or 5),
                    lines=int(args.get("lines") or 200),
                    skill=_normalize_text(args.get("skill")),
                    contains=_normalize_text(args.get("contains")),
                    query=_normalize_text(args.get("query")),
                    cursor=_normalize_text(args.get("cursor")),
                    page_size=int(args.get("page_size") or 50),
                    file=_normalize_text(args.get("file")),
                    scope=_default_log_scope(args.get("scope")),
                    include_hub=bool(args["include_hub"]) if "include_hub" in args else None,
                )
            )
        if tool == "get_adaos_logs":
            return _tool_text(
                client.get_adaos_logs(
                    limit=int(args.get("limit") or 5),
                    lines=int(args.get("lines") or 200),
                    contains=_normalize_text(args.get("contains")),
                    query=_normalize_text(args.get("query")),
                    cursor=_normalize_text(args.get("cursor")),
                    page_size=int(args.get("page_size") or 50),
                    file=_normalize_text(args.get("file")),
                    scope=_default_log_scope(args.get("scope")),
                    include_hub=bool(args["include_hub"]) if "include_hub" in args else None,
                )
            )
        if tool == "get_events_logs":
            return _tool_text(
                client.get_events_logs(
                    limit=int(args.get("limit") or 5),
                    lines=int(args.get("lines") or 200),
                    contains=_normalize_text(args.get("contains")),
                    query=_normalize_text(args.get("query")),
                    cursor=_normalize_text(args.get("cursor")),
                    page_size=int(args.get("page_size") or 50),
                    file=_normalize_text(args.get("file")),
                    scope=_default_log_scope(args.get("scope")),
                    include_hub=bool(args["include_hub"]) if "include_hub" in args else None,
                )
            )
        if tool == "get_subnet_info":
            return _tool_text(client.get_subnet_info(target_id=_normalize_text(args.get("target_id"))))
        if tool == "get_subnet_analysis_health":
            return _tool_text(
                client.get_subnet_analysis_health(
                    target_id=_normalize_text(args.get("target_id")),
                    probe_logs=bool(args["probe_logs"]) if "probe_logs" in args else True,
                    lines=int(args.get("lines") or 20),
                    include_hub=bool(args["include_hub"]) if "include_hub" in args else True,
                )
            )
        if tool == "get_subnet_timeline":
            return _tool_text(
                client.get_subnet_timeline(
                    target_id=_normalize_text(args.get("target_id")),
                    limit=int(args.get("limit") or 100),
                    include_control_reports=bool(args["include_control_reports"]) if "include_control_reports" in args else True,
                    include_profile_ops=bool(args["include_profile_ops"]) if "include_profile_ops" in args else True,
                )
            )
        if tool == "get_subnet_diagnostics":
            return _tool_text(
                client.get_subnet_diagnostics(
                    target_id=_normalize_text(args.get("target_id")),
                    session_limit=int(args.get("session_limit") or 5),
                )
            )
        raise KeyError(tool)

    def handle_request(self, request: Mapping[str, Any]) -> dict[str, Any] | None:
        method = str(request.get("method") or "").strip()
        request_id = request.get("id")
        params = request.get("params")
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": self.profile.server_name, "version": "0.1.0"},
                    "instructions": self.instructions(),
                }
                return {"jsonrpc": "2.0", "id": request_id, "result": result}
            if method == "ping":
                return {"jsonrpc": "2.0", "id": request_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": self.tool_definitions()}}
            if method == "resources/list":
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"resources": self.resource_definitions()},
                }
            if method == "resources/read":
                payload = dict(params or {})
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": self.read_resource(str(payload.get("uri") or "")),
                }
            if method == "tools/call":
                payload = dict(params or {})
                name = str(payload.get("name") or "").strip()
                arguments = payload.get("arguments")
                return {"jsonrpc": "2.0", "id": request_id, "result": self.call_tool(name, arguments)}
            if method.startswith("notifications/"):
                return None
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"Method not supported: {method}"},
            }
        except Exception as exc:
            if method == "tools/call":
                error_payload = {
                    "ok": False,
                    "error": {
                        "message": str(exc),
                        "type": exc.__class__.__name__,
                    },
                }
                return {"jsonrpc": "2.0", "id": request_id, "result": _tool_text(error_payload, error=True)}
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32000, "message": str(exc)},
            }


def _read_framed_message(stream: BinaryIO) -> dict[str, Any] | None:
    headers: dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in {b"\r\n", b"\n"}:
            break
        try:
            key, value = line.decode("utf-8").split(":", 1)
        except ValueError:
            continue
        headers[key.strip().lower()] = value.strip()
    try:
        length = int(headers.get("content-length") or "0")
    except ValueError:
        length = 0
    if length <= 0:
        return None
    body = stream.read(length)
    if not body:
        return None
    return json.loads(body.decode("utf-8"))


def _write_framed_message(stream: BinaryIO, payload: Mapping[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\nContent-Type: application/json\r\n\r\n".encode("ascii")
    stream.write(header)
    stream.write(body)
    stream.flush()


def serve_codex_stdio_bridge(profile: CodexBridgeProfile | None = None) -> None:
    bridge = CodexRootMcpBridge(profile or load_codex_bridge_profile())
    input_stream = sys.stdin.buffer
    output_stream = sys.stdout.buffer
    while True:
        message = _read_framed_message(input_stream)
        if message is None:
            return
        response = bridge.handle_request(message)
        if response is not None:
            _write_framed_message(output_stream, response)


__all__ = [
    "CodexBridgeProfile",
    "CodexRootMcpBridge",
    "DEFAULT_CODEX_TARGET_CAPABILITIES",
    "build_codex_stdio_command",
    "default_profile_paths",
    "load_codex_bridge_profile",
    "serve_codex_stdio_bridge",
    "write_codex_bridge_profile",
]
