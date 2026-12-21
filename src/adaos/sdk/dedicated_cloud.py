"""Root-mediated Dedicated observations and operator lifecycle controls."""

from __future__ import annotations

import os
import re
from uuid import NAMESPACE_URL, UUID, uuid5

from adaos.sdk import access
from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.root.management import require_operator
from adaos.services.desktop_access import require_sdk_desktop
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.policy.invocation import current_envelope
from adaos.services.policy.skill_capabilities import require_skill_capability
from adaos.services.root.client import RootHttpClient, RootHttpError


_PATH = "/v1/root_mgmnt/dedicated-cloud"
_SCHEMA = "adaos.dedicated.cloud-observation.v1"


class ObservationUnavailable(RuntimeError):
    """A Root observation could not be confirmed."""

    def __init__(self, code: str = "cloud_observation_unavailable"):
        super().__init__(code)
        self.code = code


def _require_operator() -> None:
    ctx = require_ctx("sdk.dedicated_cloud")
    require_skill_capability(ctx, "external_provider.use")
    identity = access.application()
    skill = ctx.skill_ctx.get()
    if not identity or identity.get("application_id") != "infra_ops" or getattr(skill, "name", "") != "infra_ops_skill":
        raise CallerAccessDenied("infrastructure_cloud_scope_required")
    require_operator()


def require_observer() -> None:
    """Authorize process-local observation and retained incident data."""
    envelope = current_envelope()
    permission = "workspace.write" if envelope is not None and envelope.permission_id == "workspace.write" else "workspace.read"
    access.require(permission)
    _require_operator()


def _request(method: str, *, payload: dict | None = None) -> dict:
    _require_operator()
    if method == "POST":
        _require_desktop_write()
    elif method != "GET" or payload is not None:
        raise ValueError("Invalid cloud operator request")
    token = str(os.getenv("ROOT_MGMNT_TOKEN") or os.getenv("ROOT_TOKEN") or "").strip()
    if not token:
        raise ObservationUnavailable("root_operator_connection_missing")
    client = RootHttpClient(base_url="https://ru.api.inimatic.com", timeout=6,
                            default_headers={"X-Root-Mgmnt-Token": token, "X-Root-Mgmnt-Actor": "infra_ops.skill"})
    return client.request(method, _PATH, **({"json": payload} if payload is not None else {}))


def snapshot() -> dict:
    require_observer()
    try:
        state = _request("GET")
    except RootHttpError as error:
        raise ObservationUnavailable() from error
    if not isinstance(state, dict) or state.get("ok") is not True or state.get("schema") != _SCHEMA:
        raise ObservationUnavailable()
    return state


def _require_desktop_write() -> None:
    access.require("workspace.write")
    envelope = current_envelope()
    if envelope is None or envelope.effect != "external_write" or envelope.effective_scope.kind != "webspace":
        raise CallerAccessDenied("infrastructure_cloud_operator_action_required")
    require_sdk_desktop(envelope.effective_scope.id, administer=True)


def change(*, subnet_id: str, cloud_node_id: str, member_id: str, action: str,
           offer_id: str | None = None, confirmed_hourly_kopecks: int | None = None,
           expected_incarnation: int | None = None) -> dict:
    _require_desktop_write()
    _require_operator()
    request = access.invocation() or {}
    intent = request.get("idempotency_key") or request.get("request_id")
    if not intent or action not in {"start", "stop"} or not re.fullmatch(r"sn_[A-Za-z0-9_-]{1,93}", subnet_id):
        raise ValueError("A scoped Dedicated operation is required")
    if any(str(UUID(value)) != value for value in (cloud_node_id, member_id)):
        raise ValueError("A retained cloud node and member are required")
    body = {"action": action, "subnet_id": subnet_id, "expected_cloud_node_id": cloud_node_id,
            "expected_member_id": member_id,
            "operation_id": str(uuid5(NAMESPACE_URL, f"adaos:infra-cloud:{cloud_node_id}:{member_id}:{action}:{intent}"))}
    if expected_incarnation is not None:
        if type(expected_incarnation) is not int or expected_incarnation < 0:
            raise ValueError("A valid Dedicated incarnation is required")
        body["expected_incarnation"] = expected_incarnation
    if action == "start":
        if (not offer_id or not re.fullmatch(r"(cpu|gpu)\.(small|medium|large)", offer_id)
                or type(confirmed_hourly_kopecks) is not int or not 0 < confirmed_hourly_kopecks <= 99_999_999):
            raise ValueError("The live Dedicated quote requires confirmation")
        body.update(offer_id=offer_id, confirmed_hourly_kopecks=confirmed_hourly_kopecks)
    try:
        receipt = _request("POST", payload=body)
    except ObservationUnavailable as error:
        return {"ok": False, "operation_id": body["operation_id"], "error": error.code}
    except RootHttpError as error:
        code = error.error_code
        if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", code):
            code = "cloud_operation_unconfirmed"
        return {"ok": False, "operation_id": body["operation_id"], "error": code}
    if not isinstance(receipt, dict) or receipt.get("ok") is not True or receipt.get("operation_id") != body["operation_id"]:
        return {"ok": False, "operation_id": body["operation_id"], "error": "cloud_operation_unconfirmed"}
    return {"ok": True, "operation_id": body["operation_id"], "action": action}
