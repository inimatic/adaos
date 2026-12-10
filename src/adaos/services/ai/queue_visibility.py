"""Project managed inference waiting for one authenticated Hub viewer."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping


def viewer_tag(subnet_id: str) -> str | None:
    from adaos.services.policy.caller import current_caller

    caller = current_caller()
    if not subnet_id or caller is None or caller.kind != "user" or not caller.id:
        return None
    return hashlib.sha256(f"{subnet_id}\0user:{caller.id}".encode()).hexdigest()


def get_queue_snapshot() -> dict:
    from adaos.services import economic_policy
    from adaos.services.agent_context import get_ctx
    from adaos.services.personalization_runtime import current_user_id
    from adaos.services.policy.caller import current_caller
    from adaos.services.policy.invocation import current_invocation

    unavailable = {
        "status": "unavailable",
        "scope": "unavailable",
        "my": None,
        "subscription": None,
        "observed_at": None,
    }
    caller = current_caller()
    if (
        caller is None
        or caller.kind != "user"
        or not caller.id
        or (current_invocation() or {}).get("conversation_actor_id")
    ):
        return unavailable
    try:
        ctx = get_ctx()
        authority = getattr(ctx, "authority_context", None) or ctx
        base = economic_policy._economic_authority_base_dir()
        conf = economic_policy._load_config_best_effort(base)
        subnet = str(
            getattr(conf, "subnet_id", "") or getattr(conf, "subnet_id_value", "") or ""
        )
        tag = viewer_tag(subnet)
        if not tag:
            return unavailable
        owner = caller.id == current_user_id(authority)
        root = (
            os.getenv("ADAOS_ECONOMIC_LLM_AUTHORITY_BASE_URL")
            or economic_policy._global_root_base_url()
        )
        client = economic_policy._economic_root_http_client(
            conf, base_dir=base, root_base_url=root
        )
        data = client.request(
            "GET",
            "/v1/hub/economic/inference-queue",
            timeout=4,
            headers={
                "X-AdaOS-Inference-Viewer": tag,
                "X-AdaOS-Inference-Scope": "subscription" if owner else "personal",
            },
        )
    except Exception:
        return unavailable
    if not isinstance(data, Mapping) or data.get("status") not in ("ready", "partial"):
        return unavailable

    def counts(source, *, plan=False):
        if not isinstance(source, Mapping):
            return None
        fields = ["active", "queued", "plan_delayed_requests_7d", "plan_wait_ms_7d"]
        if plan:
            fields.append("concurrency")
        return {
            key: source[key]
            if type(source.get(key)) is int and source[key] >= 0
            else None
            for key in fields
        }

    mine = counts(data.get("my"))
    subscription = (
        counts(data.get("subscription"), plan=True)
        if owner and data.get("scope") == "subscription"
        else None
    )
    if mine is None:
        return unavailable
    rows = data["my"].get("requests")
    if isinstance(rows, list):
        requests = []
        for row in rows[:128]:
            if not isinstance(row, Mapping) or row.get("status") not in (
                "queued",
                "running",
            ):
                continue
            if not isinstance(row.get("id"), str) or not re.fullmatch(
                r"[a-zA-Z0-9._:-]{1,150}", row["id"]
            ):
                continue
            item = {"id": row["id"], "status": row["status"]}
            if type(row.get("accepted_at_ms")) is int and row["accepted_at_ms"] >= 0:
                item["accepted_at_ms"] = row["accepted_at_ms"]
            if row.get("wait_reason") in (
                "subscription",
                "processing",
                "service_demand",
                "provider",
            ):
                item["wait_reason"] = row["wait_reason"]
            requests.append(item)
        mine["requests"] = requests
    partial = (
        data["status"] == "partial"
        or not isinstance(rows, list)
        or any(v is None for v in mine.values())
        or owner
        and (subscription is None or any(v is None for v in subscription.values()))
    )
    return {
        "status": "partial" if partial else "ready",
        "scope": "subscription" if subscription is not None else "personal",
        "my": mine,
        "subscription": subscription,
        "observed_at": data.get("observed_at")
        if isinstance(data.get("observed_at"), str)
        else None,
    }
