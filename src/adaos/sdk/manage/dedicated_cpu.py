"""Owner controls and observations for the RU Dedicated CPU pilot."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from adaos.sdk import access
from adaos.sdk.core._ctx import require_ctx
from adaos.services.desktop_access import require_sdk_desktop
from adaos.services.join_codes import create as create_join_code
from adaos.services.policy.caller import CallerAccessDenied, current_caller_scope
from adaos.services.policy.invocation import current_accepted_executor_facts, current_envelope
from adaos.services.policy.skill_capabilities import require_skill_capability
from adaos.services.root.client import RootHttpClient, RootHttpError
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment
from adaos.services.subnet.link_manager import get_hub_link_manager
from adaos.services.tool_continuations import is_admitted_development_mutation


def _client(ctx: Any) -> RootHttpClient:
    config = ctx.config
    client = RootHttpClient.from_hub_config(config) if config.role == "hub" else None
    if client is None:
        raise RootHttpError("A registered Hub is required", status_code=503, error_code="cloud_hub_required")
    return client


def _status(ctx: Any) -> dict:
    result = _client(ctx).request("POST", "/v1/dedicated-cpu", json={"action": "status"}, timeout=8)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RootHttpError("Cloud node status is unavailable", status_code=503, error_code="cloud_controller_unavailable")
    node = result.get("node")
    if node:
        member_id = node.get("member_id")
        node["connected"] = bool(member_id and get_hub_link_manager().is_connected(member_id))
    return result


def status() -> dict:
    """Return the provider lifecycle state without exposing controller credentials."""
    access.require("workspace.read")
    try:
        return _status(require_ctx())
    except RootHttpError as error:
        return {"ok": False, "node": None, "can_allocate": False,
                "error": error.error_code or "cloud_controller_unavailable"}


def _require_desktop_admin(ctx: Any) -> None:
    access.require("workspace.write")
    require_skill_capability(ctx, "desktop.settings.write")
    scope = current_caller_scope()
    envelope = current_envelope()
    if scope is None or scope.kind != "webspace" or envelope is None or envelope.effect != "external_write":
        raise CallerAccessDenied("cloud_node_admin_required")
    require_sdk_desktop(scope.id, administer=True, capability="desktop.settings.write")


def change(action: str, *, confirmed_hourly_kopecks: int | None = None, expected_member_id: str | None = None) -> dict:
    """Submit a reviewed create, start, or drain-and-stop intent."""
    ctx = require_ctx()
    _require_desktop_admin(ctx)
    request = access.invocation() or {}
    request_id = request.get("idempotency_key") or request.get("request_id")
    if not request_id or action not in {"create", "start", "stop", "delete"}:
        raise ValueError("a supported cloud node operation requires an invocation identity")
    try:
        snapshot = _status(ctx)
        if action in {"create", "start"} and not snapshot.get("can_allocate"):
            return {"ok": False, "error": "cloud_cpu_entitlement_required"}
        if expected_member_id and expected_member_id != (snapshot.get("node") or {}).get("member_id"):
            return {"ok": False, "error": "cloud_node_state_conflict"}
        subnet_id = str(ctx.config.subnet_id)
        operation_id = str(uuid5(NAMESPACE_URL, f"adaos:dedicated-cpu:{subnet_id}:{action}:{request_id}"))
        body = {"action": action, "operation_id": operation_id}
        if action in {"create", "start"}:
            offer = snapshot.get("offer") or {}
            if type(confirmed_hourly_kopecks) is not int or confirmed_hourly_kopecks != offer.get("hourly_kopecks"):
                return {"ok": False, "error": "cloud_cpu_quote_confirmation_required"}
            body["confirmed_hourly_kopecks"] = confirmed_hourly_kopecks
        client = _client(ctx)
        if action == "create":
            existing = snapshot.get("node")
            if existing and existing.get("operation_id") == operation_id:
                return snapshot
            if existing and existing.get("phase") not in {"failed", "released"}:
                return {"ok": False, "error": "cloud_node_state_conflict"}
            member_id = str(uuid5(NAMESPACE_URL, f"adaos:member:{operation_id}"))
            admission = client.request("POST", "/v1/subnets/join-code",
                                       json={"ttl_minutes": 30, "length": 12}, timeout=8)
            owner = getattr(ctx, "authority_context", None) or ctx
            pairing = create_join_code(subnet_id=subnet_id, ttl_seconds=1800, member_node_id=member_id, ctx=owner)
            root_url = client.base_url.rstrip("/")
            body["pairing"] = {"registration_url": root_url, "registration_code": str(admission["code"]).replace("-", ""),
                               "url": f"{root_url}/hubs/{subnet_id}", "code": pairing.code.replace("-", ""),
                               "member_id": member_id}
        return client.request("POST", "/v1/dedicated-cpu", json=body, timeout=10)
    except RootHttpError as error:
        return {"ok": False, "error": error.error_code or "cloud_operation_unconfirmed"}


def _require_development_owner(ctx: Any, reason: str) -> str:
    current = ctx.skill_ctx.get()
    request = access.invocation() or {}
    desktop = request.get("webspace_id")
    if current is None or not desktop or not is_admitted_development_mutation(current.name):
        raise CallerAccessDenied(reason)
    dev_root = ctx.paths.dev_skills_dir().resolve()
    active = Path(current.path).resolve()
    runtime_root = SkillRuntimeEnvironment(skills_root=dev_root, skill_name=current.name).runtime_root.resolve()
    if active.name != current.name or not active.is_relative_to(dev_root) or (
        active.parent != dev_root and not active.is_relative_to(runtime_root)
    ):
        raise CallerAccessDenied(reason)
    require_sdk_desktop(desktop, administer=True)
    return f"skill:{current.name}"


def _workload_file_digest(ctx: Any, component_ref: str, files: tuple[str, ...]) -> str:
    current = ctx.skill_ctx.get()
    if current is None or component_ref != f"skill:{current.name}":
        raise CallerAccessDenied("dedicated_workload_component_required")
    root = Path(current.path).resolve()
    digest = hashlib.sha256()
    if len(files) > 16 or len(files) != len(set(files)):
        raise ValueError("a bounded workload file selection is required")
    for item in sorted(files):
        relative = Path(item)
        source = (root / relative).resolve()
        if (relative.as_posix() != item or relative.is_absolute() or ".." in relative.parts or relative.suffix != ".py"
                or not source.is_relative_to(root) or not source.is_file() or source.stat().st_size > 131_072):
            raise ValueError("workload files must belong to the active skill source")
        digest.update(item.encode() + b"\x00" + hashlib.sha256(source.read_bytes()).digest())
    return "sha256:" + digest.hexdigest()


def workload(cloud_node_id: str, *, files: tuple[str, ...] = ()) -> dict:
    """Resolve the approved Application or DEV workload for a managed member."""
    from adaos.services.execution.dedicated_workload import METHOD

    ctx = require_ctx()
    access.require("workspace.write")
    require_skill_capability(ctx, "execution.jobs")
    envelope = current_envelope()
    grant_required = "dedicated_workload_application_grant_required"
    if envelope is None:
        if not files:
            raise CallerAccessDenied(grant_required)
        component_ref = _require_development_owner(ctx, grant_required)
        package_digest = _workload_file_digest(ctx, component_ref, files)
    else:
        facts = current_accepted_executor_facts()
        if facts is None or "execution.jobs" not in facts.grant.permission_ceiling:
            raise CallerAccessDenied(grant_required)
        component_ref = envelope.binding.component_ref
        package_digest = _workload_file_digest(ctx, component_ref, files) if files else envelope.binding.package_digest
    node = _status(ctx).get("node") or {}
    if node.get("cloud_node_id") != cloud_node_id or node.get("phase") != "ready" or not node.get("connected"):
        raise RuntimeError("dedicated_workload_node_unavailable")
    member = node["member_id"]
    manager = get_hub_link_manager()
    link = manager.application_execution_link_ref(member, require_protocol=True)
    if link is None:
        raise RuntimeError("dedicated_workload_link_unavailable")
    requested = {"component_ref": component_ref, "package_digest": package_digest}
    result = manager.rpc_call_sync(member, method=METHOD, params=requested, timeout=6, expected_link_ref=link)
    if (not isinstance(result, dict) or result.get("node_id") != member
            or any(result.get(key) != value for key, value in requested.items())):
        raise RuntimeError("dedicated_workload_receipt_mismatch")
    return result


def stop_when_idle(cloud_node_id: str, *, settled_batch: str) -> dict:
    ctx = require_ctx()
    access.require("workspace.write")
    require_skill_capability(ctx, "execution.dedicated.stop_idle")
    owner_required = "dedicated_idle_stop_owner_required"
    if current_envelope() is None:
        _require_development_owner(ctx, owner_required)
    else:
        scope = current_caller_scope()
        if scope is None or scope.kind != "webspace":
            raise CallerAccessDenied(owner_required)
        require_sdk_desktop(scope.id, administer=True)
    snapshot = _status(ctx)
    node = snapshot.get("node") or {}
    if node.get("cloud_node_id") != cloud_node_id or node.get("phase") != "ready":
        return {"ok": True, "node": node}
    operation = str(uuid5(NAMESPACE_URL, f"adaos:dedicated-idle:{ctx.config.subnet_id}:{cloud_node_id}:{settled_batch}"))
    return _client(ctx).request("POST", "/v1/dedicated-cpu", json={"action": "stop", "operation_id": operation}, timeout=8)
