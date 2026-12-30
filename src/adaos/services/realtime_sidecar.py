from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import hashlib
import json
import os
import random
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.error import URLError
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

from adaos.services.bounded_io import env_int, rotate_file_if_needed
from adaos.services.env_policy import TRUE_VALUES, env_bool, env_int as runtime_env_int
from adaos.services.log_redaction import redact_log_text, redact_log_value
from adaos.services.realtime_close_reason import safe_realtime_close_reason
from adaos.services.nats_config import (
    normalize_nats_ws_url,
    nats_url_uses_websocket,
    order_nats_ws_candidates,
    public_nats_ws_api,
)
from adaos.services.node_runtime_state import load_nats_runtime_config, migrate_legacy_nats_runtime_config
from adaos.services.nats_ws_transport import (
    _set_tcp_keepalive,
    _ws_proxy_from_env,
)
from adaos.services.runtime_dotenv import merged_runtime_dotenv_env
from adaos.services.runtime_paths import current_base_dir, current_repo_root
from adaos.services.runtime_topology import DEFAULT_LOOPBACK_HOST, DEFAULT_RUNTIME_PORT, supervisor_base_from_env

NATS_PING = b"PING\r\n"
NATS_PONG = b"PONG\r\n"
_NATS_PAYLOAD_COMMANDS = {b"MSG", b"HMSG", b"PUB", b"HPUB"}


class _NatsControlObserver:
    """Observe control lines without treating payload bytes as protocol frames."""

    def __init__(self) -> None:
        self._line_buffer = bytearray()
        self._payload_remaining = 0
        self._disabled = False

    def feed(self, data: bytes) -> tuple[int, int]:
        if not data or self._disabled:
            return 0, 0
        ping_count = 0
        pong_count = 0
        offset = 0
        total = len(data)
        while offset < total:
            if self._payload_remaining > 0:
                consumed = min(self._payload_remaining, total - offset)
                self._payload_remaining -= consumed
                offset += consumed
                continue

            line_end = data.find(b"\n", offset)
            if line_end < 0:
                self._line_buffer.extend(data[offset:])
                if len(self._line_buffer) > 1024 * 1024:
                    self._disabled = True
                    self._line_buffer.clear()
                break
            if self._line_buffer:
                self._line_buffer.extend(data[offset : line_end + 1])
                line = bytes(self._line_buffer)
                self._line_buffer.clear()
            else:
                line = data[offset : line_end + 1]
            offset = line_end + 1

            parts = line.strip().split()
            kind = parts[0].upper() if parts else b""
            if kind == b"PING":
                ping_count += 1
            elif kind == b"PONG":
                pong_count += 1
            elif kind in _NATS_PAYLOAD_COMMANDS:
                try:
                    payload_len = int(parts[-1])
                except (IndexError, TypeError, ValueError):
                    continue
                if payload_len >= 0:
                    self._payload_remaining = payload_len + 2
        return ping_count, pong_count
_realtime_remote_quarantine_until: dict[str, float] = {}
_ROUTE_TUNNEL_RUNTIME_STATE: dict[str, dict[str, Any]] = {
    "ws": {
        "listener_ready": False,
        "listener_host": None,
        "listener_port": None,
        "listener_url": None,
        "upstream_host": None,
        "upstream_port": None,
        "upstream_url": None,
        "active_sessions": 0,
        "accepted_total": 0,
        "upstream_connect_total": 0,
        "upstream_disconnect_total": 0,
        "upstream_terminal_close_total": 0,
        "session_resume_total": 0,
        "handshake_failure_total": 0,
        "downstream_protocol_failure_total": 0,
        "downstream_reconnect_required_total": 0,
        "uncertain_send_total": 0,
        "pending_total": 0,
        "max_pending_total": 0,
        "last_upstream_close_code": None,
        "last_upstream_close_reason": None,
        "last_upstream_close_terminal": None,
        "last_upstream_close_at": None,
    },
    "yws": {
        "listener_ready": False,
        "listener_host": None,
        "listener_port": None,
        "listener_url": None,
        "upstream_host": None,
        "upstream_port": None,
        "upstream_url": None,
        "active_sessions": 0,
        "accepted_total": 0,
        "upstream_connect_total": 0,
        "upstream_disconnect_total": 0,
        "upstream_terminal_close_total": 0,
        "session_resume_total": 0,
        "handshake_failure_total": 0,
        "downstream_protocol_failure_total": 0,
        "downstream_reconnect_required_total": 0,
        "uncertain_send_total": 0,
        "pending_total": 0,
        "max_pending_total": 0,
        "last_upstream_close_code": None,
        "last_upstream_close_reason": None,
        "last_upstream_close_terminal": None,
        "last_upstream_close_at": None,
    },
}
_REALTIME_SIDECAR_DIAG_CACHE: dict[str, Any] = {
    "generation": 0,
    "record": None,
    "path": None,
    "refreshed_at": 0.0,
    "refreshing": False,
    "request_total": 0,
    "cache_hit_total": 0,
    "cache_miss_total": 0,
    "refresh_total": 0,
    "refresh_failure_total": 0,
    "last_error": None,
    "last_error_at": 0.0,
}
_REALTIME_SIDECAR_DIAG_CACHE_LOCK = threading.Lock()
_REALTIME_SIDECAR_DIAG_EXECUTOR_LOCK = threading.Lock()
_REALTIME_SIDECAR_DIAG_EXECUTOR: ThreadPoolExecutor | None = None
_REALTIME_SIDECAR_DIAG_FUTURE: Future[tuple[str, dict[str, Any] | None]] | None = None
_MEDIA_PROXY_RUNTIME_STATE: dict[str, Any] = {
    "listener_ready": False,
    "listener_host": None,
    "listener_port": None,
    "listener_url": None,
    "public_bases": [],
    "last_error": None,
}
_REALTIME_CONTROL_READY_CACHE: dict[str, Any] = {
    "host": None,
    "port": None,
    "checked_at": 0.0,
    "ready": False,
}

_LIFECYCLE_RUNTIME_FIELDS = (
    "runtime_state",
    "runtime_api_ready",
    "runtime_serving_state",
    "runtime_authority_state",
    "readiness_probe_status",
    "readiness_grace_active",
    "listener_running",
    "desired_running",
    "stopping",
    "managed_alive",
    "runtime_instance_id",
    "last_start_at",
    "transition_role",
    "active_slot",
    "managed_slot",
    "runtime_url",
    "runtime_port",
    "transition_mode",
    "warm_switch_allowed",
    "warm_switch_reason",
    "last_error",
)
_LIFECYCLE_UPDATE_FIELDS = (
    "state",
    "phase",
    "action",
    "message",
    "reason",
    "target_rev",
    "target_version",
    "target_slot",
    "planned_reason",
    "candidate_prewarm_state",
    "scheduled_for",
    "started_at",
    "finished_at",
    "updated_at",
)
_LIFECYCLE_ATTEMPT_FIELDS = (
    "state",
    "action",
    "phase",
    "target_rev",
    "target_version",
    "target_slot",
    "planned_reason",
    "candidate_prewarm_state",
    "completion_reason",
    "requested_at",
    "started_at",
    "finished_at",
)


def _truthy(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    try:
        text = str(value).strip().lower()
    except Exception:
        return default
    if not text:
        return default
    return text in TRUE_VALUES


def _realtime_remote_quarantine_s() -> float:
    raw = os.getenv("ADAOS_REALTIME_REMOTE_QUARANTINE_S")
    try:
        value = float(str(raw or "60").strip() or "60")
    except Exception:
        value = 60.0
    if value < 5.0:
        value = 5.0
    return value


def _realtime_remote_stable_session_s() -> float:
    raw = os.getenv("ADAOS_REALTIME_REMOTE_STABLE_SESSION_S")
    try:
        value = float(str(raw or "30").strip() or "30")
    except Exception:
        value = 30.0
    return max(5.0, value)


def _realtime_remote_connect_retry_initial_s() -> float:
    raw = os.getenv("ADAOS_REALTIME_REMOTE_CONNECT_RETRY_INITIAL_S")
    try:
        value = float(str(raw or "1.0").strip() or "1.0")
    except Exception:
        value = 1.0
    if value < 0.05:
        value = 0.05
    return value


def _realtime_remote_connect_retry_max_s() -> float:
    raw = os.getenv("ADAOS_REALTIME_REMOTE_CONNECT_RETRY_MAX_S")
    try:
        value = float(str(raw or "15.0").strip() or "15.0")
    except Exception:
        value = 15.0
    return max(_realtime_remote_connect_retry_initial_s(), value)


def _realtime_remote_connect_retry_factor() -> float:
    raw = os.getenv("ADAOS_REALTIME_REMOTE_CONNECT_RETRY_FACTOR")
    try:
        value = float(str(raw or "1.6").strip() or "1.6")
    except Exception:
        value = 1.6
    if value < 1.0:
        value = 1.0
    return value


def _realtime_remote_connect_retry_jitter_ratio() -> float:
    raw = os.getenv("ADAOS_REALTIME_REMOTE_CONNECT_RETRY_JITTER_RATIO")
    try:
        value = float(str(raw if raw is not None else "0.2").strip() or "0.2")
    except Exception:
        value = 0.2
    return max(0.0, min(value, 0.5))


def _realtime_remote_quarantine_key(url: str) -> str:
    try:
        parsed = urlparse(str(url))
        base = urlunparse(parsed._replace(query="", fragment=""))
    except Exception:
        base = str(url or "").strip()
    normalized = normalize_nats_ws_url(base, fallback=None)
    return str(normalized or base or "").strip()


def _should_quarantine_realtime_remote(
    details: str,
    *,
    connected_for_s: float | None = None,
) -> bool:
    text = str(details or "").strip().lower()
    if not text:
        return False
    # A route that carried a live session for long enough is known-good. One
    # abnormal close is a recoverable transport interruption, not evidence that
    # the endpoint itself should be quarantined. An immediate repeat on the new
    # session remains eligible for quarantine and candidate failover.
    if (
        connected_for_s is not None
        and float(connected_for_s) >= _realtime_remote_stable_session_s()
    ):
        return False
    return any(
        token in text
        for token in (
            "unexpected eof",
            "connectionclosederror",
            "connection closed",
            "no close frame received or sent",
            "close code=1006",
            "code=1006",
            "connection reset",
            "winerror 10054",
        )
    )


def _quarantine_realtime_remote(url: str, *, details: str | None = None) -> None:
    key = _realtime_remote_quarantine_key(url)
    if not key:
        return
    _realtime_remote_quarantine_until[key] = time.monotonic() + _realtime_remote_quarantine_s()


def _available_realtime_remote_candidates() -> list[str]:
    candidates = resolve_realtime_remote_candidates()
    if not candidates:
        return []
    now_m = time.monotonic()
    available: list[str] = []
    quarantined: list[tuple[float, int, str]] = []
    for index, candidate in enumerate(candidates):
        until = float(_realtime_remote_quarantine_until.get(_realtime_remote_quarantine_key(candidate), 0.0))
        if now_m >= until:
            available.append(candidate)
            continue
        quarantined.append((until, index, candidate))
    if available:
        return available
    quarantined.sort(key=lambda item: (item[0], item[1]))
    return [candidate for _until, _index, candidate in quarantined] or candidates


def _default_realtime_sidecar_role(role: str | None = None) -> str | None:
    role_norm = str(role or "").strip().lower() or None
    if role_norm:
        return role_norm
    try:
        from adaos.services.agent_context import get_ctx

        ctx = get_ctx()
        cfg = getattr(ctx, "config", None)
        role_norm = str(getattr(cfg, "role", "") or "").strip().lower() or None
        if role_norm:
            return role_norm
    except Exception:
        pass
    return None


def _realtime_sidecar_repo_root() -> Path | None:
    try:
        from adaos.services.agent_context import get_ctx

        ctx = get_ctx()
        repo_root = ctx.paths.repo_root()
        raw = repo_root() if callable(repo_root) else repo_root
        if raw:
            return Path(raw).expanduser().resolve()
    except Exception:
        pass
    return current_repo_root()


def _safe_realtime_relative_base() -> Path:
    try:
        return Path.cwd()
    except FileNotFoundError:
        pass
    except Exception:
        pass
    root = current_repo_root()
    try:
        if root is not None and root.exists():
            return root
    except Exception:
        pass
    return current_base_dir()


def realtime_sidecar_enablement_policy(*, role: str | None = None) -> dict[str, Any]:
    role_norm = _default_realtime_sidecar_role(role)
    default_enabled = role_norm == "hub"
    raw = os.getenv("ADAOS_REALTIME_ENABLE")
    env_var = "ADAOS_REALTIME_ENABLE"
    if raw is None:
        raw = os.getenv("HUB_REALTIME_ENABLE")
        env_var = "HUB_REALTIME_ENABLE"
    if raw is not None:
        enabled = _truthy(raw, default=False)
        value = str(raw).strip()
        return {
            "role": role_norm,
            "enabled": enabled,
            "default_enabled": default_enabled,
            "explicit": True,
            "source": "env_override",
            "env_var": env_var,
            "env_value": value,
            "reason": f"{env_var}={value or '0'}",
        }
    if role_norm == "hub":
        return {
            "role": role_norm,
            "enabled": True,
            "default_enabled": True,
            "explicit": False,
            "source": "role_default",
            "env_var": None,
            "env_value": None,
            "reason": "hub runtimes use sidecar as the default realtime transport",
        }
    if role_norm:
        return {
            "role": role_norm,
            "enabled": False,
            "default_enabled": False,
            "explicit": False,
            "source": "role_default",
            "env_var": None,
            "env_value": None,
            "reason": "non-hub runtimes keep sidecar disabled by default",
        }
    return {
        "role": None,
        "enabled": False,
        "default_enabled": False,
        "explicit": False,
        "source": "role_unresolved",
        "env_var": None,
        "env_value": None,
        "reason": "runtime role is unresolved, so sidecar stays disabled by default",
    }


def realtime_sidecar_enabled(*, role: str | None = None, os_name: str | None = None) -> bool:
    policy = realtime_sidecar_enablement_policy(role=role)
    return bool(policy.get("enabled"))


def realtime_sidecar_host() -> str:
    return (
        str(os.getenv("ADAOS_REALTIME_HOST", DEFAULT_LOOPBACK_HOST) or DEFAULT_LOOPBACK_HOST).strip()
        or DEFAULT_LOOPBACK_HOST
    )


def realtime_sidecar_port() -> int:
    raw = os.getenv("ADAOS_REALTIME_PORT")
    try:
        port = int(str(raw or "7422").strip() or "7422")
    except Exception:
        port = 7422
    if port <= 0:
        port = 7422
    return port


def realtime_sidecar_control_port() -> int:
    default_port = int(realtime_sidecar_port()) + 4
    raw = os.getenv("ADAOS_REALTIME_CONTROL_PORT")
    try:
        port = int(str(raw or default_port).strip() or str(default_port))
    except Exception:
        port = default_port
    if port <= 0:
        port = default_port
    return port


def realtime_sidecar_local_url() -> str:
    return f"nats://{realtime_sidecar_host()}:{realtime_sidecar_port()}"


def _realtime_sidecar_lifecycle_manager() -> str:
    return "supervisor" if env_bool("ADAOS_SUPERVISOR_ENABLED") else "runtime"


def _route_tunnel_runtime_paths() -> dict[str, str]:
    return {
        "ws": "/ws",
        "yws": "/yws",
    }


def _route_tunnel_listener_host() -> str:
    raw = str(os.getenv("ADAOS_REALTIME_ROUTE_PROXY_HOST") or "").strip()
    return raw or realtime_sidecar_host()


def _route_tunnel_listener_port(kind: str) -> int:
    key = str(kind or "").strip().lower()
    env_map = {
        "ws": "ADAOS_REALTIME_ROUTE_WS_PORT",
        "yws": "ADAOS_REALTIME_ROUTE_YWS_PORT",
    }
    default_offsets = {
        "ws": 1,
        "yws": 2,
    }
    raw = os.getenv(env_map.get(key, ""))
    default_port = int(realtime_sidecar_port()) + int(default_offsets.get(key, 0) or 0)
    try:
        port = int(str(raw or default_port).strip() or str(default_port))
    except Exception:
        port = default_port
    if port <= 0:
        port = default_port
    return port


def _route_tunnel_proxy_enabled(*, role: str | None = None) -> bool:
    raw = os.getenv("ADAOS_REALTIME_ROUTE_PROXY_ENABLE")
    if raw is not None:
        return _truthy(raw, default=False)
    return bool(realtime_sidecar_enabled(role=role))


def _media_proxy_enabled(*, role: str | None = None) -> bool:
    raw = os.getenv("ADAOS_REALTIME_MEDIA_PROXY_ENABLE")
    if raw is not None:
        return _truthy(raw, default=False)
    return _truthy(os.getenv("ADAOS_REALTIME_MEDIA_PROXY_DEFAULT_ENABLE"), default=False) and bool(
        realtime_sidecar_enabled(role=role)
    )


def _media_proxy_listener_host() -> str:
    raw = str(os.getenv("ADAOS_REALTIME_MEDIA_PROXY_HOST") or "").strip()
    return raw or realtime_sidecar_host()


def _media_proxy_listener_port() -> int:
    default_port = int(realtime_sidecar_port()) + 3
    raw = os.getenv("ADAOS_REALTIME_MEDIA_PROXY_PORT")
    try:
        port = int(str(raw or default_port).strip() or str(default_port))
    except Exception:
        port = default_port
    if port <= 0:
        port = default_port
    return port


def _split_csv(value: str | None) -> list[str]:
    return [item.strip() for item in str(value or "").replace(";", ",").split(",") if item.strip()]


def _media_proxy_normalized_base_url(value: str | None) -> str:
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        return ""
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", "", ""))


def _media_proxy_public_bases(*, host: str | None = None, port: int | None = None) -> list[str]:
    bases: list[str] = []
    for raw in (
        os.getenv("ADAOS_REALTIME_MEDIA_PUBLIC_BASES"),
        os.getenv("ADAOS_REDEVICE_MEDIA_BASES"),
        os.getenv("ADAOS_MEDIA_DIRECT_BASES"),
    ):
        for value in _split_csv(raw):
            base = _media_proxy_normalized_base_url(value)
            if base and base not in bases:
                bases.append(base)
    if bases:
        return bases
    host_token = str(host or "").strip()
    if not host_token or host_token in {"0.0.0.0", "::", "[::]", "127.0.0.1", "localhost", "::1", "[::1]"}:
        return []
    listener_port = int(port or 0)
    if listener_port <= 0:
        return []
    return [f"http://{host_token}:{listener_port}"]


def _media_proxy_listener_url(*, host: str, port: int) -> str:
    return f"http://{str(host or '').strip() or DEFAULT_LOOPBACK_HOST}:{int(port)}"


def _route_tunnel_configured_endpoint() -> tuple[str, int]:
    host = str(os.getenv("ADAOS_RUNTIME_HOST") or "").strip() or DEFAULT_LOOPBACK_HOST
    return host, runtime_env_int("ADAOS_RUNTIME_PORT", DEFAULT_RUNTIME_PORT, minimum=1)


def _read_route_tunnel_upstream_endpoint() -> tuple[str, int]:
    """Resolve the current configured target once; may perform filesystem I/O."""
    dynamic = _route_tunnel_supervisor_runtime_endpoint()
    if dynamic is not None:
        return dynamic
    direct = _route_tunnel_direct_runtime_endpoint()
    if direct is not None:
        return direct
    return _route_tunnel_configured_endpoint()


def _route_tunnel_snapshot_endpoint() -> tuple[str, int]:
    # An owner-loop status projection needs no synchronous Supervisor read.
    # It uses the process configuration and independently observed sidecar
    # evidence below. Actual supervised route admission still reads the
    # authoritative writer binding in its attachment worker.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _read_route_tunnel_upstream_endpoint()
    return _route_tunnel_configured_endpoint()


def _route_tunnel_direct_runtime_endpoint() -> tuple[str, int] | None:
    if env_bool("ADAOS_SUPERVISOR_ENABLED"):
        return None
    if str(os.getenv("ADAOS_RUNTIME_LAUNCH_MODE") or "").strip().lower() != "api_serve":
        return None
    try:
        from adaos.services.node_config import load_config

        configured = str(load_config().local_api_url or "").strip().rstrip("/")
        parsed = urlparse(configured)
    except Exception:
        return None
    host = str(parsed.hostname or "").strip()
    port = parsed.port
    if parsed.scheme not in {"http", "https"} or not host or not isinstance(port, int) or port <= 0:
        return None
    return host, int(port)


def _route_tunnel_supervisor_base_url() -> str | None:
    if not env_bool("ADAOS_SUPERVISOR_ENABLED"):
        return None
    raw = str(os.getenv("ADAOS_SUPERVISOR_URL") or os.getenv("ADAOS_SUPERVISOR_BASE") or "").strip().rstrip("/")
    if raw:
        return raw
    return supervisor_base_from_env()


def _route_tunnel_runtime_endpoint_from_payload(payload: dict[str, Any] | None) -> tuple[str, int] | None:
    if not isinstance(payload, dict):
        return None
    runtime = payload.get("runtime") if isinstance(payload.get("runtime"), dict) else payload
    runtime_url = str(runtime.get("runtime_url") or "").strip().rstrip("/")
    if not runtime_url:
        return None
    parsed = urlparse(runtime_url)
    host = str(parsed.hostname or "").strip()
    port = parsed.port
    if not host or not isinstance(port, int) or port <= 0:
        return None
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return None
    return host, int(port)


def _route_tunnel_supervisor_state_endpoint() -> tuple[str, int] | None:
    if not env_bool("ADAOS_SUPERVISOR_ENABLED"):
        return None
    try:
        path = current_base_dir() / "state" / "supervisor" / "runtime.json"
        with path.open("rb") as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return None
        payload = json.loads(raw)
    except Exception:
        return None
    endpoint = _route_tunnel_runtime_endpoint_from_payload(payload if isinstance(payload, dict) else {})
    if endpoint is None:
        return None
    runtime = payload.get("runtime") if isinstance(payload.get("runtime"), dict) else payload
    if isinstance(runtime, dict):
        if runtime.get("desired_running") is False or runtime.get("managed_alive") is False:
            return None
    return endpoint


def _route_tunnel_supervisor_http_endpoint() -> tuple[str, int] | None:
    base = _route_tunnel_supervisor_base_url()
    if not base:
        return None
    timeout_s = 0.25
    try:
        timeout_s = max(0.05, float(os.getenv("ADAOS_REALTIME_ROUTE_SUPERVISOR_TIMEOUT_S", "0.25") or "0.25"))
    except Exception:
        timeout_s = 0.25
    try:
        request = UrlRequest(base + "/api/supervisor/public/update-status", headers={"Accept": "application/json"})
        with urlopen(request, timeout=timeout_s) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except (OSError, URLError, json.JSONDecodeError, TimeoutError):
        return None
    except Exception:
        return None
    return _route_tunnel_runtime_endpoint_from_payload(payload if isinstance(payload, dict) else {})


def _route_tunnel_supervisor_runtime_endpoint() -> tuple[str, int] | None:
    endpoint = _route_tunnel_supervisor_state_endpoint()
    if endpoint is not None:
        return endpoint
    # Process-local status snapshots must never synchronously call back into
    # the single-threaded supervisor that is currently building the snapshot.
    if str(os.getenv("ADAOS_REALTIME_CHILD") or "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    return _route_tunnel_supervisor_http_endpoint()


def _route_tunnel_listener_url(*, host: str, port: int, path: str) -> str:
    return f"ws://{str(host or '').strip() or '127.0.0.1'}:{int(port)}{path}"


def _route_tunnel_upstream_url(*, host: str, port: int, path: str) -> str:
    return f"ws://{str(host or '').strip() or '127.0.0.1'}:{int(port)}{path}"


def _route_tunnel_listener_base_url(*, host: str, port: int) -> str:
    return f"ws://{str(host or '').strip() or '127.0.0.1'}:{int(port)}"


def _reset_route_tunnel_runtime_state() -> None:
    paths = _route_tunnel_runtime_paths()
    upstream_host, upstream_port = _route_tunnel_snapshot_endpoint()
    listener_host = _route_tunnel_listener_host()
    for kind, path in paths.items():
        listener_port = _route_tunnel_listener_port(kind)
        entry = _ROUTE_TUNNEL_RUNTIME_STATE.setdefault(kind, {})
        entry.clear()
        entry.update(
            {
                "listener_ready": False,
                "listener_host": listener_host,
                "listener_port": listener_port,
                "listener_url": _route_tunnel_listener_url(host=listener_host, port=listener_port, path=path),
                "upstream_host": upstream_host,
                "upstream_port": upstream_port,
                "upstream_url": _route_tunnel_upstream_url(host=upstream_host, port=upstream_port, path=path),
                "active_sessions": 0,
                "accepted_total": 0,
                "upstream_connect_total": 0,
                "upstream_disconnect_total": 0,
                "upstream_terminal_close_total": 0,
                "session_resume_total": 0,
                "handshake_failure_total": 0,
                "downstream_protocol_failure_total": 0,
                "downstream_reconnect_required_total": 0,
                "uncertain_send_total": 0,
                "pending_total": 0,
                "max_pending_total": 0,
                "last_upstream_close_code": None,
                "last_upstream_close_reason": None,
                "last_upstream_close_terminal": None,
                "last_upstream_close_at": None,
            }
        )


def _set_route_tunnel_runtime_state(kind: str, **values: Any) -> None:
    key = str(kind or "").strip().lower()
    if key not in _ROUTE_TUNNEL_RUNTIME_STATE:
        return
    entry = _ROUTE_TUNNEL_RUNTIME_STATE.setdefault(key, {})
    entry.update(values)


def _increment_route_tunnel_runtime_counter(kind: str, field: str, delta: int = 1) -> int:
    key = str(kind or "").strip().lower()
    if key not in _ROUTE_TUNNEL_RUNTIME_STATE:
        return 0
    entry = _ROUTE_TUNNEL_RUNTIME_STATE.setdefault(key, {})
    value = max(0, int(entry.get(field) or 0) + int(delta))
    entry[field] = value
    return value


def _route_tunnel_runtime_state(kind: str) -> dict[str, Any]:
    key = str(kind or "").strip().lower()
    payload = _ROUTE_TUNNEL_RUNTIME_STATE.get(key)
    return dict(payload) if isinstance(payload, dict) else {}


def _reset_media_proxy_runtime_state() -> None:
    listener_host = _media_proxy_listener_host()
    listener_port = _media_proxy_listener_port()
    _MEDIA_PROXY_RUNTIME_STATE.clear()
    _MEDIA_PROXY_RUNTIME_STATE.update(
        {
            "listener_ready": False,
            "listener_host": listener_host,
            "listener_port": listener_port,
            "listener_url": _media_proxy_listener_url(host=listener_host, port=listener_port),
            "public_bases": _media_proxy_public_bases(host=listener_host, port=listener_port),
            "last_error": None,
            "active_requests": 0,
        }
    )


def _set_media_proxy_runtime_state(**values: Any) -> None:
    _MEDIA_PROXY_RUNTIME_STATE.update(values)


def _media_proxy_runtime_state() -> dict[str, Any]:
    return dict(_MEDIA_PROXY_RUNTIME_STATE)


def realtime_sidecar_route_tunnel_listeners(
    *, role: str | None = None, upstream_endpoint: tuple[str, int] | None = None,
) -> dict[str, Any]:
    enabled = bool(_route_tunnel_proxy_enabled(role=role))
    lifecycle_manager = _realtime_sidecar_lifecycle_manager()
    default_upstream = upstream_endpoint or _route_tunnel_snapshot_endpoint()
    listener_host = _route_tunnel_listener_host()
    paths = _route_tunnel_runtime_paths()
    record = None
    if lifecycle_manager == "supervisor" and not _truthy(os.getenv("ADAOS_REALTIME_CHILD"), default=False):
        record = realtime_sidecar_diag_cache_snapshot(max_age_s=1.0).get("record")
    listeners: dict[str, Any] = {}
    for kind, path in paths.items():
        port = _route_tunnel_listener_port(kind)
        runtime_state = _route_tunnel_runtime_state(kind)
        upstream_host, upstream_port = default_upstream
        if not bool(runtime_state.get("listener_ready")):
            diag_state = _route_tunnel_runtime_state_from_supervisor_diag(kind, record)
            if diag_state:
                runtime_state.update(diag_state)
                # Pair listener and upstream with the same observation rather
                # than combining a new binding with an independently read
                # runtime.json (or a prior active slot).
                host = diag_state.get("upstream_host")
                observed_port = diag_state.get("upstream_port")
                if host in {"127.0.0.1", "localhost", "::1"} and type(observed_port) is int and 0 < observed_port <= 65535:
                    upstream_host, upstream_port = host, observed_port
        listener_ready = bool(runtime_state.get("listener_ready"))
        listener_url = str(runtime_state.get("listener_url") or "").strip() or _route_tunnel_listener_url(
            host=listener_host,
            port=port,
            path=path,
        )
        listeners[kind] = {
            "enabled": enabled,
            "listener_host": str(runtime_state.get("listener_host") or listener_host).strip() or listener_host,
            "listener_port": int(runtime_state.get("listener_port") or port),
            "listener_url": listener_url,
            "listener_ready": listener_ready,
            "upstream_host": upstream_host,
            "upstream_port": int(upstream_port),
            "upstream_url": _route_tunnel_upstream_url(host=upstream_host, port=upstream_port, path=path),
            "upstream_path": path,
            "upstream_configured": int(upstream_port) > 0,
            "lifecycle_manager": lifecycle_manager,
            "sessions": {
                "active": int(runtime_state.get("active_sessions") or 0),
                "accepted_total": int(runtime_state.get("accepted_total") or 0),
                "upstream_connect_total": int(runtime_state.get("upstream_connect_total") or 0),
                "upstream_disconnect_total": int(runtime_state.get("upstream_disconnect_total") or 0),
                "upstream_terminal_close_total": int(
                    runtime_state.get("upstream_terminal_close_total") or 0
                ),
                "session_resume_total": int(runtime_state.get("session_resume_total") or 0),
                "handshake_failure_total": int(runtime_state.get("handshake_failure_total") or 0),
                "downstream_protocol_failure_total": int(
                    runtime_state.get("downstream_protocol_failure_total") or 0
                ),
                "downstream_reconnect_required_total": int(
                    runtime_state.get("downstream_reconnect_required_total") or 0
                ),
                "uncertain_send_total": int(runtime_state.get("uncertain_send_total") or 0),
                "pending_total": int(runtime_state.get("pending_total") or 0),
                "max_pending_total": int(runtime_state.get("max_pending_total") or 0),
                "last_upstream_close_code": runtime_state.get("last_upstream_close_code"),
                "last_upstream_close_reason": runtime_state.get("last_upstream_close_reason"),
                "last_upstream_close_terminal": runtime_state.get("last_upstream_close_terminal"),
                "last_upstream_close_at": runtime_state.get("last_upstream_close_at"),
            },
        }
    return listeners


def realtime_sidecar_route_tunnel_ws_bases(*, path: str | None = None, role: str | None = None) -> list[str]:
    path_norm = str(path or "").strip().lower()
    if path_norm.startswith("/yws"):
        ordered_kinds = ["yws"]
    elif path_norm.startswith("/ws"):
        ordered_kinds = ["ws"]
    else:
        return []
    listeners = realtime_sidecar_route_tunnel_listeners(role=role)
    bases: list[str] = []
    seen: set[str] = set()
    for kind in ordered_kinds:
        listener = listeners.get(kind)
        if not isinstance(listener, dict):
            continue
        if not bool(listener.get("enabled")) or not bool(listener.get("upstream_configured")):
            continue
        if not bool(listener.get("listener_ready")):
            continue
        base = _route_tunnel_listener_base_url(
            host=str(listener.get("listener_host") or "127.0.0.1").strip() or "127.0.0.1",
            port=int(listener.get("listener_port") or 0),
        )
        if not base or base in seen:
            continue
        seen.add(base)
        bases.append(base)
    return bases


def realtime_sidecar_route_tunnel_contract(
    *, role: str | None = None, upstream_endpoint: tuple[str, int] | None = None,
) -> dict[str, Any]:
    enabled = bool(realtime_sidecar_enabled(role=role))
    lifecycle_manager = _realtime_sidecar_lifecycle_manager()
    listeners = realtime_sidecar_route_tunnel_listeners(role=role, upstream_endpoint=upstream_endpoint)

    def _entry(kind: str, *, logical_channels: list[str], ownership_blocker: str) -> dict[str, Any]:
        listener = listeners.get(kind) if isinstance(listeners.get(kind), dict) else {}
        listener_ready = bool(listener.get("listener_ready"))
        listener_enabled = bool(listener.get("enabled"))
        upstream_configured = bool(listener.get("upstream_configured"))
        handoff_ready = enabled and listener_enabled and upstream_configured and listener_ready
        blockers: list[str] = []
        if handoff_ready:
            blockers = []
        elif not enabled:
            blockers.append(ownership_blocker)
            blockers.append("realtime sidecar is disabled")
        elif not listener_enabled:
            blockers.append(ownership_blocker)
            blockers.append("sidecar local route proxy listeners are disabled")
        elif not upstream_configured:
            blockers.append(ownership_blocker)
            blockers.append("local runtime websocket proxy target is not configured")
        else:
            blockers.append(ownership_blocker)
            blockers.append("sidecar local websocket proxy listener is not running yet")
        current_owner = "sidecar" if handoff_ready else "runtime"
        current_support = "disabled" if not enabled else ("ready" if handoff_ready else "planned")
        return {
            "current_owner": current_owner,
            "planned_owner": "sidecar",
            "migration_phase": "phase_2_route_tunnel_ownership",
            "logical_channels": logical_channels,
            "current_support": current_support,
            "delegation_mode": "local_ws_proxy",
            "listener_ready": listener_ready,
            "handoff_ready": handoff_ready,
            "listener": {
                "host": listener.get("listener_host"),
                "port": listener.get("listener_port"),
                "url": listener.get("listener_url"),
            },
            "upstream": {
                "host": listener.get("upstream_host"),
                "port": listener.get("upstream_port"),
                "url": listener.get("upstream_url"),
            },
            "reconnect_policy": {
                "session_aware_paths": ["/ws/subnet"] if kind == "ws" else [],
                "session_resume": "hello_handshake" if kind == "ws" else "unsupported",
                "protocol_opaque": "downstream_reconnect_required",
            },
            "sessions": dict(listener.get("sessions") or {}),
            "blockers": blockers,
        }

    ws_entry = _entry(
        "ws",
        logical_channels=[
            "hub_member.command",
            "hub_member.event",
            "hub_member.presence",
        ],
        ownership_blocker="browser route websocket still terminates in the runtime FastAPI app",
    )
    yws_entry = _entry(
        "yws",
        logical_channels=[
            "hub_member.sync",
        ],
        ownership_blocker="Yjs websocket/session ownership still lives in the runtime gateway",
    )
    ready_total = sum(
        1
        for item in (ws_entry, yws_entry)
        if isinstance(item, dict) and bool(item.get("handoff_ready"))
    )
    current_support = "disabled" if not enabled else ("ready" if ready_total >= 2 else "planned")
    return {
        "current_support": current_support,
        "lifecycle_manager": lifecycle_manager,
        "ownership_boundary": "transport_only",
        "ws": ws_entry,
        "yws": yws_entry,
    }


def realtime_sidecar_media_proxy_contract(*, role: str | None = None) -> dict[str, Any]:
    enabled = bool(_media_proxy_enabled(role=role))
    lifecycle_manager = _realtime_sidecar_lifecycle_manager()
    listener_host = _media_proxy_listener_host()
    listener_port = _media_proxy_listener_port()
    runtime_state = _media_proxy_runtime_state()
    listener_ready = bool(runtime_state.get("listener_ready"))
    # After a stop/failed bind, describe the next configured listener rather
    # than the address of the previous transport generation.
    host = str(runtime_state.get("listener_host") or listener_host).strip() if listener_ready else listener_host
    port = int(runtime_state.get("listener_port") or listener_port) if listener_ready else listener_port
    listener_url = ((str(runtime_state.get("listener_url") or "").strip() if listener_ready else "")
                    or _media_proxy_listener_url(host=host, port=port))
    raw_public_bases = runtime_state.get("public_bases") if listener_ready else None
    if not isinstance(raw_public_bases, list) or not raw_public_bases:
        raw_public_bases = _media_proxy_public_bases(host=host, port=port)
    public_bases = [str(item).strip().rstrip("/") for item in raw_public_bases if str(item or "").strip()]
    handoff_ready = enabled and listener_ready
    blockers: list[str] = []
    if not enabled:
        blockers.append("sidecar media proxy is disabled")
    elif not listener_ready:
        blockers.append("sidecar media proxy listener is not running yet")
    if enabled and listener_ready and not public_bases:
        blockers.append("no endpoint-reachable media base is published")
    current_support = "disabled" if not enabled else ("ready" if handoff_ready else "planned")
    return {
        "current_support": current_support,
        "lifecycle_manager": lifecycle_manager,
        "current_owner": "sidecar" if handoff_ready else "runtime",
        "planned_owner": "sidecar",
        "migration_phase": "phase_3_endpoint_media_http_proxy",
        "ownership_boundary": "media_content_read_only",
        "delegation_mode": "local_http_media_proxy",
        "listener_ready": listener_ready,
        "handoff_ready": handoff_ready,
        "listener": {
            "host": host,
            "port": port,
            "url": listener_url,
        },
        "public_bases": public_bases,
        "route_paths": [
            "/api/node/media/files/content/{filename}",
            "/media/files/content/{filename}",
            "/api/node/media-indexer/content/{playback_id}",
            "/media/media-indexer/content/{playback_id}",
            "/api/node/media/resources/content/{resource_id}",
            "/media/resources/content/{resource_id}",
        ],
        "auth": {
            "query_token": True,
            "x_adaos_token": True,
            "authorization_bearer": True,
        },
        "cache_policy": "private_max_age_3600",
        "range_requests": True,
        "sessions": {"active": int(runtime_state.get("active_requests") or 0)},
        "blockers": blockers,
        "last_error": runtime_state.get("last_error"),
    }


def _local_runtime_token() -> str:
    raw = str(os.getenv("ADAOS_TOKEN") or "").strip()
    if raw:
        return raw
    try:
        from adaos.services.agent_context import get_ctx

        return str(get_ctx().config.token or "dev-local-token").strip() or "dev-local-token"
    except Exception:
        return "dev-local-token"


def _media_proxy_presented_token(*, headers: dict[str, str], query: dict[str, str]) -> str | None:
    authorization = str(headers.get("authorization") or "").strip()
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    header_token = str(headers.get("x-adaos-token") or "").strip()
    if header_token:
        return header_token
    query_token = str(query.get("token") or "").strip()
    return query_token or None


def _media_proxy_token_ok(*, headers: dict[str, str], query: dict[str, str]) -> bool:
    return _media_proxy_presented_token(headers=headers, query=query) == _local_runtime_token()


def _media_proxy_file_path(filename: str) -> Path:
    from adaos.services.media_library import MEDIA_SKILL_NAME, media_file_path, sanitize_media_filename
    from adaos.services.skill.runtime_env import SkillRuntimeEnvironment

    try:
        return media_file_path(filename)
    except RuntimeError as exc:
        if "AgentContext is not initialized" not in str(exc):
            raise
    name = sanitize_media_filename(filename)
    env = SkillRuntimeEnvironment(
        skills_root=current_base_dir() / "workspace" / "skills",
        skill_name=MEDIA_SKILL_NAME,
    )
    active_version = env.resolve_active_version()
    candidates: list[Path] = []
    if active_version:
        candidates.append(env.files_dir(active_version) / name)
    candidates.append(env.runtime_root / "data" / "files" / name)
    for version in env.list_versions():
        candidate = env.files_dir(version) / name
        if candidate not in candidates:
            candidates.append(candidate)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0] if candidates else env.runtime_root / "data" / "files" / name


def _media_proxy_guess_media_type(filename: str) -> str:
    from adaos.services.media_library import guess_media_type

    return guess_media_type(filename)


def _realtime_sidecar_output_path(raw: str, filename: str, *, relative_base: Path | None = None) -> Path:
    if not raw:
        return current_base_dir() / "logs" / "core" / filename
    path = Path(raw)
    if path.is_absolute():
        return path
    if path.parts and path.parts[0] == ".adaos":
        return current_base_dir().joinpath(*path.parts[1:])
    return (relative_base or _safe_realtime_relative_base()) / path


def realtime_sidecar_log_path() -> Path:
    return _realtime_sidecar_output_path(os.getenv("ADAOS_REALTIME_LOG", "").strip(), "realtime_sidecar.log")


def realtime_sidecar_diag_path(
    *,
    env: Mapping[str, str] | None = None,
    relative_base: Path | None = None,
) -> Path:
    values = os.environ if env is None else env
    raw = values.get("ADAOS_REALTIME_DIAG_FILE", "").strip() or values.get("ADAOS_REALTIME_DIAG", "").strip()
    return _realtime_sidecar_output_path(raw, "realtime_sidecar.jsonl", relative_base=relative_base)


def _realtime_sidecar_diag_executor() -> ThreadPoolExecutor:
    global _REALTIME_SIDECAR_DIAG_EXECUTOR
    with _REALTIME_SIDECAR_DIAG_EXECUTOR_LOCK:
        if _REALTIME_SIDECAR_DIAG_EXECUTOR is None:
            _REALTIME_SIDECAR_DIAG_EXECUTOR = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="adaos-sidecar-diag",
            )
        return _REALTIME_SIDECAR_DIAG_EXECUTOR


def _load_realtime_sidecar_diag_record(*, max_bytes: int = 128 * 1024) -> tuple[str, dict[str, Any] | None]:
    path = realtime_sidecar_diag_path()
    if not path.exists() or not path.is_file():
        return str(path), None
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - max_bytes), os.SEEK_SET)
        lines = fh.read().splitlines()
    for raw_line in reversed(lines):
        try:
            candidate = json.loads(raw_line.decode("utf-8", errors="replace"))
        except Exception:
            continue
        if isinstance(candidate, dict):
            return str(path), candidate
    return str(path), None


def _complete_realtime_sidecar_diag_refresh(
    generation: int,
    *,
    result: tuple[str, dict[str, Any] | None] | None = None,
    error: Exception | None = None,
) -> None:
    global _REALTIME_SIDECAR_DIAG_FUTURE
    now_mono = time.monotonic()
    with _REALTIME_SIDECAR_DIAG_CACHE_LOCK:
        if generation != int(_REALTIME_SIDECAR_DIAG_CACHE.get("generation") or 0):
            return
        _REALTIME_SIDECAR_DIAG_CACHE["refreshing"] = False
        _REALTIME_SIDECAR_DIAG_FUTURE = None
        if error is not None:
            _REALTIME_SIDECAR_DIAG_CACHE["refresh_failure_total"] = (
                int(_REALTIME_SIDECAR_DIAG_CACHE.get("refresh_failure_total") or 0) + 1
            )
            _REALTIME_SIDECAR_DIAG_CACHE["last_error"] = f"{type(error).__name__}: {error}"
            _REALTIME_SIDECAR_DIAG_CACHE["last_error_at"] = time.time()
            return
        path, record = result or ("", None)
        _REALTIME_SIDECAR_DIAG_CACHE["path"] = path or None
        _REALTIME_SIDECAR_DIAG_CACHE["record"] = dict(record) if isinstance(record, dict) else None
        _REALTIME_SIDECAR_DIAG_CACHE["refreshed_at"] = now_mono
        _REALTIME_SIDECAR_DIAG_CACHE["last_error"] = None
        _REALTIME_SIDECAR_DIAG_CACHE["last_error_at"] = 0.0


def _finish_realtime_sidecar_diag_future(
    generation: int,
    future: Future[tuple[str, dict[str, Any] | None]],
) -> None:
    try:
        result = future.result()
    except Exception as exc:
        _complete_realtime_sidecar_diag_refresh(generation, error=exc)
    else:
        _complete_realtime_sidecar_diag_refresh(generation, result=result)


def _schedule_realtime_sidecar_diag_refresh() -> None:
    global _REALTIME_SIDECAR_DIAG_FUTURE
    with _REALTIME_SIDECAR_DIAG_CACHE_LOCK:
        if bool(_REALTIME_SIDECAR_DIAG_CACHE.get("refreshing")):
            return
        generation = int(_REALTIME_SIDECAR_DIAG_CACHE.get("generation") or 0)
        _REALTIME_SIDECAR_DIAG_CACHE["refreshing"] = True
        _REALTIME_SIDECAR_DIAG_CACHE["refresh_total"] = (
            int(_REALTIME_SIDECAR_DIAG_CACHE.get("refresh_total") or 0) + 1
        )
    try:
        future = _realtime_sidecar_diag_executor().submit(_load_realtime_sidecar_diag_record)
    except Exception as exc:
        _complete_realtime_sidecar_diag_refresh(generation, error=exc)
        return
    with _REALTIME_SIDECAR_DIAG_CACHE_LOCK:
        if generation != int(_REALTIME_SIDECAR_DIAG_CACHE.get("generation") or 0):
            future.cancel()
            return
        _REALTIME_SIDECAR_DIAG_FUTURE = future
    future.add_done_callback(lambda completed: _finish_realtime_sidecar_diag_future(generation, completed))


def _refresh_realtime_sidecar_diag_cache_sync() -> None:
    with _REALTIME_SIDECAR_DIAG_CACHE_LOCK:
        if bool(_REALTIME_SIDECAR_DIAG_CACHE.get("refreshing")):
            return
        generation = int(_REALTIME_SIDECAR_DIAG_CACHE.get("generation") or 0)
        _REALTIME_SIDECAR_DIAG_CACHE["refreshing"] = True
        _REALTIME_SIDECAR_DIAG_CACHE["refresh_total"] = (
            int(_REALTIME_SIDECAR_DIAG_CACHE.get("refresh_total") or 0) + 1
        )
    try:
        result = _load_realtime_sidecar_diag_record()
    except Exception as exc:
        _complete_realtime_sidecar_diag_refresh(generation, error=exc)
    else:
        _complete_realtime_sidecar_diag_refresh(generation, result=result)


def _reset_realtime_sidecar_diag_cache() -> None:
    global _REALTIME_SIDECAR_DIAG_FUTURE
    with _REALTIME_SIDECAR_DIAG_CACHE_LOCK:
        generation = int(_REALTIME_SIDECAR_DIAG_CACHE.get("generation") or 0) + 1
        _REALTIME_SIDECAR_DIAG_CACHE.update(
            {
                "generation": generation,
                "record": None,
                "path": None,
                "refreshed_at": 0.0,
                "refreshing": False,
                "request_total": 0,
                "cache_hit_total": 0,
                "cache_miss_total": 0,
                "refresh_total": 0,
                "refresh_failure_total": 0,
                "last_error": None,
                "last_error_at": 0.0,
            }
        )
        future = _REALTIME_SIDECAR_DIAG_FUTURE
        _REALTIME_SIDECAR_DIAG_FUTURE = None
    if future is not None:
        future.cancel()


def realtime_sidecar_diag_cache_snapshot(
    *, max_age_s: float = 1.0, allow_sync_refresh: bool = True,
) -> dict[str, Any]:
    """Return cached diagnostics, with an explicitly nonblocking read option.

    Attachment/discovery consumers must not synchronously refresh a record,
    even when called by a synchronous HTTP dependency. They use the same
    single-flight dedicated refresh worker as the asyncio owner loop.
    """

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        running_loop = False
    else:
        running_loop = True

    max_age = max(0.1, float(max_age_s))
    now_mono = time.monotonic()
    with _REALTIME_SIDECAR_DIAG_CACHE_LOCK:
        refreshed_at = float(_REALTIME_SIDECAR_DIAG_CACHE.get("refreshed_at") or 0.0)
        stale = refreshed_at <= 0.0 or (now_mono - refreshed_at) > max_age
        _REALTIME_SIDECAR_DIAG_CACHE["request_total"] = (
            int(_REALTIME_SIDECAR_DIAG_CACHE.get("request_total") or 0) + 1
        )
        counter = "cache_miss_total" if stale else "cache_hit_total"
        _REALTIME_SIDECAR_DIAG_CACHE[counter] = int(_REALTIME_SIDECAR_DIAG_CACHE.get(counter) or 0) + 1

    if (running_loop or not allow_sync_refresh) and stale:
        _schedule_realtime_sidecar_diag_refresh()
    elif stale:
        _refresh_realtime_sidecar_diag_cache_sync()

    now_mono = time.monotonic()
    with _REALTIME_SIDECAR_DIAG_CACHE_LOCK:
        refreshed_at = float(_REALTIME_SIDECAR_DIAG_CACHE.get("refreshed_at") or 0.0)
        age_s = round(max(0.0, now_mono - refreshed_at), 3) if refreshed_at > 0.0 else None
        stale = age_s is None or age_s > max_age
        refreshing = bool(_REALTIME_SIDECAR_DIAG_CACHE.get("refreshing"))
        record = _REALTIME_SIDECAR_DIAG_CACHE.get("record")
        if refreshing and not isinstance(record, dict):
            state = "refreshing"
        elif isinstance(record, dict):
            state = "stale" if stale else "ready"
        elif _REALTIME_SIDECAR_DIAG_CACHE.get("last_error"):
            state = "error"
        else:
            state = "empty"
        return {
            "state": state,
            "record": dict(record) if isinstance(record, dict) else None,
            "path": _REALTIME_SIDECAR_DIAG_CACHE.get("path"),
            "age_s": age_s,
            "stale": stale,
            "refreshing": refreshing,
            "request_total": int(_REALTIME_SIDECAR_DIAG_CACHE.get("request_total") or 0),
            "cache_hit_total": int(_REALTIME_SIDECAR_DIAG_CACHE.get("cache_hit_total") or 0),
            "cache_miss_total": int(_REALTIME_SIDECAR_DIAG_CACHE.get("cache_miss_total") or 0),
            "refresh_total": int(_REALTIME_SIDECAR_DIAG_CACHE.get("refresh_total") or 0),
            "refresh_failure_total": int(_REALTIME_SIDECAR_DIAG_CACHE.get("refresh_failure_total") or 0),
            "last_error": _REALTIME_SIDECAR_DIAG_CACHE.get("last_error"),
            "last_error_at": float(_REALTIME_SIDECAR_DIAG_CACHE.get("last_error_at") or 0.0),
        }


class RealtimeSidecarDiagMonitor:
    """Refresh sidecar evidence even without browser requests or loop progress.

    Use the same single-flight cache as demand refresh. The dedicated reader
    neither waits for a task on the Core owner loop nor competes for its
    default executor. The record's own timestamps remain authoritative;
    repeatedly reading an old file cannot renew a runtime binding.
    """

    def __init__(self, *, enabled: Callable[[], bool] = realtime_sidecar_enabled, interval_s: float = 0.5) -> None:
        self._enabled = enabled
        self._interval_s = max(0.1, float(interval_s))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="adaos-sidecar-observation", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        # A blocked filesystem read is not part of Core shutdown admission.
        # Its late result still has the original observation timestamp.
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if self._enabled():
                    _refresh_realtime_sidecar_diag_cache_sync()
            except Exception:
                pass
            self._stop.wait(self._interval_s)


def _route_tunnel_runtime_state_from_supervisor_diag(kind: str, record: dict[str, Any] | None) -> dict[str, Any]:
    """Read supervisor-owned listener evidence from the sidecar process.

    Runtime and supervisor processes do not share the sidecar child's in-memory
    listener flags.  A fresh diagnostics record is the cross-process ownership
    contract; without it the runtime incorrectly routes browser WS/YWS back to
    its own FastAPI listener even while the sidecar proxy is ready.
    """
    key = str(kind or "").strip().lower()
    if key not in {"ws", "yws"} or not isinstance(record, dict):
        return {}
    try:
        record_ts = float(record.get("ts") or 0.0)
    except (TypeError, ValueError):
        return {}
    try:
        diag_every_s = max(0.1, float(os.getenv("ADAOS_REALTIME_DIAG_EVERY_S", "2") or "2"))
    except Exception:
        diag_every_s = 2.0
    if record_ts <= 0 or not 0 <= time.time() - record_ts <= max(10.0, diag_every_s * 3.0):
        return {}
    contract = record.get("route_tunnel_contract")
    entry = contract.get(key) if isinstance(contract, dict) and isinstance(contract.get(key), dict) else {}
    if not bool(entry.get("handoff_ready")) or str(entry.get("current_owner") or "").strip().lower() != "sidecar":
        return {}
    listener = entry.get("listener") if isinstance(entry.get("listener"), dict) else {}
    upstream = entry.get("upstream") if isinstance(entry.get("upstream"), dict) else {}
    try:
        listener_port = int(listener.get("port") or 0)
    except Exception:
        listener_port = 0
    if listener_port <= 0:
        return {}
    return {
        "listener_ready": True,
        "listener_host": str(listener.get("host") or DEFAULT_LOOPBACK_HOST).strip() or DEFAULT_LOOPBACK_HOST,
        "listener_port": listener_port,
        "listener_url": str(listener.get("url") or "").strip() or None,
        "upstream_host": str(upstream.get("host") or "").strip() or None,
        "upstream_port": upstream.get("port"),
        "upstream_url": str(upstream.get("url") or "").strip() or None,
        "evidence_source": "supervisor_sidecar_diag",
        "evidence_observed_at": record_ts,
    }


def _realtime_sidecar_log_max_bytes() -> int:
    return env_int("ADAOS_REALTIME_LOG_MAX_BYTES", 32 * 1024 * 1024, minimum=0)


def _realtime_sidecar_diag_max_bytes() -> int:
    return env_int("ADAOS_REALTIME_DIAG_MAX_BYTES", 32 * 1024 * 1024, minimum=0)


def _realtime_sidecar_log_backups() -> int:
    return env_int("ADAOS_REALTIME_LOG_BACKUPS", 5, minimum=0)


def _realtime_sidecar_diag_backups() -> int:
    return env_int("ADAOS_REALTIME_DIAG_BACKUPS", 5, minimum=0)


def _rotate_realtime_sidecar_log_if_needed(path: Path) -> bool:
    return rotate_file_if_needed(
        path,
        max_bytes=_realtime_sidecar_log_max_bytes(),
        backup_count=_realtime_sidecar_log_backups(),
    )


def _rotate_realtime_sidecar_diag_if_needed(path: Path) -> bool:
    return rotate_file_if_needed(
        path,
        max_bytes=_realtime_sidecar_diag_max_bytes(),
        backup_count=_realtime_sidecar_diag_backups(),
    )


def _append_realtime_sidecar_diag(path: Path, snapshot: dict[str, Any]) -> None:
    _rotate_realtime_sidecar_diag_if_needed(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(redact_log_value(snapshot), ensure_ascii=False) + "\n")


def _host_matches_listener(host: str, other: str | None) -> bool:
    target = str(host or "").strip().lower()
    current = str(other or "").strip().lower()
    if not target:
        return not current
    if not current:
        return False
    if target == current:
        return True
    local_any = {"0.0.0.0", "::", "[::]"}
    loopbacks = {"127.0.0.1", "::1", "localhost"}
    if target in loopbacks and (current in loopbacks or current in local_any):
        return True
    return False


def _process_looks_like_adaos_realtime(proc: Any) -> bool:
    try:
        cmdline = [str(part).lower() for part in proc.cmdline()]
    except Exception:
        return False
    joined = " ".join(cmdline)
    if "adaos.services.realtime_sidecar" in joined:
        return True
    if "adaosd" in joined and "realtime-sidecar" in joined:
        return True
    return "adaos" in joined and "realtime" in joined and "serve" in joined


def _y_py_loaded() -> bool:
    try:
        return any(name == "y_py" or name.startswith("y_py.") for name in sys.modules)
    except Exception:
        return False


def _skip_realtime_listener_pid_scan() -> bool:
    return _y_py_loaded() and not env_bool("ADAOS_REALTIME_ALLOW_Y_PY_PSUTIL_NET_CONNECTIONS", default=False)


def _find_realtime_listener_pid(host: str, port: int) -> int | None:
    if _skip_realtime_listener_pid_scan():
        return None
    try:
        import psutil
    except Exception:
        return None
    gc_was_enabled = False
    try:
        if _y_py_loaded():
            gc_was_enabled = gc.isenabled()
            if gc_was_enabled:
                gc.disable()
        for conn in psutil.net_connections(kind="inet"):
            if conn.status != psutil.CONN_LISTEN:
                continue
            laddr = getattr(conn, "laddr", None)
            if not laddr or int(getattr(laddr, "port", 0) or 0) != int(port):
                continue
            listener_host = getattr(laddr, "ip", None) or getattr(laddr, "host", None)
            if not _host_matches_listener(host, listener_host):
                continue
            pid = int(conn.pid or 0)
            if pid > 0:
                return pid
    except Exception:
        return None
    finally:
        if gc_was_enabled:
            with contextlib.suppress(Exception):
                gc.enable()
    return None


def _listener_process_relationship(
    listener_pid: int | None,
    managed_pid: int | None,
    *,
    max_depth: int = 16,
) -> str:
    """Classify listener ownership across launcher/shim process boundaries."""

    if not isinstance(listener_pid, int) or listener_pid <= 0:
        return "unverified"
    if not isinstance(managed_pid, int) or managed_pid <= 0:
        return "external"
    if listener_pid == managed_pid:
        return "managed_process"
    try:
        import psutil
    except Exception:
        return "unverified"
    current_pid = listener_pid
    visited: set[int] = set()
    for _ in range(max(1, int(max_depth))):
        if current_pid in visited or current_pid <= 0:
            return "unverified"
        visited.add(current_pid)
        try:
            parent_pid = int(psutil.Process(current_pid).ppid() or 0)
        except psutil.Error:
            return "unverified"
        if parent_pid == managed_pid:
            return "managed_descendant"
        if parent_pid <= 0:
            return "external"
        current_pid = parent_pid
    return "unverified"


def _is_realtime_sidecar_control_ready_sync(
    host: str,
    control_port: int,
    *,
    timeout_s: float = 0.15,
) -> bool:
    normalized_host = str(host or "127.0.0.1").strip() or "127.0.0.1"
    url_host = (
        f"[{normalized_host}]"
        if ":" in normalized_host and not normalized_host.startswith("[")
        else normalized_host
    )
    request = UrlRequest(
        f"http://{url_host}:{int(control_port)}/ready",
        headers={"Accept": "application/json", "Connection": "close"},
    )
    try:
        with urlopen(request, timeout=max(0.05, float(timeout_s))) as response:
            if int(getattr(response, "status", 0) or 0) != 200:
                return False
            payload = json.loads(response.read(2049).decode("utf-8", errors="strict"))
    except Exception:
        return False
    return bool(
        isinstance(payload, dict)
        and payload.get("schema") == "adaos.realtime_sidecar.control.v1"
        and payload.get("ready") is True
    )


def _cached_realtime_sidecar_control_ready(
    host: str,
    control_port: int,
    *,
    ttl_s: float = 1.0,
) -> bool:
    now = time.monotonic()
    cached_host = str(_REALTIME_CONTROL_READY_CACHE.get("host") or "")
    cached_port = int(_REALTIME_CONTROL_READY_CACHE.get("port") or 0)
    checked_at = float(_REALTIME_CONTROL_READY_CACHE.get("checked_at") or 0.0)
    if (
        cached_host == str(host or "")
        and cached_port == int(control_port)
        and now - checked_at <= max(0.0, float(ttl_s))
    ):
        return bool(_REALTIME_CONTROL_READY_CACHE.get("ready"))
    ready = _is_realtime_sidecar_control_ready_sync(host, control_port)
    _REALTIME_CONTROL_READY_CACHE.update(
        {
            "host": str(host or ""),
            "port": int(control_port),
            "checked_at": now,
            "ready": ready,
        }
    )
    return ready


def _terminate_process_tree(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        import psutil
    except Exception:
        return False
    try:
        proc = psutil.Process(pid)
    except psutil.Error:
        return False
    try:
        children = proc.children(recursive=True)
    except psutil.Error:
        children = []
    for child in reversed(children):
        try:
            child.terminate()
        except psutil.Error:
            pass
    psutil.wait_procs(children, timeout=3.0)
    for child in children:
        try:
            if child.is_running():
                child.kill()
        except psutil.Error:
            pass
    try:
        proc.terminate()
        proc.wait(timeout=5.0)
    except psutil.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=3.0)
        except psutil.Error:
            pass
    except psutil.Error:
        pass
    return True


def _realtime_ws_heartbeat_s() -> float | None:
    raw = os.getenv("ADAOS_REALTIME_WS_HEARTBEAT_S")
    if raw is None:
        raw = "20"
    try:
        value = float(str(raw).strip() or "0")
    except Exception:
        value = 0.0
    if value <= 0.0:
        return None
    if value < 5.0:
        value = 5.0
    return value


def _realtime_ws_max_queue() -> int | None:
    raw = os.getenv("ADAOS_REALTIME_WS_MAX_QUEUE")
    if raw is None:
        return None
    try:
        value = int(str(raw).strip() or "0")
    except Exception:
        return None
    if value <= 0:
        return None
    return value


def _realtime_ws_proxy() -> str | bool | None:
    raw = os.getenv("ADAOS_REALTIME_WS_PROXY")
    if raw is None:
        return _ws_proxy_from_env()
    try:
        value = str(raw).strip()
    except Exception:
        return _ws_proxy_from_env()
    if not value:
        return None
    lowered = value.lower()
    if lowered in {"auto", "system", "default", "1", "true", "yes"}:
        return True
    if lowered in {"none", "off", "0", "false", "no"}:
        return None
    return value


def _realtime_nats_ping_interval_s() -> float | None:
    # The sidecar is a transparent byte relay, not a NATS protocol endpoint.
    # Injecting PING between two TCP reads can place those bytes inside a PUB
    # payload while its declared size remains unchanged. NATS then reports a
    # parser error at MSG_END_R and closes the upstream connection. Keepalive
    # belongs to the runtime NATS client; WebSocket control ping/pong remains
    # available to the transport. Legacy env knobs are intentionally ignored.
    return None


def _realtime_probe_grace_s() -> float:
    raw = os.getenv("ADAOS_REALTIME_PROBE_GRACE_S")
    try:
        value = float(str(raw if raw is not None else "0.15").strip() or "0.15")
    except Exception:
        value = 0.15
    return max(0.0, min(value, 2.0))


def _realtime_max_local_sessions() -> int:
    raw = os.getenv("ADAOS_REALTIME_MAX_LOCAL_SESSIONS")
    try:
        value = int(str(raw if raw is not None else "2").strip() or "2")
    except Exception:
        value = 2
    return max(1, min(value, 8))


def _realtime_session_drain_timeout_s() -> float:
    raw = os.getenv("ADAOS_REALTIME_SESSION_DRAIN_TIMEOUT_S")
    try:
        value = float(str(raw if raw is not None else "2.5").strip() or "2.5")
    except Exception:
        value = 2.5
    return max(0.05, min(value, 5.0))


def _realtime_client_ping_stale_s() -> float:
    raw = os.getenv("ADAOS_REALTIME_CLIENT_PING_STALE_S")
    try:
        value = float(str(raw if raw is not None else "6.0").strip() or "6.0")
    except Exception:
        value = 6.0
    return max(1.0, min(value, 60.0))


def _endpoint_parts(value: Any) -> tuple[str | None, int | None]:
    if not value:
        return None, None
    try:
        host = str(getattr(value, "ip", None) or getattr(value, "host", None) or value[0]).strip()
        port = int(getattr(value, "port", None) or value[1])
    except Exception:
        return None, None
    return host or None, port if port > 0 else None


def _realtime_local_client_identity(*, peer_name: Any, socket_name: Any) -> dict[str, Any]:
    """Resolve a loopback NATS client without making identity an availability dependency."""

    peer_host, peer_port = _endpoint_parts(peer_name)
    local_host, local_port = _endpoint_parts(socket_name)
    result: dict[str, Any] = {
        "pid": None,
        "runtime_instance_id": None,
        "transition_role": None,
        "source": "unresolved",
    }
    if not peer_host or not peer_port or not local_port:
        return result
    try:
        import psutil
    except Exception:
        result["source"] = "psutil_unavailable"
        return result
    try:
        for conn in psutil.net_connections(kind="tcp"):
            laddr_host, laddr_port = _endpoint_parts(getattr(conn, "laddr", None))
            raddr_host, raddr_port = _endpoint_parts(getattr(conn, "raddr", None))
            if laddr_port != peer_port or raddr_port != local_port:
                continue
            if not _host_matches_listener(peer_host, laddr_host):
                continue
            if local_host and not _host_matches_listener(local_host, raddr_host):
                continue
            pid = int(getattr(conn, "pid", 0) or 0)
            if pid <= 0:
                continue
            result["pid"] = pid
            result["source"] = "tcp_owner"
            try:
                process_env = psutil.Process(pid).environ()
            except Exception:
                process_env = {}
            result["runtime_instance_id"] = (
                str(process_env.get("ADAOS_RUNTIME_INSTANCE_ID") or "").strip() or None
            )
            result["transition_role"] = (
                str(process_env.get("ADAOS_RUNTIME_TRANSITION_ROLE") or "").strip().lower() or None
            )
            return result
    except Exception as exc:
        result["source"] = f"tcp_owner_error:{type(exc).__name__}"
    return result


def _ws_socket(ws: Any) -> Any | None:
    try:
        transport = getattr(ws, "transport", None)
        if transport is None:
            protocol = getattr(ws, "protocol", None)
            transport = getattr(protocol, "transport", None)
        if transport is None:
            return None
        return transport.get_extra_info("socket")
    except Exception:
        return None


def _is_normal_ws_close(exc: BaseException) -> bool:
    if type(exc).__name__ == "ConnectionClosedOK":
        return True
    code = getattr(exc, "code", None)
    if code in {1000, 1001}:
        return True
    sent = getattr(exc, "sent", None)
    rcvd = getattr(exc, "rcvd", None)
    sent_code = getattr(sent, "code", None)
    rcvd_code = getattr(rcvd, "code", None)
    return bool(
        sent_code in {1000, 1001}
        and (rcvd_code is None or rcvd_code in {1000, 1001})
    )


def _sidecar_loop_mode() -> str:
    raw = os.getenv("ADAOS_REALTIME_WIN_LOOP")
    if raw is None:
        return "proactor"
    value = str(raw).strip().lower()
    if value in {"selector", "proactor", "auto"}:
        return value
    return "proactor"


def apply_realtime_loop_policy() -> None:
    if os.name != "nt":
        return
    mode = _sidecar_loop_mode()
    if mode == "auto":
        return
    try:
        if mode == "selector":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        elif mode == "proactor":
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    except Exception:
        pass


def _load_node_yaml() -> dict[str, Any]:
    try:
        from adaos.services.capacity import _load_node_yaml as load_yaml
    except Exception:
        return {}
    try:
        payload = load_yaml()
    except TypeError:
        try:
            payload = load_yaml(None)
        except Exception:
            payload = {}
    except Exception:
        payload = {}
    return dict(payload) if isinstance(payload, dict) else {}


def resolve_realtime_remote_candidates() -> list[str]:
    explicit_url = str(os.getenv("ADAOS_REALTIME_REMOTE_WS_URL") or "").strip() or None
    nats_cfg = load_nats_runtime_config()
    if not nats_cfg:
        legacy_payload = _load_node_yaml()
        legacy_nats = legacy_payload.get("nats") if isinstance(legacy_payload.get("nats"), dict) else {}
        nats_cfg = dict(legacy_nats) if isinstance(legacy_nats, dict) else {}
    if not nats_cfg:
        nats_cfg = migrate_legacy_nats_runtime_config()
    node_url_raw = str((nats_cfg or {}).get("ws_url") or "").strip() or None
    if explicit_url and nats_url_uses_websocket(explicit_url):
        base = normalize_nats_ws_url(explicit_url, fallback=None)
        candidates: list[str] = []
        for item in [base]:
            if isinstance(item, str) and item.startswith("ws") and item not in candidates:
                candidates.append(item)
        extra = str(os.getenv("ADAOS_REALTIME_REMOTE_WS_ALT", "") or "").strip()
        if extra:
            for item in [part.strip() for part in extra.split(",") if part.strip()]:
                normalized = normalize_nats_ws_url(item, fallback=None)
                if isinstance(normalized, str) and normalized.startswith("ws") and normalized not in candidates:
                    candidates.append(normalized)
        allow_api_fallback = _truthy(os.getenv("ADAOS_REALTIME_ALLOW_API_FALLBACK"), default=False)
        if allow_api_fallback:
            for item in [public_nats_ws_api()]:
                if item not in candidates:
                    candidates.append(item)
        return candidates
    target_url = explicit_url or node_url_raw
    if target_url and not nats_url_uses_websocket(target_url):
        allow_api_fallback = _truthy(os.getenv("ADAOS_REALTIME_ALLOW_API_FALLBACK"), default=True)
        allow_tcp_fallback = _truthy(os.getenv("ADAOS_REALTIME_ALLOW_TCP_FALLBACK"), default=False)
        ordered = [public_nats_ws_api()] if allow_api_fallback else []
        base_tcp = str(target_url).strip()
        if allow_tcp_fallback and base_tcp.startswith("nats://") and base_tcp not in ordered:
            ordered.append(base_tcp)
        return ordered
    node_url = normalize_nats_ws_url(node_url_raw, fallback=None)
    base = normalize_nats_ws_url(explicit_url or node_url, fallback=None)
    candidates: list[str] = []
    for item in [base, public_nats_ws_api()]:
        if isinstance(item, str) and item.startswith("ws") and item not in candidates:
            candidates.append(item)
    extra = str(os.getenv("ADAOS_REALTIME_REMOTE_WS_ALT", "") or "").strip()
    if extra:
        for item in [part.strip() for part in extra.split(",") if part.strip()]:
            normalized = normalize_nats_ws_url(item, fallback=None)
            if isinstance(normalized, str) and normalized.startswith("ws") and normalized not in candidates:
                candidates.append(normalized)
    # The api-domain ingress is the canonical public websocket endpoint for sidecar sessions. The
    # dedicated hostname is a legacy alias and is only used when explicitly supplied through ALT.
    prefer_dedicated = os.getenv("ADAOS_REALTIME_PREFER_DEDICATED", "0")
    ordered = order_nats_ws_candidates(candidates, explicit_url=base, prefer_dedicated=prefer_dedicated)
    api_ingress = public_nats_ws_api()
    allow_api_fallback = _truthy(os.getenv("ADAOS_REALTIME_ALLOW_API_FALLBACK"), default=True)
    if base and api_ingress in ordered and api_ingress != base and not allow_api_fallback:
        ordered = [item for item in ordered if item != api_ingress]
    return ordered


async def _is_port_open(host: str, port: int) -> bool:
    try:
        reader, writer = await asyncio.open_connection(host, port)
    except Exception:
        return False
    try:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    except Exception:
        pass
    return True


async def _probe_realtime_sidecar_control_ready(
    *,
    host: str,
    control_port: int,
    timeout_s: float,
) -> bool:
    writer: asyncio.StreamWriter | None = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, int(control_port)),
            timeout=max(0.1, float(timeout_s)),
        )
        writer.write(
            b"GET /ready HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Accept: application/json\r\n"
            b"Connection: close\r\n\r\n"
        )
        await asyncio.wait_for(writer.drain(), timeout=max(0.1, float(timeout_s)))
        head = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"),
            timeout=max(0.1, float(timeout_s)),
        )
        if not head.startswith(b"HTTP/1.1 200"):
            return False
        content_length = 0
        for line in head.split(b"\r\n"):
            name, separator, value = line.partition(b":")
            if separator and name.strip().lower() == b"content-length":
                content_length = int(value.strip() or b"0")
                break
        if content_length <= 0 or content_length > 2048:
            return False
        body = await asyncio.wait_for(
            reader.readexactly(content_length),
            timeout=max(0.1, float(timeout_s)),
        )
        payload = json.loads(body.decode("utf-8", errors="strict"))
        return bool(
            isinstance(payload, dict)
            and payload.get("schema") == "adaos.realtime_sidecar.control.v1"
            and payload.get("ready") is True
        )
    except Exception:
        return False
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def probe_realtime_sidecar_ready(
    *,
    host: str,
    port: int,
    control_port: int | None = None,
    timeout_s: float = 2.0,
) -> bool:
    resolved_control_port = int(control_port) if control_port is not None else realtime_sidecar_control_port()
    if await _probe_realtime_sidecar_control_ready(
        host=host,
        control_port=resolved_control_port,
        timeout_s=timeout_s,
    ):
        return True
    pid_scan_skipped = _skip_realtime_listener_pid_scan()
    try:
        if not pid_scan_skipped and _find_realtime_listener_pid(host, port):
            return True
    except Exception:
        pass
    # A connect-only probe is indistinguishable from a real local NATS client
    # and can create a remote websocket session. Keep it as an explicit legacy
    # escape hatch only.
    if not _truthy(os.getenv("ADAOS_REALTIME_READY_PROBE_CONNECT"), default=False):
        return False
    try:
        return bool(await asyncio.wait_for(_is_port_open(host, port), timeout=max(0.1, float(timeout_s))))
    except Exception:
        return False


async def wait_realtime_sidecar_ready(*, host: str, port: int, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if await probe_realtime_sidecar_ready(host=host, port=port, timeout_s=min(remaining, 2.5)):
            return True
        await asyncio.sleep(0.1)
    return False


async def wait_realtime_sidecar_bound(*, host: str, port: int, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    while time.monotonic() < deadline:
        # ``start()`` binds the NATS listener before the control endpoint.  A
        # positive control probe therefore proves that the requested listener
        # is already bound without a global psutil.net_connections() scan.
        # The latter can take longer than the complete dev-start timeout on a
        # busy Windows host and previously produced a false startup failure.
        if await _probe_realtime_sidecar_control_ready(
            host=host,
            control_port=realtime_sidecar_control_port(),
            timeout_s=min(0.5, max(0.1, deadline - time.monotonic())),
        ):
            return True
        if _find_realtime_listener_pid(host, port):
            return True
        if _skip_realtime_listener_pid_scan() and await probe_realtime_sidecar_ready(
            host=host,
            port=port,
            timeout_s=min(0.5, max(0.1, deadline - time.monotonic())),
        ):
            return True
        await asyncio.sleep(0.1)
    return False


def realtime_sidecar_implementation() -> str:
    value = str(os.getenv("ADAOS_REALTIME_IMPLEMENTATION") or "python").strip().lower()
    if value not in {"python", "go"}:
        raise RuntimeError("ADAOS_REALTIME_IMPLEMENTATION must be 'python' or 'go'")
    return value


def _realtime_sidecar_go_binary(*, repo_root: Path | None = None) -> Path:
    suffix = ".exe" if os.name == "nt" else ""
    explicit = str(os.getenv("ADAOS_REALTIME_GO_BINARY") or "").strip()
    candidates: list[Path] = []
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_absolute() and repo_root is not None:
            path = repo_root / path
        candidates.append(path)
    candidates.append(current_base_dir() / "tools" / f"adaosd{suffix}")
    if repo_root is not None:
        candidates.append(repo_root / "src" / "adaos" / "integrations" / "adaosd" / "bin" / f"adaosd{suffix}")
    discovered = shutil.which("adaosd")
    if discovered:
        candidates.append(Path(discovered))
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
            if resolved.is_file():
                return resolved
        except Exception:
            continue
    checked = ", ".join(str(path) for path in candidates)
    raise RuntimeError(f"Go realtime sidecar selected but adaosd binary was not found; checked: {checked}")


def _realtime_sidecar_launch_command(*, host: str, port: int, repo_root: Path | None) -> list[str]:
    if realtime_sidecar_implementation() == "python":
        return [
            sys.executable,
            "-m",
            "adaos.services.realtime_sidecar",
            "--host",
            host,
            "--port",
            str(port),
        ]
    binary = _realtime_sidecar_go_binary(repo_root=repo_root)
    return [str(binary), "realtime-sidecar", "--host", host, "--port", str(port)]


def _configure_go_sidecar_lifecycle_env(env: dict[str, str], *, role: str | None) -> None:
    if realtime_sidecar_implementation() != "go" or str(role or "").strip().lower() != "hub":
        return
    try:
        from adaos.services.node_config import load_config

        conf = load_config()
        base_url = str(getattr(getattr(conf, "root_settings", None), "base_url", "") or "").strip().rstrip("/")
        cert_path = Path(conf.hub_cert_path()).expanduser().resolve()
        key_path = Path(conf.hub_key_path()).expanduser().resolve()
        ca_path = Path(conf.ca_cert_path()).expanduser().resolve()
    except Exception:
        return
    if base_url:
        env["ADAOS_SIDECAR_LIFECYCLE_URL"] = base_url + "/v1/hub/lifecycle/report"
    if cert_path.is_file():
        env["ADAOS_SIDECAR_LIFECYCLE_CERT"] = str(cert_path)
    if key_path.is_file():
        env["ADAOS_SIDECAR_LIFECYCLE_KEY"] = str(key_path)
    if ca_path.is_file():
        env["ADAOS_SIDECAR_LIFECYCLE_CA"] = str(ca_path)


async def start_realtime_sidecar_subprocess(
    *,
    role: str | None = None,
    repo_root: str | Path | None = None,
) -> subprocess.Popen[Any] | None:
    if not realtime_sidecar_enabled(role=role):
        return None
    remote_candidates = resolve_realtime_remote_candidates()
    if not remote_candidates:
        return None
    host = realtime_sidecar_host()
    port = realtime_sidecar_port()
    # Only the supervisor's explicit, identity-checked restart may retire a
    # running sidecar. Starting a new child never takes over an occupied port.
    if await _is_port_open(host, port):
        return None
    env = merged_runtime_dotenv_env(os.environ.copy())
    env["ADAOS_REALTIME_ENABLE"] = "1"
    env["ADAOS_REALTIME_CHILD"] = "1"
    env["ADAOS_BASE_DIR"] = str(current_base_dir())
    env.setdefault("ADAOS_REALTIME_PREFER_DEDICATED", "0")
    env.setdefault("ADAOS_REALTIME_ALLOW_API_FALLBACK", "0")
    env.setdefault("ADAOS_REALTIME_WIN_LOOP", "proactor")
    resolved_repo_root = (
        Path(repo_root).expanduser().resolve()
        if str(repo_root or "").strip()
        else _realtime_sidecar_repo_root()
    )
    launch_cwd = (
        resolved_repo_root
        if isinstance(resolved_repo_root, Path) and resolved_repo_root.exists()
        else Path(os.getcwd()).resolve()
    )
    if resolved_repo_root is not None:
        env["ADAOS_ROOT_REPO_ROOT"] = str(resolved_repo_root)
    env["ADAOS_REALTIME_REMOTE_WS_URL"] = remote_candidates[0]
    if len(remote_candidates) > 1:
        env["ADAOS_REALTIME_REMOTE_WS_ALT"] = ",".join(remote_candidates[1:])
    _configure_go_sidecar_lifecycle_env(env, role=role)
    diag_path = str(realtime_sidecar_diag_path(env=env, relative_base=launch_cwd))
    env["ADAOS_REALTIME_DIAG_FILE"] = diag_path
    # Older adaosd binaries read this setting.
    env["ADAOS_REALTIME_DIAG"] = diag_path
    log_path = realtime_sidecar_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_realtime_sidecar_log_if_needed(log_path)
    stdout_handle = log_path.open("ab")
    args = _realtime_sidecar_launch_command(
        host=host,
        port=port,
        repo_root=resolved_repo_root,
    )
    if (
        (
            str(env.get("ADAOS_REALTIME_RTC_OWNER") or "").strip().lower() == "sidecar"
            or str(env.get("ADAOS_REALTIME_ROOT_ROUTE_V1") or "") == "1"
        )
        and str(role or _default_realtime_sidecar_role() or "").strip().lower() == "hub"
    ):
        args = [sys.executable, "-m", "adaos.services.realtime_companion_launcher", *args]
    from adaos.services.process_resource_policy import protected_creationflags

    creationflags = (int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) | protected_creationflags()) if os.name == "nt" else 0
    if os.name == "nt":
        # A dedicated process group lets the runtime request a graceful
        # CTRL_BREAK shutdown.  TerminateProcess would tear down an active
        # WebSocket without a close frame and surface as synthetic code 1006
        # on the peer even during an operator-requested restart.
        creationflags |= int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    proc = subprocess.Popen(
        args,
        cwd=str(launch_cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=stdout_handle,
        stderr=subprocess.STDOUT,
        start_new_session=(os.name != "nt"),
        creationflags=creationflags,
    )
    with contextlib.suppress(Exception):
        stdout_handle.close()
    if not await wait_realtime_sidecar_bound(host=host, port=port, timeout_s=10.0):
        await asyncio.to_thread(_terminate_process_tree, proc.pid)
        raise RuntimeError(f"adaos-realtime sidecar did not bind {host}:{port}")
    return proc


def _realtime_sidecar_shutdown_signal() -> Any:
    if os.name == "nt":
        return getattr(signal, "CTRL_BREAK_EVENT", None)
    return getattr(signal, "SIGTERM", None)


async def _request_realtime_sidecar_graceful_shutdown(*, timeout_s: float = 2.0) -> bool:
    writer: asyncio.StreamWriter | None = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(realtime_sidecar_host(), realtime_sidecar_control_port()),
            timeout=max(0.1, float(timeout_s)),
        )
        writer.write(
            b"POST /shutdown HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Connection: close\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        await asyncio.wait_for(writer.drain(), timeout=max(0.1, float(timeout_s)))
        response = await asyncio.wait_for(reader.read(256), timeout=max(0.1, float(timeout_s)))
        return response.startswith(b"HTTP/1.1 202")
    except Exception:
        return False
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def stop_realtime_sidecar_subprocess(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    if proc.poll() is not None:
        return
    graceful_requested = await _request_realtime_sidecar_graceful_shutdown()
    graceful_signal = _realtime_sidecar_shutdown_signal()
    if not graceful_requested and graceful_signal is not None:
        try:
            proc.send_signal(graceful_signal)
            graceful_requested = True
        except Exception:
            graceful_requested = False
    if not graceful_requested:
        with contextlib.suppress(Exception):
            proc.terminate()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        listener_pid = await asyncio.to_thread(
            _find_realtime_listener_pid,
            realtime_sidecar_host(),
            realtime_sidecar_port(),
        )
        if proc.poll() is not None and listener_pid is None:
            return
        await asyncio.sleep(0.1)
    if proc.poll() is None:
        await asyncio.to_thread(_terminate_process_tree, proc.pid)


def _realtime_sidecar_listener_snapshot(
    proc: subprocess.Popen[Any] | None = None,
    *,
    role: str | None = None,
) -> dict[str, Any]:
    host = realtime_sidecar_host()
    port = realtime_sidecar_port()
    control_port = realtime_sidecar_control_port()
    enablement_policy = realtime_sidecar_enablement_policy(role=role)
    pid_scan_skipped = _skip_realtime_listener_pid_scan()
    listener_pid = None if pid_scan_skipped else _find_realtime_listener_pid(host, port)
    managed_pid: int | None = None
    managed_alive = False
    managed_exit_code: int | None = None
    try:
        if proc is not None:
            pid = int(getattr(proc, "pid", 0) or 0)
            managed_pid = pid or None
            exit_code = proc.poll()
            if exit_code is None:
                managed_alive = True
            elif isinstance(exit_code, int):
                managed_exit_code = exit_code
    except Exception:
        managed_pid = managed_pid if isinstance(managed_pid, int) and managed_pid > 0 else None
        managed_alive = False
        managed_exit_code = None
    listener_running = bool(isinstance(listener_pid, int) and listener_pid > 0)
    listener_liveness_basis = "listener_pid" if listener_running else None
    if not listener_running and managed_alive and pid_scan_skipped:
        # The async supervisor health check verifies the control endpoint. A
        # managed live process is sufficient for this synchronous snapshot and
        # avoids blocking its event loop while the child is still binding.
        listener_running = True
        listener_liveness_basis = "managed_process"
    elif not listener_running and (
        pid_scan_skipped or enablement_policy.get("enabled") is True or proc is not None
    ):
        listener_running = _cached_realtime_sidecar_control_ready(host, control_port)
        if listener_running:
            listener_liveness_basis = "control_ready"
    listener_process_relationship = (
        _listener_process_relationship(listener_pid, managed_pid)
        if listener_running
        else "not_running"
    )
    listener_matches_managed = listener_process_relationship in {
        "managed_process",
        "managed_descendant",
    }
    adopted_listener = bool(
        listener_running
        and listener_process_relationship == "external"
    )
    payload = {
        "host": host,
        "port": int(port),
        "control_port": int(control_port),
        "local_url": realtime_sidecar_local_url(),
        "log_path": str(realtime_sidecar_log_path()),
        "diag_path": str(realtime_sidecar_diag_path()),
        "managed_pid": managed_pid,
        "managed_alive": managed_alive,
        "managed_created_at": getattr(proc, "_adaos_created_at", None) if proc is not None else None,
        "managed_exit_code": managed_exit_code,
        "listener_pid": int(listener_pid) if isinstance(listener_pid, int) and listener_pid > 0 else None,
        "listener_running": listener_running,
        "listener_liveness_basis": listener_liveness_basis,
        "listener_process_relationship": listener_process_relationship,
        "listener_matches_managed": listener_matches_managed,
        "adopted_listener": adopted_listener,
        "enablement_policy": enablement_policy,
        "route_tunnel_contract": realtime_sidecar_route_tunnel_contract(role=role),
        "media_proxy_contract": realtime_sidecar_media_proxy_contract(role=role),
    }
    if pid_scan_skipped:
        payload["listener_pid_unavailable_reason"] = "y_py_loaded"
    return payload


def realtime_sidecar_listener_snapshot(
    proc: subprocess.Popen[Any] | None = None,
    *,
    role: str | None = None,
) -> dict[str, Any]:
    """Return a best-effort snapshot without making diagnostics a control dependency."""

    try:
        return _realtime_sidecar_listener_snapshot(proc, role=role)
    except Exception as exc:
        try:
            host = realtime_sidecar_host()
        except Exception:
            host = "127.0.0.1"
        try:
            port = int(realtime_sidecar_port())
        except Exception:
            port = 7422
        managed_pid: int | None = None
        managed_alive = False
        managed_exit_code: int | None = None
        try:
            pid = int(getattr(proc, "pid", 0) or 0) if proc is not None else 0
            managed_pid = pid or None
            exit_code = proc.poll() if proc is not None else None
            managed_alive = bool(proc is not None and exit_code is None)
            managed_exit_code = exit_code if isinstance(exit_code, int) else None
        except Exception:
            pass
        try:
            control_port = realtime_sidecar_control_port()
            listener_running = _cached_realtime_sidecar_control_ready(host, control_port)
        except Exception:
            control_port = None
            listener_running = False
        try:
            enablement_policy = realtime_sidecar_enablement_policy(role=role)
        except Exception as policy_exc:
            enablement_policy = {
                "enabled": None,
                "role": str(role or "").strip().lower() or None,
                "source": "snapshot_error",
                "error_type": type(policy_exc).__name__,
                "error": str(policy_exc)[:500],
            }
        return {
            "host": host,
            "port": port,
            "control_port": control_port,
            "local_url": f"nats://{host}:{port}",
            "log_path": None,
            "diag_path": None,
            "managed_pid": managed_pid,
            "managed_alive": managed_alive,
            "managed_exit_code": managed_exit_code,
            "listener_pid": None,
            "listener_running": bool(listener_running),
            "listener_liveness_basis": "control_ready" if listener_running else None,
            "listener_process_relationship": "unverified" if listener_running else "not_running",
            "listener_matches_managed": False,
            "adopted_listener": False,
            "enablement_policy": enablement_policy,
            "route_tunnel_contract": {},
            "media_proxy_contract": {},
            "snapshot_error": True,
            "snapshot_error_type": type(exc).__name__,
            "snapshot_error_message": str(exc)[:1000],
        }


async def restart_realtime_sidecar_subprocess(
    *,
    proc: subprocess.Popen[Any] | None,
    role: str | None = None,
    repo_root: str | Path | None = None,
) -> tuple[subprocess.Popen[Any] | None, dict[str, Any]]:
    before = realtime_sidecar_listener_snapshot(proc, role=role)
    if not realtime_sidecar_enabled(role=role):
        return proc, {
            "ok": True,
            "accepted": False,
            "enabled": False,
            "reason": "disabled",
            "before": before,
            "after": before,
        }
    if (proc is None or proc.poll() is not None) and before.get("listener_running"):
        # Recover and prove ownership in the Supervisor first. A listener on
        # a configured port is not permission to stop another process.
        return proc, {
            "ok": False, "accepted": False, "enabled": True,
            "reason": "existing_sidecar_not_owned", "before": before, "after": before,
        }
    else:
        await stop_realtime_sidecar_subprocess(proc)
    new_proc = await start_realtime_sidecar_subprocess(role=role, repo_root=repo_root)
    after = realtime_sidecar_listener_snapshot(new_proc, role=role)
    restarted = bool(new_proc is not None and new_proc.poll() is None and after.get("listener_running"))
    return new_proc, {
        "ok": restarted,
        "accepted": restarted,
        "enabled": True,
        "reason": "restarted" if restarted else "sidecar_start_failed",
        "before": before,
        "after": after,
    }


@dataclass
class _RelayStats:
    session_id: str | None = None
    local_client_pid: int | None = None
    runtime_instance_id: str | None = None
    transition_role: str | None = None
    remote_url: str | None = None
    ws_ping_interval_s: float | None = None
    sidecar_nats_ping_interval_s: float | None = None
    local_connected_at: float | None = None
    remote_connected_at: float | None = None
    local_rx_bytes: int = 0
    local_tx_bytes: int = 0
    remote_rx_bytes: int = 0
    remote_tx_bytes: int = 0
    last_local_rx_at: float | None = None
    last_local_tx_at: float | None = None
    last_remote_rx_at: float | None = None
    last_remote_tx_at: float | None = None
    local_nats_pings_tx: int = 0
    local_nats_pongs_tx: int = 0
    remote_nats_pings_rx: int = 0
    remote_nats_pongs_rx: int = 0
    sidecar_nats_pings_tx: int = 0
    sidecar_nats_pongs_rx: int = 0
    sidecar_nats_pings_outstanding: int = 0
    client_nats_pings_outstanding: int = 0
    client_nats_oldest_ping_at: float | None = None
    last_error: str | None = None
    active_session: bool = False
    local_client_total: int = 0
    session_open_total: int = 0
    session_close_total: int = 0
    remote_connect_total: int = 0
    remote_connect_fail_total: int = 0
    remote_connect_retry_total: int = 0
    remote_connect_retrying: bool = False
    remote_connect_retry_delay_s: float | None = None
    remote_quarantine_total: int = 0
    superseded_total: int = 0
    overlap_admitted_total: int = 0
    overlap_rejected_total: int = 0
    overlap_cleanup_wait_total: int = 0
    same_owner_reconnect_total: int = 0
    same_owner_reconnect_rejected_total: int = 0
    last_overlap_allowed: bool | None = None
    last_overlap_reason: str | None = None
    last_overlap_at: float | None = None
    last_session_open_at: float | None = None
    last_session_close_at: float | None = None
    last_remote_connect_error: str | None = None
    last_remote_connect_error_at: float | None = None
    last_remote_disconnect_at: float | None = None


def _read_lifecycle_state(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return dict(payload) if isinstance(payload, dict) else {}


def _sidecar_runtime_lifecycle_state(
    *, base_dir: Path | None = None, probe_readiness: bool = False,
) -> dict[str, Any]:
    if env_bool("ADAOS_SUPERVISOR_ENABLED"):
        root = Path(base_dir).resolve() if base_dir is not None else current_base_dir()
        runtime = _read_lifecycle_state(root / "state" / "supervisor" / "runtime.json")
        binding_path = root / "state" / "supervisor" / "realtime-binding.json"
        if probe_readiness:
            from adaos.services.realtime_runtime_binding import read_runtime_binding_observation

            observation = read_runtime_binding_observation(binding_path)
            matches = bool(observation and observation["runtime_instance_id"] == runtime.get("runtime_instance_id")
                           and observation["runtime_port"] == runtime.get("runtime_port")
                           and runtime.get("desired_running") is not False
                           and runtime.get("managed_alive") is not False
                           and runtime.get("stopping") is not True)
            admitted = bool(matches and observation["route_admitted"])
            runtime["runtime_api_ready"] = admitted
            runtime["runtime_binding"] = {k: observation[k] for k in (
                "source", "runtime_instance_id", "transition_role", "runtime_port", "runtime_host", "observed_at",
            )} if admitted else None
            runtime["runtime_binding_observation"] = observation if matches else None
            runtime["runtime_serving_state"] = observation["serving_state"] if matches else "unavailable"
            runtime["runtime_authority_state"] = observation["authority_state"] if matches else "unverified"
            if not admitted and runtime.get("runtime_state") == "ready":
                runtime["runtime_state"] = "unavailable"
        return runtime

    host, port = _read_route_tunnel_upstream_endpoint()
    # A bound TCP listener can still be booting, draining, or stuck. In
    # api_serve mode there is no supervisor readiness observation to reuse.
    # This runs in the lifecycle worker thread, independently of Core's loop.
    api_ready = False
    probe_status = "not_probed"
    if probe_readiness:
        try:
            request = UrlRequest(f"http://{host}:{int(port)}/health/ready", headers={"Accept": "application/json"})
            # Desktop hydration and owner-thread Yjs collection can briefly
            # delay this otherwise cheap endpoint. A sub-second probe made
            # Root disable a working routed session during those pauses.
            with urlopen(request, timeout=2.0) as response:
                payload = json.loads(response.read(4096))
                api_ready = response.status == 200 and isinstance(payload, dict) and payload.get("ok") is True
                probe_status = "ready" if api_ready else "not_ready"
        except TimeoutError:
            probe_status = "timeout"
        except URLError as exc:
            probe_status = "timeout" if isinstance(exc.reason, TimeoutError) else "unavailable"
        except Exception:
            probe_status = "unavailable"
    return {
        "runtime_state": "ready" if api_ready else "unavailable" if probe_readiness else "unknown",
        "runtime_api_ready": api_ready,
        "readiness_probe_status": probe_status,
        "desired_running": True,
        "stopping": False,
        "managed_alive": True,
        "runtime_instance_id": str(os.getenv("ADAOS_RUNTIME_INSTANCE_ID") or "").strip() or None,
        "transition_role": str(os.getenv("ADAOS_RUNTIME_TRANSITION_ROLE") or "active").strip().lower() or "active",
        "runtime_url": f"http://{host}:{int(port)}",
        "runtime_port": int(port),
    }


def _unmanaged_readiness_observation(
    state: dict[str, Any], last_ready_at: float | None, *, now: float,
) -> tuple[dict[str, Any], float | None]:
    """Debounce a timeout briefly; explicit rejection never inherits readiness."""
    observed = dict(state)
    observed["readiness_grace_active"] = False
    if state.get("runtime_api_ready") is True:
        return observed, now
    if (state.get("readiness_probe_status") == "timeout" and last_ready_at is not None
            and 0 <= now - last_ready_at <= 6.0):
        observed.update(runtime_api_ready=True, runtime_state="ready", readiness_grace_active=True)
        return observed, last_ready_at
    return observed, None


def _realtime_handoff_overlap_decision(
    *,
    new_client: dict[str, Any],
    existing_clients: list[dict[str, Any]],
    base_dir: Path | None = None,
) -> dict[str, Any]:
    explicit = os.getenv("ADAOS_REALTIME_HANDOFF_OVERLAP")
    if explicit is not None:
        allowed = _truthy(explicit)
        return {
            "allowed": allowed,
            "reason": "explicit_override" if allowed else "explicitly_disabled",
        }
    if not env_bool("ADAOS_SUPERVISOR_ENABLED"):
        return {"allowed": False, "reason": "supervisor_not_enabled"}

    state = _sidecar_runtime_lifecycle_state(base_dir=base_dir)
    managed_pid = int(state.get("managed_pid") or 0)
    candidate_pid = int(state.get("candidate_managed_pid") or 0)
    managed_instance = str(state.get("runtime_instance_id") or "").strip() or None
    candidate_instance = str(state.get("candidate_runtime_instance_id") or "").strip() or None
    new_pid = int(new_client.get("pid") or 0)
    new_instance = str(new_client.get("runtime_instance_id") or "").strip() or None
    existing_pids = {int(item.get("pid") or 0) for item in existing_clients}
    existing_instances = {
        str(item.get("runtime_instance_id") or "").strip()
        for item in existing_clients
        if str(item.get("runtime_instance_id") or "").strip()
    }
    checks = {
        "transition_mode": str(state.get("transition_mode") or "").strip().lower() == "warm_switch",
        "warm_switch_allowed": state.get("warm_switch_allowed") is True,
        "candidate_ready": bool(
            state.get("candidate_slot")
            and state.get("candidate_managed_alive") is True
            and state.get("candidate_runtime_api_ready") is True
        ),
        "new_is_candidate": candidate_pid > 0 and new_pid == candidate_pid,
        "old_is_managed": managed_pid > 0 and managed_pid in existing_pids,
        "candidate_instance_matches": bool(
            not candidate_instance or (new_instance and new_instance == candidate_instance)
        ),
        "managed_instance_matches": bool(
            not managed_instance or managed_instance in existing_instances
        ),
    }
    allowed = all(checks.values())
    failed = [name for name, ok in checks.items() if not ok]
    return {
        "allowed": allowed,
        "reason": "verified_warm_switch" if allowed else f"handoff_unverified:{','.join(failed)}",
        "managed_pid": managed_pid or None,
        "candidate_pid": candidate_pid or None,
        "new_pid": new_pid or None,
    }


def _realtime_same_owner_reconnect(
    *,
    new_client: dict[str, Any],
    existing_clients: list[dict[str, Any]],
) -> bool:
    new_pid = int(new_client.get("pid") or 0)
    if new_pid <= 0 or len(existing_clients) != 1:
        return False
    existing = existing_clients[0]
    if int(existing.get("pid") or 0) != new_pid:
        return False
    new_instance = str(new_client.get("runtime_instance_id") or "").strip() or None
    existing_instance = str(existing.get("runtime_instance_id") or "").strip() or None
    return not (new_instance and existing_instance and new_instance != existing_instance)


def _compact_lifecycle_fields(payload: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: payload[field] for field in fields if field in payload}


def _sidecar_lifecycle_semantic_fingerprint(payload: dict[str, Any]) -> str:
    semantic = json.loads(json.dumps(payload, ensure_ascii=False))
    semantic.pop("reported_at", None)
    semantic.pop("source_epoch", None)
    semantic.pop("revision", None)
    supervisor = semantic.get("supervisor") if isinstance(semantic.get("supervisor"), dict) else {}
    supervisor.pop("observed_at", None)
    transport = semantic.get("transport") if isinstance(semantic.get("transport"), dict) else {}
    rtc = transport.get("rtc_peer") if isinstance(transport.get("rtc_peer"), dict) else {}
    rtc.pop("observed_at", None)
    raw = json.dumps(semantic, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _rtc_companion_contract() -> dict[str, Any] | None:
    if str(os.getenv("ADAOS_REALTIME_RTC_OWNER") or "").strip().lower() != "sidecar":
        return None
    profile = "adaos.realtime.rtc.events-bridge.v1"
    unavailable = {
        "schema": profile, "owner": "sidecar", "ready": False, "epoch": None,
        "capabilities": {"events": True, "sync": False, "media": False},
    }
    generation = str(os.getenv("ADAOS_REALTIME_LAUNCH_GENERATION") or "")
    if not generation:
        return unavailable
    try:
        path = current_base_dir() / "state" / "realtime" / "rtc-peer.json"
        with path.open("rb") as handle:
            raw = handle.read(16 * 1024 + 1)
        if len(raw) > 16 * 1024:
            return unavailable
        record = json.loads(raw)
        if (
            record.get("schema") != profile or record.get("owner") != "sidecar"
            or record.get("launch_generation") != generation
            or record.get("ready") is not True
            or not isinstance(record.get("observed_at"), (float, int))
            or not -1 <= time.time() - record["observed_at"] <= 5
            or not isinstance(record.get("epoch"), str) or not record["epoch"]
        ):
            return unavailable
        return {
            **unavailable, "ready": True,
            **_compact_lifecycle_fields(record, ("epoch", "observed_at", "active_peer_total", "attached_events_total")),
        }
    except (OSError, ValueError, AttributeError):
        return unavailable


def _root_route_companion_contract() -> dict[str, Any] | None:
    if str(os.getenv("ADAOS_REALTIME_ROOT_ROUTE_V1") or "") != "1":
        return None
    schema = "adaos.realtime.root-route.v1"
    unavailable = {"schema": schema, "owner": "sidecar", "ready": False, "epoch": None}
    generation = str(os.getenv("ADAOS_REALTIME_LAUNCH_GENERATION") or "")
    if not generation:
        return unavailable
    try:
        path = current_base_dir() / "state" / "realtime" / "root-route.json"
        with path.open("rb") as handle:
            data = handle.read(16 * 1024 + 1)
        if len(data) > 16 * 1024:
            return unavailable
        record = json.loads(data)
        if (
            record.get("schema") != schema or record.get("owner") != "sidecar"
            or record.get("launch_generation") != generation or record.get("ready") is not True
            or not isinstance(record.get("observed_at"), (int, float))
            or not -1 <= time.time() - record["observed_at"] <= 5
            or not isinstance(record.get("epoch"), str) or not record["epoch"]
        ):
            return unavailable
        return {**unavailable, "ready": True, **_compact_lifecycle_fields(
            record, ("epoch", "active_session_total", "observed_at"),
        )}
    except (OSError, ValueError, AttributeError):
        return unavailable


def build_sidecar_lifecycle_report(
    *,
    base_dir: Path,
    transport_snapshot: dict[str, Any],
    runtime_listener_ready: bool,
    source_epoch: str,
    revision: int,
    reported_at: float | None = None,
    runtime_listener_unavailable_for_s: float = 0.0,
    runtime_crash_grace_s: float = 6.0,
    shutdown_kind: str | None = None,
    shutdown_reason: str | None = None,
    runtime_state: dict[str, Any] | None = None,
    supervisor_enabled: bool | None = None,
) -> dict[str, Any]:
    now = time.time() if reported_at is None else float(reported_at)
    state_dir = Path(base_dir).resolve() / "state"
    runtime = (
        dict(runtime_state)
        if isinstance(runtime_state, dict)
        else _read_lifecycle_state(state_dir / "supervisor" / "runtime.json")
    )
    use_supervisor_state = supervisor_enabled is not False
    attempt = (
        _read_lifecycle_state(state_dir / "supervisor" / "update_attempt.json")
        if use_supervisor_state
        else {}
    )
    status = (
        _read_lifecycle_state(state_dir / "core_update" / "status.json")
        if use_supervisor_state
        else {
            "state": "idle",
            "phase": "",
            "message": "supervisor disabled",
            "reason": "supervisor_disabled",
            "updated_at": now,
        }
    )
    compact_runtime = _compact_lifecycle_fields(runtime, _LIFECYCLE_RUNTIME_FIELDS)
    desired_running = compact_runtime.get("desired_running") is not False
    managed_alive = compact_runtime.get("managed_alive") is not False
    runtime_was_ready = bool(
        compact_runtime.get("runtime_api_ready") is True
        or str(compact_runtime.get("runtime_state") or "").strip().lower() == "ready"
    )
    update_state = str(status.get("state") or attempt.get("state") or "").strip().lower()
    update_active = update_state not in {"", "idle", "succeeded", "success", "failed", "cancelled", "canceled"}
    stopping = compact_runtime.get("stopping") is True or not desired_running
    listener_unavailable_for_s = max(0.0, float(runtime_listener_unavailable_for_s or 0.0))
    crash_grace_s = max(2.0, float(runtime_crash_grace_s or 6.0))
    listener_proves_runtime_crash = bool(
        not runtime_listener_ready
        and desired_running
        and managed_alive
        and runtime_was_ready
        and not stopping
        and not update_active
        and listener_unavailable_for_s >= crash_grace_s
    )
    if listener_proves_runtime_crash:
        managed_alive = False
        compact_runtime["managed_alive"] = False
        compact_runtime["runtime_state"] = "crashed"
        compact_runtime["listener_evidence"] = "unreachable_after_grace"
    listener_ready = bool(runtime_listener_ready and desired_running and managed_alive)
    compact_runtime["listener_running"] = listener_ready
    if not listener_ready:
        compact_runtime["runtime_api_ready"] = False
        if listener_proves_runtime_crash:
            compact_runtime["runtime_state"] = "crashed"
        elif not desired_running or not managed_alive:
            compact_runtime["runtime_state"] = "stopped"
        elif str(compact_runtime.get("runtime_state") or "").strip().lower() == "ready":
            compact_runtime["runtime_state"] = "unavailable"

    preparation = None
    if use_supervisor_state and managed_alive and not stopping and not shutdown_kind:
        from adaos.services.runtime_boot_progress import read_active_runtime_preparation

        preparation = read_active_runtime_preparation(state_dir, runtime)

    active_session = bool(transport_snapshot.get("active_session"))
    remote_connected = isinstance(transport_snapshot.get("remote_connected_ago_s"), (int, float))
    transport_error = str(transport_snapshot.get("last_error") or "").strip() or None
    transport_classification = classify_realtime_sidecar_transport(
        transport_snapshot,
        diag_fresh=True,
    )
    transport_ready = transport_classification.get("transport_ready") is True
    transport_state = "ready" if transport_ready else (
        "degraded"
        if active_session or bool(transport_snapshot.get("remote_connect_retrying"))
        else "offline"
    )

    payload = {
        "schema": "adaos.hub.lifecycle.sidecar.v1",
        "source": "realtime_sidecar",
        "source_epoch": str(source_epoch),
        "revision": int(revision),
        "reported_at": now,
        "supervisor": {
            "observed_at": now,
            "status": _compact_lifecycle_fields(status, _LIFECYCLE_UPDATE_FIELDS),
            "attempt": _compact_lifecycle_fields(attempt, _LIFECYCLE_ATTEMPT_FIELDS),
            "runtime": compact_runtime,
            **({"preparation": preparation} if preparation is not None else {}),
        },
        "transport": {
            "owner": "sidecar",
            "state": transport_state,
            "ready": transport_ready,
            "listener_ready": bool(transport_snapshot.get("listen")),
            "active_session": active_session,
            "remote_connected": remote_connected,
            "remote_connect_retrying": bool(transport_snapshot.get("remote_connect_retrying")),
            "remote_connect_failure_streak": int(
                transport_snapshot.get("remote_connect_failure_streak") or 0
            ),
            "remote_connect_backoff_remaining_s": transport_snapshot.get(
                "remote_connect_backoff_remaining_s"
            ),
            "last_error": transport_error,
            "session_id": str(transport_snapshot.get("session_id") or "").strip() or None,
            "status_reason": transport_classification.get("status_reason"),
            "client_nats_pings_outstanding": int(
                transport_snapshot.get("client_nats_pings_outstanding") or 0
            ),
            "client_nats_oldest_ping_ago_s": transport_snapshot.get(
                "client_nats_oldest_ping_ago_s"
            ),
        },
    }
    rtc = transport_snapshot.get("rtc_peer_contract")
    if isinstance(rtc, dict):
        # The report is mTLS-authenticated; retain the independent peer
        # owner/epoch without exposing SDP or the IPC credential.
        payload["transport"]["rtc_peer"] = rtc
    root_route = transport_snapshot.get("root_route_contract")
    if isinstance(root_route, dict):
        payload["transport"]["root_route_epoch"] = root_route.get("epoch") if root_route.get("ready") is True else None
    normalized_shutdown_kind = str(shutdown_kind or "").strip().lower()
    if normalized_shutdown_kind:
        payload["shutdown"] = {
            "kind": normalized_shutdown_kind,
            "reason": str(shutdown_reason or "service_stop").strip() or "service_stop",
            "observed_at": now,
        }
    return payload


def classify_realtime_sidecar_transport(
    record: dict[str, Any] | None,
    *,
    diag_fresh: bool,
) -> dict[str, Any]:
    """Classify live transport state from one sidecar diagnostics record.

    ``remote_connected_ago_s`` is historical evidence and keeps increasing
    after a relay closes. Readiness therefore also requires an active session.
    This shared classifier keeps runtime and supervisor status consistent.
    """

    item = record if isinstance(record, dict) else {}
    active_session = bool(item.get("active_session")) or int(item.get("active_session_total") or 0) > 0
    remote_connected = isinstance(item.get("remote_connected_ago_s"), (int, float))
    retrying = bool(item.get("remote_connect_retrying"))
    last_error = str(item.get("last_error") or "").strip() or None
    client_pings_outstanding = int(item.get("client_nats_pings_outstanding") or 0)
    oldest_client_ping_ago_s = item.get("client_nats_oldest_ping_ago_s")
    client_ping_stale = bool(
        client_pings_outstanding > 0
        and isinstance(oldest_client_ping_ago_s, (int, float))
        and float(oldest_client_ping_ago_s) >= _realtime_client_ping_stale_s()
    )

    if not item:
        return {
            "status": "unknown",
            "summary": "sidecar diagnostics do not show an active session",
            "session_state": "starting",
            "status_reason": "sidecar diagnostics do not show an active session yet",
            "remote_session_state": "unknown",
            "transport_ready": False,
            "active_session": False,
        }
    if not diag_fresh:
        return {
            "status": "degraded",
            "summary": "sidecar diagnostics are stale",
            "session_state": "stale_diag",
            "status_reason": "sidecar diagnostics are stale",
            "remote_session_state": "stale",
            "transport_ready": False,
            "active_session": active_session,
        }
    if last_error:
        return {
            "status": "degraded",
            "summary": f"sidecar reports transport error: {last_error}",
            "session_state": "remote_connect_failed",
            "status_reason": last_error,
            "remote_session_state": "down",
            "transport_ready": False,
            "active_session": active_session,
        }
    if client_ping_stale:
        return {
            "status": "degraded",
            "summary": "sidecar remote session is not completing NATS protocol roundtrips",
            "session_state": "remote_unresponsive",
            "status_reason": (
                f"oldest of {client_pings_outstanding} NATS PING request(s) has waited "
                f"{float(oldest_client_ping_ago_s):.1f}s for PONG"
            ),
            "remote_session_state": "unresponsive",
            "transport_ready": False,
            "active_session": active_session,
        }
    if active_session and remote_connected:
        return {
            "status": "ready",
            "summary": "sidecar remote session is connected",
            "session_state": "remote_ready",
            "status_reason": "remote session is connected",
            "remote_session_state": "ready",
            "transport_ready": True,
            "active_session": True,
        }
    if active_session or retrying:
        return {
            "status": "degraded",
            "summary": "sidecar transport is reconnecting",
            "session_state": "remote_connecting",
            "status_reason": "sidecar relay session has not established a live remote transport yet",
            "remote_session_state": "reconnecting",
            "transport_ready": False,
            "active_session": active_session,
        }
    return {
        "status": "degraded",
        "summary": "sidecar local listener is active but remote session is not connected",
        "session_state": "local_only",
        "status_reason": "local listener is active but remote session is not connected",
        "remote_session_state": "down",
        "transport_ready": False,
        "active_session": False,
    }


def _sidecar_lifecycle_report_target() -> tuple[str, Path | None, Path, Path] | None:
    try:
        from adaos.services.node_config import load_config

        conf = load_config()
        if str(getattr(conf, "role", "") or "").strip().lower() != "hub":
            return None
        base_url = str(getattr(getattr(conf, "root_settings", None), "base_url", "") or "").strip().rstrip("/")
        cert_path = Path(conf.hub_cert_path()).resolve()
        key_path = Path(conf.hub_key_path()).resolve()
        ca_path = Path(conf.ca_cert_path()).resolve()
    except Exception:
        return None
    if not base_url or not cert_path.is_file() or not key_path.is_file():
        return None
    return base_url, (ca_path if ca_path.is_file() else None), cert_path, key_path


def _sidecar_lifecycle_ssl_context(ca_path: Path | None) -> ssl.SSLContext:
    mode = str(os.getenv("ADAOS_ROOT_CA_MODE") or "append").strip().lower()
    if ca_path is not None and mode != "append":
        return ssl.create_default_context(cafile=str(ca_path))
    context = ssl.create_default_context()
    if ca_path is not None:
        # The AdaOS CA authenticates the mTLS peer, while the public Root
        # certificate normally chains to a system trust root. Keep both sets.
        context.load_verify_locations(cafile=str(ca_path))
    return context


def _post_sidecar_lifecycle_report(payload: dict[str, Any]) -> None:
    target = _sidecar_lifecycle_report_target()
    if target is None:
        raise RuntimeError("hub lifecycle mTLS target is unavailable")
    base_url, ca_path, cert_path, key_path = target
    context = _sidecar_lifecycle_ssl_context(ca_path)
    context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = UrlRequest(
        base_url + "/v1/hub/lifecycle/report",
        data=body,
        method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    try:
        timeout_s = max(0.5, float(os.getenv("ADAOS_SIDECAR_LIFECYCLE_REPORT_TIMEOUT_S", "5") or "5"))
    except Exception:
        timeout_s = 5.0
    with urlopen(request, timeout=timeout_s, context=context) as response:
        status = int(getattr(response, "status", 0) or 0)
        if status < 200 or status >= 300:
            raise RuntimeError(f"root lifecycle report returned HTTP {status}")
        response.read()


class RealtimeSidecarServer:
    def __init__(self, *, host: str, port: int, control_port: int | None = None) -> None:
        self._host = str(host or "127.0.0.1")
        self._port = int(port)
        self._control_port = int(control_port) if control_port is not None else realtime_sidecar_control_port()
        self._server: asyncio.AbstractServer | None = None
        self._control_server: asyncio.AbstractServer | None = None
        self._route_servers: dict[str, Any] = {}
        self._media_server: asyncio.AbstractServer | None = None
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._diag_task: asyncio.Task[Any] | None = None
        self._lifecycle_task: asyncio.Task[Any] | None = None
        self._lifecycle_source_epoch = str(uuid.uuid4())
        self._lifecycle_revision = 0
        self._lifecycle_fingerprint: str | None = None
        self._lifecycle_report_status: dict[str, Any] = {}
        self._local_runtime_binding_status: dict[str, Any] = {}
        self._local_route_endpoint: tuple[str, int] | None = None
        self._stopped = asyncio.Event()
        self._shutdown_requested = asyncio.Event()
        self._stats = _RelayStats()
        self._pending_ping_sources: deque[tuple[str, float]] = deque()
        self._active_client_identities: dict[asyncio.Task[Any], dict[str, Any]] = {}
        self._active_remote_transports: dict[asyncio.Task[Any], Any] = {}
        self._client_admission_lock = asyncio.Lock()
        self._remote_connect_gate = asyncio.Lock()
        self._remote_retry_delay_s = _realtime_remote_connect_retry_initial_s()
        self._remote_retry_not_before = 0.0
        self._remote_retry_failure_streak = 0
        _reset_route_tunnel_runtime_state()
        _reset_media_proxy_runtime_state()

    def _begin_session_stats(self, *, session_id: str, client_identity: dict[str, Any]) -> None:
        previous = self._stats
        self._stats = _RelayStats(
            session_id=session_id,
            local_client_pid=int(client_identity.get("pid") or 0) or None,
            runtime_instance_id=str(client_identity.get("runtime_instance_id") or "").strip() or None,
            transition_role=str(client_identity.get("transition_role") or "").strip().lower() or None,
            local_connected_at=time.monotonic(),
            active_session=True,
            local_client_total=int(previous.local_client_total or 0),
            session_open_total=int(previous.session_open_total or 0),
            session_close_total=int(previous.session_close_total or 0),
            remote_connect_total=int(previous.remote_connect_total or 0),
            remote_connect_fail_total=int(previous.remote_connect_fail_total or 0),
            remote_connect_retry_total=int(previous.remote_connect_retry_total or 0),
            remote_quarantine_total=int(previous.remote_quarantine_total or 0),
            superseded_total=int(previous.superseded_total or 0),
            overlap_admitted_total=int(previous.overlap_admitted_total or 0),
            overlap_rejected_total=int(previous.overlap_rejected_total or 0),
            overlap_cleanup_wait_total=int(previous.overlap_cleanup_wait_total or 0),
            same_owner_reconnect_total=int(previous.same_owner_reconnect_total or 0),
            same_owner_reconnect_rejected_total=int(
                previous.same_owner_reconnect_rejected_total or 0
            ),
            last_overlap_allowed=previous.last_overlap_allowed,
            last_overlap_reason=previous.last_overlap_reason,
            last_overlap_at=previous.last_overlap_at,
            last_session_open_at=time.monotonic(),
            last_session_close_at=previous.last_session_close_at,
            last_remote_connect_error=previous.last_remote_connect_error,
            last_remote_connect_error_at=previous.last_remote_connect_error_at,
            last_remote_disconnect_at=previous.last_remote_disconnect_at,
        )

    def _session_is_current(self, session_id: str) -> bool:
        return self._stats.session_id == session_id

    def _log(self, msg: str) -> None:
        try:
            print(redact_log_text(f"[adaos-realtime] ts={time.time():.3f} pid={os.getpid()} {msg}"), flush=True)
        except Exception:
            pass

    @property
    def listen_host(self) -> str:
        return self._host

    @property
    def listen_port(self) -> int:
        try:
            if self._server is not None and getattr(self._server, "sockets", None):
                sock = self._server.sockets[0]
                return int(sock.getsockname()[1])
        except Exception:
            pass
        return int(self._port)

    @property
    def control_port(self) -> int:
        try:
            if self._control_server is not None and getattr(self._control_server, "sockets", None):
                sock = self._control_server.sockets[0]
                return int(sock.getsockname()[1])
        except Exception:
            pass
        return int(self._control_port)

    def _diag_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()

        def _ago(value: float | None) -> float | None:
            if not isinstance(value, (int, float)):
                return None
            return round(now - float(value), 3)

        return {
            "ts": round(time.time(), 3),
            "pid": os.getpid(),
            "transport_epoch": self._lifecycle_source_epoch,
            "launch_generation": os.getenv("ADAOS_REALTIME_LAUNCH_GENERATION") or "",
            "runtime_binding": self._local_runtime_binding_status.get("runtime_binding"),
            "runtime_binding_observation": self._local_runtime_binding_status.get("runtime_binding_observation"),
            "lifecycle_report": {"source_epoch": self._lifecycle_source_epoch, **self._lifecycle_report_status},
            "listen": f"{self._host}:{self._port}",
            "session_id": self._stats.session_id,
            "local_client_pid": self._stats.local_client_pid,
            "runtime_instance_id": self._stats.runtime_instance_id,
            "transition_role": self._stats.transition_role,
            "active_session": self._stats.active_session,
            "active_session_total": len(self._live_session_tasks()),
            "ownership_boundary": "transport_only",
            "enablement_policy": realtime_sidecar_enablement_policy(),
            "route_tunnel_contract": realtime_sidecar_route_tunnel_contract(
                upstream_endpoint=self._local_route_endpoint,
            ),
            "media_proxy_contract": realtime_sidecar_media_proxy_contract(),
            "rtc_peer_contract": _rtc_companion_contract(),
            "root_route_contract": _root_route_companion_contract(),
            "remote_url": self._stats.remote_url,
            "ws_ping_interval_s": self._stats.ws_ping_interval_s,
            "sidecar_nats_ping_interval_s": self._stats.sidecar_nats_ping_interval_s,
            "local_connected_ago_s": _ago(self._stats.local_connected_at),
            "remote_connected_ago_s": _ago(self._stats.remote_connected_at),
            "local_rx_bytes": self._stats.local_rx_bytes,
            "local_tx_bytes": self._stats.local_tx_bytes,
            "remote_rx_bytes": self._stats.remote_rx_bytes,
            "remote_tx_bytes": self._stats.remote_tx_bytes,
            "last_local_rx_ago_s": _ago(self._stats.last_local_rx_at),
            "last_local_tx_ago_s": _ago(self._stats.last_local_tx_at),
            "last_remote_rx_ago_s": _ago(self._stats.last_remote_rx_at),
            "last_remote_tx_ago_s": _ago(self._stats.last_remote_tx_at),
            "local_nats_pings_tx": self._stats.local_nats_pings_tx,
            "local_nats_pongs_tx": self._stats.local_nats_pongs_tx,
            "remote_nats_pings_rx": self._stats.remote_nats_pings_rx,
            "remote_nats_pongs_rx": self._stats.remote_nats_pongs_rx,
            "sidecar_nats_pings_tx": self._stats.sidecar_nats_pings_tx,
            "sidecar_nats_pongs_rx": self._stats.sidecar_nats_pongs_rx,
            "sidecar_nats_pings_outstanding": self._stats.sidecar_nats_pings_outstanding,
            "client_nats_pings_outstanding": self._stats.client_nats_pings_outstanding,
            "client_nats_oldest_ping_ago_s": _ago(self._stats.client_nats_oldest_ping_at),
            "last_error": self._stats.last_error,
            "local_client_total": self._stats.local_client_total,
            "session_open_total": self._stats.session_open_total,
            "session_close_total": self._stats.session_close_total,
            "remote_connect_total": self._stats.remote_connect_total,
            "remote_connect_fail_total": self._stats.remote_connect_fail_total,
            "remote_connect_retry_total": self._stats.remote_connect_retry_total,
            "remote_connect_retrying": self._stats.remote_connect_retrying,
            "remote_connect_retry_delay_s": self._stats.remote_connect_retry_delay_s,
            "remote_connect_failure_streak": self._remote_retry_failure_streak,
            "remote_connect_backoff_remaining_s": round(
                max(0.0, self._remote_retry_not_before - now),
                3,
            ),
            "remote_connect_next_delay_s": round(self._remote_retry_delay_s, 3),
            "remote_quarantine_total": self._stats.remote_quarantine_total,
            "superseded_total": self._stats.superseded_total,
            "overlap_admitted_total": self._stats.overlap_admitted_total,
            "overlap_rejected_total": self._stats.overlap_rejected_total,
            "overlap_cleanup_wait_total": self._stats.overlap_cleanup_wait_total,
            "same_owner_reconnect_total": self._stats.same_owner_reconnect_total,
            "same_owner_reconnect_rejected_total": (
                self._stats.same_owner_reconnect_rejected_total
            ),
            "last_overlap_allowed": self._stats.last_overlap_allowed,
            "last_overlap_reason": self._stats.last_overlap_reason,
            "last_overlap_ago_s": _ago(self._stats.last_overlap_at),
            "last_session_open_ago_s": _ago(self._stats.last_session_open_at),
            "last_session_close_ago_s": _ago(self._stats.last_session_close_at),
            "last_remote_disconnect_ago_s": _ago(self._stats.last_remote_disconnect_at),
            "last_remote_connect_error": self._stats.last_remote_connect_error,
            "last_remote_connect_error_ago_s": _ago(self._stats.last_remote_connect_error_at),
            "loop_policy": type(asyncio.get_event_loop_policy()).__name__,
            "loop": type(asyncio.get_running_loop()).__name__,
        }

    async def _diag_loop(self) -> None:
        try:
            every_s = float(os.getenv("ADAOS_REALTIME_DIAG_EVERY_S", "2") or "2")
        except Exception:
            every_s = 2.0
        if every_s <= 0:
            every_s = 2.0
        path = realtime_sidecar_diag_path()
        while not self._stopped.is_set():
            try:
                await self._refresh_local_runtime_binding()
                snapshot = self._diag_snapshot()
                await asyncio.to_thread(_append_realtime_sidecar_diag, path, snapshot)
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=every_s)
            except asyncio.TimeoutError:
                continue

    async def _refresh_local_runtime_binding(self) -> None:
        """Observe the supervised writer independently of Root reporting.

        Local ingress must not depend on lifecycle-report enablement, Root
        connectivity, or the existence of a NATS client. Never publish a
        binding when the fresh supervisor observation or listener is absent.
        """
        if not env_bool("ADAOS_SUPERVISOR_ENABLED"):
            self._local_runtime_binding_status = {}
            self._local_route_endpoint = await asyncio.to_thread(_read_route_tunnel_upstream_endpoint)
            return
        try:
            runtime = await asyncio.to_thread(_sidecar_runtime_lifecycle_state, probe_readiness=True)
            ready = runtime.get("runtime_api_ready") is True and await self._runtime_listener_ready_for_lifecycle(runtime)
        except Exception:
            self._local_runtime_binding_status = {}
            self._local_route_endpoint = None
            return
        # Replace both fields together; readers during the probe may see the
        # previous observation with its original, non-renewed timestamp.
        self._local_runtime_binding_status = {
            "runtime_binding": runtime.get("runtime_binding") if ready else None,
            "runtime_binding_observation": runtime.get("runtime_binding_observation"),
        }
        binding = self._local_runtime_binding_status["runtime_binding"]
        if isinstance(binding, dict) and binding.get("runtime_host") in {"127.0.0.1", "localhost", "::1"}:
            self._local_route_endpoint = (binding["runtime_host"], binding["runtime_port"])
        else:
            self._local_route_endpoint = _route_tunnel_runtime_endpoint_from_payload(runtime)

    async def _runtime_listener_ready_for_lifecycle(
        self,
        runtime_state: dict[str, Any] | None = None,
    ) -> bool:
        runtime = (
            dict(runtime_state)
            if isinstance(runtime_state, dict)
            else await asyncio.to_thread(_sidecar_runtime_lifecycle_state)
        )
        if runtime.get("desired_running") is False or runtime.get("managed_alive") is False:
            return False
        endpoint = _route_tunnel_runtime_endpoint_from_payload(runtime)
        if endpoint is None:
            return False
        writer: asyncio.StreamWriter | None = None
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(endpoint[0], endpoint[1]),
                timeout=0.25,
            )
            return True
        except Exception:
            return False
        finally:
            if writer is not None:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

    async def _lifecycle_report_loop(self) -> None:
        try:
            from adaos.services.node_config import load_config

            config = await asyncio.to_thread(load_config)
            node_role = str(getattr(config, "role", "") or "").strip().lower()
        except Exception:
            node_role = ""
        if node_role and node_role != "hub":
            return
        try:
            scan_s = max(0.5, float(os.getenv("ADAOS_SIDECAR_LIFECYCLE_SCAN_S", "2") or "2"))
        except Exception:
            scan_s = 2.0
        try:
            heartbeat_s = max(5.0, float(os.getenv("ADAOS_SIDECAR_LIFECYCLE_HEARTBEAT_S", "15") or "15"))
        except Exception:
            heartbeat_s = 15.0
        try:
            runtime_crash_grace_s = max(
                2.0,
                float(os.getenv("ADAOS_SIDECAR_RUNTIME_CRASH_GRACE_S", "6") or "6"),
            )
        except Exception:
            runtime_crash_grace_s = 6.0
        last_success_at = 0.0
        next_attempt_at = 0.0
        failure_total = 0
        last_error = ""
        runtime_listener_missing_since: float | None = None
        last_runtime_ready_at: float | None = None
        while not self._stopped.is_set():
            now = time.time()
            supervisor_enabled = env_bool("ADAOS_SUPERVISOR_ENABLED")
            runtime_state = await asyncio.to_thread(_sidecar_runtime_lifecycle_state, probe_readiness=True)
            if not supervisor_enabled:
                runtime_state, last_runtime_ready_at = _unmanaged_readiness_observation(
                    runtime_state, last_runtime_ready_at, now=time.monotonic(),
                )
            runtime_listener_ready = await self._runtime_listener_ready_for_lifecycle(runtime_state)
            runtime_binding = runtime_state.get("runtime_binding") if runtime_listener_ready else None
            self._lifecycle_report_status.update(
                observed_at=time.time(),
                runtime_binding=runtime_binding,
                runtime_binding_observation=runtime_state.get("runtime_binding_observation"),
                runtime_api_ready=runtime_state.get("runtime_api_ready") is True,
                runtime_listener_ready=runtime_listener_ready,
                readiness_probe_status=runtime_state.get("readiness_probe_status"),
                readiness_grace_active=runtime_state.get("readiness_grace_active") is True,
            )
            if runtime_listener_ready:
                runtime_listener_missing_since = None
            elif runtime_listener_missing_since is None:
                runtime_listener_missing_since = now
            runtime_listener_unavailable_for_s = (
                max(0.0, now - runtime_listener_missing_since)
                if runtime_listener_missing_since is not None
                else 0.0
            )
            payload = await asyncio.to_thread(
                build_sidecar_lifecycle_report,
                base_dir=current_base_dir(),
                transport_snapshot=self._diag_snapshot(),
                runtime_listener_ready=runtime_listener_ready,
                source_epoch=self._lifecycle_source_epoch,
                revision=self._lifecycle_revision,
                reported_at=now,
                runtime_listener_unavailable_for_s=runtime_listener_unavailable_for_s,
                runtime_crash_grace_s=runtime_crash_grace_s,
                runtime_state=runtime_state,
                supervisor_enabled=supervisor_enabled,
            )
            fingerprint = _sidecar_lifecycle_semantic_fingerprint(payload)
            changed = fingerprint != self._lifecycle_fingerprint
            if changed:
                self._lifecycle_revision += 1
                self._lifecycle_fingerprint = fingerprint
                payload["revision"] = self._lifecycle_revision
            should_report = changed or (now - last_success_at) >= heartbeat_s
            if should_report and now >= next_attempt_at:
                self._lifecycle_report_status.update(last_attempt_at=time.time(), revision=payload["revision"])
                try:
                    await asyncio.to_thread(_post_sidecar_lifecycle_report, payload)
                except Exception as exc:
                    failure_total += 1
                    error = f"{type(exc).__name__}: {exc}"
                    delay_s = min(60.0, max(2.0, float(2 ** min(5, failure_total - 1))))
                    next_attempt_at = time.time() + delay_s
                    if failure_total == 1 or error != last_error:
                        self._log(f"lifecycle report deferred retry_s={delay_s:.1f} err={error}")
                    last_error = error
                    self._lifecycle_report_status.update(
                        consecutive_failure_total=failure_total, last_error=redact_log_text(error),
                    )
                else:
                    if failure_total > 0:
                        self._log(f"lifecycle report recovered after failures={failure_total}")
                    failure_total = 0
                    last_error = ""
                    next_attempt_at = 0.0
                    last_success_at = time.time()
                    self._lifecycle_report_status.update(
                        last_success_at=last_success_at, consecutive_failure_total=0, last_error=None,
                    )
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=scan_s)
            except asyncio.TimeoutError:
                continue

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, self._host, self._port)
        try:
            self._control_server = await asyncio.start_server(
                self._handle_control_client,
                self._host,
                self._control_port,
            )
            self._log(f"control ready listen=http://{self._host}:{self.control_port}")
        except Exception as exc:
            self._control_server = None
            self._log(
                f"control bind failed listen={self._host}:{self._control_port} "
                f"err={type(exc).__name__}: {exc}"
            )
        await self._start_route_tunnel_listeners()
        await self._start_media_proxy_listener()
        self._diag_task = asyncio.create_task(self._diag_loop(), name="adaos-realtime-diag")
        lifecycle_enabled = _truthy(os.getenv("ADAOS_SIDECAR_LIFECYCLE_REPORT_ENABLE"), default=True)
        is_managed_child = _truthy(os.getenv("ADAOS_REALTIME_CHILD"), default=False)
        if lifecycle_enabled and is_managed_child:
            self._lifecycle_task = asyncio.create_task(
                self._lifecycle_report_loop(),
                name="adaos-realtime-lifecycle-report",
            )
        self._log(
            f"serve start listen=nats://{self.listen_host}:{self.listen_port} remote_candidates={resolve_realtime_remote_candidates()} "
            f"loop={type(asyncio.get_running_loop()).__name__} log={realtime_sidecar_log_path()} diag={realtime_sidecar_diag_path()}"
        )

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        assert self._server is not None
        async with self._server:
            serve_task = asyncio.create_task(
                self._server.serve_forever(),
                name="adaos-realtime-nats-listener",
            )
            shutdown_task = asyncio.create_task(
                self._shutdown_requested.wait(),
                name="adaos-realtime-control-shutdown",
            )
            try:
                done, _pending = await asyncio.wait(
                    (serve_task, shutdown_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if shutdown_task in done and not serve_task.done():
                    serve_task.cancel()
                await serve_task
            except asyncio.CancelledError:
                pass
            finally:
                if not shutdown_task.done():
                    shutdown_task.cancel()
                    with contextlib.suppress(BaseException):
                        await shutdown_task

    @property
    def shutdown_requested(self) -> bool:
        return self._shutdown_requested.is_set()

    async def _handle_control_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        shutdown_accepted = False
        try:
            request = await asyncio.wait_for(reader.read(4096), timeout=2.0)
            request_line = request.split(b"\r\n", 1)[0]
            shutdown_accepted = request_line == b"POST /shutdown HTTP/1.1"
            readiness_requested = request_line == b"GET /ready HTTP/1.1"
            ready = bool(
                readiness_requested
                and self._server is not None
                and self._server.is_serving()
                and not self._stopped.is_set()
            )
            if readiness_requested:
                body = json.dumps(
                    {
                        "schema": "adaos.realtime_sidecar.control.v1",
                        "ready": ready,
                        "listen_host": self.listen_host,
                        "listen_port": self.listen_port,
                    },
                    ensure_ascii=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                status = b"200 OK" if ready else b"503 Service Unavailable"
                content_type = b"Content-Type: application/json\r\n"
            else:
                body = b""
                status = b"202 Accepted" if shutdown_accepted else b"404 Not Found"
                content_type = b""
            writer.write(
                b"HTTP/1.1 "
                + status
                + b"\r\nConnection: close\r\n"
                + content_type
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        if shutdown_accepted:
            self._log("graceful shutdown requested through local control endpoint")
            self._shutdown_requested.set()

    async def close(self, *, planned_shutdown: bool = False) -> None:
        lifecycle_reporting = self._lifecycle_task is not None
        if self._lifecycle_task is not None and not self._lifecycle_task.done():
            self._lifecycle_task.cancel()
            with contextlib.suppress(BaseException):
                await self._lifecycle_task
        self._lifecycle_task = None
        if planned_shutdown and lifecycle_reporting:
            try:
                runtime_state = await asyncio.to_thread(_sidecar_runtime_lifecycle_state)
                payload = await asyncio.to_thread(
                    build_sidecar_lifecycle_report,
                    base_dir=current_base_dir(),
                    transport_snapshot=self._diag_snapshot(),
                    runtime_listener_ready=False,
                    source_epoch=self._lifecycle_source_epoch,
                    revision=self._lifecycle_revision + 1,
                    shutdown_kind="planned",
                    shutdown_reason="service_stop",
                    runtime_state=runtime_state,
                    supervisor_enabled=env_bool("ADAOS_SUPERVISOR_ENABLED"),
                )
                await asyncio.wait_for(
                    asyncio.to_thread(_post_sidecar_lifecycle_report, payload),
                    timeout=6.0,
                )
                self._log("planned shutdown lifecycle report delivered")
            except Exception as exc:
                self._log(
                    "planned shutdown lifecycle report deferred "
                    f"err={type(exc).__name__}: {exc}"
                )
        self._stopped.set()
        active_tasks = self._live_session_tasks()
        for task in active_tasks:
            task.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        self._active_tasks.clear()
        if self._control_server is not None:
            self._control_server.close()
            with contextlib.suppress(BaseException):
                await self._control_server.wait_closed()
            self._control_server = None
        for server in list(self._route_servers.values()):
            server.close()
        for server in list(self._route_servers.values()):
            with contextlib.suppress(BaseException):
                await server.wait_closed()
        self._route_servers.clear()
        _reset_route_tunnel_runtime_state()
        if self._media_server is not None:
            self._media_server.close()
            with contextlib.suppress(BaseException):
                await self._media_server.wait_closed()
            self._media_server = None
        _reset_media_proxy_runtime_state()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(BaseException):
                await self._server.wait_closed()
        if self._diag_task is not None and not self._diag_task.done():
            self._diag_task.cancel()
            with contextlib.suppress(BaseException):
                await self._diag_task
    async def _start_route_tunnel_listeners(self) -> None:
        listeners = realtime_sidecar_route_tunnel_listeners()
        for kind, listener in listeners.items():
            if not isinstance(listener, dict):
                continue
            if not bool(listener.get("enabled")):
                continue
            if not bool(listener.get("upstream_configured")):
                self._log(f"{kind} proxy skipped because runtime upstream is not configured")
                continue
            host = str(listener.get("listener_host") or "127.0.0.1").strip() or "127.0.0.1"
            port = int(listener.get("listener_port") or 0)
            if port <= 0:
                continue
            try:
                server = await self._serve_route_tunnel_websocket(kind=kind, host=host, port=port)
            except Exception as exc:
                self._log(f"{kind} proxy bind failed listen={host}:{port} err={type(exc).__name__}: {exc}")
                continue
            self._route_servers[kind] = server
            _set_route_tunnel_runtime_state(
                kind,
                listener_ready=True,
                listener_host=host,
                listener_port=port,
            )
            self._log(
                f"{kind} proxy ready listen={listener.get('listener_url')} upstream={listener.get('upstream_url')}"
            )

    async def _start_media_proxy_listener(self) -> None:
        contract = realtime_sidecar_media_proxy_contract()
        if not bool(_media_proxy_enabled()):
            return
        listener = contract.get("listener") if isinstance(contract.get("listener"), dict) else {}
        host = str(listener.get("host") or "127.0.0.1").strip() or "127.0.0.1"
        port = int(listener.get("port") or 0)
        if port <= 0:
            return
        try:
            self._media_server = await asyncio.start_server(self._handle_media_proxy_http, host, port)
        except Exception as exc:
            details = f"{type(exc).__name__}: {exc}"
            _set_media_proxy_runtime_state(last_error=details, listener_ready=False)
            self._log(f"media proxy bind failed listen={host}:{port} err={details}")
            return
        _set_media_proxy_runtime_state(
            listener_ready=True,
            listener_host=host,
            listener_port=port,
            listener_url=_media_proxy_listener_url(host=host, port=port),
            public_bases=_media_proxy_public_bases(host=host, port=port),
            last_error=None,
        )
        self._log(
            f"media proxy ready listen={_media_proxy_listener_url(host=host, port=port)} "
            f"public_bases={_media_proxy_public_bases(host=host, port=port)}"
        )

    async def _read_media_proxy_request(self, reader: asyncio.StreamReader) -> bytes:
        limit = 16384
        try:
            limit = max(1024, int(os.getenv("ADAOS_REALTIME_MEDIA_PROXY_HEADER_LIMIT", "16384") or "16384"))
        except Exception:
            limit = 16384
        data = bytearray()
        deadline_s = 5.0
        try:
            deadline_s = max(0.5, float(os.getenv("ADAOS_REALTIME_MEDIA_PROXY_HEADER_TIMEOUT_S", "5") or "5"))
        except Exception:
            deadline_s = 5.0
        end_at = time.monotonic() + deadline_s
        while b"\r\n\r\n" not in data:
            remaining = end_at - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("request_header_timeout")
            chunk = await asyncio.wait_for(reader.read(1024), timeout=remaining)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError("request_header_too_large")
        return bytes(data)

    async def _media_proxy_response(
        self,
        writer: asyncio.StreamWriter,
        *,
        status: int,
        reason: str,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        method: str = "GET",
    ) -> None:
        header_map = {
            "Connection": "close",
            "X-AdaOS-Route": "realtime-sidecar-media-proxy",
            "Content-Length": str(len(body)),
            "Content-Type": "text/plain; charset=utf-8",
            **(headers or {}),
        }
        writer.write(f"HTTP/1.1 {int(status)} {reason}\r\n".encode("ascii", errors="replace"))
        for key, value in header_map.items():
            writer.write(f"{key}: {value}\r\n".encode("latin-1", errors="replace"))
        writer.write(b"\r\n")
        if method.upper() != "HEAD" and body:
            writer.write(body)
        await writer.drain()

    def _media_proxy_parse_range(self, raw: str | None, *, size: int) -> tuple[int, int] | None:
        value = str(raw or "").strip().lower()
        if not value:
            return None
        if not value.startswith("bytes=") or "," in value:
            raise ValueError("unsupported_range")
        spec = value[6:].strip()
        if "-" not in spec:
            raise ValueError("invalid_range")
        start_raw, end_raw = spec.split("-", 1)
        if start_raw == "":
            suffix = int(end_raw)
            if suffix <= 0:
                raise ValueError("invalid_range")
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(start_raw)
            end = int(end_raw) if end_raw else size - 1
        if size <= 0 or start < 0 or end < start or start >= size:
            raise ValueError("invalid_range")
        return start, min(end, size - 1)

    async def _stream_media_proxy_file(
        self,
        writer: asyncio.StreamWriter,
        *,
        target: Path,
        mime_type: str,
        method: str,
        byte_range: tuple[int, int] | None,
    ) -> None:
        from adaos.services.isolated_media_reader import _IsolatedMediaFileReader

        # A filesystem read (particularly indexed network storage) must
        # never block Root transport, RTC or YWS on the sidecar owner loop.
        reader = await _IsolatedMediaFileReader.open(target, 3.0, 5.0)
        try:
            await self._stream_media_proxy_reader(
                writer, reader=reader, mime_type=mime_type,
                method=method, byte_range=byte_range,
            )
        finally:
            await reader.close()

    async def _stream_media_proxy_reader(
        self,
        writer: asyncio.StreamWriter,
        *,
        reader: Any,
        mime_type: str,
        method: str,
        byte_range: tuple[int, int] | None,
    ) -> None:
        size = int(reader.size)
        start = 0
        end = max(0, size - 1)
        status = 200
        reason = "OK"
        headers: dict[str, str] = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, max-age=3600",
            "Content-Type": mime_type,
        }
        if byte_range is not None:
            start, end = byte_range
            if start >= size or end >= size:
                await self._media_proxy_response(
                    writer, status=416, reason="Range Not Satisfiable",
                    headers={"Content-Range": f"bytes */{size}"},
                    body=b"range_not_satisfiable", method=method,
                )
                return
            status = 206
            reason = "Partial Content"
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        length = max(0, end - start + 1) if size > 0 else 0
        headers["Content-Length"] = str(length)
        writer.write(f"HTTP/1.1 {status} {reason}\r\n".encode("ascii", errors="replace"))
        for key, value in {
            "Connection": "close",
            "X-AdaOS-Route": "realtime-sidecar-media-proxy",
            **headers,
        }.items():
            writer.write(f"{key}: {value}\r\n".encode("latin-1", errors="replace"))
        writer.write(b"\r\n")
        # After a status line is written the only safe failure outcome is an
        # incomplete response/closed connection, never a second HTTP status.
        try:
            if method.upper() == "HEAD" or length <= 0:
                await asyncio.wait_for(writer.drain(), timeout=5.0)
                return
            remaining = length
            reader.seek(start)
            while remaining > 0:
                chunk = await reader.read(min(262144, remaining))
                if not chunk:
                    raise EOFError("media_source_changed")
                remaining -= len(chunk)
                writer.write(chunk)
                await asyncio.wait_for(writer.drain(), timeout=5.0)
        except Exception as exc:
            _set_media_proxy_runtime_state(last_error=f"media_stream_incomplete:{type(exc).__name__}")

    async def _handle_media_proxy_http(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        admitted = False
        try:
            raw = await self._read_media_proxy_request(reader)
            if not raw:
                return
            text = raw.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1", errors="replace")
            lines = text.split("\r\n")
            request_line = lines[0] if lines else ""
            parts = request_line.split()
            if len(parts) < 3:
                await self._media_proxy_response(writer, status=400, reason="Bad Request", body=b"bad_request")
                return
            method = parts[0].upper()
            target_raw = parts[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" not in line:
                    continue
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
            if method not in {"GET", "HEAD"}:
                await self._media_proxy_response(
                    writer,
                    status=405,
                    reason="Method Not Allowed",
                    headers={"Allow": "GET, HEAD"},
                    body=b"method_not_allowed",
                    method=method,
                )
                return
            parsed = urlparse(target_raw)
            query = dict(parse_qsl(parsed.query, keep_blank_values=True))
            if not _media_proxy_token_ok(headers=headers, query=query):
                await self._media_proxy_response(
                    writer,
                    status=401,
                    reason="Unauthorized",
                    body=b"invalid_or_missing_token",
                    method=method,
                )
                return
            active = int(_MEDIA_PROXY_RUNTIME_STATE.get("active_requests") or 0)
            if active >= 16:
                await self._media_proxy_response(
                    writer, status=503, reason="Service Unavailable",
                    body=b"media_session_limit", method=method,
                )
                return
            _set_media_proxy_runtime_state(active_requests=active + 1)
            admitted = True
            path = unquote(str(parsed.path or ""))
            reference_prefixes = (
                "/api/node/media/resources/content/",
                "/media/resources/content/",
            )
            reference_id = ""
            for prefix in reference_prefixes:
                if path.startswith(prefix):
                    reference_id = path[len(prefix):]
                    break
            if reference_id:
                try:
                    from adaos.services.media_core import resolve_media_reference

                    resource = await asyncio.to_thread(resolve_media_reference, reference_id)
                    target = resource.path
                    mime_type = resource.mime_type
                except ValueError:
                    await self._media_proxy_response(
                        writer,
                        status=400,
                        reason="Bad Request",
                        body=b"invalid_media_reference_id",
                        method=method,
                    )
                    return
                except PermissionError:
                    await self._media_proxy_response(
                        writer,
                        status=403,
                        reason="Forbidden",
                        body=b"path_outside_media_reference_root",
                        method=method,
                    )
                    return
                except (FileNotFoundError, NotADirectoryError):
                    await self._media_proxy_response(
                        writer,
                        status=404,
                        reason="Not Found",
                        body=b"media_reference_not_found",
                        method=method,
                    )
                    return
                try:
                    byte_range = self._media_proxy_parse_range(headers.get("range"), size=int((await asyncio.to_thread(target.stat)).st_size))
                except Exception:
                    await self._media_proxy_response(
                        writer,
                        status=416,
                        reason="Range Not Satisfiable",
                        headers={"Content-Range": f"bytes */{int((await asyncio.to_thread(target.stat)).st_size)}"},
                        body=b"range_not_satisfiable",
                        method=method,
                    )
                    return
                await self._stream_media_proxy_file(
                    writer,
                    target=target,
                    mime_type=mime_type,
                    method=method,
                    byte_range=byte_range,
                )
                return

            indexer_prefixes = (
                "/api/node/media-indexer/content/",
                "/media/media-indexer/content/",
            )
            playback_id = ""
            for prefix in indexer_prefixes:
                if path.startswith(prefix):
                    playback_id = path[len(prefix):]
                    break
            if playback_id:
                try:
                    from adaos.services.media_indexer_library import guess_indexer_media_type, resolve_media_indexer_content

                    target, payload = await asyncio.to_thread(resolve_media_indexer_content, playback_id)
                    mime_type = str(payload.get("mime_type") or "") or guess_indexer_media_type(target.name)
                except ValueError:
                    await self._media_proxy_response(
                        writer,
                        status=400,
                        reason="Bad Request",
                        body=b"invalid_playback_id",
                        method=method,
                    )
                    return
                except PermissionError:
                    await self._media_proxy_response(
                        writer,
                        status=403,
                        reason="Forbidden",
                        body=b"path_outside_indexed_directory",
                        method=method,
                    )
                    return
                except FileNotFoundError:
                    await self._media_proxy_response(
                        writer,
                        status=404,
                        reason="Not Found",
                        body=b"media_indexer_item_not_found",
                        method=method,
                    )
                    return
                try:
                    byte_range = self._media_proxy_parse_range(headers.get("range"), size=int((await asyncio.to_thread(target.stat)).st_size))
                except Exception:
                    await self._media_proxy_response(
                        writer,
                        status=416,
                        reason="Range Not Satisfiable",
                        headers={"Content-Range": f"bytes */{int((await asyncio.to_thread(target.stat)).st_size)}"},
                        body=b"range_not_satisfiable",
                        method=method,
                    )
                    return
                await self._stream_media_proxy_file(
                    writer,
                    target=target,
                    mime_type=mime_type,
                    method=method,
                    byte_range=byte_range,
                )
                return

            prefixes = (
                "/api/node/media/files/content/",
                "/media/files/content/",
            )
            filename = ""
            for prefix in prefixes:
                if path.startswith(prefix):
                    filename = path[len(prefix):]
                    break
            if not filename:
                await self._media_proxy_response(writer, status=404, reason="Not Found", body=b"not_found", method=method)
                return
            try:
                target = await asyncio.to_thread(_media_proxy_file_path, filename)
            except ValueError:
                try:
                    from adaos.services.media_indexer_library import guess_indexer_media_type, resolve_media_indexer_content_by_name

                    target, payload = await asyncio.to_thread(resolve_media_indexer_content_by_name, filename)
                    mime_type = str(payload.get("mime_type") or "") or guess_indexer_media_type(target.name)
                except ValueError:
                    await self._media_proxy_response(
                        writer,
                        status=400,
                        reason="Bad Request",
                        body=b"invalid_filename",
                        method=method,
                    )
                    return
                except PermissionError:
                    await self._media_proxy_response(
                        writer,
                        status=403,
                        reason="Forbidden",
                        body=b"path_outside_indexed_directory",
                        method=method,
                    )
                    return
                except FileNotFoundError:
                    await self._media_proxy_response(
                        writer,
                        status=400,
                        reason="Bad Request",
                        body=b"invalid_filename",
                        method=method,
                    )
                    return
            else:
                mime_type = _media_proxy_guess_media_type(target.name)
            if not await asyncio.to_thread(target.is_file):
                try:
                    from adaos.services.media_indexer_library import guess_indexer_media_type, resolve_media_indexer_content_by_name

                    target, payload = await asyncio.to_thread(resolve_media_indexer_content_by_name, filename)
                    mime_type = str(payload.get("mime_type") or "") or guess_indexer_media_type(target.name)
                except ValueError:
                    await self._media_proxy_response(
                        writer,
                        status=400,
                        reason="Bad Request",
                        body=b"invalid_filename",
                        method=method,
                    )
                    return
                except PermissionError:
                    await self._media_proxy_response(
                        writer,
                        status=403,
                        reason="Forbidden",
                        body=b"path_outside_indexed_directory",
                        method=method,
                    )
                    return
                except FileNotFoundError:
                    await self._media_proxy_response(
                        writer,
                        status=404,
                        reason="Not Found",
                        body=b"media_file_not_found",
                        method=method,
                    )
                    return
            try:
                byte_range = self._media_proxy_parse_range(headers.get("range"), size=int((await asyncio.to_thread(target.stat)).st_size))
            except Exception:
                await self._media_proxy_response(
                    writer,
                    status=416,
                    reason="Range Not Satisfiable",
                    headers={"Content-Range": f"bytes */{int((await asyncio.to_thread(target.stat)).st_size)}"},
                    body=b"range_not_satisfiable",
                    method=method,
                )
                return
            await self._stream_media_proxy_file(
                writer,
                target=target,
                mime_type=mime_type,
                method=method,
                byte_range=byte_range,
            )
        except Exception as exc:
            _set_media_proxy_runtime_state(last_error=f"{type(exc).__name__}: {exc}")
            with contextlib.suppress(Exception):
                await self._media_proxy_response(
                    writer,
                    status=500,
                    reason="Internal Server Error",
                    body=b"media_proxy_error",
                )
        finally:
            if admitted:
                _set_media_proxy_runtime_state(
                    active_requests=max(0, int(_MEDIA_PROXY_RUNTIME_STATE.get("active_requests") or 0) - 1),
                )
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _serve_route_tunnel_websocket(self, *, kind: str, host: str, port: int) -> Any:
        import websockets  # type: ignore

        async def _handler(websocket: Any, path: str | None = None) -> None:
            await self._handle_route_tunnel_websocket(kind=kind, websocket=websocket, path=path)

        kwargs = {
            "host": host,
            "port": port,
            "max_size": None,
            "compression": None,
            "ping_interval": None,
            "ping_timeout": None,
        }
        try:
            return await websockets.serve(_handler, **kwargs)
        except TypeError:
            kwargs.pop("ping_timeout", None)
            return await websockets.serve(_handler, **kwargs)

    def _route_tunnel_requested_path(self, *, websocket: Any, path: str | None, default_path: str) -> str:
        request = getattr(websocket, "request", None)
        raw = str(
            getattr(websocket, "path", None)
            or getattr(request, "path", None)
            or path
            or default_path
        ).strip()
        if not raw:
            return default_path
        if raw.startswith("/"):
            return raw
        return "/" + raw.lstrip("/")

    @staticmethod
    def _routed_member_headers(websocket: Any) -> dict[str, str] | None:
        from adaos.services.bootstrap_runtime.route_http_auth import (
            ROUTED_MEMBER_CREDENTIAL_HEADER,
            authenticated_root_loopback_headers,
            local_member_link_headers,
        )
        headers = getattr(getattr(websocket, "request", None), "headers", None)
        if headers is None:
            headers = getattr(websocket, "request_headers", {})
        if headers.get("x-adaos-route") != "root-routed":
            return None
        peer = getattr(websocket, "remote_address", None)
        token = _local_runtime_token()
        if not authenticated_root_loopback_headers(headers, peer[0] if peer else None, token):
            raise ValueError("invalid_member_route")
        authorization = headers.get("authorization", "")
        if not authorization.lower().startswith("bearer "):
            raise ValueError("invalid_member_route")
        return local_member_link_headers({
            ROUTED_MEMBER_CREDENTIAL_HEADER: authorization[7:],
            "x-adaos-route-authenticated": headers.get("x-adaos-route-authenticated"),
            "x-adaos-route-principal": headers.get("x-adaos-route-principal"),
        }, token_local=token)

    async def _connect_route_tunnel_upstream(self, *, target: str,
                                             member_headers: Mapping[str, str] | None = None) -> Any:
        import websockets  # type: ignore

        # A browser is already attached to the sidecar when Core performs
        # its authenticated upgrade. A short event-loop/registry stall in
        # Core must not immediately destroy that physical browser socket.
        # Keep the subnet tunnel's fast reconnect behavior separate: unlike
        # the opaque browser control/Yjs paths it has a resumable hello.
        # Still bound the initial browser attach; do not retry an admitted
        # upstream or treat listener readiness as successful sync.
        browser_attach = urlparse(target).path != "/ws/subnet"
        kwargs = {
            "open_timeout": 8.0 if browser_attach else 2.5,
            "close_timeout": 2.0,
            "max_size": (64 << 20) + (64 << 10),
            "compression": None,
            "ping_interval": None,
            "ping_timeout": None,
        }
        if member_headers is not None:
            from adaos.services.subnet.link_client import _connect_paired_member

            if urlparse(target).hostname not in {"127.0.0.1", "::1"}:
                raise ValueError("invalid_member_route")
            return await _connect_paired_member(target, additional_headers=member_headers, **kwargs)
        try:
            return await websockets.connect(target, **kwargs)
        except TypeError:
            kwargs.pop("ping_timeout", None)
            return await websockets.connect(target, **kwargs)

    def _route_tunnel_reconnect_delay_s(self) -> float:
        try:
            return max(0.05, float(os.getenv("ADAOS_REALTIME_ROUTE_RECONNECT_DELAY_S", "0.25") or "0.25"))
        except Exception:
            return 0.25

    def _route_tunnel_handshake_timeout_s(self) -> float:
        try:
            return max(
                0.25,
                float(os.getenv("ADAOS_REALTIME_ROUTE_HANDSHAKE_TIMEOUT_S", "3.0") or "3.0"),
            )
        except Exception:
            return 3.0

    def _route_tunnel_queue_limit(self) -> int:
        try:
            return max(1, int(str(os.getenv("ADAOS_REALTIME_ROUTE_QUEUE_LIMIT", "256") or "256").strip()))
        except Exception:
            return 256

    def _route_tunnel_target_url(self, *, requested_path: str) -> str | None:
        if env_bool("ADAOS_SUPERVISOR_ENABLED"):
            from adaos.services.realtime_runtime_binding import read_active_binding

            state_dir = current_base_dir() / "state" / "supervisor"
            binding = read_active_binding(state_dir / "realtime-binding.json")
            runtime = _read_lifecycle_state(state_dir / "runtime.json")
            if (binding is None or binding["runtime_instance_id"] != runtime.get("runtime_instance_id")
                    or binding["runtime_port"] != runtime.get("runtime_port")
                    or runtime.get("desired_running") is not True or runtime.get("managed_alive") is not True
                    or runtime.get("transition_role") != "active" or runtime.get("stopping") is True):
                return None
            host = binding["runtime_host"]
            if ":" in host and not host.startswith("["):
                host = "[" + host + "]"
            return f"ws://{host}:{binding['runtime_port']}{requested_path}"
        target_host, target_port = _read_route_tunnel_upstream_endpoint()
        return f"ws://{target_host}:{target_port}{requested_path}"

    async def _wait_route_tunnel_target(self, *, requested_path: str,
                                        client_done: asyncio.Event, timeout_s: float = 6.0) -> str | None:
        # The downstream carrier is already owned by the sidecar. During a
        # short Core recovery wait for the current writer instead of routing
        # through a stale runtime.json or rebuilding the physical transport.
        deadline = time.monotonic() + timeout_s
        while not client_done.is_set() and not self._stopped.is_set():
            target = await asyncio.to_thread(self._route_tunnel_target_url, requested_path=requested_path)
            if target is not None:
                return target
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("runtime_binding_unavailable")
            try:
                await asyncio.wait_for(client_done.wait(), min(0.25, remaining))
            except asyncio.TimeoutError:
                pass
        return None

    @staticmethod
    def _route_tunnel_json_message(message: Any) -> dict[str, Any] | None:
        try:
            if isinstance(message, bytes):
                message = message.decode("utf-8")
            payload = json.loads(message) if isinstance(message, str) else None
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    @classmethod
    def _route_tunnel_is_subnet_hello(cls, message: Any) -> bool:
        payload = cls._route_tunnel_json_message(message)
        return bool(payload and str(payload.get("t") or "").strip().lower() == "hello")

    @classmethod
    def _route_tunnel_subnet_ack(cls, message: Any) -> tuple[bool, str]:
        payload = cls._route_tunnel_json_message(message)
        if not payload or str(payload.get("t") or "").strip().lower() != "hello.ack":
            return False, "hello_ack_required"
        if payload.get("ok") is not True:
            return False, str(payload.get("error") or "hello_rejected")
        return True, "ready"

    @staticmethod
    def _route_tunnel_upstream_close_details(
        upstream_ws: Any,
        errors: list[Exception],
    ) -> tuple[int | None, str]:
        code: int | None = None
        reason = ""
        candidates: list[Any] = [upstream_ws, *errors]
        for candidate in candidates:
            if candidate is None:
                continue
            frames = [getattr(candidate, "rcvd", None), getattr(candidate, "sent", None)]
            for source in [candidate, *frames]:
                if source is None:
                    continue
                if code is None:
                    raw_code = getattr(source, "close_code", None)
                    if raw_code is None:
                        raw_code = getattr(source, "code", None)
                    try:
                        parsed_code = int(raw_code)
                    except (TypeError, ValueError):
                        parsed_code = 0
                    if 1000 <= parsed_code <= 4999:
                        code = parsed_code
                if not reason:
                    reason = str(
                        getattr(source, "close_reason", None)
                        or getattr(source, "reason", None)
                        or ""
                    ).strip()
            if code is not None and reason:
                break
        return code, reason[:256]

    @staticmethod
    def _route_tunnel_upstream_close_is_terminal(code: int | None) -> bool:
        if code is None:
            return False
        if code == 1000 or 4000 <= code <= 4999:
            return True
        # 1013 is an authoritative retry/guard decision for this attachment.
        # Neither an opaque carrier nor a session-aware subnet tunnel may
        # hide it behind a generic restart or immediately retry it upstream.
        return code in {1002, 1003, 1007, 1008, 1009, 1010, 1013}

    async def _handle_route_tunnel_websocket(
        self,
        *,
        kind: str,
        websocket: Any,
        path: str | None,
    ) -> None:
        listeners = realtime_sidecar_route_tunnel_listeners()
        listener = listeners.get(str(kind or "").strip().lower())
        if not isinstance(listener, dict):
            with contextlib.suppress(Exception):
                await websocket.close(code=1011, reason="listener_unavailable")
            return
        target_port = int(listener.get("upstream_port") or 0)
        if target_port <= 0:
            with contextlib.suppress(Exception):
                await websocket.close(code=1011, reason="upstream_unconfigured")
            return
        upstream_path = str(listener.get("upstream_path") or "/ws").strip() or "/ws"
        requested_path = self._route_tunnel_requested_path(
            websocket=websocket,
            path=path,
            default_path=upstream_path,
        )
        requested_path_only = str(urlparse(requested_path).path or "").strip() or upstream_path
        path_allowed = requested_path_only == upstream_path or requested_path_only.startswith(
            upstream_path.rstrip("/") + "/"
        )
        if not path_allowed:
            with contextlib.suppress(Exception):
                await websocket.close(code=1008, reason="unexpected_path")
            return
        # Diagnostic correlation is not admission authority. A published
        # local endpoint may become obsolete when the sidecar itself restarts;
        # reject a stale epoch before attaching to any upstream.
        try:
            query = dict(parse_qsl(urlparse(requested_path).query, keep_blank_values=True, max_num_fields=128))
        except ValueError:
            with contextlib.suppress(Exception):
                await websocket.close(code=1008, reason="invalid_route_query")
            return
        ingress_epoch = query.get("rt_ingress_epoch")
        if ingress_epoch and ingress_epoch != self._lifecycle_source_epoch:
            with contextlib.suppress(Exception):
                await websocket.close(code=1012, reason="sidecar_epoch_changed")
            return
        attempt = query.get("client_yws_attempt_id" if kind == "yws" else "client_ws_attempt_id", "")
        if not isinstance(attempt, str) or len(attempt) > 128 or not all(c.isascii() and (c.isalnum() or c in "_.:-") for c in attempt):
            attempt = ""
        ingress_id = "ing-" + uuid.uuid4().hex[:12]
        reconnect_delay_s = self._route_tunnel_reconnect_delay_s()
        handshake_timeout_s = self._route_tunnel_handshake_timeout_s()
        session_aware_reconnect = kind == "ws" and requested_path_only == "/ws/subnet"
        try:
            member_headers = self._routed_member_headers(websocket) if session_aware_reconnect else None
        except Exception:
            with contextlib.suppress(Exception):
                await websocket.close(code=1008, reason="invalid_member_route")
            return
        outgoing: asyncio.Queue[Any] = asyncio.Queue(maxsize=self._route_tunnel_queue_limit())
        client_done = asyncio.Event()
        bootstrap_ready = asyncio.Event()
        bootstrap_message: Any = None
        successful_handshakes = 0
        session_pending = 0
        session_pending_bytes = 0
        relay_tasks: set[asyncio.Task[Any]] = set()
        active_upstream: Any = None

        def _adjust_queue_depth(delta: int) -> None:
            nonlocal session_pending
            session_pending = max(0, session_pending + int(delta))
            pending_total = _increment_route_tunnel_runtime_counter(kind, "pending_total", delta)
            runtime_state = _route_tunnel_runtime_state(kind)
            _set_route_tunnel_runtime_state(
                kind,
                max_pending_total=max(
                    int(runtime_state.get("max_pending_total") or 0),
                    pending_total,
                ),
            )

        async def _client_reader() -> None:
            nonlocal bootstrap_message, session_pending_bytes
            try:
                async for message in websocket:
                    if session_aware_reconnect and self._route_tunnel_is_subnet_hello(message):
                        if bootstrap_message is not None:
                            _increment_route_tunnel_runtime_counter(kind, "downstream_protocol_failure_total")
                            with contextlib.suppress(Exception):
                                await websocket.close(code=1002, reason="duplicate_hello")
                            return
                        bootstrap_message = message
                        bootstrap_ready.set()
                        continue
                    if session_aware_reconnect and bootstrap_message is None:
                        _increment_route_tunnel_runtime_counter(kind, "downstream_protocol_failure_total")
                        with contextlib.suppress(Exception):
                            await websocket.close(code=1002, reason="hello_required")
                        return
                    size = len(message.encode("utf-8")) if isinstance(message, str) else len(message)
                    if outgoing.full() or session_pending_bytes + size > (72 << 20):
                        with contextlib.suppress(Exception):
                            await websocket.close(code=1013, reason="route_output_pressure")
                        return
                    outgoing.put_nowait(message)
                    session_pending_bytes += size
                    _adjust_queue_depth(1)
            finally:
                client_done.set()

        async def _send_to_upstream(upstream_ws: Any) -> None:
            nonlocal session_pending_bytes
            while not client_done.is_set():
                try:
                    message = await asyncio.wait_for(outgoing.get(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue
                _adjust_queue_depth(-1)
                session_pending_bytes -= len(message.encode("utf-8")) if isinstance(message, str) else len(message)
                try:
                    await upstream_ws.send(message)
                except Exception:
                    _increment_route_tunnel_runtime_counter(kind, "uncertain_send_total")
                    raise

        async def _recv_from_upstream(upstream_ws: Any) -> None:
            async for message in upstream_ws:
                await websocket.send(message)

        async def _wait_for_bootstrap() -> Any:
            while bootstrap_message is None and not client_done.is_set():
                try:
                    await asyncio.wait_for(bootstrap_ready.wait(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue
            if bootstrap_message is None:
                raise RuntimeError("downstream_closed_before_hello")
            return bootstrap_message

        client_task = asyncio.create_task(_client_reader(), name=f"adaos-realtime-{kind}-proxy-client")
        _increment_route_tunnel_runtime_counter(kind, "accepted_total")
        _increment_route_tunnel_runtime_counter(kind, "active_sessions")
        self._log(f"{kind} ingress accepted epoch={self._lifecycle_source_epoch} session={ingress_id} client_attempt={attempt or '-'}")
        try:
            while not client_done.is_set() and not self._stopped.is_set():
                target_log = "runtime_binding_wait"
                try:
                    target = await self._wait_route_tunnel_target(requested_path=requested_path, client_done=client_done)
                    if target is None:
                        break
                    target_log = target.partition("?")[0]
                    upstream_ws = await self._connect_route_tunnel_upstream(target=target, member_headers=member_headers)
                    active_upstream = upstream_ws
                except Exception as exc:
                    self._log(
                        f"{kind} proxy upstream connect failed target={target_log} err={type(exc).__name__}"
                    )
                    response = getattr(exc, "response", None)
                    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
                    if status in {401, 403, 410}:
                        client_task.cancel()
                        with contextlib.suppress(Exception):
                            await websocket.close(code=1008, reason="upstream_access_denied")
                        break
                    if not session_aware_reconnect:
                        _increment_route_tunnel_runtime_counter(kind, "downstream_reconnect_required_total")
                        client_task.cancel()
                        with contextlib.suppress(Exception):
                            if target_log == "runtime_binding_wait":
                                # A verified writer is temporarily absent, not
                                # a browser reconnect-storm quarantine.
                                await websocket.close(
                                    code=1013, reason="runtime_binding_unavailable;retry_after_ms=3000",
                                )
                            else:
                                await websocket.close(code=1012, reason="upstream_connect_failed")
                        break
                    try:
                        await asyncio.wait_for(client_done.wait(), timeout=reconnect_delay_s)
                    except asyncio.TimeoutError:
                        continue
                    break

                _increment_route_tunnel_runtime_counter(kind, "upstream_connect_total")
                self._log(f"{kind} ingress upstream attached session={ingress_id} client_attempt={attempt or '-'}")
                if session_aware_reconnect:
                    try:
                        await upstream_ws.send(await _wait_for_bootstrap())
                        acknowledgement = await asyncio.wait_for(
                            upstream_ws.recv(),
                            timeout=handshake_timeout_s,
                        )
                        ack_ok, ack_reason = self._route_tunnel_subnet_ack(acknowledgement)
                        if not ack_ok:
                            raise RuntimeError(ack_reason)
                        if successful_handshakes == 0:
                            await websocket.send(acknowledgement)
                        else:
                            _increment_route_tunnel_runtime_counter(kind, "session_resume_total")
                        successful_handshakes += 1
                    except Exception as exc:
                        _increment_route_tunnel_runtime_counter(kind, "handshake_failure_total")
                        self._log(
                            f"{kind} proxy upstream handshake failed target={target_log} "
                            f"err={type(exc).__name__}"
                        )
                        with contextlib.suppress(Exception):
                            await upstream_ws.close()
                        active_upstream = None
                        with contextlib.suppress(Exception):
                            await websocket.close(code=1012, reason="upstream_handshake_failed")
                        break

                self._log(
                    f"{kind} proxy upstream connected target={target_log} "
                    f"resume={'handshake' if successful_handshakes > 1 else 'initial'} "
                    f"pending={outgoing.qsize()}"
                )
                send_task = asyncio.create_task(
                    _send_to_upstream(upstream_ws),
                    name=f"adaos-realtime-{kind}-proxy-upstream",
                )
                recv_task = asyncio.create_task(
                    _recv_from_upstream(upstream_ws),
                    name=f"adaos-realtime-{kind}-proxy-downstream",
                )
                relay_tasks.update((send_task, recv_task))
                done, pending = await asyncio.wait(
                    [send_task, recv_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                for task in pending:
                    with contextlib.suppress(BaseException):
                        await task
                errors: list[Exception] = []
                for task in done:
                    try:
                        await task
                    except Exception as exc:
                        errors.append(exc)
                close_code, close_reason = self._route_tunnel_upstream_close_details(
                    upstream_ws,
                    errors,
                )
                close_reason = safe_realtime_close_reason(
                    close_reason, fallback="upstream_closed",
                ) if close_reason else ""
                terminal_close = self._route_tunnel_upstream_close_is_terminal(close_code)
                _set_route_tunnel_runtime_state(
                    kind,
                    last_upstream_close_code=close_code,
                    last_upstream_close_reason=close_reason or None,
                    last_upstream_close_terminal=terminal_close,
                    last_upstream_close_at=time.time(),
                )
                with contextlib.suppress(Exception):
                    await upstream_ws.close()
                active_upstream = None
                if client_done.is_set():
                    break
                _increment_route_tunnel_runtime_counter(kind, "upstream_disconnect_total")
                relay_tasks.difference_update((send_task, recv_task))
                if errors:
                    exc = errors[0]
                    self._log(
                        f"{kind} proxy upstream disconnected target={target_log} "
                        f"err={type(exc).__name__}"
                    )
                else:
                    self._log(f"{kind} proxy upstream disconnected target={target_log}")
                if terminal_close and (session_aware_reconnect or close_code != 1000):
                    _increment_route_tunnel_runtime_counter(kind, "upstream_terminal_close_total")
                    self._log(
                        f"{kind} proxy upstream terminal close target={target_log} "
                        f"code={close_code} reason={close_reason or '<none>'}"
                    )
                    client_task.cancel()
                    with contextlib.suppress(Exception):
                        await websocket.close(
                            code=int(close_code or 1000),
                            reason=safe_realtime_close_reason(
                                close_reason,
                                fallback="upstream_terminal_close",
                            ),
                        )
                    break
                if not session_aware_reconnect:
                    _increment_route_tunnel_runtime_counter(kind, "downstream_reconnect_required_total")
                    client_task.cancel()
                    with contextlib.suppress(Exception):
                        await websocket.close(code=1012, reason="upstream_reconnect_required")
                    break
                try:
                    await asyncio.wait_for(client_done.wait(), timeout=reconnect_delay_s)
                except asyncio.TimeoutError:
                    continue
        finally:
            _increment_route_tunnel_runtime_counter(kind, "active_sessions", -1)
            self._log(f"{kind} ingress closed session={ingress_id} client_attempt={attempt or '-'}")
            if session_pending:
                _increment_route_tunnel_runtime_counter(kind, "pending_total", -session_pending)
            if active_upstream is not None:
                with contextlib.suppress(Exception):
                    await active_upstream.close()
            for task in relay_tasks:
                task.cancel()
            if relay_tasks:
                await asyncio.gather(*relay_tasks, return_exceptions=True)
            client_task.cancel()
            with contextlib.suppress(BaseException):
                await client_task
        with contextlib.suppress(Exception):
            await websocket.close()

    def _tagged_remote_url(self, url: str, *, session_id: str) -> str:
        if not _truthy(os.getenv("ADAOS_REALTIME_CONNECT_TAG_QUERY", "1"), default=True):
            return url
        try:
            parsed = urlparse(str(url))
            params = dict(parse_qsl(parsed.query, keep_blank_values=True))
            params.setdefault("adaos_conn", session_id)
            return urlunparse(parsed._replace(query=urlencode(params)))
        except Exception:
            return url

    async def _connect_remote(self, *, session_id: str) -> tuple[Any, str]:
        import websockets  # type: ignore

        last_exc: Exception | None = None
        heartbeat_s = _realtime_ws_heartbeat_s()
        max_queue = _realtime_ws_max_queue()
        proxy = _realtime_ws_proxy()
        for candidate in _available_realtime_remote_candidates():
            target = self._tagged_remote_url(candidate, session_id=session_id)
            try:
                kwargs = {
                    "subprotocols": ["nats"],
                    "open_timeout": 5.0,
                    "close_timeout": 2.0,
            "max_size": (64 << 20) + (64 << 10),
                    "max_queue": max_queue,
                    "compression": None,
                    "ping_interval": heartbeat_s,
                    "ping_timeout": None,
                    "proxy": proxy,
                }
                try:
                    ws = await websockets.connect(target, **kwargs)
                except TypeError:
                    kwargs.pop("proxy", None)
                    ws = await websockets.connect(target, **kwargs)
                sock = _ws_socket(ws)
                keepalive_ok = _set_tcp_keepalive(sock)
                if self._session_is_current(session_id):
                    self._stats.ws_ping_interval_s = heartbeat_s
                self._stats.remote_connect_total = int(self._stats.remote_connect_total or 0) + 1
                if self._session_is_current(session_id):
                    self._stats.last_remote_connect_error = None
                    self._stats.last_remote_connect_error_at = None
                self._log(
                    f"remote connect ok url={target} ping_interval={heartbeat_s} max_queue={max_queue} "
                    f"proxy={proxy} tcp_keepalive={keepalive_ok}"
                )
                return ws, target
            except Exception as exc:
                last_exc = exc
                self._stats.remote_connect_fail_total = int(self._stats.remote_connect_fail_total or 0) + 1
                if self._session_is_current(session_id):
                    self._stats.last_remote_connect_error = f"{type(exc).__name__}: {exc}"
                    self._stats.last_remote_connect_error_at = time.monotonic()
                self._log(f"remote connect failed url={target} err={type(exc).__name__}: {exc}")
        raise RuntimeError(f"realtime remote connect failed: {type(last_exc).__name__}: {last_exc}") from last_exc

    def _schedule_remote_connect_retry(self) -> float:
        initial_s = _realtime_remote_connect_retry_initial_s()
        max_s = _realtime_remote_connect_retry_max_s()
        base_s = max(initial_s, min(float(self._remote_retry_delay_s), max_s))
        jitter = _realtime_remote_connect_retry_jitter_ratio()
        scheduled_s = base_s * random.uniform(1.0 - jitter, 1.0 + jitter)
        scheduled_s = max(initial_s, min(scheduled_s, max_s))
        self._remote_retry_not_before = time.monotonic() + scheduled_s
        self._remote_retry_delay_s = min(max_s, base_s * _realtime_remote_connect_retry_factor())
        self._remote_retry_failure_streak += 1
        return scheduled_s

    def _reset_remote_connect_backoff(self) -> None:
        self._remote_retry_delay_s = _realtime_remote_connect_retry_initial_s()
        self._remote_retry_not_before = 0.0
        self._remote_retry_failure_streak = 0

    async def _reset_remote_connect_backoff_after_stable(self, session_id: str) -> None:
        await asyncio.sleep(_realtime_remote_stable_session_s())
        if self._session_is_current(session_id) and self._stats.active_session:
            self._reset_remote_connect_backoff()
            self._log(f"remote connect backoff reset after stable session id={session_id}")

    async def _connect_remote_with_retry(
        self,
        *,
        session_id: str,
        writer: asyncio.StreamWriter,
    ) -> tuple[Any, str]:
        while not self._stopped.is_set() and not writer.is_closing():
            async with self._remote_connect_gate:
                remaining_s = max(0.0, self._remote_retry_not_before - time.monotonic())
                if remaining_s > 0.0:
                    if self._session_is_current(session_id):
                        self._stats.remote_connect_retrying = True
                        self._stats.remote_connect_retry_delay_s = round(remaining_s, 3)
                    self._log(
                        f"remote connect backoff active id={session_id} remaining={remaining_s:.3f}s "
                        f"streak={self._remote_retry_failure_streak}"
                    )
                    try:
                        await asyncio.wait_for(self._stopped.wait(), timeout=remaining_s)
                        break
                    except asyncio.TimeoutError:
                        pass
                try:
                    ws, remote_url = await self._connect_remote(session_id=session_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    details = f"{type(exc).__name__}: {exc}"
                    delay_s = self._schedule_remote_connect_retry()
                    if self._session_is_current(session_id):
                        self._stats.last_error = details
                        self._stats.remote_connect_retrying = True
                        self._stats.remote_connect_retry_delay_s = round(delay_s, 3)
                    self._stats.remote_connect_retry_total = (
                        int(self._stats.remote_connect_retry_total or 0) + 1
                    )
                    self._log(
                        f"remote connect retry scheduled id={session_id} in={delay_s:.3f}s "
                        f"streak={self._remote_retry_failure_streak} err={details}"
                    )
                    continue
                self._remote_retry_not_before = 0.0
                if self._session_is_current(session_id):
                    self._stats.remote_connect_retrying = False
                    self._stats.remote_connect_retry_delay_s = None
                    self._stats.last_error = None
                return ws, remote_url
        if self._session_is_current(session_id):
            self._stats.remote_connect_retrying = False
            self._stats.remote_connect_retry_delay_s = None
        raise RuntimeError("realtime remote connect stopped before connection was established")

    async def _relay_local_to_remote(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        ws: Any,
        *,
        session_id: str,
    ) -> None:
        send_q: asyncio.Queue[bytes] = asyncio.Queue()
        send_event = asyncio.Event()
        recv_q: asyncio.Queue[bytes] = asyncio.Queue()
        pending_ping_sources: deque[tuple[str, float]] = deque()
        local_controls = _NatsControlObserver()
        remote_controls = _NatsControlObserver()
        if len(self._live_session_tasks()) <= 1:
            self._pending_ping_sources = pending_ping_sources
        client_pings_outstanding = 0

        async def _queue_remote_payload(payload: bytes) -> None:
            await send_q.put(payload)
            send_event.set()

        async def _local_reader_loop() -> None:
            nonlocal client_pings_outstanding
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    return
                observed_at = time.monotonic()
                if self._session_is_current(session_id):
                    self._stats.local_rx_bytes += len(chunk)
                    self._stats.last_local_rx_at = observed_at
                ping_count, pong_count = local_controls.feed(chunk)
                if ping_count:
                    client_pings_outstanding += ping_count
                    pending_ping_sources.extend(
                        ("client", observed_at) for _ in range(ping_count)
                    )
                    if self._session_is_current(session_id):
                        self._stats.local_nats_pings_tx += ping_count
                        self._stats.client_nats_pings_outstanding += ping_count
                        if self._stats.client_nats_oldest_ping_at is None:
                            self._stats.client_nats_oldest_ping_at = observed_at
                if pong_count and self._session_is_current(session_id):
                    self._stats.local_nats_pongs_tx += pong_count
                await _queue_remote_payload(chunk)

        async def _remote_writer_loop() -> None:
            nonlocal client_pings_outstanding
            recv_task: asyncio.Task[Any] | None = asyncio.create_task(ws.recv(), name="adaos-realtime-ws-recv")
            wake_task: asyncio.Task[Any] | None = None
            try:
                while True:
                    if recv_task is not None and recv_task.done():
                        try:
                            raw = await recv_task
                        except Exception as exc:
                            if _is_normal_ws_close(exc):
                                return
                            raise
                        finally:
                            recv_task = None
                        if isinstance(raw, str):
                            payload = raw.encode("utf-8", errors="replace")
                        else:
                            payload = bytes(raw)
                        if not payload:
                            recv_task = asyncio.create_task(ws.recv(), name="adaos-realtime-ws-recv")
                            continue
                        if self._session_is_current(session_id):
                            self._stats.remote_rx_bytes += len(payload)
                            self._stats.last_remote_rx_at = time.monotonic()
                        ping_count, pong_count = remote_controls.feed(payload)
                        if ping_count and self._session_is_current(session_id):
                            self._stats.remote_nats_pings_rx += ping_count
                        if pong_count:
                            if self._session_is_current(session_id):
                                self._stats.remote_nats_pongs_rx += pong_count
                            for _ in range(pong_count):
                                pending = (
                                    pending_ping_sources.popleft()
                                    if pending_ping_sources
                                    else None
                                )
                                source = pending[0] if pending else None
                                if source == "client":
                                    if client_pings_outstanding > 0:
                                        client_pings_outstanding -= 1
                                    if (
                                        self._session_is_current(session_id)
                                        and self._stats.client_nats_pings_outstanding > 0
                                    ):
                                        self._stats.client_nats_pings_outstanding -= 1
                                elif client_pings_outstanding > 0:
                                    client_pings_outstanding -= 1
                                    if (
                                        self._session_is_current(session_id)
                                        and self._stats.client_nats_pings_outstanding > 0
                                    ):
                                        self._stats.client_nats_pings_outstanding -= 1
                            if self._session_is_current(session_id):
                                self._stats.client_nats_oldest_ping_at = (
                                    pending_ping_sources[0][1] if pending_ping_sources else None
                                )
                        await recv_q.put(payload)
                        recv_task = asyncio.create_task(ws.recv(), name="adaos-realtime-ws-recv")
                        continue

                    try:
                        payload = send_q.get_nowait()
                    except asyncio.QueueEmpty:
                        payload = None
                    if payload is not None:
                        await ws.send(payload)
                        if self._session_is_current(session_id):
                            self._stats.remote_tx_bytes += len(payload)
                            self._stats.last_remote_tx_at = time.monotonic()
                        if send_q.empty():
                            send_event.clear()
                        continue

                    send_event.clear()
                    wake_task = asyncio.create_task(send_event.wait(), name="adaos-realtime-ws-send")
                    done, pending = await asyncio.wait({recv_task, wake_task}, return_when=asyncio.FIRST_COMPLETED)
                    if wake_task in done:
                        wake_task = None
                        continue
                    if wake_task in pending and not wake_task.done():
                        wake_task.cancel()
                    wake_task = None
                    if recv_task not in done:
                        continue
            finally:
                cleanup_tasks: list[asyncio.Task[Any]] = []
                if recv_task is not None and not recv_task.done():
                    recv_task.cancel()
                    cleanup_tasks.append(recv_task)
                if wake_task is not None and not wake_task.done():
                    wake_task.cancel()
                    cleanup_tasks.append(wake_task)
                if cleanup_tasks:
                    await asyncio.gather(*cleanup_tasks, return_exceptions=True)

        async def _remote_reader_loop() -> None:
            while True:
                payload = await recv_q.get()
                writer.write(payload)
                await writer.drain()
                if self._session_is_current(session_id):
                    self._stats.local_tx_bytes += len(payload)
                    self._stats.last_local_tx_at = time.monotonic()

        if self._session_is_current(session_id):
            self._stats.sidecar_nats_ping_interval_s = _realtime_nats_ping_interval_s()
        tasks = [
            asyncio.create_task(_local_reader_loop(), name="adaos-realtime-l2r"),
            asyncio.create_task(_remote_writer_loop(), name="adaos-realtime-ws-io"),
            asyncio.create_task(_remote_reader_loop(), name="adaos-realtime-r2l"),
        ]
        results: list[Any] = []
        try:
            _done, pending = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            results = list(await asyncio.gather(*tasks, return_exceptions=True))
        finally:
            # Session replacement and runtime shutdown can cancel the relay
            # while it is still inside ``asyncio.wait``. Always retrieve every
            # child result so a remote close cannot escape later as
            # "Task exception was never retrieved".
            for task in tasks:
                if not task.done():
                    task.cancel()
            cleanup_results = list(
                await asyncio.gather(*tasks, return_exceptions=True)
            )
            if not results:
                results = cleanup_results
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                raise result

    async def _bridge_session(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        client_identity: dict[str, Any],
    ) -> None:
        ws = None
        remote_url: str | None = None
        stable_task: asyncio.Task[Any] | None = None
        session_id = f"rt-{uuid.uuid4().hex[:10]}"
        self._begin_session_stats(session_id=session_id, client_identity=client_identity)
        self._stats.session_open_total = int(self._stats.session_open_total or 0) + 1
        current_task = asyncio.current_task()
        try:
            ws, remote_url = await self._connect_remote_with_retry(session_id=session_id, writer=writer)
            if current_task is not None:
                self._active_remote_transports[current_task] = ws
            if self._session_is_current(session_id):
                self._stats.remote_url = remote_url
                self._stats.remote_connected_at = time.monotonic()
            stable_task = asyncio.create_task(
                self._reset_remote_connect_backoff_after_stable(session_id),
                name="adaos-realtime-stable-backoff-reset",
            )
            self._log(f"session open id={session_id} remote={remote_url}")
            await self._relay_local_to_remote(reader, writer, ws, session_id=session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            details = f"{type(exc).__name__}: {exc}"
            try:
                code = getattr(exc, "code", None)
                reason = getattr(exc, "reason", None)
                rcvd = getattr(exc, "rcvd", None)
                sent = getattr(exc, "sent", None)
                if code is not None or reason is not None or rcvd is not None or sent is not None:
                    details += f" code={code} reason={reason} rcvd={rcvd} sent={sent}"
            except Exception:
                pass
            if self._session_is_current(session_id):
                self._stats.last_error = details
            connected_for_s = (
                max(0.0, time.monotonic() - float(self._stats.remote_connected_at))
                if self._session_is_current(session_id) and self._stats.remote_connected_at is not None
                else None
            )
            quarantine_candidate = _should_quarantine_realtime_remote(details)
            should_quarantine = _should_quarantine_realtime_remote(
                details,
                connected_for_s=connected_for_s,
            )
            if remote_url and should_quarantine:
                _quarantine_realtime_remote(remote_url, details=details)
                self._stats.remote_quarantine_total = int(self._stats.remote_quarantine_total or 0) + 1
                self._log(
                    f"remote quarantined url={_realtime_remote_quarantine_key(remote_url)} "
                    f"for={_realtime_remote_quarantine_s():.0f}s err={details}"
                )
            elif remote_url and quarantine_candidate:
                self._log(
                    f"remote stable session interrupted url={_realtime_remote_quarantine_key(remote_url)} "
                    f"connected_for={float(connected_for_s or 0.0):.1f}s; reconnecting without quarantine "
                    f"err={details}"
                )
            self._log(f"session error id={session_id} err={details}")
        finally:
            if stable_task is not None and not stable_task.done():
                stable_task.cancel()
                with contextlib.suppress(BaseException):
                    await stable_task
            self._stats.session_close_total = int(self._stats.session_close_total or 0) + 1
            if self._session_is_current(session_id):
                self._stats.last_session_close_at = time.monotonic()
                self._stats.last_remote_disconnect_at = time.monotonic()
            if ws is not None:
                with contextlib.suppress(Exception):
                    await ws.close()
                with contextlib.suppress(Exception):
                    await ws.wait_closed()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            if current_task is not None:
                self._active_remote_transports.pop(current_task, None)
            self._log(f"session close id={session_id}")

    def _live_session_tasks(self) -> set[asyncio.Task[Any]]:
        live = {task for task in self._active_tasks if not task.done()}
        if len(live) != len(self._active_tasks):
            self._active_tasks = live
        return live

    def _abort_remote_transport(self, task: asyncio.Task[Any]) -> None:
        ws = self._active_remote_transports.get(task)
        transport = getattr(ws, "transport", None)
        if transport is None:
            protocol = getattr(ws, "protocol", None)
            transport = getattr(protocol, "transport", None)
        abort = getattr(transport, "abort", None)
        if callable(abort):
            with contextlib.suppress(Exception):
                abort()

    async def _retire_same_owner_session(self, active_tasks: set[asyncio.Task[Any]]) -> bool:
        for task in active_tasks:
            self._abort_remote_transport(task)
            task.cancel()
        await asyncio.wait(active_tasks, timeout=_realtime_session_drain_timeout_s())
        return not self._live_session_tasks()

    async def _admit_client_session(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        client_identity: dict[str, Any],
    ) -> asyncio.Task[Any] | None:
        async with self._client_admission_lock:
            active_tasks = self._live_session_tasks()
            if active_tasks:
                try:
                    await asyncio.wait_for(reader.read(1), timeout=_realtime_probe_grace_s())
                except asyncio.TimeoutError:
                    pass
                except Exception:
                    writer.close()
                    with contextlib.suppress(Exception):
                        await writer.wait_closed()
                    return None
                else:
                    writer.close()
                    with contextlib.suppress(Exception):
                        await writer.wait_closed()
                    return None
                existing_clients = [
                    dict(self._active_client_identities.get(task) or {})
                    for task in active_tasks
                ]
                decision = await asyncio.to_thread(
                    _realtime_handoff_overlap_decision,
                    new_client=client_identity,
                    existing_clients=existing_clients,
                )
                same_owner_reconnect = _realtime_same_owner_reconnect(
                    new_client=client_identity,
                    existing_clients=existing_clients,
                )
                if not bool(decision.get("allowed")) and same_owner_reconnect:
                    retired = await self._retire_same_owner_session(active_tasks)
                    active_tasks = self._live_session_tasks()
                    if retired:
                        self._stats.same_owner_reconnect_total = int(
                            self._stats.same_owner_reconnect_total or 0
                        ) + 1
                        self._stats.last_overlap_allowed = False
                        self._stats.last_overlap_reason = "same_owner_reconnect_replaced"
                        self._stats.last_overlap_at = time.monotonic()
                        self._log("retired prior relay for same-owner reconnect")
                    else:
                        self._stats.same_owner_reconnect_rejected_total = int(
                            self._stats.same_owner_reconnect_rejected_total or 0
                        ) + 1
                        decision = {
                            "allowed": False,
                            "reason": "same_owner_reconnect_cleanup_timeout",
                        }
                elif not bool(decision.get("allowed")):
                    self._stats.overlap_cleanup_wait_total = int(
                        self._stats.overlap_cleanup_wait_total or 0
                    ) + 1
                    await asyncio.wait(
                        active_tasks,
                        timeout=_realtime_session_drain_timeout_s(),
                    )
                    active_tasks = self._live_session_tasks()
                    if not active_tasks:
                        self._stats.last_overlap_allowed = False
                        self._stats.last_overlap_reason = "prior_session_drained"
                        self._stats.last_overlap_at = time.monotonic()
                else:
                    active_tasks = self._live_session_tasks()
                if active_tasks and (
                    not bool(decision.get("allowed"))
                    or len(active_tasks) >= _realtime_max_local_sessions()
                ):
                    reason = str(decision.get("reason") or "concurrent_session_limit")
                    if len(active_tasks) >= _realtime_max_local_sessions():
                        reason = "concurrent_session_limit"
                    self._stats.overlap_rejected_total = int(
                        self._stats.overlap_rejected_total or 0
                    ) + 1
                    self._stats.last_overlap_allowed = False
                    self._stats.last_overlap_reason = reason
                    self._stats.last_overlap_at = time.monotonic()
                    self._log(f"rejecting overlapping local NATS client reason={reason}")
                    writer.close()
                    with contextlib.suppress(Exception):
                        await writer.wait_closed()
                    return None
                if active_tasks:
                    reason = str(decision.get("reason") or "verified_warm_switch")
                    self._stats.overlap_admitted_total = int(
                        self._stats.overlap_admitted_total or 0
                    ) + 1
                    self._stats.last_overlap_allowed = True
                    self._stats.last_overlap_reason = reason
                    self._stats.last_overlap_at = time.monotonic()
                    self._log(f"admitting overlapping local NATS client reason={reason}")
            task = asyncio.create_task(
                self._bridge_session(reader, writer, client_identity=client_identity),
                name="adaos-realtime-session",
            )
            self._active_tasks.add(task)
            self._active_client_identities[task] = dict(client_identity)
            self._stats.active_session = True
            return task

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        try:
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        self._stats.local_client_total = int(self._stats.local_client_total or 0) + 1
        client_identity = await asyncio.to_thread(
            _realtime_local_client_identity,
            peer_name=writer.get_extra_info("peername"),
            socket_name=writer.get_extra_info("sockname"),
        )
        task = await self._admit_client_session(
            reader,
            writer,
            client_identity=client_identity,
        )
        if task is None:
            return
        try:
            with contextlib.suppress(BaseException):
                await task
        finally:
            self._active_tasks.discard(task)
            self._active_client_identities.pop(task, None)
            self._stats.active_session = bool(self._live_session_tasks())


def _install_realtime_shutdown_handlers(
    *,
    loop: asyncio.AbstractEventLoop,
    shutdown_requested: asyncio.Event,
) -> dict[Any, Any]:
    previous: dict[Any, Any] = {}

    def _request_shutdown(_signum: int, _frame: Any) -> None:
        loop.call_soon_threadsafe(shutdown_requested.set)

    names = ("SIGBREAK",) if os.name == "nt" else ("SIGTERM",)
    for name in names:
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, _request_shutdown)
        except (OSError, RuntimeError, ValueError):
            previous.pop(signum, None)
    return previous


def _restore_realtime_shutdown_handlers(previous: dict[Any, Any]) -> None:
    for signum, handler in previous.items():
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            signal.signal(signum, handler)


async def run_realtime_sidecar(*, host: str | None = None, port: int | None = None) -> int:
    apply_realtime_loop_policy()
    server = RealtimeSidecarServer(host=host or realtime_sidecar_host(), port=port or realtime_sidecar_port())
    shutdown_requested = asyncio.Event()
    previous_handlers = _install_realtime_shutdown_handlers(
        loop=asyncio.get_running_loop(),
        shutdown_requested=shutdown_requested,
    )
    serve_task: asyncio.Task[Any] | None = None
    shutdown_task: asyncio.Task[Any] | None = None
    try:
        serve_task = asyncio.create_task(server.serve_forever(), name="adaos-realtime-serve")
        shutdown_task = asyncio.create_task(shutdown_requested.wait(), name="adaos-realtime-shutdown")
        done, _pending = await asyncio.wait(
            (serve_task, shutdown_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if shutdown_task in done and not serve_task.done():
            serve_task.cancel()
        await serve_task
    except asyncio.CancelledError:
        pass
    finally:
        if shutdown_task is not None and not shutdown_task.done():
            shutdown_task.cancel()
            with contextlib.suppress(BaseException):
                await shutdown_task
        await server.close(
            planned_shutdown=shutdown_requested.is_set() or server.shutdown_requested,
        )
        _restore_realtime_shutdown_handlers(previous_handlers)
    return 0


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m adaos.services.realtime_sidecar",
        description="Run the AdaOS realtime sidecar without importing the full CLI.",
    )
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    return int(asyncio.run(run_realtime_sidecar(host=args.host, port=args.port)))


if __name__ == "__main__":
    from adaos.services.process_resource_policy import ensure_protected_process_priority

    ensure_protected_process_priority("sidecar")
    raise SystemExit(_main())
