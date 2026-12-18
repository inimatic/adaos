from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from threading import Lock, Thread
from typing import Any, Mapping

from adaos.services.redevice_versions import endpoint_version_info
from adaos.services.zone_hosts import zone_public_base_url

TRANSPORT_LADDER = (
    "webrtc_p2p",
    "local_ws",
    "local_http",
    "http_chunked",
    "mjpeg",
    "segment_upload",
    "redevice_poll",
    "root_relay_inline",
    "root_relay",
)

DEFAULT_INLINE_COMMAND_BYTES = 80_000
_REGISTRY_REFRESH_INTERVAL_S = 20.0
_registry_refresh_lock = Lock()
_registry_refresh_running = False
_registry_refresh_completed: tuple[tuple[str, str, str], float] | None = None
_log = logging.getLogger(__name__)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _local_scope() -> tuple[str, str]:
    hub_id = _text(os.environ.get("ADAOS_SUBNET_ID") or os.environ.get("ADAOS_HUB_ID"))
    owner_id = _text(os.environ.get("ADAOS_OWNER_ID") or os.environ.get("ADAOS_SUBNET_OWNER_ID"))
    try:
        from adaos.services.agent_context import get_ctx

        conf = getattr(get_ctx(), "config", None)
        if conf is not None:
            hub_id = hub_id or _text(getattr(conf, "subnet_id", ""))
            owner_id = owner_id or _text(getattr(conf, "owner_id", ""))
            root = getattr(conf, "root_settings", None)
            owner = getattr(root, "owner", None)
            owner_id = owner_id or _text(getattr(owner, "owner_id", ""))
    except Exception:
        pass
    if not hub_id:
        try:
            from adaos.services.node_config import load_config

            conf = load_config()
            hub_id = _text(getattr(conf, "subnet_id", ""))
            owner_id = owner_id or _text(getattr(conf, "owner_id", ""))
            root = getattr(conf, "root_settings", None)
            owner = getattr(root, "owner", None)
            owner_id = owner_id or _text(getattr(owner, "owner_id", ""))
        except Exception:
            pass
    return hub_id, owner_id


def endpoint_scope(endpoint: Mapping[str, Any]) -> dict[str, str]:
    policy = _mapping(endpoint.get("endpoint_policy"))
    manifest = _mapping(endpoint.get("endpoint_manifest"))
    admission = _mapping(endpoint.get("admission_session"))
    return {
        "hub_id": (
            _text(endpoint.get("hub_id"))
            or _text(endpoint.get("subnet_id"))
            or _text(policy.get("hub_id"))
            or _text(policy.get("subnet_id"))
            or _text(manifest.get("hub_id"))
            or _text(manifest.get("subnet_id"))
            or _text(admission.get("hub_id"))
            or _text(admission.get("subnet_id"))
        ),
        "owner_id": (
            _text(endpoint.get("owner_id"))
            or _text(policy.get("owner_id"))
            or _text(policy.get("subnet_owner_id"))
            or _text(manifest.get("owner_id"))
            or _text(admission.get("owner_id"))
        ),
    }


def endpoint_matches_scope(
    endpoint: Mapping[str, Any],
    *,
    hub_id: str | None = None,
    owner_id: str | None = None,
) -> bool:
    scope = endpoint_scope(endpoint)
    expected_hub = _text(hub_id)
    expected_owner = _text(owner_id)
    endpoint_hub = _text(scope.get("hub_id"))
    endpoint_owner = _text(scope.get("owner_id"))
    if not expected_hub and not expected_owner:
        return True
    if not endpoint_hub and not endpoint_owner:
        return False
    if expected_hub and endpoint_hub and endpoint_hub != expected_hub:
        return False
    if expected_owner and endpoint_owner and endpoint_owner != expected_owner:
        return False
    return True


def _apply_root_scope(
    endpoint: Mapping[str, Any],
    *,
    hub_id: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Attach authoritative root query scope to legacy endpoint snapshots.

    Older ReDevice agents can keep the original admission hub in their local
    manifest/policy after the root record has been moved or re-admitted. If the
    root API returned the row for an explicit hub scope, that top-level scope is
    authoritative for inventory isolation. Fully unscoped rows are still left
    untouched and filtered out by endpoint_matches_scope.
    """

    item = dict(endpoint)
    expected_hub = _text(hub_id)
    expected_owner = _text(owner_id)
    if not expected_hub and not expected_owner:
        return item

    embedded_scope = endpoint_scope(item)
    embedded_hub = _text(embedded_scope.get("hub_id"))
    embedded_owner = _text(embedded_scope.get("owner_id"))

    if expected_hub and embedded_hub and not _text(item.get("hub_id") or item.get("subnet_id")):
        item["hub_id"] = expected_hub
        item["subnet_id"] = expected_hub
    if expected_owner and (embedded_owner or embedded_hub) and not _text(item.get("owner_id")):
        item["owner_id"] = expected_owner
    return item


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _root_base(value: str | None = None) -> str:
    raw = (
        value
        or os.environ.get("ADAOS_ROOT_API_BASE")
        or os.environ.get("PUBLIC_ROOT_BASE")
        or os.environ.get("ROOT_API_BASE")
        or zone_public_base_url("ru")
    )
    return _text(raw).rstrip("/")


def _age_seconds(value: Any, *, now: float | None = None) -> int | None:
    try:
        ts = float(value or 0)
    except Exception:
        return None
    if ts <= 0:
        return None
    return max(0, int((now or time.time()) - ts))


def online_state(value: Any, *, sticky_seconds: int = 15 * 60) -> str:
    age = _age_seconds(value)
    if age is None:
        return "unknown"
    if age < 120:
        return "online"
    if age < max(121, int(sticky_seconds)):
        return "stale"
    return "offline"


def display_name(endpoint: Mapping[str, Any]) -> str:
    manifest = _mapping(endpoint.get("endpoint_manifest"))
    return (
        _text(endpoint.get("display_name"))
        or _text(endpoint.get("device_label"))
        or _text(manifest.get("display_name"))
        or _text(endpoint.get("endpoint_id"))
        or _text(endpoint.get("code"))
        or "ReDevice"
    )


def _policy_endpoint_id(endpoint: Mapping[str, Any]) -> str:
    policy = _mapping(endpoint.get("endpoint_policy"))
    profile = _mapping(policy.get("transport_profile")) or _mapping(policy.get("transport_policy"))
    return _text(policy.get("endpoint_id")) or _text(profile.get("endpoint_id"))


def _primary_endpoint_id(endpoint: Mapping[str, Any]) -> str:
    return _text(endpoint.get("endpoint_id")) or _text(endpoint.get("id"))


def endpoint_id(endpoint: Mapping[str, Any]) -> str:
    manifest = _mapping(endpoint.get("endpoint_manifest"))
    return (
        _policy_endpoint_id(endpoint)
        or _primary_endpoint_id(endpoint)
        or _text(manifest.get("endpoint_id"))
        or _text(endpoint.get("code"))
    )


def endpoint_alias_ids(endpoint: Mapping[str, Any]) -> list[str]:
    manifest = _mapping(endpoint.get("endpoint_manifest"))
    policy = _mapping(endpoint.get("endpoint_policy"))
    profile = _mapping(policy.get("transport_profile")) or _mapping(policy.get("transport_policy"))
    candidates = (
        _primary_endpoint_id(endpoint),
        _text(manifest.get("endpoint_id")),
        _text(policy.get("endpoint_id")),
        _text(profile.get("endpoint_id")),
    )
    result: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        token = _text(candidate)
        if not token or token in seen:
            continue
        seen.add(token)
        result.append(token)
    return result


def pair_code(endpoint: Mapping[str, Any]) -> str:
    return _text(endpoint.get("code") or endpoint.get("pair_code"))


def endpoint_root_base(endpoint: Mapping[str, Any] | None) -> str | None:
    item = _mapping(endpoint)
    policy = _mapping(item.get("endpoint_policy"))
    manifest = _mapping(item.get("endpoint_manifest"))
    candidates = (
        item.get("root_url"),
        item.get("control_root_url"),
        policy.get("control_root_url"),
        policy.get("root_url"),
        manifest.get("control_root_url"),
        manifest.get("root_url"),
    )
    for candidate in candidates:
        token = _text(candidate)
        if token:
            return token.rstrip("/")
    return None


def _endpoint_rank(endpoint: Mapping[str, Any]) -> tuple[int, int]:
    state = online_state(endpoint.get("last_seen_at"))
    state_rank = {"online": 0, "stale": 1, "unknown": 2, "offline": 3}.get(state, 4)
    try:
        last_seen = int(float(endpoint.get("last_seen_at") or 0))
    except Exception:
        last_seen = 0
    return state_rank, -last_seen


def choose_endpoint(endpoints: list[Mapping[str, Any]], code: str | None = None) -> Mapping[str, Any] | None:
    """Choose a live ReDevice endpoint, healing stale pair-code selections.

    Root admission can leave old pair codes for the same physical endpoint in
    history. Skills should keep user selection stable by endpoint identity, but
    commands still have to target the currently polling pair code.
    """

    admitted = [
        item
        for item in endpoints
        if _text(item.get("state")) in {"approved", "consumed"} and pair_code(item)
    ]
    if not admitted:
        return None

    token = _text(code)
    if token:
        exact = [item for item in admitted if pair_code(item) == token]
        if exact:
            exact.sort(key=_endpoint_rank)
            selected = exact[0]
            selected_rank = _endpoint_rank(selected)[0]
            selected_id = endpoint_id(selected)
            if selected_rank <= 1:
                return selected
            if selected_id:
                replacements = [
                    item
                    for item in admitted
                    if endpoint_id(item) == selected_id and pair_code(item) != token
                ]
                replacements.sort(key=_endpoint_rank)
                if replacements and _endpoint_rank(replacements[0])[0] < selected_rank:
                    return replacements[0]
            return selected
        history_matches = [
            item
            for item in admitted
            if any(_text(hist.get("code")) == token for hist in list(item.get("admission_history") or []))
        ]
        if history_matches:
            history_matches.sort(key=_endpoint_rank)
            return history_matches[0]

    admitted.sort(key=_endpoint_rank)
    return admitted[0]


def default_transport_profile(endpoint: Mapping[str, Any] | None = None) -> dict[str, Any]:
    endpoint = endpoint or {}
    return {
        "schema_version": "transport-profile.v1",
        "endpoint_id": endpoint_id(endpoint) or pair_code(endpoint) or "unknown",
        "preferred_order": list(TRANSPORT_LADDER),
        "routes": {
            "webrtc_p2p": {
                "available": False,
                "state": "disabled",
                "directions": ["control", "events", "content_in", "audio_in", "audio_out", "video_in", "video_out", "sensor_out"],
                "requires_signaling": True,
                "reason": "not_negotiated",
            },
            "local_ws": {
                "available": False,
                "state": "disabled",
                "directions": ["control", "events", "content_in", "sensor_out"],
                "reason": "not_advertised",
            },
            "local_http": {
                "available": False,
                "state": "disabled",
                "directions": ["content_in"],
                "reason": "not_advertised",
            },
            "http_chunked": {
                "available": False,
                "state": "disabled",
                "directions": ["content_in", "content_out", "audio_in", "audio_out"],
                "reason": "not_advertised",
            },
            "mjpeg": {
                "available": False,
                "state": "disabled",
                "directions": ["video_in", "video_out"],
                "reason": "not_advertised",
            },
            "segment_upload": {
                "available": False,
                "state": "disabled",
                "directions": ["content_in", "content_out", "audio_in", "audio_out", "video_in", "video_out"],
                "reason": "not_advertised",
            },
            "redevice_poll": {
                "available": True,
                "state": "ready",
                "directions": ["control", "events"],
                "legacy_safe": True,
            },
            "root_relay_inline": {
                "available": True,
                "state": "degraded",
                "directions": ["content_in"],
                "legacy_safe": True,
                "requires_root_relay": True,
                "limits": {"max_inline_command_bytes": DEFAULT_INLINE_COMMAND_BYTES},
            },
            "root_relay": {
                "available": False,
                "state": "disabled",
                "directions": ["control", "events", "content_in", "content_out", "audio_in", "audio_out", "video_in", "video_out"],
                "requires_root_relay": True,
                "reason": "not_configured",
            },
        },
        "fallback_allowed": ["redevice_poll", "root_relay_inline"],
        "limits": {"max_inline_command_bytes": DEFAULT_INLINE_COMMAND_BYTES},
        "updated_at": _iso_now(),
    }


def transport_profile(endpoint: Mapping[str, Any] | None = None) -> dict[str, Any]:
    endpoint = endpoint or {}
    policy = _mapping(endpoint.get("endpoint_policy"))
    manifest = _mapping(endpoint.get("endpoint_manifest"))
    candidates = (
        endpoint.get("command_transport_profile"),
        policy.get("transport_profile"),
        policy.get("transport_policy"),
        manifest.get("transport_profile"),
        endpoint.get("transport_profile"),
    )
    for candidate in candidates:
        profile = _mapping(candidate)
        if profile:
            base = default_transport_profile(endpoint)
            base.update(profile)
            routes = _mapping(base.get("routes"))
            default_routes = _mapping(default_transport_profile(endpoint).get("routes"))
            for key, value in default_routes.items():
                routes.setdefault(key, value)
            base["routes"] = routes
            order = [item for item in list(base.get("preferred_order") or []) if _text(item)]
            if not order:
                order = list(TRANSPORT_LADDER)
            base["preferred_order"] = order
            limits = _mapping(default_transport_profile(endpoint).get("limits"))
            limits.update(_mapping(base.get("limits")))
            base["limits"] = limits
            return base
    return default_transport_profile(endpoint)


def with_local_content_route(
    endpoint: Mapping[str, Any] | None,
    *,
    reason: str = "command_media_candidates",
) -> dict[str, Any]:
    """Return an endpoint snapshot with a command-scoped direct content route.

    This does not mutate admission policy. It lets a skill state that the
    current command carries endpoint-reachable media URLs, so transport
    selection can prefer local HTTP over inline root relay for this command.
    """

    item = dict(endpoint or {})
    profile = transport_profile(item)
    routes = dict(_mapping(profile.get("routes")))
    local_http = dict(_mapping(routes.get("local_http")))
    directions = set(_text(value) for value in list(local_http.get("directions") or []))
    directions.add("content_in")
    local_http.update(
        {
            "available": True,
            "state": "ready",
            "directions": sorted(value for value in directions if value),
            "legacy_safe": True,
            "reason": reason,
        }
    )
    routes["local_http"] = local_http
    order = [_text(value) for value in list(profile.get("preferred_order") or TRANSPORT_LADDER) if _text(value)]
    if "local_http" not in order:
        insert_at = order.index("root_relay_inline") if "root_relay_inline" in order else len(order)
        order.insert(insert_at, "local_http")
    profile["routes"] = routes
    profile["preferred_order"] = order
    item["command_transport_profile"] = profile
    return item


def _route_ready(route: Mapping[str, Any]) -> bool:
    state = _text(route.get("state")) or "unknown"
    return bool(route.get("available")) and state not in {"failed", "disabled"}


def _route_supports(route: Mapping[str, Any], direction: str) -> bool:
    return direction in set(_text(item) for item in list(route.get("directions") or []))


def _select_direction(profile: Mapping[str, Any], direction: str, *, allow_root_relay: bool) -> tuple[str, dict[str, Any]]:
    routes = _mapping(profile.get("routes"))
    order = [_text(item) for item in list(profile.get("preferred_order") or TRANSPORT_LADDER)]
    for transport in order:
        if not transport:
            continue
        if not allow_root_relay and transport.startswith("root_relay"):
            continue
        route = _mapping(routes.get(transport))
        if _route_ready(route) and _route_supports(route, direction):
            return transport, route
    return "", {}


def select_transport(
    endpoint: Mapping[str, Any] | None,
    *,
    intent: str = "display.command",
    content_bytes: int = 0,
    allow_root_relay: bool = True,
) -> dict[str, Any]:
    profile = transport_profile(endpoint or {})
    control_transport, control_route = _select_direction(profile, "control", allow_root_relay=allow_root_relay)
    event_transport, event_route = _select_direction(profile, "events", allow_root_relay=allow_root_relay)
    content_transport = ""
    content_route: dict[str, Any] = {}
    media_direction = ""
    if intent.startswith(("audio.input", "audio.capture", "audio.stream.in")):
        media_direction = "audio_in"
    elif intent.startswith(("audio.output", "audio.stream.out")):
        media_direction = "audio_out"
    elif intent.startswith(("display.", "content.", "audio.")):
        media_direction = "content_in"
    if media_direction:
        content_transport, content_route = _select_direction(profile, media_direction, allow_root_relay=allow_root_relay)
    selected = content_transport or control_transport or event_transport or "unavailable"
    limits = _mapping(profile.get("limits"))
    route_limits = _mapping(content_route.get("limits"))
    max_inline = int(route_limits.get("max_inline_command_bytes") or limits.get("max_inline_command_bytes") or DEFAULT_INLINE_COMMAND_BYTES)
    inline_fits = not content_bytes or content_bytes <= max_inline
    requires_root = bool(content_route.get("requires_root_relay") or control_route.get("requires_root_relay") or selected.startswith("root_relay"))
    degraded = selected in {"redevice_poll", "root_relay_inline", "root_relay"} or bool(content_route.get("state") == "degraded")
    return {
        "schema_version": "transport-selection.v1",
        "intent": intent,
        "selected_transport": selected,
        "control": {
            "transport": control_transport or "unavailable",
            "state": _text(control_route.get("state")) or "unavailable",
        },
        "events": {
            "transport": event_transport or "unavailable",
            "state": _text(event_route.get("state")) or "unavailable",
        },
        "content": {
            "transport": content_transport or "unavailable",
            "state": _text(content_route.get("state")) or "unavailable",
            "direction": media_direction or "none",
            "inline_fits": inline_fits,
            "content_bytes": int(content_bytes or 0),
            "max_inline_command_bytes": max_inline,
        },
        "fallback_order": list(profile.get("preferred_order") or TRANSPORT_LADDER),
        "requires_root_relay": requires_root,
        "degraded": degraded,
        "legacy_safe": bool(content_route.get("legacy_safe") or control_route.get("legacy_safe")),
        "profile_schema": _text(profile.get("schema_version")) or "transport-profile.v1",
        "updated_at": _iso_now(),
    }


def compact_endpoint(endpoint: Mapping[str, Any], *, selected_codes: set[str] | None = None) -> dict[str, Any]:
    policy = _mapping(endpoint.get("endpoint_policy"))
    manifest = _mapping(endpoint.get("endpoint_manifest"))
    last_event = _mapping(endpoint.get("last_event"))
    scope = endpoint_scope(endpoint)
    active_app = _mapping(endpoint.get("active_app")) or _mapping(last_event.get("active_app"))
    active_surface = _mapping(endpoint.get("active_surface")) or _mapping(last_event.get("active_surface"))
    code = pair_code(endpoint)
    eid = endpoint_id(endpoint)
    state = _text(endpoint.get("state")) or "-"
    online = online_state(endpoint.get("last_seen_at"))
    selected = bool(code and selected_codes and code in selected_codes)
    age = _age_seconds(endpoint.get("last_seen_at"))
    version_info = endpoint_version_info(endpoint)
    return {
        "id": code or eid,
        "code": code,
        "admission_code": code,
        "admission_state": state,
        "admission_session_id": _text(endpoint.get("admission_session_id"))
        or _text(_mapping(endpoint.get("admission_session")).get("session_id")),
        "admission_history_count": len(list(endpoint.get("admission_history") or [])),
        "endpoint_id": eid,
        "hub_id": _text(scope.get("hub_id")),
        "subnet_id": _text(scope.get("hub_id")),
        "owner_id": _text(scope.get("owner_id")),
        "title": display_name(endpoint),
        "display_name": display_name(endpoint),
        "state": state,
        "selected": selected,
        "selected_label": "selected" if selected else "",
        "online_state": online,
        "online": online in {"online", "stale"},
        "last_seen_age_s": age,
        "last_seen": "-" if age is None else f"{age}s" if age < 60 else f"{age // 60}m {age % 60}s",
        "zone_id": _text(endpoint.get("zone_id")) or "-",
        "trust_level": _text(policy.get("trust_level") or manifest.get("trust_level")) or "limited",
        "software_version": _text(version_info.get("software_version")),
        "software_version_code": _text(version_info.get("software_version_code")),
        "software_version_source": _text(version_info.get("software_version_source")),
        "served_version": _text(version_info.get("served_version")),
        "served_version_code": _text(version_info.get("served_version_code")),
        "served_version_source": _text(version_info.get("served_version_source")),
        "version_status": _text(version_info.get("version_status")) or "unknown",
        "version_info": version_info,
        "active_app": active_app or None,
        "active_surface": active_surface or None,
        "assignment": _text(endpoint.get("assignment")) or None,
        "assignment_updated_at": endpoint.get("assignment_updated_at"),
        "endpoint_assignment": _mapping(endpoint.get("endpoint_assignment")) or None,
        "root_url": endpoint_root_base(endpoint),
        "endpoint_root_url": _text(endpoint.get("endpoint_root_url")) or _text(policy.get("root_url")) or None,
        "service_state": _mapping(endpoint.get("service_state")) or None,
        "transport_profile": transport_profile(endpoint),
        "aliases": list(endpoint.get("aliases") or []),
        "labels": list(endpoint.get("labels") or []),
        "selectable": bool(code and state in {"approved", "consumed"}),
        "raw": dict(endpoint),
    }


def current_endpoint_records(endpoints: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Collapse admission/session history into current endpoint identities.

    Root can keep old pair-code rows after revoke/re-admission. Skills should
    operate on the current endpoint identity and keep previous admissions as
    history, otherwise a revoked session can appear beside a live endpoint and
    confuse selection/online state.
    """

    groups: dict[str, list[dict[str, Any]]] = {}
    anonymous: list[dict[str, Any]] = []
    for endpoint in endpoints:
        item = dict(endpoint)
        key = endpoint_id(item)
        if not key:
            anonymous.append(item)
            continue
        groups.setdefault(key, []).append(item)

    result: list[dict[str, Any]] = []
    for eid, items in groups.items():
        active = [item for item in items if _text(item.get("state")) in {"approved", "consumed"}]
        pool = active or items
        pool.sort(
            key=lambda item: (
                _endpoint_rank(item)[0],
                0 if _primary_endpoint_id(item) == eid else 1,
                _endpoint_rank(item)[1],
            )
        )
        current_source = pool[0]
        current = dict(current_source)
        current["endpoint_id"] = eid
        current_code = pair_code(current)
        history: list[dict[str, Any]] = []
        alias_ids: list[str] = []
        seen_alias_ids: set[str] = set()
        for item in items:
            for alias_id in endpoint_alias_ids(item):
                if alias_id == eid or alias_id in seen_alias_ids:
                    continue
                seen_alias_ids.add(alias_id)
                alias_ids.append(alias_id)
        for item in sorted(items, key=_endpoint_rank):
            if item is current_source:
                continue
            history.append(
                {
                    "code": pair_code(item),
                    "endpoint_id": _primary_endpoint_id(item) or endpoint_id(item),
                    "state": _text(item.get("state")),
                    "last_seen_at": item.get("last_seen_at"),
                    "online_state": online_state(item.get("last_seen_at")),
                    "admission_session_id": _text(item.get("admission_session_id"))
                    or _text(_mapping(item.get("admission_session")).get("session_id")),
                }
            )
        if history:
            current["admission_history"] = history
        if alias_ids:
            current["endpoint_alias_ids"] = alias_ids
        if current_code:
            result.append(current)
    result.extend(anonymous)
    result.sort(key=_endpoint_rank)
    return result


def _local_registry_endpoints(*, hub_id: str | None = None, owner_id: str | None = None) -> list[dict[str, Any]]:
    try:
        from adaos.services import access_links
    except Exception:
        return []
    expected_hub = _text(hub_id)
    expected_owner = _text(owner_id)
    result: list[dict[str, Any]] = []
    try:
        entries = access_links.list_links("redevice")
    except Exception:
        return []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        item = dict(entry)
        if not endpoint_matches_scope(item, hub_id=expected_hub, owner_id=expected_owner):
            continue
        code = pair_code(item)
        eid = endpoint_id(item)
        if not code or not eid:
            continue
        state = "consumed" if _text(item.get("connection_state")) in {"online", "stale"} else "approved"
        if bool(item.get("revoked")) or _text(item.get("admission_policy")) == "deny":
            state = "revoked"
        result.append(
            {
                **item,
                "code": code,
                "pair_code": code,
                "endpoint_id": eid,
                "state": state,
                "root_url": endpoint_root_base(item),
                "endpoint_root_url": _text(item.get("endpoint_root_url")) or None,
                "last_seen_at": item.get("last_seen_at"),
            }
        )
    return result


def list_cached_endpoints(
    *,
    hub_id: str | None = None,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return the local ReDevice projection without opening a network connection."""
    expected_hub, expected_owner = _local_scope()
    expected_hub = _text(hub_id) or expected_hub
    expected_owner = _text(owner_id) or expected_owner
    return current_endpoint_records(
        _local_registry_endpoints(hub_id=expected_hub, owner_id=expected_owner)
    )


@dataclass(frozen=True)
class ReDeviceBridge:
    root_base: str | None = None
    timeout: int | float = 20

    @property
    def base_url(self) -> str:
        return _root_base(self.root_base)

    def _scope_query(self, *, hub_id: str | None = None, owner_id: str | None = None) -> str:
        expected_hub, expected_owner = _local_scope()
        expected_hub = _text(hub_id) or expected_hub
        expected_owner = _text(owner_id) or expected_owner
        query = urllib.parse.urlencode(
            {
                key: value
                for key, value in {
                    "hub_id": expected_hub,
                    "subnet_id": expected_hub,
                    "owner_id": expected_owner,
                }.items()
                if value
            }
        )
        return f"?{query}" if query else ""

    def request_json(self, method: str, path: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        body = None if payload is None else json.dumps(dict(payload)).encode("utf-8")
        req = urllib.request.Request(url, data=body, method=method.upper())
        req.add_header("accept", "application/json")
        if body is not None:
            req.add_header("content-type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                return json.loads(res.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            return {"ok": False, "error": f"http_{exc.code}", "detail": detail}
        except Exception as exc:
            return {"ok": False, "error": "request_failed", "detail": str(exc)}

    def list_endpoints(
        self,
        *,
        sync_registry: bool = True,
        hub_id: str | None = None,
        owner_id: str | None = None,
    ) -> list[dict[str, Any]]:
        snapshot = self.fetch_endpoint_snapshot(
            sync_registry=sync_registry,
            hub_id=hub_id,
            owner_id=owner_id,
        )
        return [dict(item) for item in snapshot["endpoints"]]

    def fetch_endpoint_snapshot(
        self,
        *,
        sync_registry: bool = True,
        hub_id: str | None = None,
        owner_id: str | None = None,
    ) -> dict[str, Any]:
        expected_hub, expected_owner = _local_scope()
        expected_hub = _text(hub_id) or expected_hub
        expected_owner = _text(owner_id) or expected_owner
        path = "/v1/redevice/devices" + self._scope_query(hub_id=expected_hub, owner_id=expected_owner)
        res = self.request_json("GET", path)
        devices = res.get("devices") if isinstance(res, Mapping) else None
        remote_ok = isinstance(devices, list) and not _text(res.get("error"))
        endpoints = [dict(item) for item in devices if isinstance(item, Mapping)] if isinstance(devices, list) else []
        endpoints = [_apply_root_scope(item, hub_id=expected_hub, owner_id=expected_owner) for item in endpoints]
        endpoints = [
            item
            for item in endpoints
            if endpoint_matches_scope(item, hub_id=expected_hub, owner_id=expected_owner)
        ]
        merged = list(endpoints)
        seen = {endpoint_id(item) for item in merged if endpoint_id(item)}
        for local in list_cached_endpoints(hub_id=expected_hub, owner_id=expected_owner):
            eid = endpoint_id(local)
            if eid and eid in seen:
                continue
            if eid:
                seen.add(eid)
            merged.append(local)
        endpoints = current_endpoint_records(merged)
        if sync_registry and remote_ok:
            self.sync_local_registry(endpoints)
        return {
            "endpoints": endpoints,
            "remote": {
                "attempted": True,
                "ok": remote_ok,
                "error": "" if remote_ok else _text(res.get("error")) or "invalid_response",
                "detail": "" if remote_ok else _text(res.get("detail")),
                "item_count": len([item for item in devices if isinstance(item, Mapping)])
                if isinstance(devices, list)
                else 0,
            },
        }

    def sync_local_registry(self, endpoints: list[Mapping[str, Any]]) -> None:
        try:
            from adaos.services import access_links
        except Exception:
            return
        expected_hub, expected_owner = _local_scope()
        for endpoint in endpoints:
            if not endpoint_matches_scope(endpoint, hub_id=expected_hub, owner_id=expected_owner):
                continue
            eid = endpoint_id(endpoint)
            if not eid:
                continue
            compact = compact_endpoint(endpoint)
            policy = _mapping(endpoint.get("endpoint_policy"))
            manifest = _mapping(endpoint.get("endpoint_manifest"))
            scope = endpoint_scope(endpoint)
            trust = _text(policy.get("trust_level") or compact.get("trust_level")) or "limited"
            try:
                access_links.touch_redevice_link(
                    eid,
                    display_name=display_name(endpoint),
                    pair_code=pair_code(endpoint) or None,
                    hub_id=_text(scope.get("hub_id")) or None,
                    owner_id=_text(scope.get("owner_id")) or None,
                    root_url=endpoint_root_base(endpoint),
                    endpoint_root_url=_text(endpoint.get("endpoint_root_url")) or _text(policy.get("root_url")) or None,
                    endpoint_token=_text(endpoint.get("endpoint_token")) or None,
                    online=compact.get("online_state") in {"online", "stale"},
                    connection_state=_text(compact.get("online_state")) or None,
                    trust_level=trust,
                    endpoint_policy=policy or None,
                    endpoint_manifest=manifest or None,
                    diagnostic_report=_mapping(endpoint.get("diagnostic_report")) or None,
                    endpoint_health=_mapping(endpoint.get("endpoint_health")) or None,
                    service_state=_mapping(endpoint.get("service_state")) or None,
                    active_app=_mapping(compact.get("active_app")) or None,
                    active_surface=_mapping(compact.get("active_surface")) or None,
                    last_seen_at=endpoint.get("last_seen_at"),
                )
            except Exception:
                continue

    def send_command(self, code: str, command: Mapping[str, Any]) -> dict[str, Any]:
        token = urllib.parse.quote(_text(code), safe="")
        if not token:
            return {"ok": False, "error": "code_required"}
        return self.request_json("POST", f"/v1/redevice/devices/{token}/commands{self._scope_query()}", {"command": dict(command)})

    def update_profile(
        self,
        code: str,
        *,
        display_name: str | None = None,
        aliases: list[str] | None = None,
    ) -> dict[str, Any]:
        token = urllib.parse.quote(_text(code), safe="")
        if not token:
            return {"ok": False, "error": "code_required"}
        payload: dict[str, Any] = {}
        if display_name is not None:
            payload["display_name"] = _text(display_name)
        if aliases is not None:
            payload["aliases"] = [_text(item) for item in aliases if _text(item)]
        return self.request_json("PATCH", f"/v1/redevice/devices/{token}/profile{self._scope_query()}", payload)

    def revoke(self, code: str) -> dict[str, Any]:
        token = urllib.parse.quote(_text(code), safe="")
        if not token:
            return {"ok": False, "error": "code_required"}
        return self.request_json("POST", f"/v1/redevice/devices/{token}/revoke{self._scope_query()}", {})

    def retire(self, code: str) -> dict[str, Any]:
        token = urllib.parse.quote(_text(code), safe="")
        if not token:
            return {"ok": False, "error": "code_required"}
        return self.request_json("POST", f"/v1/redevice/devices/{token}/retire{self._scope_query()}", {})


def bridge(root_base: str | None = None) -> ReDeviceBridge:
    return ReDeviceBridge(root_base=root_base)


def list_endpoints(
    *,
    root_base: str | None = None,
    sync_registry: bool = True,
    hub_id: str | None = None,
    owner_id: str | None = None,
    timeout: int | float | None = None,
) -> list[dict[str, Any]]:
    client = bridge(root_base) if timeout is None else ReDeviceBridge(root_base=root_base, timeout=timeout)
    return client.list_endpoints(sync_registry=sync_registry, hub_id=hub_id, owner_id=owner_id)


def fetch_endpoint_snapshot(
    *,
    root_base: str | None = None,
    sync_registry: bool = True,
    hub_id: str | None = None,
    owner_id: str | None = None,
    timeout: int | float | None = None,
) -> dict[str, Any]:
    """Fetch Root endpoints and return explicit transport outcome plus merged records."""
    client = bridge(root_base) if timeout is None else ReDeviceBridge(root_base=root_base, timeout=timeout)
    return client.fetch_endpoint_snapshot(
        sync_registry=sync_registry,
        hub_id=hub_id,
        owner_id=owner_id,
    )


def request_registry_refresh() -> bool:
    """Schedule ReDevice reconciliation separately from local inventory reads."""
    from adaos.services.agent_context import get_ctx, use_ctx

    global _registry_refresh_running
    ctx = get_ctx()
    authority = getattr(ctx, "authority_context", None) or ctx
    with use_ctx(authority):
        hub_id, owner_id = _local_scope()
        root_base = _root_base()
    if not hub_id or not root_base:
        return False
    scope = (root_base, hub_id, owner_id)
    with _registry_refresh_lock:
        if _registry_refresh_running:
            return False
        if _registry_refresh_completed is not None:
            latest_scope, finished_at = _registry_refresh_completed
            if latest_scope == scope and time.monotonic() - finished_at < _REGISTRY_REFRESH_INTERVAL_S:
                return False
        _registry_refresh_running = True

    try:
        Thread(target=_refresh_registry, args=(authority, scope), name="redevice-registry-refresh", daemon=True).start()
    except RuntimeError:
        with _registry_refresh_lock:
            _registry_refresh_running = False
        return False
    return True


def _refresh_registry(authority: Any, scope: tuple[str, str, str]) -> None:
    from adaos.services.agent_context import use_ctx

    global _registry_refresh_completed, _registry_refresh_running
    root_base, hub_id, owner_id = scope
    try:
        with use_ctx(authority):
            client = bridge(root_base)
            snapshot = client.fetch_endpoint_snapshot(sync_registry=False, hub_id=hub_id, owner_id=owner_id)
            if snapshot["remote"]["ok"] and (_root_base(), *_local_scope()) == scope:
                client.sync_local_registry(snapshot["endpoints"])
    except Exception as exc:
        _log.debug("ReDevice registry refresh failed (%s)", type(exc).__name__)
    finally:
        with _registry_refresh_lock:
            _registry_refresh_completed = (scope, time.monotonic())
            _registry_refresh_running = False


def send_command(code: str, command: Mapping[str, Any], *, root_base: str | None = None) -> dict[str, Any]:
    return bridge(root_base).send_command(code, command)
