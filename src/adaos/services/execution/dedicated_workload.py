"""Private work endpoint discovery over the authenticated Dedicated member link."""

from __future__ import annotations

import json
from ipaddress import ip_address
from pathlib import Path
import re
from urllib.parse import urlsplit

from adaos.services.agent_context import get_ctx


METHOD = "execution.dedicated.workload"


def workload_offer(request: dict) -> dict:
    ctx = get_ctx()
    config = ctx.config
    if config.role != "member" or set(request) != {"component_ref", "package_digest"}:
        raise PermissionError("dedicated_workload_not_admitted")
    base = Path(ctx.paths.base_dir())
    marker = json.loads((base / "dedicated-member.json").read_bytes())
    if (marker.get("subnet_id"), marker.get("member_id")) != (config.subnet_id, config.node_id):
        raise PermissionError("dedicated_workload_not_admitted")
    with (base / "dedicated-workload.json").open("rb") as file:
        payload = file.read(16001)
    if len(payload) > 16000:
        raise RuntimeError("dedicated_workload_receipt_invalid")
    offer = json.loads(payload)
    if (offer.get("schema") != "adaos.dedicated.workload.v1"
            or any(offer.get(key) != value for key, value in request.items())
            or not re.fullmatch(r"[A-Za-z0-9_-]{32,100}", offer.get("bearer", ""))):
        raise PermissionError("dedicated_workload_revision_mismatch")
    endpoint = urlsplit(offer.get("url", ""))
    if (endpoint.scheme != "https" or endpoint.username is not None or endpoint.port != 9443
            or endpoint.path or endpoint.query or endpoint.fragment
            or not ip_address(endpoint.hostname).is_global
            or not offer.get("server_certificate", "").startswith("-----BEGIN CERTIFICATE-----")):
        raise PermissionError("dedicated_workload_endpoint_invalid")
    return {**offer, "node_id": config.node_id}
