"""Independent Root/browser route carrier for the sidecar continuity profile.

The Root gateway owns broker subscriptions and authenticates a purpose-bound
route lease. This process owns only the admitted WS/YWS tunnel attachments.
It never connects to an arbitrary URL, translates an unverified guest into a
node owner, or replays an opaque websocket message across a route epoch.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit

from aiohttp import (
    ClientSession,
    ClientTimeout,
    TraceConfig,
    WSServerHandshakeError,
    WSMsgType,
)
from adaos.services.realtime_close_reason import safe_realtime_close_reason

SCHEMA = "adaos.realtime.root-route.v1"
MAX_CHUNK = 300_000
MAX_FRAME = 16 << 20
MAX_ENVELOPE = 512 << 10
MAX_SESSIONS = 32
MAX_PENDING = 32 << 20
_log = logging.getLogger("adaos.realtime.root-route")
_ROOM = re.compile(r"^[A-Za-z0-9_.:@-]{1,192}$")
_EPOCH = re.compile(r"^[a-f0-9]{32}$")
_SAFE_QUERY = {
    "dev",
    "device_id",
    "browser_session_id",
    "browser_page_id",
    "client_session_id",
    "client_ws_attempt_id",
    "client_yws_attempt_id",
    "client_build_id",
    "client_build_version",
    "client_build",
    "browser_platform",
    "browser_origin",
    "browser_env",
    "ystore_generation",
    "remote_proxy",
    "direct_sync_eligible",
    "webrtc_yjs_loopback",
    "webrtc_prepare_attempted",
    "startup_sync_policy",
    "protocol_version",
}


def enabled() -> bool:
    return str(os.getenv("ADAOS_REALTIME_ROOT_ROUTE_V1") or "").strip() == "1"


def local_route_target(
    payload: dict[str, Any],
    *,
    owner_token: str,
    ws_port: int,
    yws_port: int,
    ingress_epoch: str,
) -> str:
    path = payload.get("path")
    if payload.get("proto") != "ws" or not isinstance(path, str):
        raise ValueError("invalid_route_open")
    if path == "/ws":
        port = ws_port
    elif (
        path.startswith("/yws/")
        and path[5:] not in {".", ".."}
        and _ROOM.fullmatch(path[5:])
    ):
        port = yws_port
    else:
        raise ValueError("sidecar_route_path_not_admitted")
    if not 1 <= port <= 65535:
        raise ValueError("invalid_local_route_port")
    headers = payload.get("headers")
    if (
        not isinstance(headers, dict)
        or headers.get("x-adaos-route-authenticated") != "1"
    ):
        raise PermissionError("root_route_admission_required")
    credential = headers.get("x-adaos-desktop-credential")
    params: dict[str, str] = {}
    if credential is not None:
        if (
            not isinstance(credential, str)
            or not 1 <= len(credential) <= 1024
            or not credential.startswith("adaos-desktop-v1.")
        ):
            raise PermissionError("invalid_desktop_route_credential")
        params["desktop_token"] = credential
    elif headers.get("x-adaos-route-principal") == "verified" and owner_token:
        params["token"] = owner_token
    else:
        raise PermissionError("root_route_principal_not_admitted")
    raw_query = payload.get("query") or ""
    if not isinstance(raw_query, str) or len(raw_query) > 16 * 1024:
        raise ValueError("invalid_route_query")
    for key, value in parse_qsl(
        raw_query.lstrip("?"), keep_blank_values=True, max_num_fields=64
    ):
        if key in _SAFE_QUERY and len(value) <= 512:
            params[key] = value
    params["adaos_routed"] = "1"
    params["adaos_development_access"] = (
        "1" if headers.get("x-adaos-development-access") == "1" else "0"
    )
    params["rt_ingress_epoch"] = ingress_epoch
    return f"http://127.0.0.1:{port}{path}?{urlencode(params)}"


def _safe_close(code: Any, reason: Any) -> tuple[int, str]:
    code = (
        int(code)
        if isinstance(code, int)
        and (
            code in {1000, 1001, 1002, 1003, 1007, 1008, 1009, 1011, 1012, 1013, 1014}
            or 3000 <= code <= 4999
        )
        else 1012
    )
    return code, safe_realtime_close_reason(
        reason, fallback="desktop_access_denied" if code == 1008 else "upstream_closed",
    )


class RouteAttachment:
    def __init__(
        self,
        session: "RootRouteSession",
        key: str,
        payload: dict[str, Any],
        target: str,
    ):
        self.session, self.key, self.target = session, key, target
        self.open_digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode()
        ).digest()
        self.queue: asyncio.Queue[tuple[dict[str, Any], int]] = asyncio.Queue(
            maxsize=64
        )
        self.task: asyncio.Task | None = None
        self.upstream = None
        self.ready = False
        self.closed = False
        self.partial: dict[str, Any] | None = None
        self.close_info: tuple[int, str] | None = None

    def enqueue(self, payload: dict[str, Any], size: int) -> bool:
        if (
            self.closed
            or self.queue.full()
            or self.session.pending_bytes + size > MAX_PENDING
        ):
            return False
        self.session.pending_bytes += size
        self.queue.put_nowait((payload, size))
        return True

    def _decode_frame(self, payload: dict[str, Any]) -> bytes | str:
        if payload.get("kind") == "bin" and isinstance(payload.get("data_b64"), str):
            return base64.b64decode(payload["data_b64"], validate=True)
        if payload.get("kind") == "text" and isinstance(payload.get("data"), str):
            return payload["data"]
        raise ValueError("route_frame_invalid")

    def _accept_chunk(self, payload: dict[str, Any]) -> bytes | str | None:
        ident, idx, total = payload.get("id"), payload.get("idx"), payload.get("total")
        kind = payload.get("kind")
        if (
            not isinstance(ident, str)
            or len(ident) > 96
            or type(idx) is not int
            or type(total) is not int
            or not 1 <= total <= 128
            or not 0 <= idx < total
        ):
            raise ValueError("route_chunk_invalid")
        part = self._decode_frame(payload)
        size = len(part if isinstance(part, bytes) else part.encode())
        if self.partial is None:
            if idx != 0:
                raise ValueError("route_chunk_gap")
            self.partial = {
                "id": ident,
                "total": total,
                "kind": kind,
                "parts": [],
                "bytes": 0,
            }
        current = self.partial
        if (
            current["id"] != ident
            or current["total"] != total
            or current["kind"] != kind
            or idx != len(current["parts"])
        ):
            raise ValueError("route_chunk_order_changed")
        if (
            self.session.partial_bytes + size > MAX_PENDING
            or current["bytes"] + size > MAX_FRAME
        ):
            raise ValueError("route_chunk_limit")
        current["parts"].append(part)
        current["bytes"] += size
        self.session.partial_bytes += size
        if len(current["parts"]) != total:
            return None
        result = (
            b"".join(current["parts"]) if kind == "bin" else "".join(current["parts"])
        )
        self.session.partial_bytes -= current["bytes"]
        self.partial = None
        return result

    async def send_upstream(self):
        while not self.closed:
            payload, size = await self.queue.get()
            self.session.pending_bytes -= size
            kind = payload.get("t")
            if kind == "close":
                return
            if kind == "resend_chunks":
                # This profile deliberately reconnects on an incomplete
                # wire frame; it does not replay an opaque semantic message.
                raise ValueError("route_chunk_resync_required")
            if kind == "chunk":
                frame = self._accept_chunk(payload)
                if frame is None:
                    continue
            elif kind == "frame" and self.partial is None:
                frame = self._decode_frame(payload)
            else:
                raise ValueError("route_frame_order_invalid")
            if isinstance(frame, bytes):
                await self.upstream.send_bytes(frame)
            else:
                await self.upstream.send_str(frame)

    async def receive_upstream(self):
        while not self.closed:
            message = await self.upstream.receive()
            if message.type in {WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED}:
                self.close_info = _safe_close(
                    message.data
                    if message.type == WSMsgType.CLOSE
                    else self.upstream.close_code,
                    message.extra if message.type == WSMsgType.CLOSE else None,
                )
                return
            if message.type not in {WSMsgType.BINARY, WSMsgType.TEXT}:
                if message.type == WSMsgType.ERROR:
                    raise RuntimeError("local_route_error")
                continue
            value = message.data
            binary = isinstance(value, bytes)
            if len(value if binary else value.encode()) > MAX_FRAME:
                raise ValueError("route_frame_limit")
            width = MAX_CHUNK if binary else 80_000
            if len(value) <= width:
                await self.session.reply(self.key, self.frame(value))
            else:
                ident = uuid.uuid4().hex
                total = (len(value) + width - 1) // width
                if total > 128:
                    raise ValueError("route_chunk_limit")
                for idx in range(total):
                    frame = self.frame(value[idx * width : (idx + 1) * width])
                    frame.update(t="chunk", id=ident, idx=idx, total=total)
                    await self.session.reply(self.key, frame)

    @staticmethod
    def frame(value: str | bytes) -> dict[str, Any]:
        if isinstance(value, bytes):
            return {
                "t": "frame",
                "kind": "bin",
                "data_b64": base64.b64encode(value).decode("ascii"),
            }
        return {"t": "frame", "kind": "text", "data": value}

    async def run(self):
        code, reason = 1012, "local_route_unavailable"
        try:
            async with self.session.http.ws_connect(
                self.target,
                max_msg_size=MAX_FRAME,
                heartbeat=10,
            ) as upstream:
                self.upstream = upstream
                self.ready = True
                await self.session.reply(self.key, self.open_ack())
                tasks = {
                    asyncio.create_task(self.send_upstream()),
                    asyncio.create_task(self.receive_upstream()),
                }
                try:
                    done, pending = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in done:
                        task.result()
                    code, reason = self.close_info or _safe_close(
                        upstream.close_code, None
                    )
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except WSServerHandshakeError as exc:
            if exc.status in {401, 403, 410}:
                code, reason = 1008, "desktop_access_denied"
            else:
                code, reason = 1012, "local_route_unavailable"
        except Exception as exc:
            _log.debug("local route detached: %s", type(exc).__name__)
        finally:
            if not self.closed:
                self.closed = True
                self.session.remember_closed(self.key, code, reason)
                with contextlib.suppress(Exception):
                    await self.session.reply(
                        self.key, {"t": "close", "code": code, "reason": reason}
                    )
            self.release_buffers()
            if self.session.routes.get(self.key) is self:
                self.session.routes.pop(self.key, None)

    def open_ack(self):
        return {
            "t": "open_ack",
            "carrier": "sidecar_route_v1",
            "route_epoch": self.session.epoch,
        }

    def release_buffers(self):
        while not self.queue.empty():
            _, size = self.queue.get_nowait()
            self.session.pending_bytes -= size
        if self.partial:
            self.session.partial_bytes -= self.partial["bytes"]
            self.partial = None

    async def close(self):
        self.closed = True
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.release_buffers()


class RootRouteSession:
    def __init__(
        self,
        *,
        hub_id: str,
        epoch: str,
        root_ws,
        http: ClientSession,
        owner_token: str,
        local_binding: Callable[[], dict[str, Any]],
    ):
        self.hub_id, self.epoch, self.root_ws, self.http = hub_id, epoch, root_ws, http
        self.owner_token, self.local_binding = owner_token, local_binding
        self.routes: dict[str, RouteAttachment] = {}
        self.closed_keys: dict[str, tuple[float, int, str]] = {}
        self.pending_bytes = 0
        self.partial_bytes = 0
        self.send_lock = asyncio.Lock()

    def remember_closed(self, key: str, code: int, reason: str):
        now = time.monotonic()
        self.closed_keys = {
            key: entry for key, entry in self.closed_keys.items() if now - entry[0] < 60
        }
        if len(self.closed_keys) >= 512:
            self.closed_keys.pop(next(iter(self.closed_keys)))
        self.closed_keys[key] = (now, code, reason)

    async def reply(self, key: str, payload: dict[str, Any]):
        encoded = json.dumps(
            {"route_epoch": self.epoch, "key": key, "payload": payload},
            separators=(",", ":"),
            ensure_ascii=False,
        )
        if len(encoded.encode()) > MAX_ENVELOPE:
            raise ValueError("route_envelope_limit")
        async with self.send_lock:
            await asyncio.wait_for(self.root_ws.send_str(encoded), timeout=3.0)

    async def receive(self, raw: str):
        size = len(raw.encode())
        if size > MAX_ENVELOPE:
            raise ValueError("route_envelope_limit")
        envelope = json.loads(raw)
        if not isinstance(envelope, dict) or envelope.get("route_epoch") != self.epoch:
            return
        key, payload = envelope.get("key"), envelope.get("payload")
        if (
            not isinstance(key, str)
            or not key.startswith(self.hub_id + "--")
            or not _EPOCH.fullmatch(key[len(self.hub_id) + 2 :])
            or not isinstance(payload, dict)
        ):
            return
        kind = payload.get("t")
        attachment = self.routes.get(key)
        if kind == "open":
            previous = self.closed_keys.get(key)
            if previous is not None and time.monotonic() - previous[0] < 60:
                await self.reply(
                    key, {"t": "close", "code": previous[1], "reason": previous[2]}
                )
                return
            if attachment is not None:
                digest = hashlib.sha256(
                    json.dumps(payload, sort_keys=True).encode()
                ).digest()
                if digest == attachment.open_digest and attachment.ready:
                    await self.reply(key, attachment.open_ack())
                return
            if len(self.routes) >= MAX_SESSIONS:
                await self.reply(
                    key, {"t": "close", "code": 1013, "reason": "sidecar_route_limit"}
                )
                return
            try:
                binding = await asyncio.wait_for(
                    asyncio.to_thread(self.local_binding), timeout=0.75
                )
                target = local_route_target(
                    payload, owner_token=self.owner_token, **binding
                )
            except (ValueError, PermissionError):
                await self.reply(
                    key, {"t": "close", "code": 1008, "reason": "route_not_admitted"}
                )
                return
            except Exception:
                await self.reply(
                    key,
                    {
                        "t": "close",
                        "code": 1012,
                        "reason": "sidecar_ingress_unavailable",
                    },
                )
                return
            attachment = RouteAttachment(self, key, payload, target)
            self.routes[key] = attachment
            attachment.task = asyncio.create_task(attachment.run())
        elif attachment is not None:
            if kind == "close":
                self.routes.pop(key, None)
                self.remember_closed(key, 1000, "browser_closed")
                await attachment.close()
            elif kind in {"frame", "chunk", "resend_chunks"}:
                if not attachment.enqueue(payload, size):
                    self.routes.pop(key, None)
                    self.remember_closed(key, 1013, "sidecar_route_pressure")
                    await attachment.close()
                    await self.reply(
                        key,
                        {
                            "t": "close",
                            "code": 1013,
                            "reason": "sidecar_route_pressure",
                        },
                    )

    async def close(self):
        attachments = tuple(self.routes.values())
        self.routes.clear()
        await asyncio.gather(*(a.close() for a in attachments), return_exceptions=True)


def _local_binding() -> dict[str, Any]:
    from adaos.services.realtime_sidecar import _load_realtime_sidecar_diag_record

    _, record = _load_realtime_sidecar_diag_record()
    generation = os.getenv("ADAOS_REALTIME_LAUNCH_GENERATION") or ""
    if (
        not generation
        or not isinstance(record, dict)
        or record.get("launch_generation") != generation
        or not isinstance(record.get("ts"), (int, float))
        or not -1 <= time.time() - record["ts"] <= 6
    ):
        raise RuntimeError("sidecar_ingress_not_observed")
    epoch = record.get("transport_epoch")
    if not isinstance(epoch, str) or not epoch:
        raise RuntimeError("sidecar_ingress_epoch_missing")
    result: dict[str, Any] = {"ingress_epoch": epoch}
    contract = record.get("route_tunnel_contract") or {}
    for kind in ("ws", "yws"):
        entry = contract.get(kind) or {}
        listener = entry.get("listener") or {}
        port = listener.get("port")
        if (
            entry.get("listener_ready") is not True
            or listener.get("host") not in {"127.0.0.1", "localhost"}
            or type(port) is not int
            or not 1 <= port <= 65535
        ):
            raise RuntimeError("sidecar_ingress_listener_not_ready")
        result[f"{kind}_port"] = port
    return result


def _write_state(path: Path, value: dict[str, Any]):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".next")
    temp.write_text(json.dumps(value, separators=(",", ":")), encoding="utf-8")
    os.replace(temp, path)


async def run_worker():
    from adaos.services.realtime_sidecar import (
        _sidecar_lifecycle_report_target,
        _sidecar_lifecycle_ssl_context,
        resolve_realtime_remote_candidates,
    )
    from adaos.services.runtime_paths import current_base_dir

    target = _sidecar_lifecycle_report_target()
    token = str(os.getenv("ADAOS_TOKEN") or "").strip()
    if target is None or not token:
        raise RuntimeError("sidecar_root_route_requires_hub_identity")
    base_url, ca, cert, key = target
    ssl_context = _sidecar_lifecycle_ssl_context(ca)
    ssl_context.load_cert_chain(certfile=str(cert), keyfile=str(key))
    origins = {
        (parsed.hostname, parsed.port or 443)
        for value in resolve_realtime_remote_candidates()
        if (parsed := urlsplit(value)).scheme == "wss"
    }
    path = current_base_dir() / "state" / "realtime" / "root-route.json"
    trace = TraceConfig()

    async def no_redirect(*_args):
        raise RuntimeError("sidecar_route_redirect_rejected")

    trace.on_request_redirect.append(no_redirect)
    timeout = ClientTimeout(total=5, connect=3)
    generation = os.getenv("ADAOS_REALTIME_LAUNCH_GENERATION") or ""
    async with ClientSession(
        timeout=timeout, trust_env=False, trace_configs=[trace]
    ) as http:

        async def mtls(operation, data):
            async with http.post(
                base_url + "/v1/hub/realtime/route/" + operation,
                json=data,
                ssl=ssl_context,
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise RuntimeError(f"sidecar_route_{operation}_{response.status}")
                raw = await response.content.read(16385)
                if len(raw) > 16384:
                    raise ValueError("sidecar_route_response_limit")
                return json.loads(raw)

        delay = 1.0
        while True:
            session = None
            active_since = None
            try:
                await asyncio.wait_for(asyncio.to_thread(_local_binding), timeout=0.75)
                lease = await mtls("lease", {})
                url = urlsplit(lease["route_ws_url"])
                epoch = lease.get("route_epoch")
                if (
                    lease.get("schema") != SCHEMA
                    or not isinstance(epoch, str)
                    or not _EPOCH.fullmatch(epoch)
                    or url.scheme != "wss"
                    or (url.hostname, url.port or 443) not in origins
                    or url.path != "/v1/realtime-sidecar/route"
                    or url.query
                    or url.fragment
                    or url.username
                    or url.password
                ):
                    raise ValueError("sidecar_route_lease_identity_mismatch")
                hub_id = lease.get("hub_id")
                if not isinstance(hub_id, str) or not re.fullmatch(
                    r"[A-Za-z0-9_-]{1,128}", hub_id
                ):
                    raise ValueError("sidecar_route_hub_identity_invalid")
                async with http.ws_connect(
                    lease["route_ws_url"],
                    headers={"Authorization": "Bearer " + lease["token"]},
                    heartbeat=5,
                    max_msg_size=MAX_ENVELOPE,
                ) as root_ws:
                    ready = await asyncio.wait_for(root_ws.receive_json(), timeout=5)
                    if ready != {"t": "ready", "schema": SCHEMA, "route_epoch": epoch}:
                        raise ValueError("sidecar_route_gateway_not_ready")
                    session = RootRouteSession(
                        hub_id=hub_id,
                        epoch=epoch,
                        root_ws=root_ws,
                        http=http,
                        owner_token=token,
                        local_binding=_local_binding,
                    )
                    active_since = time.monotonic()

                    async def renew():
                        while True:
                            await asyncio.sleep(5)
                            result = await mtls(
                                "renew",
                                {
                                    "route_epoch": epoch,
                                    "generation": lease["generation"],
                                },
                            )
                            if result.get("accepted") is not True:
                                raise RuntimeError("sidecar_route_lease_not_current")

                    async def diag():
                        while True:
                            await asyncio.to_thread(
                                _write_state,
                                path,
                                {
                                    "schema": SCHEMA,
                                    "owner": "sidecar",
                                    "ready": True,
                                    "epoch": epoch,
                                    "active_session_total": len(session.routes),
                                    "observed_at": time.time(),
                                    "launch_generation": generation,
                                },
                            )
                            await asyncio.sleep(1)

                    async def receive():
                        async for frame in root_ws:
                            if frame.type == WSMsgType.TEXT:
                                await session.receive(frame.data)

                    tasks = {
                        asyncio.create_task(renew()),
                        asyncio.create_task(diag()),
                        asyncio.create_task(receive()),
                    }
                    try:
                        done, _ = await asyncio.wait(
                            tasks, return_when=asyncio.FIRST_COMPLETED
                        )
                        for task in done:
                            task.result()
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log.info("independent Root route unavailable: %s", type(exc).__name__)
            finally:
                if session is not None:
                    await session.close()
                await asyncio.to_thread(
                    _write_state,
                    path,
                    {
                        "schema": SCHEMA,
                        "owner": "sidecar",
                        "ready": False,
                        "epoch": None,
                        "observed_at": time.time(),
                        "launch_generation": generation,
                    },
                )
            if active_since is not None and time.monotonic() - active_since >= 15:
                delay = 1.0
            else:
                delay = min(30.0, delay * 1.6)
            await asyncio.sleep(delay)


if __name__ == "__main__":
    asyncio.run(run_worker())
