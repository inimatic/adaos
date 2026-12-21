"""Owner controls and observations for the RU Dedicated CPU pilot."""

from __future__ import annotations

import hashlib
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from adaos.sdk import access
from adaos.sdk.core._ctx import require_ctx
from adaos.services.agent_context import use_ctx
from adaos.services.desktop_access import require_sdk_desktop
from adaos.services.join_codes import create as create_join_code
from adaos.services.policy.caller import CallerAccessDenied, current_caller_scope
from adaos.services.policy.invocation import current_accepted_executor_facts, current_envelope
from adaos.services.policy.skill_capabilities import require_skill_capability
from adaos.services.root.client import RootHttpClient, RootHttpError
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment
from adaos.services.subnet.link_manager import get_hub_link_manager
from adaos.services.tool_continuations import is_admitted_development_mutation


_ROUTE = "/v1/dedicated-cpu"
_observations: dict[tuple[str, str], dict | None] = {}
_observation_lock = Lock()


def _scope(ctx: Any) -> tuple[str, str]:
    return str(ctx.config.subnet_id), str(getattr(ctx.config, "zone_id", ""))


def _client(ctx: Any) -> RootHttpClient:
    config = ctx.config
    client = RootHttpClient.from_hub_config(config) if config.role == "hub" else None
    if client is None:
        raise RootHttpError("A registered Hub is required", status_code=503, error_code="cloud_hub_required")
    return client


def _status(ctx: Any) -> dict:
    result = _client(ctx).request("POST", _ROUTE, json={"action": "status"}, timeout=8)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RootHttpError("Cloud node status is unavailable", status_code=503, error_code="cloud_controller_unavailable")
    node = result.get("node")
    if node:
        member_id = node.get("member_id")
        node["connected"] = bool(member_id and get_hub_link_manager().is_connected(member_id))
        node = dict(node)
    with _observation_lock:
        _observations[_scope(ctx)] = node
    return result


def status() -> dict:
    """Return the provider lifecycle state without exposing controller credentials."""
    access.require("workspace.read")
    try:
        return _status(require_ctx())
    except RootHttpError as error:
        return {"ok": False, "node": None, "can_allocate": False,
                "error": error.error_code or "cloud_controller_unavailable"}


def observed_node() -> dict | None:
    """Use the most recent cloud observation alongside the local membership projection."""
    access.require("workspace.read")
    ctx = require_ctx()
    if ctx.config.role != "hub":
        return None
    with _observation_lock:
        node = _observations.get(_scope(ctx))
        return dict(node) if node else None


def quote(offer_id: str) -> dict:
    """Read the selected configuration and subscription decision from zonal Root."""
    access.require("workspace.read")
    try:
        return _client(require_ctx()).request("POST", _ROUTE, json={"action": "quote", "offer_id": offer_id}, timeout=8)
    except RootHttpError as error:
        return {"ok": False, "reason": error.error_code or "cloud_controller_unavailable"}


def _require_desktop_admin(ctx: Any) -> None:
    access.require("workspace.write")
    require_skill_capability(ctx, "desktop.settings.write")
    scope = current_caller_scope()
    envelope = current_envelope()
    if scope is None or scope.kind != "webspace" or envelope is None or envelope.effect != "external_write":
        raise CallerAccessDenied("cloud_node_admin_required")
    require_sdk_desktop(scope.id, administer=True, capability="desktop.settings.write")


def _reviewed_node(node: dict) -> dict:
    keys = ("cloud_node_id", "member_id", "incarnation")
    return {f"expected_{key}": node[key] for key in keys if node.get(key) is not None}


def _confirm_member_departure(ctx: Any, node: dict) -> None:
    from adaos.services.access_links import delete_member_link, member_departure
    from adaos.services.node_departure import report_deleted_node_to_root

    member = node.get("member_id")
    operation = node.get("operation_id")
    if not member or not operation:
        raise RootHttpError("Released membership identity is unavailable", status_code=409,
                            error_code="cloud_member_departure_unconfirmed")
    subnet = str(ctx.config.subnet_id)
    owner = getattr(ctx, "authority_context", None) or ctx
    with use_ctx(owner):
        departure = member_departure(member) or delete_member_link(member, operation_id=operation, subnet_id=subnet)
        if departure.get("node_id") != member or departure.get("subnet_id") != subnet:
            raise RootHttpError("The terminal membership record changed", status_code=409, error_code="cloud_node_state_conflict")
        try:
            confirmation = report_deleted_node_to_root(departure, role="member")
        except RuntimeError as error:
            raise RootHttpError("Member departure remains unconfirmed", status_code=503,
                                error_code="cloud_member_departure_unconfirmed") from error
        if confirmation.get("status") != "confirmed":
            raise RootHttpError("Member departure remains unconfirmed", status_code=503,
                                error_code="cloud_member_departure_unconfirmed")


def _erase_retired_profile(ctx: Any, node: dict) -> dict:
    _confirm_member_departure(ctx, node)
    erase_id = str(uuid5(NAMESPACE_URL, f"adaos:dedicated-profile-erase:{ctx.config.subnet_id}:{node['operation_id']}"))
    return _client(ctx).request("POST", _ROUTE, json={"action": "erase", "operation_id": erase_id,
                                                      **_reviewed_node(node)}, timeout=10)


def _released_enrolled_node(snapshot: dict, node: dict) -> bool:
    return (snapshot.get("controller_online") is True and bool(node.get("member_id"))
            and node.get("phase") == "released" and node.get("billing_state") == "released"
            and node.get("profile_saved") is False)


def change(action: str, *, confirmed_hourly_kopecks: int | None = None, expected_member_id: str | None = None,
           expected_incarnation: int | None = None, offer_id: str | None = None, idle_stop_enabled: bool | None = None) -> dict:
    """Submit a reviewed operation on the displayed Dedicated node incarnation."""
    ctx = require_ctx()
    _require_desktop_admin(ctx)
    request = access.invocation() or {}
    request_id = request.get("idempotency_key") or request.get("request_id")
    if not request_id or action not in {"create", "start", "stop", "force_stop", "idle_policy", "delete"}:
        raise ValueError("a supported cloud node operation requires an invocation identity")
    if action in {"force_stop", "idle_policy"} and (not expected_member_id or expected_incarnation is None):
        return {"ok": False, "error": "cloud_node_state_conflict"}
    if (action == "idle_policy" and type(idle_stop_enabled) is not bool
            or action != "idle_policy" and idle_stop_enabled is not None):
        return {"ok": False, "error": "cloud_idle_policy_invalid"}
    subnet_id = str(ctx.config.subnet_id)
    operation_id = str(uuid5(NAMESPACE_URL, f"adaos:dedicated-cpu:{subnet_id}:{action}:{request_id}"))
    try:
        snapshot = _status(ctx)
        node = snapshot.get("node") or {}
        operation = snapshot.get("operation") or {}
        if ((expected_member_id and expected_member_id != node.get("member_id"))
                or expected_incarnation is not None and (type(expected_incarnation) is not int
                                                        or expected_incarnation != node.get("incarnation"))):
            return {"ok": False, "error": "cloud_node_state_conflict"}
        if action == "delete" and node.get("phase") == "retiring" and not operation:
            return _erase_retired_profile(ctx, node)
        if operation_id in (node.get("operation_id"), operation.get("operation_id")):
            if action == "delete" and not operation and _released_enrolled_node(snapshot, node):
                _confirm_member_departure(ctx, node)
            return {**snapshot, "operation_id": operation_id}
        if operation:
            return {"ok": False, "error": "cloud_node_state_conflict"}
        body = {"action": action, "operation_id": operation_id}
        if action != "create":
            body.update(_reviewed_node(node))
        if action == "idle_policy":
            body["idle_stop_enabled"] = idle_stop_enabled
        if action in {"create", "start"}:
            if not snapshot.get("controller_online"):
                return {"ok": False, "error": "cloud_controller_unavailable"}
            if offer_id is None:
                if not snapshot.get("can_allocate"):
                    return {"ok": False, "error": "cloud_cpu_entitlement_required"}
                offer = snapshot.get("offer") or {}
            else:
                offer = next((item for item in snapshot.get("offers", ()) if item.get("id") == offer_id), {})
                if not offer.get("available"):
                    return {"ok": False, "error": "cloud_offer_unavailable"}
                if offer.get("entitled") is None:
                    return {"ok": False, "error": "cloud_entitlement_unavailable"}
                if not offer["entitled"]:
                    return {"ok": False, "error": "cloud_cpu_entitlement_required"}
                body["offer_id"] = offer_id
            if type(confirmed_hourly_kopecks) is not int or confirmed_hourly_kopecks != offer.get("hourly_kopecks"):
                return {"ok": False, "error": "cloud_cpu_quote_confirmation_required"}
            body["confirmed_hourly_kopecks"] = confirmed_hourly_kopecks
        client = _client(ctx)
        if action == "create":
            if node and node.get("phase") not in {"failed", "released"}:
                return {"ok": False, "error": "cloud_node_state_conflict"}
            if node.get("phase") == "released" and node.get("member_id"):
                if not _released_enrolled_node(snapshot, node):
                    return {"ok": False, "error": "cloud_member_departure_unconfirmed"}
                _confirm_member_departure(ctx, node)
            member_id = str(uuid5(NAMESPACE_URL, f"adaos:member:{operation_id}"))
            admission = client.request("POST", "/v1/subnets/join-code",
                                       json={"ttl_minutes": 30, "length": 12}, timeout=8)
            owner = getattr(ctx, "authority_context", None) or ctx
            pairing = create_join_code(subnet_id=subnet_id, ttl_seconds=1800, member_node_id=member_id, ctx=owner)
            root_url = client.base_url.rstrip("/")
            body["pairing"] = {"registration_url": root_url, "registration_code": str(admission["code"]).replace("-", ""),
                               "url": f"{root_url}/hubs/{subnet_id}", "code": pairing.code.replace("-", ""),
                               "member_id": member_id}
        accepted = client.request("POST", _ROUTE, json=body, timeout=10)
        if action != "delete" or not node.get("member_id") or not accepted.get("ok"):
            return accepted
        deadline = monotonic() + 8
        while monotonic() < deadline:
            observed = _status(ctx)
            checked = observed.get("node") or {}
            if _reviewed_node(checked) != _reviewed_node(node):
                break
            if checked.get("operation_id") == operation_id and not observed.get("operation"):
                if checked.get("phase") == "retiring":
                    return _erase_retired_profile(ctx, checked)
                if _released_enrolled_node(observed, checked):
                    _confirm_member_departure(ctx, checked)
                    return accepted
            sleep(0.5)
        return accepted
    except RootHttpError as error:
        return {"ok": False, "error": error.error_code or "cloud_operation_unconfirmed", "operation_id": operation_id}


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
    return {**result, "incarnation": node.get("incarnation")}


def stop_when_idle(cloud_node_id: str, *, settled_batch: str, expected_incarnation: int | None = None) -> dict:
    """Stop the instance that served a settled batch when it is still current."""
    if expected_incarnation is not None and (type(expected_incarnation) is not int or expected_incarnation < 1):
        raise ValueError("Invalid Dedicated workload incarnation")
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
    if expected_incarnation is not None and node.get("incarnation") != expected_incarnation:
        return {"ok": True, "node": node, "stale_batch": True}
    operation = str(uuid5(NAMESPACE_URL, f"adaos:dedicated-idle:{ctx.config.subnet_id}:{cloud_node_id}:{settled_batch}"))
    return _client(ctx).request("POST", _ROUTE, json={"action": "stop", "operation_id": operation, **_reviewed_node(node)}, timeout=8)
