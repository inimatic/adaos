"""Compact observations of the *serving* Core, independent of skills and Yjs.

Member observations belong to the authenticated member link. A catalog, slot
history, installer target or a skill worker's checkout cannot name a running
Core. In particular a missing report is not an idle updater.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Mapping
from typing import Any

from adaos.build_info import runtime_source_identity
from adaos.domain.node_identity import node_identities_match, node_identity_token
from adaos.services.runtime_identity import runtime_identity_snapshot
from adaos.services.runtime_paths import current_base_dir

SCHEMA = "adaos.node.runtime_status.v1"
MEMBER_CURRENT_FOR_S = 30.0
MEMBER_REPORT_CLOCK_TOLERANCE_S = 60.0
MAX_UPDATE_RECORD_BYTES = 1024 * 1024
MAX_MEMBERS = 40
_MEMBER_READS: dict[tuple[Any, str, bool], asyncio.Task] = {}
_MAX_MEMBER_READS = 8


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any, limit: int = 160) -> str | None:
    return (value.strip()[:limit] or None) if isinstance(value, str) else None


def _timestamp(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) and value > 0 else None
    except (ValueError, OverflowError):
        return None


def _update(value: Any, *, source: str, legacy: bool = False) -> dict[str, Any]:
    data = _mapping(value)
    state = _text(data.get("state"), 64)
    # Older Core's read_status() synthesizes idle on missing/corrupt state.
    # A legacy heartbeat cannot distinguish that result from a recorded idle.
    if not state or state == "unknown" or (legacy and state == "idle") or data.get("available") is False:
        return {"available": False, "state": None, "source": source}
    result: dict[str, Any] = {"available": True, "state": state, "source": source}
    for key in ("phase", "action", "target_version", "target_slot", "reason", "message"):
        token = _text(data.get(key), 320 if key == "message" else 160)
        if token is not None:
            result[key] = token
    for key in ("updated_at", "started_at", "finished_at", "scheduled_for"):
        if (stamp := _timestamp(data.get(key))) is not None:
            result[key] = stamp
    return result


def _read_local_update() -> dict[str, Any]:
    # Do not call read_status() (its compatibility fallback invents idle),
    # or status_path() (which creates the state directory on a read).
    path = current_base_dir() / "state" / "core_update" / "status.json"
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_UPDATE_RECORD_BYTES + 1)
        if len(raw) > MAX_UPDATE_RECORD_BYTES:
            raise ValueError("update_record_over_budget")
        value = json.loads(raw)
    except (OSError, ValueError):
        value = None
    return _update(value, source="local_update_record")


def _empty(node_id: str, *, role: str | None = None, reason: str = "no_runtime_observation") -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "node_id": node_id,
        "role": role,
        "available": False,
        "freshness": "unavailable",
        "authority": None,
        "reason": reason,
        "observed_at": None,
        "received_at": None,
        "runtime_instance_id": None,
        "version": None,
        "build_version": None,
        "commit": None,
        "branch": None,
        "slot": None,
        "mode": None,
        "connected": False,
        "ready": None,
        "node_state": "unknown",
        "update": {"available": False, "state": None, "source": None},
    }


def _source_fields(value: Mapping[str, Any]) -> dict[str, Any]:
    full_version = _text(value.get("build_version") or value.get("version"))
    mode = _text(value.get("mode"), 32)
    slot = _text(value.get("slot"), 16)
    return {
        "version": full_version.split("+", 1)[0] if full_version else None,
        "build_version": full_version,
        "commit": _text(value.get("commit"), 80),
        "branch": _text(value.get("branch")),
        "mode": mode,
        "slot": slot if mode == "managed_slot" and slot in {"A", "B"} else None,
    }


def current_runtime_status(*, identity: Mapping[str, Any] | None = None, now: float | None = None) -> dict[str, Any]:
    if identity is None:
        from adaos.services.system_model.service import current_node_identity_status_payload

        identity = current_node_identity_status_payload()
    node_id = str(identity.get("node_id") or "")
    role = _text(identity.get("role"), 32)
    runtime = runtime_identity_snapshot()
    if not runtime.get("shared_state_write_authorized") or runtime.get("transition_role") != "active":
        return _empty(node_id, role=role, reason="runtime_not_authoritative")
    source = _source_fields(runtime_source_identity())
    observed = float(now if now is not None else time.time())
    return {
        **_empty(node_id, role=role),
        **source,
        "available": bool(source["build_version"]),
        "freshness": "current" if source["build_version"] else "unavailable",
        "authority": "runtime_owner",
        "reason": None if source["build_version"] else "boot_identity_unavailable",
        "subnet_id": _text(identity.get("subnet_id")),
        "display_name": _text(identity.get("primary_node_name"))
        or next((_text(name) for name in identity.get("node_names") or [] if _text(name)), None),
        "runtime_instance_id": _text(runtime.get("runtime_instance_id")),
        "observed_at": observed,
        "received_at": observed,
        "connected": True,
        "ready": identity.get("ready") if isinstance(identity.get("ready"), bool) else None,
        "node_state": _text(identity.get("node_state"), 64) or "unknown",
        "update": _read_local_update(),
    }


def member_runtime_status(
    node_id: str, snapshot: Mapping[str, Any], *, connected: bool,
    received_at: float | None = None, now: float | None = None,
) -> dict[str, Any]:
    """Interpret only the selected member's authenticated status report."""
    result = {**_empty(node_id, role="member"), "connected": bool(connected)}
    if not node_identities_match(snapshot.get("node_id"), node_id):
        return result
    report = _mapping(snapshot.get("runtime_status"))
    legacy = "runtime_status" not in snapshot
    if legacy:
        # Legacy BUILD_INFO.version is the running build. runtime_* and slots
        # came from mutable slot history and cannot prove the running slot.
        fields = _source_fields({"version": _mapping(snapshot.get("build")).get("version")})
        observed = _timestamp(snapshot.get("captured_at"))
        update = _update(snapshot.get("update_status"), source="legacy_member_report", legacy=True)
    else:
        if (
            report.get("schema") != SCHEMA
            or not node_identities_match(report.get("node_id"), node_id)
            or report.get("authority") != "runtime_owner"
            or report.get("available") is not True
            or report.get("freshness") != "current"
            or not _text(report.get("runtime_instance_id"))
        ):
            return result
        fields = _source_fields(report)
        observed = _timestamp(report.get("observed_at"))
        update = _update(report.get("update"), source="member_report")
    if not fields["build_version"] or observed is None:
        return result
    receipt = _timestamp(received_at)
    current = bool(
        connected and receipt is not None
        and 0 <= float(now if now is not None else time.time()) - receipt < MEMBER_CURRENT_FOR_S
        and abs(receipt - observed) <= MEMBER_REPORT_CLOCK_TOLERANCE_S
    )
    return {
        **result,
        **fields,
        "available": True,
        "freshness": "current" if current else "stale",
        "authority": "legacy_member_report" if legacy else "member_report",
        "reason": None if current else "member_report_not_current",
        "subnet_id": _text(snapshot.get("subnet_id")),
        "display_name": _text(snapshot.get("primary_node_name")),
        "runtime_instance_id": None if legacy else _text(report.get("runtime_instance_id")),
        "observed_at": observed,
        "received_at": receipt,
        "connected": bool(connected),
        "ready": snapshot.get("ready") if isinstance(snapshot.get("ready"), bool) else None,
        "node_state": _text(snapshot.get("node_state"), 64) or "unknown",
        "update": update,
    }


def _member_admitted(node_id: str) -> bool:
    from adaos.services.access_links import authorize_link, get_link

    allowed, _ = authorize_link("member", node_id)
    policy = get_link("member", node_id) or {}
    return bool(allowed and policy.get("managed_state") not in {"detached", "denied", "revoked"}
                and policy.get("admission_policy") != "detached")


def _member_status(node_id: str, *, reports: Mapping[str, Any], directory: Any, subnet_id: str, persisted: bool) -> dict[str, Any]:
    record = _mapping(reports.get(node_id))
    if not _member_admitted(node_id):
        return _empty(node_id, role="member", reason="member_not_admitted")
    snapshot = _mapping(record.get("snapshot"))
    if not snapshot and persisted:
        known = directory.repo.get_node(node_id)
        if known and known.get("subnet_id") == subnet_id:
            stored = directory.repo.runtime_projection_for_node(node_id)
            snapshot = _mapping(stored.get("snapshot"))
    if snapshot.get("subnet_id") != subnet_id:
        snapshot = {}
        record = {}
    return member_runtime_status(
        node_id, snapshot, connected=bool(record.get("connected")),
        received_at=record.get("received_at"),
    )


def _node_record(status: Mapping[str, Any], *, name: str | None = None) -> dict[str, Any]:
    role = str(status.get("role") or "node")
    active = status.get("freshness") == "current" and status.get("connected") is True
    raw_id = node_identity_token(status.get("node_id"))
    return {
        "id": f"{role}:{raw_id}",
        "node_id": raw_id,
        "title": name or status.get("display_name") or raw_id,
        "is_hub": role == "hub",
        "role": role,
        "active": active,
        "status": "online" if active else "offline" if not status.get("connected") else "unknown",
        "runtime_version": status.get("version"),
        "runtime_channel": "dev" if status.get("mode") == "checkout" else "stable" if status.get("mode") == "managed_slot" else "unknown",
        "freshness": status.get("freshness"),
    }


def _update_buttons(status: Mapping[str, Any], update: Mapping[str, Any]) -> list[dict[str, str]]:
    # Presentation is advisory; existing governed Infra State actions remain
    # the mutation authority. Never advertise transition actions from a cached
    # member report, a candidate, or a development checkout.
    if status.get("authority") != "runtime_owner" or status.get("freshness") != "current" or status.get("mode") != "managed_slot":
        return []
    state = update.get("state")
    if state not in {"planned", "preparing", "countdown", "draining", "stopping"}:
        return []
    buttons = []
    if str(update.get("reason") or "").lower().startswith(("github.push:", "root.release:")):
        buttons.append({"id": "refuse_update", "label": "Refuse update", "kind": "danger"})
    if state in {"planned", "countdown"}:
        buttons.extend([
            {"id": "defer_update_5m", "label": "Delay 5m", "kind": "secondary"},
            {"id": "defer_update_15m", "label": "Delay 15m", "kind": "secondary"},
        ])
    buttons.append({"id": "cancel_update", "label": "Cancel update", "kind": "danger"})
    return buttons


def _surface(status: dict[str, Any]) -> dict[str, Any]:
    """Small presentation adapter shared by Infra State and System."""
    node = _node_record(status)
    update = _mapping(status.get("update"))
    fresh = status.get("freshness") == "current"
    channel = "dev" if status.get("mode") == "checkout" else None
    slot = status.get("slot")
    version = status.get("build_version")
    subtitle = " | ".join(str(part) for part in (channel, version, f"slot {slot}" if slot else None) if part)
    state = str(update.get("state")) if update.get("available") and update.get("state") else "Unavailable"
    description = str(update.get("message") or ("Core update status unavailable" if state == "Unavailable" else f"Core update: {state}"))
    if status.get("freshness") == "stale":
        description = f"Last reported state · {description}"
        subtitle = f"Last report · {subtitle}" if subtitle else "Last report"
    elif not fresh:
        description = "No authoritative runtime observation"
    color = "success" if fresh and state in {"idle", "ready", "succeeded", "validated"} else "warning"
    return {
        "ok": True,
        **status,
        "value": status.get("version") or "Unavailable",
        "label": "Core runtime" if fresh else "Last known Core" if status.get("available") else "Core runtime unavailable",
        "subtitle": subtitle,
        "description": description,
        "color": color,
        "buttons": _update_buttons(status, update),
        "node_details": {
            "id": node["id"],
            "status": "Online" if node["active"] and status.get("ready") is not False else "Recovering" if status.get("connected") else "Offline" if status.get("available") else "Unavailable",
            "version": version or "Unavailable",
            "slot": slot or ("Not managed" if status.get("mode") == "checkout" else "Unknown"),
            "runtime_instance_id": status.get("runtime_instance_id") or "Unknown",
            "freshness": status["freshness"],
            "observed_at": status.get("observed_at"),
        },
        "update_tile": {"value": state, "label": "Core update" if fresh else "Last known Core update" if status.get("available") else "Core update unavailable",
                        "subtitle": subtitle, "description": description, "color": color},
    }


def _subnet_name(subnet_id: str) -> str | None:
    from adaos.services.subnet_alias import display_subnet_alias, load_subnet_alias

    try:
        return display_subnet_alias(load_subnet_alias(subnet_id=subnet_id or None), subnet_id or None)
    except Exception:
        # An optional caption must not erase the authoritative node roster.
        return subnet_id or None


def runtime_status_payload(target_node_id: str | None = None, *, include_members: bool = False) -> dict[str, Any]:
    """Read local or member facts; never route a status request into a skill."""
    from adaos.services.system_model.service import current_node_identity_status_payload

    identity = current_node_identity_status_payload()
    local = current_runtime_status(identity=identity)
    target = node_identity_token(target_node_id)
    local_target = not target or node_identities_match(target, local.get("node_id"))
    if local_target and not include_members:
        return _surface(local)
    subnet_id = str(identity.get("subnet_id") or "")
    if local.get("role") != "hub" or local.get("authority") != "runtime_owner":
        result = _surface(local if local_target else _empty(target, reason="member_observation_unavailable"))
        if include_members:
            result["members"] = [_node_record(local)] if local.get("node_id") else []
            result["subnet_panel"] = {
                "subnet_id": subnet_id,
                "subnet_name": _subnet_name(subnet_id),
                "online_summary": "Local observation only; subnet roster unavailable",
                "label": "Members", "subtitle": "", "description": "", "color": "warning",
            }
            result["buttons"] = []
        return result

    from adaos.services.registry.subnet_directory import get_directory
    from adaos.services.subnet.link_manager import peek_member_runtime_reports

    reports = peek_member_runtime_reports()
    directory = get_directory()
    if not include_members:
        return _surface(_member_status(target, reports=reports, directory=directory, subnet_id=subnet_id, persisted=True))

    # One cheap directory query, not list_known_nodes/device_objects (which
    # materialize all capacity, media and runtime diagnostic inventories).
    known = {str(row["node_id"]): row for row in directory.repo.list_nodes()
             if row.get("node_id") and row.get("subnet_id") == identity.get("subnet_id")}
    members = [_node_record(local)]
    truncated = False
    for node_id in sorted(set(known) | set(reports)):
        if node_identities_match(node_id, local.get("node_id")):
            continue
        reported_subnet = _mapping(_mapping(reports.get(node_id)).get("snapshot")).get("subnet_id")
        if reported_subnet and reported_subnet != subnet_id:
            continue
        if len(members) >= MAX_MEMBERS:
            truncated = True
            break
        member = _member_status(node_id, reports=reports, directory=directory, subnet_id=subnet_id, persisted=False)
        if member.get("reason") == "member_not_admitted":
            continue
        name = member.get("display_name") or _text(_mapping(known.get(node_id)).get("hostname"))
        members.append(_node_record(member, name=name))
    name = _subnet_name(subnet_id)
    selected = local if local_target else _member_status(target, reports=reports, directory=directory, subnet_id=subnet_id, persisted=True)
    return {
        **_surface(selected),
        "buttons": [],
        "members": members,
        "members_truncated": truncated,
        "subnet_panel": {"subnet_id": subnet_id, "subnet_name": name,
                         "online_summary": f"{sum(bool(item['active']) for item in members)}/{len(members)} online"
                         + (" (shown nodes)" if truncated else ""),
                         "label": "Members", "subtitle": "", "description": "",
                         "color": "success" if all(item["active"] for item in members) and not truncated else "warning"},
    }


async def read_runtime_status(target_node_id: str | None, *, include_members: bool = False) -> dict[str, Any]:
    from adaos.services.agent_context import get_ctx
    from adaos.services.runtime_executor import BrowserControlBusy, run_runtime_browser_control, run_runtime_interactive

    target = node_identity_token(target_node_id)
    local_id = str(getattr(get_ctx().config, "node_id", "") or "")
    if not include_members and (not target or node_identities_match(target, local_id)):
        return await run_runtime_browser_control(runtime_status_payload, target or None)
    # Membership can touch durable stores. Never put roster work ahead of
    # authentication or the first Yjs attachment in the browser-control lane.
    # Duplicate widget/System callers share the same admitted read, even if
    # one caller expires. An overloaded endpoint is explicitly unavailable.
    key = (asyncio.get_running_loop(), target, include_members)
    task = _MEMBER_READS.get(key)
    if task is None:
        if len(_MEMBER_READS) >= _MAX_MEMBER_READS:
            raise BrowserControlBusy("runtime_status_read_limit")
        task = asyncio.create_task(run_runtime_interactive(
            runtime_status_payload, target or None, include_members=include_members,
        ))
        _MEMBER_READS[key] = task

        def finished(completed: asyncio.Task) -> None:
            if _MEMBER_READS.get(key) is completed:
                _MEMBER_READS.pop(key, None)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finished)
    return await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
