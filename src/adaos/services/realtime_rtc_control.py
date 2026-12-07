"""Core-to-sidecar signaling IPC; not a browser-accessible transport endpoint."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from typing import Any

from aiohttp import ClientSession, ClientTimeout

PROFILE = "adaos.realtime.rtc.events-bridge.v1"


def rtc_sidecar_enabled() -> bool:
    return str(os.getenv("ADAOS_REALTIME_RTC_OWNER") or "").strip().lower() == "sidecar"


def active_bridge_runtime() -> bool:
    from adaos.services.runtime_identity import (
        runtime_instance_id,
        runtime_shared_state_write_authorized,
    )
    from adaos.services.runtime_paths import current_authority_state_dir
    from adaos.services.env_policy import env_bool

    if not runtime_shared_state_write_authorized():
        return False
    if not env_bool("ADAOS_SUPERVISOR_ENABLED"):
        return True
    from adaos.services.realtime_runtime_binding import read_active_binding

    binding = read_active_binding(
        current_authority_state_dir() / "supervisor" / "realtime-binding.json"
    )
    return (
        binding is not None and binding["runtime_instance_id"] == runtime_instance_id()
    )


def _control_secret() -> str:
    from adaos.services.runtime_paths import current_authority_state_dir

    path = current_authority_state_dir() / "realtime" / "rtc-control.json"
    with path.open("rb") as handle:
        raw = handle.read(4097)
    if len(raw) > 4096:
        raise RuntimeError("rtc_sidecar_control_secret_invalid")
    value = json.loads(raw)
    token = value.get("token")
    if not isinstance(token, str) or not 32 <= len(token) <= 128:
        raise RuntimeError("rtc_sidecar_control_secret_invalid")
    return token


def admitted_connection_credential(connection) -> dict[str, str]:
    """Forward exactly the credential already admitted by connection_principal."""
    from adaos.apps.api.auth import _expected_token, resolve_presented_token

    headers, query = connection.headers, connection.query_params
    credential = str(
        headers.get("X-AdaOS-Desktop-Credential") or query.get("desktop_token") or ""
    )
    presented = resolve_presented_token(
        x_adaos_token=headers.get("X-AdaOS-Token"),
        authorization=headers.get("Authorization"),
        query_token=query.get("token"),
    )
    if not credential and str(presented or "").startswith("adaos-desktop-v1."):
        credential = str(presented)
    if credential:
        return {"kind": "desktop", "value": credential}
    if (
        presented
        and hmac.compare_digest(presented, _expected_token())
        and not (
            headers.get("X-AdaOS-Route-Authenticated") == "1"
            and headers.get("X-AdaOS-Route-Principal") == "unverified"
        )
    ):
        return {"kind": "owner", "value": presented}
    raise PermissionError("rtc_sidecar_desktop_credential_required")


async def _request(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not rtc_sidecar_enabled() or not await asyncio.to_thread(active_bridge_runtime):
        raise RuntimeError("rtc_sidecar_runtime_not_active")
    if action not in {"offer", "ice"}:
        raise ValueError("invalid_rtc_sidecar_action")
    try:
        secret = await asyncio.to_thread(_control_secret)
        port = int(os.getenv("ADAOS_REALTIME_RTC_CONTROL_PORT") or "7427")
        if not 1 <= port <= 65535:
            raise ValueError("invalid_rtc_control_port")
        async with ClientSession(
            timeout=ClientTimeout(total=16 if action == "offer" else 3),
            trust_env=False,
        ) as session:
            async with session.post(
                f"http://127.0.0.1:{port}/v1/rtc/{action}",
                json=payload,
                headers={"X-AdaOS-Realtime-Control": secret},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise RuntimeError(f"rtc_sidecar_{action}_{response.status}")
                raw = await response.content.read((512 << 10) + 1)
                if len(raw) > 512 << 10:
                    raise RuntimeError("rtc_sidecar_response_too_large")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise RuntimeError("rtc_sidecar_response_invalid")
                return result
    except Exception as exc:
        # Control request bodies may contain a desktop credential or a TURN
        # lease. Never put the request, exception URL, or response body in logs.
        raise RuntimeError(
            f"rtc_sidecar_{action}_unavailable:{type(exc).__name__}"
        ) from None


async def sidecar_rtc_offer(
    *,
    connection,
    principal,
    peer_id: str,
    generation_id: str | None,
    webspace_id: str,
    sdp: str,
    offer_type: str,
    negotiation_mode: str | None,
) -> dict[str, Any]:
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.webrtc.ice import native_configuration

    if not generation_id:
        raise ValueError("rtc_sidecar_generation_required")
    await asyncio.to_thread(
        DesktopAccessService().require_attachment, principal, webspace_id
    )
    result = await _request(
        "offer",
        {
            "peer_id": peer_id,
            "generation_id": generation_id,
            "webspace_id": webspace_id,
            "sdp": sdp,
            "type": offer_type,
            "negotiation_mode": negotiation_mode,
            "credential": admitted_connection_credential(connection),
            "expires_at": principal.expires_at,
            "ice_servers": await native_configuration(peer_id, generation_id),
        },
    )
    if (
        result.get("realtime_profile") != PROFILE
        or result.get("peer_owner") != "sidecar"
        or not result.get("peer_epoch")
        or result.get("sync_carrier") != "yws_only"
        or not isinstance(result.get("sdp"), str)
        or result.get("type") != "answer"
    ):
        raise RuntimeError("rtc_sidecar_profile_mismatch")
    return result


async def sidecar_rtc_ice(
    *, connection, peer_id: str, generation_id: str, candidate: Any
) -> None:
    result = await _request(
        "ice",
        {
            "peer_id": peer_id,
            "generation_id": generation_id,
            "candidate": candidate,
            "credential": admitted_connection_credential(connection),
        },
    )
    if result.get("accepted") is not True:
        raise RuntimeError("rtc_sidecar_ice_not_accepted")
