"""Opt-in sidecar RTC peer owner, independent of the Core runtime instance.

The qualified slice is the events carrier only. Commands and subscriptions
still execute through the existing authenticated Core events websocket.
The worker never upgrades a desktop credential to a node-owner credential,
never buffers/replays a business command across an attachment loss, and
does not claim Yjs or media authority.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, ClientTimeout, TraceConfig, WSMsgType, web
from aiortc import (
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.sdp import candidate_from_sdp

_log = logging.getLogger("adaos.realtime.rtc")
PROFILE = "adaos.realtime.rtc.events-bridge.v1"
CONTROL_PATH = "/v1/rtc"
MAX_PEERS = 32
MAX_FRAME_BYTES = 512 * 1024
MAX_COMMANDS = 32
_ID = re.compile(r"^[A-Za-z0-9_.:@-]{1,192}$")


def rtc_sidecar_enabled() -> bool:
    return str(os.getenv("ADAOS_REALTIME_RTC_OWNER") or "").strip().lower() == "sidecar"


def rtc_control_port() -> int:
    value = int(os.getenv("ADAOS_REALTIME_RTC_CONTROL_PORT") or "7427")
    if not 1 <= value <= 65535:
        raise ValueError("invalid_rtc_control_port")
    return value


def _identity(value: Any) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("invalid_rtc_identity")
    return value


def _credential(
    payload: dict[str, Any], owner_token: str
) -> tuple[dict[str, str], str]:
    kind, value = payload.get("kind"), payload.get("value")
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 2048
        or any(c in value for c in "\r\n")
    ):
        raise ValueError("invalid_rtc_credential")
    if kind == "desktop" and value.startswith("adaos-desktop-v1."):
        headers = {"desktop_token": value}
    elif kind == "owner" and hmac.compare_digest(value, owner_token):
        headers = {"token": value}
    else:
        raise ValueError("rtc_credential_not_admitted")
    return headers, hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()


def _ice_configuration(raw: Any) -> RTCConfiguration:
    servers = []
    if raw is None:
        raw = [{"urls": ["stun:stun.l.google.com:19302"]}]
    if not isinstance(raw, list) or len(raw) > 8:
        raise ValueError("invalid_rtc_ice_configuration")
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("invalid_rtc_ice_server")
        urls = entry.get("urls")
        if (
            not isinstance(urls, list)
            or not 1 <= len(urls) <= 8
            or any(
                not isinstance(url, str)
                or len(url) > 512
                or not url.startswith(("stun:", "turn:", "turns:"))
                for url in urls
            )
        ):
            raise ValueError("invalid_rtc_ice_server")
        servers.append(
            RTCIceServer(
                urls=urls,
                username=entry.get("username"),
                credential=entry.get("credential"),
            )
        )
    return RTCConfiguration(iceServers=servers)


class SidecarPeer:
    def __init__(
        self,
        worker: "RtcWorker",
        *,
        peer_id: str,
        generation: str,
        webspace: str,
        headers: dict[str, str],
        credential_digest: str,
        expires_at: float | None,
        configuration: RTCConfiguration,
    ):
        self.worker = worker
        self.peer_id = peer_id
        self.generation = generation
        self.webspace = webspace
        self.headers = headers
        self.credential_digest = credential_digest
        self.expires_at = expires_at
        self.pc = RTCPeerConnection(configuration)
        self.events = None
        self.bootstrap_yjs = None
        self.bridge_task: asyncio.Task | None = None
        self.upstream = None
        self.attach_epoch = 0
        self.commands: set[asyncio.Task] = set()
        self.topics: set[str] = set()
        self.send_lock = asyncio.Lock()
        self.offer_lock = asyncio.Lock()
        self.closed = False
        self.terminal = False
        self.created_at = time.monotonic()

        @self.pc.on("connectionstatechange")
        def connection_state_changed():
            if self.pc.connectionState in {"failed", "closed"} and not self.closed:
                asyncio.create_task(self.close())

        @self.pc.on("datachannel")
        def datachannel(channel):
            if channel.label == "events" and self.events is None:
                self.events = channel
                channel.on("message", self.on_message)
                channel.on("open", lambda: self.status(self.upstream is not None))
                channel.on("close", lambda: asyncio.create_task(self.close()))
                self.bridge_task = asyncio.create_task(self.bridge_loop())
            elif channel.label == "yjs" and self.bootstrap_yjs is None:
                # Legacy readiness channel only. No room is attached; the
                # explicit profile instructs the browser to use YWS.
                self.bootstrap_yjs = channel
                channel.on("message", lambda _data: channel.close())
            else:
                channel.close()

    def send_browser(self, message: dict[str, Any] | str) -> None:
        channel = self.events
        if self.closed or channel is None or channel.readyState != "open":
            return
        if channel.bufferedAmount > 4 * 1024 * 1024:
            # Close only this overloaded peer. Do not grow an unbounded
            # outbound queue or block another connection's relay.
            asyncio.create_task(self.close())
            return
        try:
            text = (
                message
                if isinstance(message, str)
                else json.dumps(message, separators=(",", ":"))
            )
            if len(text.encode()) > MAX_FRAME_BYTES:
                asyncio.create_task(self.close())
                return
            channel.send(text)
        except Exception:
            asyncio.create_task(self.close())

    def status(self, ready: bool) -> None:
        self.send_browser(
            {
                "ch": "transport",
                "t": "status",
                "profile": PROFILE,
                "peer_epoch": self.worker.epoch,
                "generation_id": self.generation,
                "events_ready": ready,
                "sync_ready": False,
                "media_ready": False,
                "attachment_epoch": self.attach_epoch,
            }
        )

    def reject_unsent(self, command_id: Any, reason: str) -> None:
        self.send_browser(
            {"ch": "events", "t": "ack", "id": command_id, "ok": False, "error": reason}
        )

    def on_message(self, raw: Any) -> None:
        if (
            self.closed
            or not isinstance(raw, str)
            or len(raw.encode()) > MAX_FRAME_BYTES
        ):
            return
        try:
            msg = json.loads(raw)
            if not isinstance(msg, dict):
                return
        except ValueError:
            return
        if msg.get("type") in {"subscribe", "unsubscribe"}:
            topics = msg.get("topics")
            if not isinstance(topics, list) or not all(
                isinstance(t, str) and 0 < len(t) <= 256 for t in topics[:129]
            ):
                return
            if len(topics) > 128:
                return
            if msg["type"] == "subscribe":
                updated = self.topics | set(topics)
                if len(updated) > 128:
                    return
                self.topics = updated
            else:
                self.topics.difference_update(topics)
            # Only the desired subscriptions are persistent. They will be
            # admitted again by Core after a new bridge hello.
            if self.upstream is not None:
                if len(self.commands) < MAX_COMMANDS:
                    self.queue_send(msg)
                else:
                    # Re-admit the desired topic set instead of silently
                    # losing a declaration under command pressure.
                    asyncio.create_task(self.upstream.close())
            return
        if msg.get("ch") != "events" or msg.get("t") != "cmd":
            return
        command_id = msg.get("id")
        kind = msg.get("kind")
        if not isinstance(command_id, (str, int)) or len(str(command_id)) > 192:
            return
        if not isinstance(kind, str) or len(kind) > 256 or kind.startswith("rtc."):
            self.reject_unsent(command_id, "rtc_signaling_requires_control")
            return
        payload = msg.get("payload") or {}
        if not isinstance(payload, dict):
            self.reject_unsent(command_id, "invalid_command_payload")
            return
        if self.upstream is None:
            self.reject_unsent(command_id, "core_bridge_unavailable")
            return
        if len(self.commands) >= MAX_COMMANDS:
            self.reject_unsent(command_id, "command_queue_full")
            return
        msg["payload"] = {
            **payload,
            "webspace_id": payload.get("webspace_id") or self.webspace,
        }
        self.queue_send(msg)

    def queue_send(self, msg: dict[str, Any]) -> None:
        upstream, epoch = self.upstream, self.attach_epoch

        async def send_once():
            async with self.send_lock:
                if (
                    self.closed
                    or self.upstream is not upstream
                    or self.attach_epoch != epoch
                ):
                    if msg.get("t") == "cmd":
                        self.reject_unsent(msg.get("id"), "core_bridge_unavailable")
                    return
                try:
                    await upstream.send_json(msg)
                except Exception:
                    # Once a send started the outcome is uncertain. Never
                    # fabricate a rejection or replay it on the next bridge.
                    await upstream.close()

        task = asyncio.create_task(send_once())
        self.commands.add(task)
        task.add_done_callback(self.commands.discard)

    async def bridge_loop(self) -> None:
        disconnected_at = time.monotonic()
        delay = 0.25
        while not self.closed and not self.terminal:
            if self.expires_at is not None and time.time() >= self.expires_at:
                self.terminal = True
                break
            if time.monotonic() - disconnected_at > 120:
                break
            ws = None
            try:
                ws = await self.worker.http.ws_connect(
                    self.worker.bridge_url,
                    params=self.headers,
                    autoping=True,
                    heartbeat=10,
                    max_msg_size=MAX_FRAME_BYTES,
                )
                hello_id = "bridge:" + uuid.uuid4().hex
                await ws.send_json(self.hello_message(hello_id))
                hello = await asyncio.wait_for(ws.receive(), timeout=3.0)
                if hello.type != WSMsgType.TEXT:
                    if ws.close_code == 1008:
                        self.terminal = True
                    raise RuntimeError("bridge_hello_unavailable")
                response = json.loads(hello.data)
                if response.get("id") != hello_id or response.get("ok") is not True:
                    if (
                        response.get("id") == hello_id
                        and response.get("error") != "core_bridge_inactive"
                    ):
                        self.terminal = True
                    raise RuntimeError("bridge_hello_denied")
                self.attach_epoch += 1
                self.upstream = ws
                self.status(True)
                delay = 0.25
                if self.topics:
                    async with self.send_lock:
                        await ws.send_json(
                            {
                                "type": "subscribe",
                                "topics": sorted(self.topics),
                                "refresh": True,
                            }
                        )
                await self.read_bridge(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log.debug("RTC bridge attachment unavailable: %s", type(exc).__name__)
            finally:
                if ws is not None and self.upstream is ws:
                    self.upstream = None
                    self.status(False)
                    disconnected_at = time.monotonic()
                if ws is not None:
                    with contextlib.suppress(Exception):
                        await ws.close()
            if self.terminal or self.closed:
                break
            await asyncio.sleep(delay)
            delay = min(3.0, delay * 1.5)
        if not self.closed:
            asyncio.create_task(self.close())

    def hello_message(self, ident: str) -> dict[str, Any]:
        return {
            "ch": "events",
            "t": "cmd",
            "id": ident,
            "kind": "rtc.bridge.hello",
            "payload": {"webspace_id": self.webspace},
        }

    async def read_bridge(self, ws) -> None:
        # Renew authorization while Core is available, including idle peers.
        # The bridge ACK is consumed locally, not exposed as a browser ACK.
        next_check = time.monotonic() + 15
        pending: str | None = None
        while not self.closed:
            if self.expires_at is not None and time.time() >= self.expires_at:
                self.terminal = True
                return
            if time.monotonic() >= next_check:
                if pending is not None:
                    return
                pending = "bridge:" + uuid.uuid4().hex
                async with self.send_lock:
                    await ws.send_json(self.hello_message(pending))
                next_check = time.monotonic() + 3
            timeout = max(0.01, next_check - time.monotonic())
            try:
                frame = await asyncio.wait_for(ws.receive(), timeout=timeout)
            except asyncio.TimeoutError:
                continue
            if frame.type != WSMsgType.TEXT:
                if ws.close_code == 1008:
                    self.terminal = True
                return
            try:
                parsed = json.loads(frame.data)
            except ValueError:
                continue
            if (
                pending is not None
                and isinstance(parsed, dict)
                and parsed.get("id") == pending
            ):
                if parsed.get("ok") is not True:
                    self.terminal = parsed.get("error") != "core_bridge_inactive"
                    return
                pending = None
                next_check = time.monotonic() + 15
                continue
            self.send_browser(frame.data)
            if (
                isinstance(parsed, dict)
                and parsed.get("error") == "core_bridge_inactive"
            ):
                return

    async def offer(self, sdp: str) -> dict[str, Any]:
        async with self.offer_lock:
            await self.pc.setRemoteDescription(
                RTCSessionDescription(type="offer", sdp=sdp)
            )
            await self.pc.setLocalDescription(await self.pc.createAnswer())
            return {
                "sdp": self.pc.localDescription.sdp,
                "type": "answer",
                "realtime_profile": PROFILE,
                "peer_owner": "sidecar",
                "peer_epoch": self.worker.epoch,
                "sync_carrier": "yws_only",
                "media_carrier": "http_only",
            }

    async def close(self):
        if self.closed:
            return
        self.closed = True
        if self.worker.peers.get(self.peer_id) is self:
            self.worker.peers.pop(self.peer_id, None)
        if self.bridge_task and self.bridge_task is not asyncio.current_task():
            self.bridge_task.cancel()
            await asyncio.gather(self.bridge_task, return_exceptions=True)
        for task in tuple(self.commands):
            task.cancel()
        if self.commands:
            await asyncio.gather(*tuple(self.commands), return_exceptions=True)
        self.headers.clear()
        await self.pc.close()


class RtcWorker:
    def __init__(self, *, bridge_port: int, token: str, control_token: str):
        if not token or not control_token or not 1 <= bridge_port <= 65535:
            raise ValueError("rtc_worker_requires_local_bridge_and_token")
        self.bridge_url = f"http://127.0.0.1:{bridge_port}/ws"
        self.token = token
        self.control_token = control_token
        self.epoch = uuid.uuid4().hex
        self.peers: dict[str, SidecarPeer] = {}
        self.http: ClientSession | None = None
        self._lock = asyncio.Lock()

    def snapshot(self) -> dict[str, Any]:
        return {
            "schema": PROFILE,
            "owner": "sidecar",
            "ready": self.http is not None,
            "epoch": self.epoch,
            "active_peer_total": len(self.peers),
            "attached_events_total": sum(
                peer.upstream is not None for peer in self.peers.values()
            ),
            "capabilities": {"events": True, "sync": False, "media": False},
            "observed_at": time.time(),
            "launch_generation": os.getenv("ADAOS_REALTIME_LAUNCH_GENERATION") or "",
        }

    async def start(self) -> None:
        trace = TraceConfig()

        async def no_redirect(*_args):
            raise RuntimeError("rtc_bridge_redirect_rejected")

        trace.on_request_redirect.append(no_redirect)
        self.http = ClientSession(
            timeout=ClientTimeout(total=5, connect=3),
            trust_env=False,
            trace_configs=[trace],
        )

    async def close(self) -> None:
        await asyncio.gather(
            *(peer.close() for peer in tuple(self.peers.values())),
            return_exceptions=True,
        )
        if self.http is not None:
            await self.http.close()
            self.http = None

    async def handle_offer(self, data: dict[str, Any]) -> dict[str, Any]:
        peer_id = _identity(data.get("peer_id"))
        generation = _identity(data.get("generation_id"))
        webspace = _identity(data.get("webspace_id"))
        sdp = data.get("sdp")
        if (
            not isinstance(sdp, str)
            or not sdp
            or len(sdp.encode()) > 256 * 1024
            or data.get("type") != "offer"
        ):
            raise ValueError("invalid_rtc_offer")
        headers, digest = _credential(data.get("credential") or {}, self.token)
        expires = data.get("expires_at")
        if expires is not None and (
            type(expires) not in (float, int)
            or not time.time() < expires < time.time() + 365 * 86400
        ):
            raise ValueError("rtc_credential_expired")
        mode = data.get("negotiation_mode")
        async with self._lock:
            peer = self.peers.get(peer_id)
            if peer is not None and generation == peer.generation:
                if (
                    digest != peer.credential_digest
                    or webspace != peer.webspace
                    or mode not in {"renegotiate", "ice_restart"}
                ):
                    raise ValueError("rtc_peer_scope_or_generation_conflict")
            else:
                if mode not in {"fresh_peer", None, ""}:
                    raise ValueError("rtc_peer_generation_missing")
                if peer is not None:
                    await peer.close()
                if len(self.peers) >= MAX_PEERS:
                    raise ValueError("rtc_peer_limit")
                peer = SidecarPeer(
                    self,
                    peer_id=peer_id,
                    generation=generation,
                    webspace=webspace,
                    headers=headers,
                    credential_digest=digest,
                    expires_at=expires,
                    configuration=_ice_configuration(data.get("ice_servers")),
                )
                self.peers[peer_id] = peer
        try:
            return await asyncio.wait_for(peer.offer(sdp), timeout=15)
        except BaseException:
            await peer.close()
            raise

    async def handle_ice(self, data: dict[str, Any]) -> dict[str, Any]:
        peer = self.peers.get(_identity(data.get("peer_id")))
        if peer is None or peer.generation != _identity(data.get("generation_id")):
            raise ValueError("rtc_peer_generation_missing")
        _headers, digest = _credential(data.get("credential") or {}, self.token)
        if not hmac.compare_digest(digest, peer.credential_digest):
            raise ValueError("rtc_peer_credential_changed")
        raw = data.get("candidate")
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("candidate"), str)
            or len(raw["candidate"]) > 4096
        ):
            raise ValueError("invalid_rtc_ice_candidate")
        candidate = candidate_from_sdp(raw["candidate"].removeprefix("candidate:"))
        candidate.sdpMid = raw.get("sdpMid")
        candidate.sdpMLineIndex = raw.get("sdpMLineIndex")
        await peer.pc.addIceCandidate(candidate)
        return {"accepted": True}

    def app(self) -> web.Application:
        app = web.Application(client_max_size=512 * 1024)

        async def control(request: web.Request) -> web.Response:
            presented = request.headers.get("X-AdaOS-Realtime-Control", "")
            if not hmac.compare_digest(presented, self.control_token):
                return web.json_response(
                    {"error": "rtc_control_auth_required"}, status=401
                )
            try:
                action = request.match_info["action"]
                if action == "status" and request.method == "GET":
                    return web.json_response(self.snapshot())
                if request.method != "POST" or action not in {"offer", "ice"}:
                    return web.json_response(
                        {"error": "rtc_control_unknown"}, status=404
                    )
                data = await request.json()
                if not isinstance(data, dict):
                    raise ValueError("invalid_rtc_control_payload")
                result = await (
                    self.handle_offer(data)
                    if action == "offer"
                    else self.handle_ice(data)
                )
                return web.json_response(result)
            except ValueError:
                return web.json_response({"error": "rtc_control_conflict"}, status=409)
            except Exception as exc:
                _log.warning("RTC control request failed: %s", type(exc).__name__)
                return web.json_response(
                    {"error": "rtc_control_unavailable"}, status=503
                )

        app.router.add_route("*", CONTROL_PATH + "/{action}", control)
        return app


def _write_diagnostic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".next")
    temporary.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    os.replace(temporary, path)


async def run_worker() -> None:
    from adaos.services.runtime_paths import current_base_dir

    token = str(os.getenv("ADAOS_TOKEN") or "").strip()
    port = int(
        os.getenv("ADAOS_REALTIME_ROUTE_WS_PORT")
        or str(int(os.getenv("ADAOS_REALTIME_PORT") or "7422") + 1)
    )
    worker = RtcWorker(
        bridge_port=port,
        token=token,
        control_token=str(os.getenv("ADAOS_REALTIME_RTC_CONTROL_TOKEN") or ""),
    )
    await worker.start()
    runner = web.AppRunner(worker.app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", rtc_control_port())
    await site.start()
    path = current_base_dir() / "state" / "realtime" / "rtc-peer.json"
    try:
        while True:
            await asyncio.to_thread(_write_diagnostic, path, worker.snapshot())
            stale = [
                peer
                for peer in worker.peers.values()
                if (
                    peer.expires_at is not None
                    and peer.expires_at <= time.time()
                    or peer.events is None
                    and time.monotonic() - peer.created_at > 45
                )
            ]
            for peer in stale:
                await peer.close()
            await asyncio.sleep(1)
    finally:
        await runner.cleanup()
        await worker.close()


if __name__ == "__main__":
    asyncio.run(run_worker())
