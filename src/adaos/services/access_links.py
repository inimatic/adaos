from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sys
import time
from datetime import datetime, timezone
from typing import Any, Literal, Mapping

from adaos.adapters.db import sqlite as sqlite_db
from adaos.adapters.db.access_link_store import (
    MEMBER_LINK_CREDENTIAL_FIELD,
    AccessLinkTransaction,
    access_link_transaction,
)

LinkKind = Literal["browser", "member", "redevice"]
MEMBER_LINK_BEARER_PREFIX = "adaos-member-1."

_DEFAULT_BROWSER_SESSION_ONLINE_STALE_S = 300.0
_UNSET = object()


def _now_ts() -> float:
    return float(time.time())


def _browser_session_online_stale_s() -> float:
    raw = str(os.getenv("ADAOS_BROWSER_SESSION_ONLINE_STALE_S") or "").strip()
    if not raw:
        return _DEFAULT_BROWSER_SESSION_ONLINE_STALE_S
    try:
        value = float(raw)
    except Exception:
        return _DEFAULT_BROWSER_SESSION_ONLINE_STALE_S
    return max(0.0, value)


def _iso_from_ts(value: float | int | None) -> str | None:
    if value is None:
        return None
    try:
        token = float(value)
    except Exception:
        return None
    if token <= 0:
        return None
    return datetime.fromtimestamp(token, tz=timezone.utc).replace(microsecond=0).isoformat()


def _normalize_text_list(value: Any) -> list[str]:
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        token = str(item or "").strip()
        folded = token.casefold()
        if not token or folded in seen:
            continue
        seen.add(folded)
        out.append(token)
    return out


def _normalize_label_list(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, Mapping):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in items:
        if isinstance(item, Mapping):
            text = str(item.get("text") or item.get("label") or item.get("value") or "").strip()
            locale = str(item.get("locale") or "und").strip() or "und"
            role = str(item.get("role") or "alias").strip() or "alias"
            status = str(item.get("status") or "confirmed").strip() or "confirmed"
            source = str(item.get("source") or "").strip()
            actor = str(item.get("actor") or "").strip()
            request_id = str(item.get("request_id") or "").strip()
            created_at = item.get("created_at")
        else:
            text = str(item or "").strip()
            locale = "und"
            role = "alias"
            status = "confirmed"
            source = ""
            actor = ""
            request_id = ""
            created_at = None
        if not text:
            continue
        key = (text.casefold(), locale.casefold(), role.casefold())
        if key in seen:
            continue
        seen.add(key)
        label: dict[str, Any] = {
            "text": text,
            "locale": locale,
            "role": role,
            "status": status,
        }
        if source:
            label["source"] = source
        if actor:
            label["actor"] = actor
        if request_id:
            label["request_id"] = request_id
        if isinstance(created_at, (int, float)) and created_at > 0:
            label["created_at"] = float(created_at)
        out.append(label)
    return out


def _normalized_alias_key(value: Any) -> str:
    return " ".join(str(value or "").strip().split()).casefold()


def _label_matches_alias(label: Mapping[str, Any], alias: str, locale: str | None) -> bool:
    return (
        str(label.get("role") or "alias").strip().casefold() == "alias"
        and _normalized_alias_key(label.get("text")) == _normalized_alias_key(alias)
        and str(label.get("locale") or "und").strip().casefold() == str(locale or "und").strip().casefold()
    )


def _mapping_or_none(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, Mapping) else None


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    token = str(value or "").strip().lower()
    if token in {"1", "true", "yes", "on"}:
        return True
    if token in {"0", "false", "no", "off"}:
        return False
    return None


def _clamped_float(value: Any, *, minimum: float = 0.0, maximum: float = 1.0) -> float | None:
    try:
        token = float(value)
    except Exception:
        return None
    if token < minimum:
        return minimum
    if token > maximum:
        return maximum
    return token


def _has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, Mapping):
        return bool(value)
    if isinstance(value, (list, tuple, set)):
        return bool(value)
    return True


def _numeric_or_none(value: Any) -> float | None:
    try:
        token = float(value) if value is not None else None
    except Exception:
        return None
    if token is None or token <= 0.0:
        return None
    return token


def _redevice_canonical_entry_id(entry_id: str, raw: Mapping[str, Any] | None = None) -> str:
    data = _mapping(raw)
    policy = _mapping(data.get("endpoint_policy"))
    profile = _mapping(policy.get("transport_profile")) or _mapping(policy.get("transport_policy"))
    manifest = _mapping(data.get("endpoint_manifest"))
    return (
        _text(policy.get("endpoint_id"))
        or _text(profile.get("endpoint_id"))
        or _text(data.get("endpoint_id"))
        or _text(data.get("id"))
        or _text(entry_id)
        or _text(manifest.get("endpoint_id"))
        or _text(data.get("pair_code") or data.get("code"))
    )


def _merge_redevice_entries(
    preferred: Mapping[str, Any],
    fallback: Mapping[str, Any],
    *,
    entry_id: str,
) -> dict[str, Any]:
    merged = dict(fallback)
    for key, value in dict(preferred).items():
        if key in {"id", "kind"}:
            continue
        if key == "aliases":
            merged[key] = _normalize_text_list(
                [*_normalize_text_list(merged.get(key)), *_normalize_text_list(value)]
            )
            continue
        if key == "labels":
            merged[key] = _normalize_label_list(
                [*_normalize_label_list(merged.get(key)), *_normalize_label_list(value)]
            )
            continue
        if key == "created_at":
            current = _numeric_or_none(merged.get(key))
            incoming = _numeric_or_none(value)
            if incoming is not None:
                merged[key] = min(current, incoming) if current is not None else incoming
            continue
        if key in {
            "updated_at",
            "last_seen_at",
            "revoked_at",
            "detached_at",
            "denied_at",
            "assignment_updated_at",
        }:
            current = _numeric_or_none(merged.get(key))
            incoming = _numeric_or_none(value)
            if incoming is not None:
                merged[key] = max(current, incoming) if current is not None else incoming
            continue
        if _has_value(value) or not _has_value(merged.get(key)):
            merged[key] = value
    merged["id"] = entry_id
    merged["kind"] = "redevice"
    return _normalize_entry("redevice", entry_id, merged)


def _redevice_entry_for_write(
    registry: AccessLinkTransaction,
    entry_id: str,
    patch: Mapping[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    requested_id = _text(entry_id)
    raw_existing = _get_entry(registry, "redevice", requested_id)
    canonical_id = _redevice_canonical_entry_id(
        requested_id,
        {
            **(raw_existing or {}),
            **{key: value for key, value in dict(patch or {}).items() if value is not None},
        },
    )
    if not canonical_id:
        canonical_id = requested_id
    canonical_existing = _get_entry(registry, "redevice", canonical_id)
    entry = canonical_existing or raw_existing or _normalize_entry("redevice", canonical_id, {})
    if raw_existing is not None and requested_id != canonical_id:
        entry = _merge_redevice_entries(entry, raw_existing, entry_id=canonical_id)

    for alias_id, raw in registry.entries("redevice"):
        alias_token = _text(alias_id)
        if not alias_token or alias_token == canonical_id:
            continue
        alias_entry = _normalize_entry("redevice", alias_token, raw)
        if _redevice_canonical_entry_id(alias_token, alias_entry) != canonical_id:
            continue
        entry = _merge_redevice_entries(entry, alias_entry, entry_id=canonical_id)
        registry.delete("redevice", alias_token)
    entry["id"] = canonical_id
    entry["kind"] = "redevice"
    return canonical_id, entry


def _normalize_endpoint_assignment(value: Any, *, fallback_role: Any = None, updated_at: Any = None) -> dict[str, Any] | None:
    data = dict(value) if isinstance(value, Mapping) else {}
    role = str(data.get("role") or data.get("assignment") or fallback_role or "").strip()
    if not role:
        return None
    try:
        updated = float(data.get("updated_at") or updated_at or 0.0) or None
    except Exception:
        updated = None
    owner = data.get("owner")
    owner_map = dict(owner) if isinstance(owner, Mapping) else {}
    owner_node_id = str(owner_map.get("node_id") or data.get("owner_node_id") or "").strip()
    owner_skill_id = str(owner_map.get("skill_id") or data.get("owner_skill_id") or "").strip()
    normalized: dict[str, Any] = {
        "role": role,
        "assignment": role,
    }
    if updated is not None:
        normalized["updated_at"] = updated
    if owner_node_id or owner_skill_id:
        normalized["owner"] = {
            **({"node_id": owner_node_id} if owner_node_id else {}),
            **({"skill_id": owner_skill_id} if owner_skill_id else {}),
        }
    source = str(data.get("source") or "").strip()
    if source:
        normalized["source"] = source
    reason = str(data.get("reason") or "").strip()
    if reason:
        normalized["reason"] = reason
    return normalized


def _normalize_entry(kind: LinkKind, entry_id: str, raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
    data = dict(raw or {})
    departure = member_departure(entry_id) if kind == "member" else None
    if departure:
        # This separate durable tombstone survives stale registry writes and
        # heartbeats from the departing process. Reinstallation needs a new ID.
        data.update(departure)
        data.update(revoked=True, admission_policy="deny", online=False, connection_state="deleted")
    now = _now_ts()
    lifetime_mode = str(data.get("lifetime_mode") or "permanent").strip().lower() or "permanent"
    expires_at = data.get("expires_at")
    try:
        expires_at_value = float(expires_at) if expires_at is not None else None
    except Exception:
        expires_at_value = None
    access_class = str(data.get("access_class") or "").strip().lower()
    if access_class not in {"device", "client"}:
        access_class = "device" if lifetime_mode == "permanent" else "client"
    admission_policy = str(data.get("admission_policy") or "").strip().lower()
    if admission_policy not in {"allow", "detached", "deny"}:
        admission_policy = "deny" if bool(data.get("revoked", False)) else "allow"
    detached_at = data.get("detached_at")
    denied_at = data.get("denied_at")
    entry: dict[str, Any] = {
        "id": entry_id,
        "kind": kind,
        "display_name": str(data.get("display_name") or "").strip(),
        "access_class": access_class,
        "lifetime_mode": "permanent" if lifetime_mode == "permanent" else "fixed",
        "expires_at": None if lifetime_mode == "permanent" else expires_at_value,
        "autorotate": bool(data.get("autorotate", True)),
        "revoked": bool(data.get("revoked", False)),
        "revoked_at": float(data.get("revoked_at") or 0.0) or None,
        "admission_policy": admission_policy,
        "detached_at": float(detached_at or 0.0) or None,
        "denied_at": float(denied_at or 0.0) or None,
        "created_at": float(data.get("created_at") or now),
        "updated_at": float(data.get("updated_at") or now),
        "last_seen_at": float(data.get("last_seen_at") or 0.0) or None,
        "online": bool(data.get("online", False)),
        "last_webspace_id": str(data.get("last_webspace_id") or "").strip() or None,
        "connection_state": str(data.get("connection_state") or "").strip().lower() or None,
        "hostname": str(data.get("hostname") or "").strip() or None,
        "device_display_name": str(data.get("device_display_name") or "").strip() or None,
        "endpoint_display_name": str(data.get("endpoint_display_name") or "").strip() or None,
        "node_names": [
            str(item or "").strip()
            for item in list(data.get("node_names") or [])
            if str(item or "").strip()
        ],
        "aliases": _normalize_text_list(data.get("aliases")),
        "labels": _normalize_label_list(data.get("labels")),
        "browser_family": str(data.get("browser_family") or "").strip() or None,
        "browser_origin": str(data.get("browser_origin") or "").strip() or None,
        "browser_zone": str(data.get("browser_zone") or "").strip() or None,
        "browser_page_id": str(data.get("browser_page_id") or "").strip() or None,
        "browser_session_id": str(data.get("browser_session_id") or "").strip() or None,
        "client_build_id": str(data.get("client_build_id") or "").strip() or None,
        "client_build_version": str(data.get("client_build_version") or "").strip() or None,
        "os_name": str(data.get("os_name") or "").strip() or None,
        "form_factor": str(data.get("form_factor") or "").strip() or None,
        "user_agent": str(data.get("user_agent") or "").strip() or None,
        "media_control": _mapping_or_none(data.get("media_control")),
        "parent_device_ref": str(data.get("parent_device_ref") or "").strip() or None,
        "endpoint_kind": str(data.get("endpoint_kind") or "").strip() or None,
        "endpoint_id": str(data.get("endpoint_id") or "").strip() or None,
        "lifecycle_state": str(data.get("lifecycle_state") or "").strip() or None,
        "departure_operation_id": str(data.get("departure_operation_id") or "").strip() or None,
        "departure_reason": str(data.get("departure_reason") or "").strip() or None,
        "deleted_at": float(data.get("deleted_at") or 0.0) or None,
    }
    if kind == "redevice":
        endpoint_assignment = _normalize_endpoint_assignment(
            data.get("endpoint_assignment"),
            fallback_role=data.get("assignment"),
            updated_at=data.get("assignment_updated_at"),
        )
        entry.update(
            {
                "pair_code": str(data.get("pair_code") or data.get("code") or "").strip() or None,
                "code": str(data.get("code") or data.get("pair_code") or "").strip() or None,
                "hub_id": str(data.get("hub_id") or data.get("subnet_id") or "").strip() or None,
                "subnet_id": str(data.get("subnet_id") or data.get("hub_id") or "").strip() or None,
                "owner_id": str(data.get("owner_id") or "").strip() or None,
                "root_url": str(data.get("root_url") or "").strip() or None,
                "endpoint_root_url": str(data.get("endpoint_root_url") or "").strip() or None,
                "endpoint_token": str(data.get("endpoint_token") or "").strip() or None,
                "admission_session_id": str(data.get("admission_session_id") or "").strip() or None,
                "trust_level": str(data.get("trust_level") or "").strip().lower() or None,
                "endpoint_policy": _mapping_or_none(data.get("endpoint_policy")),
                "endpoint_manifest": _mapping_or_none(data.get("endpoint_manifest")),
                "diagnostic_report": _mapping_or_none(data.get("diagnostic_report")),
                "endpoint_health": _mapping_or_none(data.get("endpoint_health")),
                "service_state": _mapping_or_none(data.get("service_state")),
                "active_app": _mapping_or_none(data.get("active_app")),
                "active_surface": _mapping_or_none(data.get("active_surface")),
                "assignment": str((endpoint_assignment or {}).get("role") or data.get("assignment") or "").strip() or None,
                "assignment_updated_at": float((endpoint_assignment or {}).get("updated_at") or data.get("assignment_updated_at") or 0.0) or None,
                "endpoint_assignment": endpoint_assignment,
            }
        )
    elif kind == "browser":
        browser_client_id = str(data.get("browser_client_id") or "").strip()
        parent_browser_device_id = str(data.get("parent_browser_device_id") or "").strip()
        admission_session_id = str(data.get("admission_session_id") or "").strip()
        if browser_client_id:
            entry["browser_client_id"] = browser_client_id
        if parent_browser_device_id:
            entry["parent_browser_device_id"] = parent_browser_device_id
        if admission_session_id:
            entry["admission_session_id"] = admission_session_id
        try:
            session_count = int(data.get("session_count") or 0)
        except Exception:
            session_count = 0
        if session_count > 0:
            entry["session_count"] = session_count
        try:
            active_session_count = int(data.get("active_session_count") or 0)
        except Exception:
            active_session_count = 0
        if active_session_count > 0:
            entry["active_session_count"] = active_session_count
        active_clients = [
            str(item or "").strip()
            for item in list(data.get("active_client_limit_ids") or [])
            if str(item or "").strip()
        ]
        if active_clients:
            entry["active_client_limit_ids"] = active_clients
        active_runtime_sources = [
            str(item or "").strip()
            for item in list(data.get("active_runtime_sources") or [])
            if str(item or "").strip()
        ]
        if active_runtime_sources:
            entry["active_runtime_sources"] = active_runtime_sources
        runtime_source = str(data.get("runtime_source") or "").strip()
        if runtime_source:
            entry["runtime_source"] = runtime_source
        for field_name in ("events_channel_state", "yjs_channel_state"):
            token = str(data.get(field_name) or "").strip().lower()
            if token:
                entry[field_name] = token
    return entry


def _get_entry(registry: AccessLinkTransaction, kind: LinkKind, entry_id: str) -> dict[str, Any] | None:
    token = str(entry_id or "").strip()
    if not token:
        return None
    raw = registry.get(kind, token)
    return _normalize_entry(kind, token, raw) if raw is not None else None


def _put_entry(registry: AccessLinkTransaction, kind: LinkKind, entry: Mapping[str, Any]) -> dict[str, Any]:
    token = str(entry.get("id") or "").strip()
    if not token:
        raise ValueError("entry id is required")
    normalized = _normalize_entry(kind, token, entry)
    registry.put(kind, token, normalized)
    return normalized


def _is_expired(entry: Mapping[str, Any], *, now: float | None = None) -> bool:
    expires_at = entry.get("expires_at")
    if expires_at in (None, "", 0, 0.0):
        return False
    try:
        expiry = float(expires_at)
    except Exception:
        return False
    return expiry > 0 and expiry <= float(now if now is not None else _now_ts())


def _updated(entry: dict[str, Any]) -> dict[str, Any]:
    entry["updated_at"] = _now_ts()
    return entry


_ENTITY_LIFECYCLE_FIELDS = {
    "access_class",
    "aliases",
    "browser_family",
    "browser_origin",
    "browser_zone",
    "client_build_id",
    "client_build_version",
    "display_name",
    "device_display_name",
    "form_factor",
    "hostname",
    "labels",
    "last_webspace_id",
    "node_names",
    "online",
    "os_name",
    "admission_policy",
    "connection_state",
    "revoked",
    "user_agent",
}

# Only fields represented by NamedEntityRecord.fingerprint belong here.
# Transport/session facts still emit lifecycle events, but must not invalidate
# the compact registry projection by themselves.
_ENTITY_REGISTRY_FIELDS = {
    "aliases",
    "browser_family",
    "browser_origin",
    "browser_zone",
    "display_name",
    "device_display_name",
    "form_factor",
    "hostname",
    "labels",
    "last_webspace_id",
    "node_names",
    "os_name",
}


def _entity_registry_view(entry: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(entry, Mapping):
        return {}
    kind_token = str(entry.get("kind") or "").strip()
    kind: LinkKind = (
        "redevice" if kind_token == "redevice" else ("member" if kind_token == "member" else "browser")
    )
    normalized = _normalize_entry(kind, str(entry.get("id") or ""), entry)
    return {key: normalized.get(key) for key in sorted(_ENTITY_REGISTRY_FIELDS)}


def _entity_lifecycle_view(entry: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(entry, Mapping):
        return {}
    kind_token = str(entry.get("kind") or "").strip()
    kind: LinkKind = (
        "redevice" if kind_token == "redevice" else ("member" if kind_token == "member" else "browser")
    )
    normalized = _normalize_entry(kind, str(entry.get("id") or ""), entry)
    return {key: normalized.get(key) for key in sorted(_ENTITY_LIFECYCLE_FIELDS)}


def _entity_registry_fields_changed(
    previous: Mapping[str, Any] | None,
    current: Mapping[str, Any] | None,
) -> bool:
    return _entity_registry_view(previous) != _entity_registry_view(current)


def _emit_entity_registry_changed(
    kind: LinkKind,
    previous: Mapping[str, Any] | None,
    current: Mapping[str, Any],
    *,
    reason: str,
    registry_changed: bool,
) -> None:
    try:
        from adaos.services import named_entities
        from adaos.services.agent_context import get_ctx
        from adaos.services.eventbus import emit as bus_emit

        entry_id = str(current.get("id") or "").strip()
        if not entry_id:
            return
        webspace_id = str(current.get("last_webspace_id") or "").strip()
        previous_view = _entity_lifecycle_view(previous)
        current_view = _entity_lifecycle_view(current)
        events = list(
            named_entities.device_entity_lifecycle_event_envelopes(
                kind=kind,
                entry_id=entry_id,
                previous=previous_view,
                current=current_view,
                source="access_links",
                reason=reason,
            )
        )
        previous_online = bool(previous_view.get("online"))
        current_online = bool(current_view.get("online"))
        previous_connection = str(previous_view.get("connection_state") or "").strip() or None
        current_connection = str(current_view.get("connection_state") or "").strip() or None
        if previous_online != current_online or previous_connection != current_connection:
            from adaos.services.device_presence import DEVICE_PRESENCE_CHANGED

            events.append(
                {
                    "topic": DEVICE_PRESENCE_CHANGED,
                    "payload": {
                        "schema": "adaos.device_presence.changed.v1",
                        "device_ref": f"{kind}:{entry_id}",
                        "device_id": entry_id,
                        "kind": kind,
                        "webspace_id": webspace_id or None,
                        "previous": {
                            "online": previous_online,
                            "connection_state": previous_connection,
                        },
                        "current": {
                            "online": current_online,
                            "connection_state": current_connection,
                        },
                        "reason": reason,
                    },
                }
            )
        if registry_changed:
            payload = named_entities.entity_event_payload(
                entity_ref=f"device:{kind}:{entry_id}",
                entity_kind=f"device.{kind}",
                source="access_links",
                scope={
                    "device_id": entry_id,
                    "link_kind": kind,
                    **({"webspace_id": webspace_id} if webspace_id else {}),
                },
                previous=_entity_registry_view(previous),
                current=_entity_registry_view(current),
                reason=reason,
            )
            events.append({"topic": named_entities.ENTITY_REGISTRY_CHANGED, "payload": payload})
            if kind == "redevice" and previous_online == current_online and previous_connection == current_connection:
                from adaos.services.device_presence import DEVICE_INVENTORY_CHANGED

                events.append({"topic": DEVICE_INVENTORY_CHANGED, "payload": {"kind": kind}})
        bus = get_ctx().bus
        for event in events:
            topic = str(event.get("topic") or "").strip()
            event_payload = event.get("payload")
            if topic and isinstance(event_payload, Mapping):
                bus_emit(bus, topic, dict(event_payload), source="access_links")
    except Exception:
        # Device naming must never break the browser/member access path.
        return


def _emit_entity_registry_changed_if_needed(
    kind: LinkKind,
    previous: Mapping[str, Any] | None,
    current: Mapping[str, Any],
    *,
    reason: str,
) -> None:
    registry_changed = _entity_registry_fields_changed(previous, current)
    lifecycle_changed = _entity_lifecycle_view(previous) != _entity_lifecycle_view(current)
    if registry_changed or lifecycle_changed:
        _emit_entity_registry_changed(
            kind,
            previous,
            current,
            reason=reason,
            registry_changed=registry_changed,
        )


def _emit_member_access_reactivated(
    node_id: str,
    previous: Mapping[str, Any] | None,
    current: Mapping[str, Any],
) -> None:
    try:
        from adaos.services.agent_context import get_ctx
        from adaos.services.eventbus import emit as bus_emit

        token = str(node_id or "").strip()
        if not token:
            return
        payload = {
            "node_id": token,
            "reason": "member_link.reactivated",
            "previous_admission_policy": str((previous or {}).get("admission_policy") or "").strip() or None,
            "admission_policy": str(current.get("admission_policy") or "").strip() or None,
            "connection_state": str(current.get("connection_state") or "").strip() or None,
            "online": current.get("online"),
        }
        bus_emit(get_ctx().bus, "subnet.member.access.reactivated", payload, source="access_links")
    except Exception:
        return


def _emit_entity_event_envelopes(events: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...]) -> None:
    try:
        from adaos.services.agent_context import get_ctx
        from adaos.services.eventbus import emit as bus_emit

        bus = get_ctx().bus
    except Exception:
        return
    for event in list(events or []):
        if not isinstance(event, Mapping):
            continue
        topic = str(event.get("topic") or "").strip()
        payload = event.get("payload")
        if not topic or not isinstance(payload, Mapping):
            continue
        try:
            bus_emit(bus, topic, dict(payload), source="access_links")
        except Exception:
            continue


def get_link(kind: LinkKind, entry_id: str) -> dict[str, Any] | None:
    with access_link_transaction() as registry:
        entry = _get_entry(registry, kind, entry_id)
    if entry is None or (kind == "browser" and _is_expired(entry)):
        return None
    return entry


def list_links(kind: LinkKind | None = None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    kinds: list[LinkKind] = [kind] if kind else ["browser", "member", "redevice"]
    now = _now_ts()
    with access_link_transaction() as registry:
        raw_rows = [(token, entry_id, raw) for token in kinds
                    for entry_id, raw in registry.entries(token)]
    for token, entry_id, raw in raw_rows:
        entry = _normalize_entry(token, entry_id, raw)
        if token == "browser" and _is_expired(entry, now=now):
            continue
        result.append(entry)
    result.sort(
        key=lambda item: (
            0 if item.get("access_class") == "device" else 1,
            str(item.get("last_webspace_id") or ""),
            str(item.get("display_name") or item.get("hostname") or item.get("id") or ""),
        )
    )
    return result


def authorize_link(kind: LinkKind, entry_id: str) -> tuple[bool, str | None]:
    token = str(entry_id or "").strip()
    if kind == "member" and member_departure(token):
        return False, "deleted"
    # No presence read, no expiry sweep, and no inventory traversal.
    with access_link_transaction() as registry:
        raw = registry.facts(kind, token)
    if raw is None:
        return True, None
    denial = _link_admission_denial(_normalize_entry(kind, token, raw))
    return denial is None, denial


def _link_admission_denial(entry: Mapping[str, Any]) -> str | None:
    if str(entry.get("admission_policy") or "").strip().lower() == "deny":
        return "denied"
    if bool(entry.get("revoked")):
        return "revoked"
    if _is_expired(entry):
        return "expired"
    return None


class MemberLinkPairingDenied(ValueError):
    pass


def issue_member_link_bearer(node_id: str, subnet_id: str) -> str:
    """Bind a private credential after the Hub has consumed a targeted join code."""
    if not node_id or not subnet_id:
        raise MemberLinkPairingDenied("member_link_scope_required")
    bearer = MEMBER_LINK_BEARER_PREFIX + secrets.token_urlsafe(32)
    if member_departure(node_id):
        raise MemberLinkPairingDenied("member_link_deleted")
    with access_link_transaction(write=True) as registry:
        previous = _get_entry(registry, "member", node_id)
        entry = previous or _normalize_entry("member", node_id, {})
        if denial := _link_admission_denial(entry):
            raise MemberLinkPairingDenied(f"member_link_{denial}")
        if previous is None:
            entry = _put_entry(registry, "member", _updated(entry))
        registry.set_member_link_credential(node_id, {"subnet_id": subnet_id, "sha256": _member_bearer_digest(bearer)})
    if previous is None:
        _emit_entity_registry_changed_if_needed("member", None, entry, reason="member_link.paired")
    return bearer


def _member_bearer_digest(bearer: str) -> str:
    return hashlib.sha256(bearer.encode("utf-8")).hexdigest()


def _admit_member_connection(
    node_id: str, subnet_id: str, verifier: str | None,
) -> tuple[str | None, str | None]:
    if member_departure(node_id):
        return "deleted", None
    with access_link_transaction() as registry:
        raw = registry.facts("member", node_id) or {}
    credential = raw.get(MEMBER_LINK_CREDENTIAL_FIELD)
    denial = _link_admission_denial(_normalize_entry("member", node_id, raw))
    if denial:
        return denial, None
    if verifier is None:
        return ("member_identity_required", None) if credential is not None else (None, None)
    if not isinstance(credential, Mapping) or credential.get("subnet_id") != subnet_id:
        return "invalid_member_credential", None
    if not hmac.compare_digest(str(credential.get("sha256") or "").encode("utf-8"), verifier.encode("ascii")):
        return "invalid_member_credential", None
    return None, verifier


def authorize_member_connection(node_id: str, subnet_id: str, bearer: str | None) -> tuple[str | None, str | None]:
    """Return the admission denial or a private verifier bound to this live connection."""
    verifier = _member_bearer_digest(bearer) if bearer is not None else None
    return _admit_member_connection(node_id, subnet_id, verifier)


def member_connection_identity_current(node_id: str, subnet_id: str, verifier: str) -> bool:
    denial, current = _admit_member_connection(node_id, subnet_id, verifier)
    return denial is None and current is not None


def assign_browser_parent_device(entry_id: str, parent_device_ref: str | None) -> dict[str, Any] | None:
    """Persist an explicit physical-device relation for a browser endpoint."""

    token = str(entry_id or "").strip()
    if token.startswith("browser:"):
        token = token.split(":", 1)[1].strip()
    if "::" in token:
        token = token.split("::", 1)[0].strip()
    if not token:
        return None
    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, "browser", token)
        if entry is None:
            return None
        previous = dict(entry)
        entry["parent_device_ref"] = str(parent_device_ref or "").strip() or None
        entry = _updated(entry)
        saved = _put_entry(registry, "browser", entry)
    _emit_entity_registry_changed_if_needed(
        "browser", previous, saved, reason="browser_parent_device.changed"
    )
    return saved


def _browser_media_control_patch(
    *,
    media_audio_input_device_id: str | None = None,
    media_audio_input_label: str | None = None,
    media_audio_output_device_id: str | None = None,
    media_audio_output_label: str | None = None,
    media_volume: str | float | int | None = None,
    media_muted: str | bool | None = None,
    media_audio_input_supported: str | bool | None = None,
    media_audio_output_supported: str | bool | None = None,
    media_audio_output_selection_supported: str | bool | None = None,
    media_route_status_level: str | None = None,
    media_route_status_state: str | None = None,
    media_route_status_reason: str | None = None,
    media_route_status_detail: str | None = None,
    media_route_checked_at: str | float | int | None = None,
    media_route_recent_device_change: str | bool | None = None,
    media_route_bluetooth_profile_hint: str | bool | None = None,
    media_route_output_routed: str | bool | None = None,
    media_route_input_applied: str | bool | None = None,
) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    selected_input = _text(media_audio_input_device_id)
    selected_input_label = _text(media_audio_input_label)
    selected_output = _text(media_audio_output_device_id)
    selected_output_label = _text(media_audio_output_label)
    input_selection_present = media_audio_input_device_id is not None or media_audio_input_label is not None
    output_selection_present = media_audio_output_device_id is not None or media_audio_output_label is not None
    if input_selection_present:
        patch["selected_audio_input"] = {
            "device_id": selected_input or None,
            "label": selected_input_label or None,
            "kind": "audioinput",
        }
    if output_selection_present:
        patch["selected_audio_output"] = {
            "device_id": selected_output or None,
            "label": selected_output_label or None,
            "kind": "audiooutput",
        }
    volume = _clamped_float(media_volume)
    if volume is not None:
        patch["volume"] = volume
    muted = _optional_bool(media_muted)
    if muted is not None:
        patch["muted"] = muted
    capabilities: dict[str, Any] = {}
    for key, value in {
        "audio_input_selection": media_audio_input_supported,
        "audio_output_sink": media_audio_output_supported,
        "audio_output_prompt": media_audio_output_selection_supported,
    }.items():
        flag = _optional_bool(value)
        if flag is not None:
            capabilities[key] = flag
    if capabilities:
        patch["capabilities"] = capabilities
    route_status: dict[str, Any] = {}
    for key, value in {
        "level": media_route_status_level,
        "state": media_route_status_state,
        "reason": media_route_status_reason,
        "detail": media_route_status_detail,
    }.items():
        token = _text(value)
        if token:
            route_status[key] = token[:160 if key == "detail" else 64]
    checked_at = _clamped_float(media_route_checked_at, minimum=0.0, maximum=4_102_444_800_000.0)
    if checked_at is not None and checked_at > 0:
        route_status["checked_at"] = checked_at
    for key, value in {
        "recent_device_change": media_route_recent_device_change,
        "bluetooth_profile_hint": media_route_bluetooth_profile_hint,
        "output_routed": media_route_output_routed,
        "input_applied": media_route_input_applied,
    }.items():
        flag = _optional_bool(value)
        if flag is not None:
            route_status[key] = flag
    if route_status:
        patch["route_status"] = route_status
    if patch:
        patch["schema_version"] = "browser-media-control.v1"
        patch["updated_at"] = _now_ts()
    return patch


def touch_browser_session(
    device_id: str,
    *,
    webspace_id: str | None = None,
    connection_state: str | None = None,
    online: bool | None = None,
    browser_family: str | None = None,
    browser_origin: str | None = None,
    browser_zone: str | None = None,
    device_display_name: str | None = None,
    endpoint_display_name: str | None = None,
    os_name: str | None = None,
    form_factor: str | None = None,
    user_agent: str | None = None,
    client_build_id: str | None = None,
    client_build_version: str | None = None,
    media_audio_input_device_id: str | None = None,
    media_audio_input_label: str | None = None,
    media_audio_output_device_id: str | None = None,
    media_audio_output_label: str | None = None,
    media_volume: str | float | int | None = None,
    media_muted: str | bool | None = None,
    media_audio_input_supported: str | bool | None = None,
    media_audio_output_supported: str | bool | None = None,
    media_audio_output_selection_supported: str | bool | None = None,
    media_route_status_level: str | None = None,
    media_route_status_state: str | None = None,
    media_route_status_reason: str | None = None,
    media_route_status_detail: str | None = None,
    media_route_checked_at: str | float | int | None = None,
    media_route_recent_device_change: str | bool | None = None,
    media_route_bluetooth_profile_hint: str | bool | None = None,
    media_route_output_routed: str | bool | None = None,
    media_route_input_applied: str | bool | None = None,
) -> dict[str, Any] | None:
    token = str(device_id or "").strip()
    if not token:
        return None
    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, "browser", token) or _normalize_entry("browser", token, {})
        previous = dict(entry)
        entry.setdefault("display_name", "")
        entry.setdefault("access_class", "device")
        entry.setdefault("autorotate", True)
        entry.setdefault("lifetime_mode", "permanent")
        entry["last_seen_at"] = _now_ts()
        if webspace_id is not None:
            entry["last_webspace_id"] = str(webspace_id or "").strip() or None
        if connection_state is not None:
            entry["connection_state"] = str(connection_state or "").strip().lower() or None
        if online is not None:
            entry["online"] = bool(online)
        if browser_family is not None:
            entry["browser_family"] = str(browser_family or "").strip() or None
        if browser_origin is not None:
            entry["browser_origin"] = str(browser_origin or "").strip() or None
        if browser_zone is not None:
            entry["browser_zone"] = str(browser_zone or "").strip() or None
        if device_display_name is not None:
            entry["device_display_name"] = str(device_display_name or "").strip() or None
        if endpoint_display_name is not None:
            entry["display_name"] = str(endpoint_display_name or "").strip()
        if os_name is not None:
            entry["os_name"] = str(os_name or "").strip() or None
        if form_factor is not None:
            entry["form_factor"] = str(form_factor or "").strip() or None
        if user_agent is not None:
            entry["user_agent"] = str(user_agent or "").strip() or None
        if client_build_id is not None:
            entry["client_build_id"] = str(client_build_id or "").strip() or None
        if client_build_version is not None:
            entry["client_build_version"] = str(client_build_version or "").strip() or None
        media_patch = _browser_media_control_patch(
            media_audio_input_device_id=media_audio_input_device_id,
            media_audio_input_label=media_audio_input_label,
            media_audio_output_device_id=media_audio_output_device_id,
            media_audio_output_label=media_audio_output_label,
            media_volume=media_volume,
            media_muted=media_muted,
            media_audio_input_supported=media_audio_input_supported,
            media_audio_output_supported=media_audio_output_supported,
            media_audio_output_selection_supported=media_audio_output_selection_supported,
            media_route_status_level=media_route_status_level,
            media_route_status_state=media_route_status_state,
            media_route_status_reason=media_route_status_reason,
            media_route_status_detail=media_route_status_detail,
            media_route_checked_at=media_route_checked_at,
            media_route_recent_device_change=media_route_recent_device_change,
            media_route_bluetooth_profile_hint=media_route_bluetooth_profile_hint,
            media_route_output_routed=media_route_output_routed,
            media_route_input_applied=media_route_input_applied,
        )
        if media_patch:
            current_media = _mapping(entry.get("media_control"))
            current_capabilities = _mapping(current_media.get("capabilities"))
            next_capabilities = _mapping(media_patch.get("capabilities"))
            if next_capabilities:
                media_patch["capabilities"] = {**current_capabilities, **next_capabilities}
            entry["media_control"] = {**current_media, **media_patch}
        entry = _updated(entry)
        saved = _put_entry(registry, "browser", entry)
    _emit_entity_registry_changed_if_needed("browser", previous, saved, reason="browser_session.changed")
    return saved


def touch_member_link(
    node_id: str,
    *,
    hostname: str | None = None,
    node_names: list[str] | None = None,
    online: bool | None = None,
    connection_state: str | None = None,
) -> dict[str, Any] | None:
    token = str(node_id or "").strip()
    if not token:
        return None
    if member_departure(token):
        return _normalize_entry("member", token, {})
    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, "member", token) or _normalize_entry("member", token, {})
        previous = dict(entry)
        entry.setdefault("access_class", "device")
        entry.setdefault("autorotate", True)
        entry.setdefault("lifetime_mode", "permanent")
        connected_state = str(connection_state or "").strip().lower()
        reactivated = False
        if (
            not bool(entry.get("revoked"))
            and str(entry.get("admission_policy") or "").strip().lower() == "detached"
            and (online is True or connected_state in {"connected", "open", "ready", "online"})
        ):
            entry["admission_policy"] = "allow"
            entry["detached_at"] = None
            entry["denied_at"] = None
            reactivated = True
        if hostname is not None:
            entry["hostname"] = str(hostname or "").strip() or None
        if node_names is not None:
            entry["node_names"] = [str(item or "").strip() for item in list(node_names or []) if str(item or "").strip()]
        if online is not None:
            entry["online"] = bool(online)
        if connection_state is not None:
            entry["connection_state"] = str(connection_state or "").strip().lower() or None
        entry["last_seen_at"] = _now_ts()
        entry = _updated(entry)
        saved = _put_entry(registry, "member", entry)
    _emit_entity_registry_changed_if_needed("member", previous, saved, reason="member_link.changed")
    if reactivated:
        _emit_member_access_reactivated(token, previous, saved)
    return saved


def touch_redevice_link(
    endpoint_id: str,
    *,
    display_name: str | None = None,
    pair_code: str | None = None,
    hub_id: str | None = None,
    owner_id: str | None = None,
    root_url: str | None = None,
    endpoint_root_url: str | None = None,
    endpoint_token: str | None = None,
    admission_session_id: str | None = None,
    online: bool | None = None,
    connection_state: str | None = None,
    trust_level: str | None = None,
    endpoint_policy: Mapping[str, Any] | None = None,
    endpoint_manifest: Mapping[str, Any] | None = None,
    diagnostic_report: Mapping[str, Any] | None = None,
    endpoint_health: Mapping[str, Any] | None = None,
    service_state: Mapping[str, Any] | None = None,
    active_app: Mapping[str, Any] | None = None,
    active_surface: Mapping[str, Any] | None = None,
    assignment: str | None = None,
    endpoint_assignment: Mapping[str, Any] | None = None,
    last_seen_at: Any = _UNSET,
) -> dict[str, Any] | None:
    requested_token = str(endpoint_id or "").strip()
    if not requested_token:
        return None
    with access_link_transaction(write=True) as registry:
        token, entry = _redevice_entry_for_write(
            registry,
            requested_token,
            {
                "pair_code": pair_code,
                "endpoint_policy": endpoint_policy,
                "endpoint_manifest": endpoint_manifest,
            },
        )
        alias_touch = requested_token != token
        previous = dict(entry)
        entry.setdefault("access_class", "device")
        entry.setdefault("autorotate", True)
        entry.setdefault("lifetime_mode", "permanent")
        if display_name is not None:
            entry["display_name"] = str(display_name or "").strip()
        if pair_code is not None:
            incoming_pair_code = str(pair_code or "").strip() or None
            existing_pair_code = str(entry.get("pair_code") or entry.get("code") or "").strip() or None
            if not (alias_touch and existing_pair_code and incoming_pair_code and existing_pair_code != incoming_pair_code):
                entry["pair_code"] = incoming_pair_code
                entry["code"] = incoming_pair_code
        if hub_id is not None:
            entry["hub_id"] = str(hub_id or "").strip() or None
            entry["subnet_id"] = str(hub_id or "").strip() or None
        if owner_id is not None:
            entry["owner_id"] = str(owner_id or "").strip() or None
        if root_url is not None:
            entry["root_url"] = str(root_url or "").strip() or None
        if endpoint_root_url is not None:
            entry["endpoint_root_url"] = str(endpoint_root_url or "").strip() or None
        if endpoint_token is not None:
            entry["endpoint_token"] = str(endpoint_token or "").strip() or None
        if admission_session_id is not None:
            entry["admission_session_id"] = str(admission_session_id or "").strip() or None
        if online is not None:
            entry["online"] = bool(online)
        if connection_state is not None:
            entry["connection_state"] = str(connection_state or "").strip().lower() or None
        if trust_level is not None:
            entry["trust_level"] = str(trust_level or "").strip().lower() or None
        if endpoint_policy is not None:
            entry["endpoint_policy"] = dict(endpoint_policy)
        if endpoint_manifest is not None:
            incoming_manifest = dict(endpoint_manifest)
            existing_manifest = _mapping(entry.get("endpoint_manifest"))
            existing_manifest_id = _text(existing_manifest.get("endpoint_id"))
            incoming_manifest_id = _text(incoming_manifest.get("endpoint_id"))
            if not (
                alias_touch
                and existing_manifest_id
                and incoming_manifest_id
                and existing_manifest_id != incoming_manifest_id
            ):
                entry["endpoint_manifest"] = incoming_manifest
        if diagnostic_report is not None:
            entry["diagnostic_report"] = dict(diagnostic_report)
        if endpoint_health is not None:
            entry["endpoint_health"] = dict(endpoint_health)
        if service_state is not None:
            entry["service_state"] = dict(service_state)
        if active_app is not None:
            entry["active_app"] = dict(active_app)
        if active_surface is not None:
            entry["active_surface"] = dict(active_surface)
        if endpoint_assignment is not None:
            normalized_assignment = _normalize_endpoint_assignment(endpoint_assignment, fallback_role=assignment, updated_at=_now_ts())
            entry["endpoint_assignment"] = normalized_assignment
            entry["assignment"] = str((normalized_assignment or {}).get("role") or "").strip() or None
            entry["assignment_updated_at"] = (normalized_assignment or {}).get("updated_at") or _now_ts()
        if assignment is not None:
            updated_at = _now_ts()
            entry["assignment"] = str(assignment or "").strip() or None
            entry["assignment_updated_at"] = updated_at
            entry["endpoint_assignment"] = _normalize_endpoint_assignment(
                entry.get("endpoint_assignment"),
                fallback_role=assignment,
                updated_at=updated_at,
            )
        entry["last_seen_at"] = _now_ts() if last_seen_at is _UNSET else _numeric_or_none(last_seen_at)
        entry = _updated(entry)
        saved = _put_entry(registry, "redevice", entry)
    _emit_entity_registry_changed_if_needed("redevice", previous, saved, reason="redevice_link.changed")
    return saved


def set_redevice_assignment(
    endpoint_id: str,
    assignment: str | None,
    *,
    owner_node_id: str | None = None,
    owner_skill_id: str | None = None,
    source: str | None = None,
    reason: str | None = None,
) -> dict[str, Any] | None:
    token = str(endpoint_id or "").strip()
    if not token:
        return None
    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, "redevice", token)
        if entry is None:
            return None
        previous = dict(entry)
        updated_at = _now_ts()
        role = str(assignment or "").strip() or None
        entry["assignment"] = role
        entry["assignment_updated_at"] = updated_at
        if role:
            entry["endpoint_assignment"] = _normalize_endpoint_assignment(
                {
                    "role": role,
                    "updated_at": updated_at,
                    "owner": {
                        **({"node_id": str(owner_node_id or "").strip()} if str(owner_node_id or "").strip() else {}),
                        **({"skill_id": str(owner_skill_id or "").strip()} if str(owner_skill_id or "").strip() else {}),
                    },
                    "source": str(source or "").strip(),
                    "reason": str(reason or "").strip(),
                }
            )
        else:
            entry["endpoint_assignment"] = None
        entry = _updated(entry)
        saved = _put_entry(registry, "redevice", entry)
    _emit_entity_registry_changed_if_needed("redevice", previous, saved, reason="redevice_assignment.changed")
    return saved


def rename_link(
    kind: LinkKind,
    entry_id: str,
    display_name: str,
    *,
    node_names: list[str] | None = None,
) -> dict[str, Any]:
    token = str(entry_id or "").strip()
    if not token:
        raise ValueError("entry id is required")
    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, kind, token) or _normalize_entry(kind, token, {})
        previous = dict(entry)
        entry["display_name"] = str(display_name or "").strip()
        if node_names is not None:
            entry["node_names"] = [
                str(item or "").strip()
                for item in list(node_names or [])
                if str(item or "").strip()
            ]
        entry = _updated(entry)
        saved = _put_entry(registry, kind, entry)
    _emit_entity_registry_changed_if_needed(kind, previous, saved, reason="display_name.changed")
    return saved


def rename_browser_device_name(
    device_id: str,
    device_display_name: str,
) -> dict[str, Any]:
    token = str(device_id or "").strip()
    if not token:
        raise ValueError("entry id is required")
    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, "browser", token) or _normalize_entry("browser", token, {})
        previous = dict(entry)
        entry["device_display_name"] = str(device_display_name or "").strip()
        entry = _updated(entry)
        saved = _put_entry(registry, "browser", entry)
    _emit_entity_registry_changed_if_needed("browser", previous, saved, reason="device_display_name.changed")
    return saved


def add_link_alias(
    kind: LinkKind,
    entry_id: str,
    alias: str,
    *,
    locale: str | None = None,
    actor: str | None = None,
    source: str = "access_links",
    request_id: str | None = None,
    webspace_id: str | None = None,
    base_fingerprint: str | None = None,
) -> dict[str, Any]:
    token = str(entry_id or "").strip()
    alias_text = str(alias or "").strip()
    if not token:
        return {"ok": False, "status": "invalid", "error": "entry_id_required"}
    entry = get_link(kind, token)
    if entry is None:
        return {
            "ok": False,
            "status": "not_found",
            "error": "managed_link_not_found",
            "device_ref": f"{kind}:{token}",
        }

    try:
        from adaos.services import named_entities

        service = named_entities.get_named_entity_service()
        proposal = service.propose_alias_add(
            canonical_ref=f"device:{kind}:{token}",
            alias=alias_text,
            locale=locale,
            kind=f"device.{kind}",
            webspace_id=webspace_id or entry.get("last_webspace_id"),
            actor=actor,
            source=source,
            request_id=request_id,
            base_fingerprint=base_fingerprint,
        )
        result = service.apply_alias_add(proposal)
    except Exception as exc:
        return {
            "ok": False,
            "status": "invalid",
            "error": "alias_policy_failed",
            "message": str(exc),
            "device_ref": f"{kind}:{token}",
        }

    events = tuple(result.events or ())
    if result.status in {"conflict", "stale"}:
        _emit_entity_event_envelopes(events)
    if not result.ok:
        return {
            "ok": False,
            "status": result.status,
            "proposal": result.proposal.to_dict(),
            "events": [dict(item) for item in events],
            "device_ref": f"{kind}:{token}",
        }
    if result.status == "noop":
        return {
            "ok": True,
            "status": "noop",
            "proposal": result.proposal.to_dict(),
            "events": [],
            "entry": entry,
            "device_ref": f"{kind}:{token}",
        }

    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, kind, token)
        if entry is None:
            return {"ok": False, "status": "not_found", "error": "managed_link_not_found",
                    "device_ref": f"{kind}:{token}"}
        label = {
            "text": alias_text,
            "locale": str(locale or "und").strip() or "und",
            "role": "alias",
            "status": "confirmed",
            "source": source,
            "created_at": _now_ts(),
        }
        if actor:
            label["actor"] = str(actor or "").strip()
        if request_id:
            label["request_id"] = str(request_id or "").strip()
        previous_labels = [
            item
            for item in _normalize_label_list(entry.get("labels"))
            if not _label_matches_alias(item, alias_text, locale)
        ]
        entry["labels"] = _normalize_label_list([*previous_labels, label])
        entry = _updated(entry)
        saved = _put_entry(registry, kind, entry)
    _emit_entity_event_envelopes(events)
    return {
        "ok": True,
        "status": result.status,
        "proposal": result.proposal.to_dict(),
        "events": [dict(item) for item in events],
        "updated_record": result.updated_record.to_dict() if result.updated_record is not None else None,
        "entry": saved,
        "device_ref": f"{kind}:{token}",
    }


def _change_link_alias_state(
    action: Literal["remove", "deprecate"],
    kind: LinkKind,
    entry_id: str,
    alias: str,
    *,
    locale: str | None = None,
    actor: str | None = None,
    source: str = "access_links",
    request_id: str | None = None,
    webspace_id: str | None = None,
    base_fingerprint: str | None = None,
) -> dict[str, Any]:
    token = str(entry_id or "").strip()
    alias_text = str(alias or "").strip()
    if not token:
        return {"ok": False, "status": "invalid", "error": "entry_id_required"}
    entry = get_link(kind, token)
    if entry is None:
        return {
            "ok": False,
            "status": "not_found",
            "error": "managed_link_not_found",
            "device_ref": f"{kind}:{token}",
        }

    try:
        from adaos.services import named_entities

        service = named_entities.get_named_entity_service()
        proposal_factory = (
            service.propose_alias_remove if action == "remove" else service.propose_alias_deprecate
        )
        apply_factory = service.apply_alias_remove if action == "remove" else service.apply_alias_deprecate
        proposal = proposal_factory(
            canonical_ref=f"device:{kind}:{token}",
            alias=alias_text,
            locale=locale,
            kind=f"device.{kind}",
            webspace_id=webspace_id or entry.get("last_webspace_id"),
            actor=actor,
            source=source,
            request_id=request_id,
            base_fingerprint=base_fingerprint,
        )
        result = apply_factory(proposal)
    except Exception as exc:
        return {
            "ok": False,
            "status": "invalid",
            "error": "alias_policy_failed",
            "message": str(exc),
            "device_ref": f"{kind}:{token}",
        }

    events = tuple(result.events or ())
    if result.status in {"conflict", "stale"}:
        _emit_entity_event_envelopes(events)
    if not result.ok:
        return {
            "ok": False,
            "status": result.status,
            "proposal": result.proposal.to_dict(),
            "events": [dict(item) for item in events],
            "device_ref": f"{kind}:{token}",
        }
    if result.status == "noop":
        return {
            "ok": True,
            "status": "noop",
            "proposal": result.proposal.to_dict(),
            "events": [],
            "entry": entry,
            "device_ref": f"{kind}:{token}",
        }

    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, kind, token)
        if entry is None:
            return {"ok": False, "status": "not_found", "error": "managed_link_not_found",
                    "device_ref": f"{kind}:{token}"}
        labels = _normalize_label_list(entry.get("labels"))
        if action == "remove":
            labels = [label for label in labels if not _label_matches_alias(label, alias_text, locale)]
        else:
            found = False
            updated_labels: list[dict[str, Any]] = []
            for label in labels:
                if _label_matches_alias(label, alias_text, locale):
                    label = {**label, "status": "deprecated", "source": label.get("source") or source}
                    found = True
                updated_labels.append(label)
            if not found:
                updated_labels.append(
                    {
                        "text": alias_text,
                        "locale": str(locale or "und").strip() or "und",
                        "role": "alias",
                        "status": "deprecated",
                        "source": source,
                        "created_at": _now_ts(),
                    }
                )
            labels = updated_labels
        entry["aliases"] = [
            item
            for item in _normalize_text_list(entry.get("aliases"))
            if not (str(locale or "und").strip().casefold() == "und" and _normalized_alias_key(item) == _normalized_alias_key(alias_text))
        ]
        entry["labels"] = _normalize_label_list(labels)
        entry = _updated(entry)
        saved = _put_entry(registry, kind, entry)
    _emit_entity_event_envelopes(events)
    return {
        "ok": True,
        "status": result.status,
        "proposal": result.proposal.to_dict(),
        "events": [dict(item) for item in events],
        "updated_record": result.updated_record.to_dict() if result.updated_record is not None else None,
        "entry": saved,
        "device_ref": f"{kind}:{token}",
    }


def remove_link_alias(
    kind: LinkKind,
    entry_id: str,
    alias: str,
    *,
    locale: str | None = None,
    actor: str | None = None,
    source: str = "access_links",
    request_id: str | None = None,
    webspace_id: str | None = None,
    base_fingerprint: str | None = None,
) -> dict[str, Any]:
    return _change_link_alias_state(
        "remove",
        kind,
        entry_id,
        alias,
        locale=locale,
        actor=actor,
        source=source,
        request_id=request_id,
        webspace_id=webspace_id,
        base_fingerprint=base_fingerprint,
    )


def deprecate_link_alias(
    kind: LinkKind,
    entry_id: str,
    alias: str,
    *,
    locale: str | None = None,
    actor: str | None = None,
    source: str = "access_links",
    request_id: str | None = None,
    webspace_id: str | None = None,
    base_fingerprint: str | None = None,
) -> dict[str, Any]:
    return _change_link_alias_state(
        "deprecate",
        kind,
        entry_id,
        alias,
        locale=locale,
        actor=actor,
        source=source,
        request_id=request_id,
        webspace_id=webspace_id,
        base_fingerprint=base_fingerprint,
    )


def upsert_link(kind: LinkKind, entry_id: str, patch: Mapping[str, Any] | None = None) -> dict[str, Any]:
    token = str(entry_id or "").strip()
    if not token:
        raise ValueError("entry id is required")
    with access_link_transaction(write=True) as registry:
        payload = dict(patch or {})
        if kind == "redevice":
            token, entry = _redevice_entry_for_write(registry, token, payload)
        else:
            entry = _get_entry(registry, kind, token) or _normalize_entry(kind, token, {})
        previous = dict(entry)
        for key, value in payload.items():
            if key in {"id", "kind"}:
                continue
            entry[key] = value
        entry = _updated(entry)
        saved = _put_entry(registry, kind, entry)
    _emit_entity_registry_changed_if_needed(kind, previous, saved, reason="link.upserted")
    return saved


def set_link_lifetime(kind: LinkKind, entry_id: str, preset: str) -> dict[str, Any]:
    token = str(entry_id or "").strip()
    if not token:
        raise ValueError("entry id is required")
    if kind == "member" and member_departure(token):
        raise ValueError("deleted member requires a new node identity")
    preset_token = str(preset or "").strip().lower() or "permanent"
    ttl_map = {
        "1h": 3600.0,
        "1d": 86400.0,
        "7d": 7 * 86400.0,
        "30d": 30 * 86400.0,
    }
    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, kind, token) or _normalize_entry(kind, token, {})
        previous = dict(entry)
        entry["revoked"] = False
        entry["revoked_at"] = None
        entry["admission_policy"] = "allow"
        entry["detached_at"] = None
        entry["denied_at"] = None
        entry["autorotate"] = True
        if preset_token in {"permanent", "device", "indefinite"}:
            entry["lifetime_mode"] = "permanent"
            entry["access_class"] = "device"
            entry["expires_at"] = None
        else:
            ttl = ttl_map.get(preset_token, 86400.0)
            entry["lifetime_mode"] = "fixed"
            entry["access_class"] = "client" if kind == "browser" else "device"
            entry["expires_at"] = _now_ts() + ttl
        entry = _updated(entry)
        saved = _put_entry(registry, kind, entry)
    _emit_entity_registry_changed_if_needed(kind, previous, saved, reason="lifetime.changed")
    return saved


def member_departure(node_id: str) -> dict[str, Any] | None:
    return sqlite_db.durable_state_get("member_departures", str(node_id).strip())


def delete_member_link(node_id: str, *, operation_id: str, subnet_id: str) -> dict[str, Any]:
    """Terminal membership removal; ordinary detach remains reversible."""
    from adaos.services.artifact_pipeline.storage import mutation_lock
    from adaos.services.runtime_paths import current_state_dir

    token = str(node_id).strip()
    if not token or not operation_id or not subnet_id:
        raise ValueError("node, subnet and operation identities are required")
    with mutation_lock(current_state_dir() / "member_departures.lock"):
        previous = member_departure(token)
        if previous:
            if previous.get("departure_operation_id") != operation_id or previous.get("subnet_id") != subnet_id:
                raise ValueError("member already deleted by another operation")
            return previous
        now = _now_ts()
        receipt = {
            "node_id": token, "subnet_id": subnet_id, "lifecycle_state": "deleted",
            "departure_operation_id": operation_id, "departure_reason": "delete",
            "deleted_at": now, "revoked_at": now,
        }
        # Commit the terminal fact before updating the reconstructible view.
        sqlite_db.durable_state_put("member_departures", token, receipt)
    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, "member", token) or _normalize_entry("member", token, {})
        saved = _put_entry(registry, "member", entry)
    _emit_entity_registry_changed_if_needed("member", None, saved, reason="member.deleted")
    return receipt


def detach_link(kind: LinkKind, entry_id: str) -> dict[str, Any]:
    token = str(entry_id or "").strip()
    if not token:
        raise ValueError("entry id is required")
    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, kind, token) or _normalize_entry(kind, token, {})
        previous = dict(entry)
        now = _now_ts()
        entry["revoked"] = False
        entry["revoked_at"] = None
        entry["admission_policy"] = "detached"
        entry["detached_at"] = now
        entry["online"] = False
        entry["connection_state"] = "detached"
        entry = _updated(entry)
        saved = _put_entry(registry, kind, entry)
    _emit_entity_registry_changed_if_needed(kind, previous, saved, reason="link.detached")
    return saved


def _request_browser_runtime_disconnect(token: str) -> None:
    clean_token = str(token or "").strip()
    if not clean_token:
        return
    try:
        from adaos.services.yjs.gateway_ws import request_close_browser_yws_connections

        request_close_browser_yws_connections(clean_token, reason="browser_access_denied")
    except Exception:
        pass


def deny_link(kind: LinkKind, entry_id: str) -> dict[str, Any]:
    token = str(entry_id or "").strip()
    if not token:
        raise ValueError("entry id is required")
    with access_link_transaction(write=True) as registry:
        entry = _get_entry(registry, kind, token) or _normalize_entry(kind, token, {})
        previous = dict(entry)
        now = _now_ts()
        entry["revoked"] = True
        entry["revoked_at"] = now
        entry["admission_policy"] = "deny"
        entry["denied_at"] = now
        entry["online"] = False
        entry["connection_state"] = "denied"
        entry = _updated(entry)
        saved = _put_entry(registry, kind, entry)
        if kind == "member":
            credential = (registry.facts(kind, token) or {}).get(MEMBER_LINK_CREDENTIAL_FIELD)
            if isinstance(credential, Mapping):
                registry.set_member_link_credential(token, {"subnet_id": str(credential.get("subnet_id") or ""), "sha256": ""})
    if kind == "browser":
        _request_browser_runtime_disconnect(token)
        session_id = str(saved.get("admission_session_id") or "").strip()
        if session_id and session_id != token:
            _request_browser_runtime_disconnect(session_id)
    _emit_entity_registry_changed_if_needed(kind, previous, saved, reason="link.denied")
    return saved


def _runtime_peer_online(peer: Mapping[str, Any]) -> bool:
    state = str(peer.get("connection_state") or "").strip().lower()
    if state in {"connected", "open", "ready", "online"}:
        return True
    for key in ("events_channel_state", "yjs_channel_state", "data_channel_state"):
        if str(peer.get(key) or "").strip().lower() == "open":
            return True
    return bool(peer.get("online"))


def _browser_session_online_is_fresh(entry: Mapping[str, Any], *, now: float) -> bool:
    if not bool(entry.get("online")):
        return False
    stale_s = _browser_session_online_stale_s()
    if stale_s <= 0:
        return True
    try:
        last_seen_at = float(entry.get("last_seen_at") or 0.0)
    except Exception:
        last_seen_at = 0.0
    if last_seen_at <= 0:
        return False
    return (now - last_seen_at) <= stale_s


def _normalize_browser_session_freshness(entry: Mapping[str, Any], *, now: float) -> dict[str, Any]:
    normalized = dict(entry)
    if _browser_session_online_is_fresh(normalized, now=now):
        return normalized
    if bool(normalized.get("online")):
        normalized["online"] = False
        state = str(normalized.get("connection_state") or "").strip().lower()
        if state in {"connected", "open", "ready", "online", ""}:
            normalized["connection_state"] = "stale"
    return normalized


def browser_runtime_snapshots() -> tuple[dict[str, Any], dict[str, Any]]:
    # These transports keep their active sessions in process. Inventory reads
    # can observe a running owner without importing an unused transport stack.
    snapshots = []
    for module_name, reader_name in (
        ("adaos.services.yjs.gateway_ws", "active_browser_session_snapshot"),
        ("adaos.services.webrtc.peer", "webrtc_peer_snapshot"),
    ):
        read = getattr(sys.modules.get(module_name), reader_name, None)
        try:
            snapshots.append(read() if callable(read) else {})
        except Exception:
            snapshots.append({})
    return snapshots[0], snapshots[1]


def _active_browser_runtime_peers() -> list[dict[str, Any]]:
    peers: list[dict[str, Any]] = []
    active, active_webrtc = browser_runtime_snapshots()
    for raw in list(active.get("peers") or []):
        if not isinstance(raw, Mapping):
            continue
        row = dict(raw)
        row.setdefault("source", "yws_gateway")
        row.setdefault("runtime_client_id", "yws")
        row["online"] = True
        peers.append(row)

    for raw in list(active_webrtc.get("peers") or []):
        if not isinstance(raw, Mapping):
            continue
        device_id = str(raw.get("device_id") or raw.get("id") or "").strip()
        if not device_id:
            continue
        row = dict(raw)
        online = _runtime_peer_online(row)
        if online:
            row["connection_state"] = "connected"
        row["online"] = online
        row.setdefault("session_count", 1)
        row.setdefault("source", "webrtc_peer")
        row.setdefault("runtime_client_id", "webrtc")
        peers.append(row)
    return peers


def browser_snapshot(*, include_parent_policy: bool = False) -> list[dict[str, Any]]:
    now = _now_ts()
    stored_entries = list_links("browser")
    # Policy may be written before the first post-rename heartbeat.  Keep it
    # available as merge input even though policy-only rows should not appear
    # in the snapshot unless a live runtime peer exists.
    stored_by_id = {
        str(entry.get("id") or "").strip(): dict(entry)
        for entry in stored_entries
        if str(entry.get("id") or "").strip()
    }
    entries = [entry for entry in stored_entries if entry.get("last_seen_at")]
    by_id = {
        str(entry.get("id") or "").strip(): _normalize_browser_session_freshness(entry, now=now)
        for entry in entries
        if str(entry.get("id") or "").strip()
    }
    for peer in _active_browser_runtime_peers():
        device_id = str(peer.get("device_id") or peer.get("id") or "").strip()
        if not device_id:
            continue
        source = str(peer.get("source") or "runtime").strip() or "runtime"
        client_id = str(peer.get("client_limit_id") or peer.get("runtime_client_id") or "").strip()
        webspace_id = str(peer.get("webspace_id") or "").strip() or None
        connection_state = str(peer.get("connection_state") or "connected").strip() or "connected"
        online = _runtime_peer_online(peer)
        if online and connection_state not in {"connected", "open", "ready", "online"}:
            connection_state = "connected"
        parent = by_id.get(device_id)
        if parent is None and device_id in stored_by_id:
            parent = dict(stored_by_id[device_id])
        if parent is None:
            parent = _normalize_entry(
                "browser",
                device_id,
                {
                    "id": device_id,
                    "access_class": "device",
                    "lifetime_mode": "permanent",
                    "online": online,
                    "connection_state": connection_state,
                    "last_seen_at": now,
                    "last_webspace_id": webspace_id,
                },
            )
        parent["online"] = bool(parent.get("online")) or online
        parent["connection_state"] = connection_state if online else str(parent.get("connection_state") or connection_state or "").strip() or None
        parent["last_seen_at"] = max(float(parent.get("last_seen_at") or 0.0), now if online else 0.0)
        if webspace_id:
            parent["last_webspace_id"] = webspace_id
        try:
            parent["active_session_count"] = int(parent.get("active_session_count") or 0) + max(1, int(peer.get("session_count") or 0))
        except Exception:
            parent["active_session_count"] = int(parent.get("active_session_count") or 0) + 1
        if client_id:
            active_clients = [
                str(item or "").strip()
                for item in list(parent.get("active_client_limit_ids") or [])
                if str(item or "").strip()
            ]
            if client_id not in active_clients:
                active_clients.append(client_id)
            parent["active_client_limit_ids"] = active_clients
        active_transports = [
            str(item or "").strip()
            for item in list(parent.get("active_runtime_sources") or [])
            if str(item or "").strip()
        ]
        if source and source not in active_transports:
            active_transports.append(source)
        parent["active_runtime_sources"] = active_transports
        by_id[device_id] = parent
        if not client_id or parent.get("client_build_id") == "adaos-desktop":
            continue
        entry_id = f"{device_id}::{client_id}"
        if entry_id in by_id:
            continue
        parent = by_id.get(device_id) or {}
        by_id[entry_id] = _normalize_entry(
            "browser",
            entry_id,
            {
                **parent,
                "id": entry_id,
                "display_name": str(parent.get("display_name") or "").strip(),
                "access_class": "client",
                "lifetime_mode": "fixed",
                "expires_at": None,
                "online": True,
                "connection_state": connection_state,
                "last_seen_at": now,
                "last_webspace_id": webspace_id or str(parent.get("last_webspace_id") or "").strip() or None,
                "browser_client_id": client_id,
                "parent_browser_device_id": device_id,
                "session_count": int(peer.get("session_count") or 0),
                "runtime_source": source,
                "events_channel_state": str(peer.get("events_channel_state") or "").strip() or None,
                "yjs_channel_state": str(peer.get("yjs_channel_state") or "").strip() or None,
                **{
                    key: peer.get(key)
                    for key in (
                        "browser_family",
                        "browser_origin",
                        "browser_zone",
                        "browser_page_id",
                        "browser_session_id",
                        "device_display_name",
                        "endpoint_display_name",
                        "os_name",
                        "form_factor",
                        "user_agent",
                        "client_build_id",
                        "client_build_version",
                    )
                    if peer.get(key) is not None
                },
            },
        )
    if include_parent_policy:
        for entry_id, entry in by_id.items():
            parent_id, _, page_id = entry_id.partition("::")
            if not page_id.startswith("page_"):
                continue
            parent = by_id.get(parent_id) or stored_by_id.get(parent_id)
            if parent:
                entry["parent_browser_policy"] = {
                    key: parent.get(key)
                    for key in ("display_name", "device_display_name", "hostname", "browser_family", "os_name", "form_factor")
                }
    return list(by_id.values())


def member_snapshot() -> list[dict[str, Any]]:
    return list_links("member")


def redevice_snapshot() -> list[dict[str, Any]]:
    return list_links("redevice")


def lifetime_label(entry: Mapping[str, Any]) -> str:
    if str(entry.get("lifetime_mode") or "").strip().lower() == "permanent":
        return "Permanent"
    expires_at = _iso_from_ts(entry.get("expires_at"))
    return f"Until {expires_at}" if expires_at else "Fixed"
