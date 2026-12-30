"""Android-owned AdaOS loopback runtime used by the experimental APK."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import platform
import socket
import struct
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import y_py as Y

from .ystore import AndroidYStore
from .skills import AndroidSkillError, AndroidSkillRuntime
from .member_link import AndroidMemberLink
from .resources import AndroidResourceSampler
from .voice_runtime import AndroidVoicePolicyStore

_ALLOWED_ORIGINS = {
    "https://inimatic.com",
    "https://www.inimatic.com",
    "http://localhost:4200",
    "http://127.0.0.1:4200",
    "http://localhost:8100",
    "http://127.0.0.1:8100",
}
_WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WEBSOCKET_MESSAGE_BYTES = 4 * 1024 * 1024
_MAX_INBOUND_YJS_UPDATE_BYTES = 512 * 1024
_WEBSOCKET_SEND_TIMEOUT_SECONDS = 1.0
_MAX_YJS_UPDATES = 512
_MAX_YJS_JOURNAL_BYTES = 8 * 1024 * 1024
_MAX_LOOPBACK_REQUEST_THREADS = 32
_LOOPBACK_ACCEPT_BACKLOG = 16
_DEFAULT_MEMBER_ROOT_URL = "https://ru.api.inimatic.com"
_BUNDLE_ROOT = Path(__file__).with_name("bundle")
_SKILL_WEBUI_FILES = (
    ("web_desktop_skill", "web_desktop_skill.webui.json"),
    ("subnet_env", "subnet_env.webui.json"),
    ("weather_skill", "weather_skill.webui.json"),
    ("web_desktop_runtime_skill", "web_desktop_runtime_skill.webui.json"),
    ("browsers_skill", "browsers_skill.webui.json"),
    ("voice_assistant", "voice_assistant.webui.json"),
    ("notebook_skill", "notebook_skill.webui.json"),
)

_lock = threading.RLock()
_yjs_lock = threading.RLock()
_server: ThreadingHTTPServer | None = None
_thread: threading.Thread | None = None
_runtime: dict[str, Any] = {}
_desktop_snapshot: dict[str, Any] = {}
_base_yjs_update = b""
_ystore: AndroidYStore | None = None
_skills: AndroidSkillRuntime | None = None
_member_link: AndroidMemberLink | None = None
_voice_policy: AndroidVoicePolicyStore | None = None
_install_descriptor: dict[str, Any] = {}
_websocket_peers: set["_WebSocketPeer"] = set()
_resource_sampler = AndroidResourceSampler()
_dialog_command_slot = threading.BoundedSemaphore(1)
_stt_model_lock = threading.RLock()
_stt_model_install: dict[str, Any] = {"state": "idle"}


class _LoopbackServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = _LOOPBACK_ACCEPT_BACKLOG

    def __init__(self, *args: Any, web_client_origin: str, **kwargs: Any) -> None:
        self.allowed_origins = _ALLOWED_ORIGINS | {web_client_origin}
        self._request_slots = threading.BoundedSemaphore(
            _MAX_LOOPBACK_REQUEST_THREADS
        )
        self._request_metrics_lock = threading.Lock()
        self._active_request_threads = 0
        self._peak_request_threads = 0
        self._rejected_requests = 0
        super().__init__(*args, **kwargs)

    def process_request(self, request: socket.socket, client_address: Any) -> None:
        if not self._request_slots.acquire(blocking=False):
            with self._request_metrics_lock:
                self._rejected_requests += 1
            self.shutdown_request(request)
            return
        with self._request_metrics_lock:
            self._active_request_threads += 1
            self._peak_request_threads = max(
                self._peak_request_threads,
                self._active_request_threads,
            )
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release_request_slot()
            raise

    def process_request_thread(
        self,
        request: socket.socket,
        client_address: Any,
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release_request_slot()

    def _release_request_slot(self) -> None:
        with self._request_metrics_lock:
            self._active_request_threads = max(0, self._active_request_threads - 1)
        self._request_slots.release()

    def resource_snapshot(self) -> dict[str, int]:
        with self._request_metrics_lock:
            return {
                "active_request_threads": self._active_request_threads,
                "peak_request_threads": self._peak_request_threads,
                "request_thread_limit": _MAX_LOOPBACK_REQUEST_THREADS,
                "rejected_requests": self._rejected_requests,
                "accept_backlog_limit": _LOOPBACK_ACCEPT_BACKLOG,
            }

    def wait_for_request_threads(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            with self._request_metrics_lock:
                if self._active_request_threads == 0:
                    return True
            time.sleep(0.01)
        with self._request_metrics_lock:
            return self._active_request_threads == 0


class _WebSocketPeer:
    def __init__(
        self,
        connection: socket.socket,
        kind: str,
        *,
        origin: str = "",
        user_agent: str = "",
    ) -> None:
        self.connection = connection
        self.kind = kind
        self.origin = origin
        self.user_agent = user_agent
        self.connected_at = time.time()
        self.device_id = ""
        self.client_id = ""
        self.webspace_id = "desktop"
        self.browser_family = ""
        self.name = ""
        self.send_lock = threading.Lock()
        self.closed = False
        self._configure_send_timeout()

    def _configure_send_timeout(self) -> None:
        """Bound writes without changing the blocking timeout used by reads."""

        try:
            if platform.system() == "Windows":
                timeout: int | bytes = max(
                    1,
                    int(_WEBSOCKET_SEND_TIMEOUT_SECONDS * 1000),
                )
            else:
                seconds = int(_WEBSOCKET_SEND_TIMEOUT_SECONDS)
                microseconds = int(
                    (_WEBSOCKET_SEND_TIMEOUT_SECONDS - seconds) * 1_000_000
                )
                timeout = struct.pack("ll", seconds, microseconds)
            self.connection.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_SNDTIMEO,
                timeout,
            )
        except (AttributeError, OSError, TypeError, struct.error):
            # Some test doubles and embedded socket implementations don't
            # expose SO_SNDTIMEO. Their send failure is still handled below.
            pass

    def _abort_locked(self) -> None:
        self.closed = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def send(self, opcode: int, payload: bytes = b"") -> None:
        if self.closed:
            return
        frame = _encode_websocket_frame(opcode, payload)
        with self.send_lock:
            if self.closed:
                return
            try:
                self.connection.sendall(frame)
            except OSError:
                self._abort_locked()

    def close(self, code: int | None = None, reason: str = "") -> None:
        with self.send_lock:
            if self.closed:
                return
            self.closed = True
            if code is not None:
                close_reason = str(reason or "").encode("utf-8")[:123]
                try:
                    self.connection.sendall(
                        _encode_websocket_frame(
                            0x8,
                            struct.pack("!H", max(1000, int(code))) + close_reason,
                        )
                    )
                except OSError:
                    pass
            self._abort_locked()


class _Handler(BaseHTTPRequestHandler):
    server_version = "AdaOSAndroidPoC/0.2"
    protocol_version = "HTTP/1.1"

    def do_OPTIONS(self) -> None:  # noqa: N802 - stdlib HTTP API
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Accept, Authorization, Content-Type, If-None-Match, X-AdaOS-Device-Id, "
            "X-AdaOS-Token, X-AdaOS-Trace-Id",
        )
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802 - stdlib HTTP API
        request = urlsplit(self.path)
        path = request.path.rstrip("/") or "/"
        if str(self.headers.get("Upgrade") or "").strip().lower() == "websocket":
            if path == "/ws":
                self._serve_websocket("control")
                return
            if path == "/yws" or path.startswith("/yws/"):
                room_spec = path.removeprefix("/yws/") or "desktop"
                room, separator, generation_text = room_spec.partition("~g")
                if room != "desktop":
                    self._json(404, {"ok": False, "error": "webspace_not_found", "webspace_id": room})
                    return
                requested_generation: int | None = None
                if separator:
                    try:
                        requested_generation = max(1, int(generation_text))
                    except (TypeError, ValueError):
                        self._json(
                            400,
                            {
                                "ok": False,
                                "error": "ystore_generation_invalid",
                                "generation": generation_text,
                            },
                        )
                        return
                current_generation = (
                    int(_ystore.stats().get("generation") or 1)
                    if _ystore is not None
                    else 1
                )
                reject_reason = ""
                if (
                    requested_generation is not None
                    and requested_generation != current_generation
                ):
                    reject_reason = (
                        "ystore_generation_mismatch:"
                        f"{requested_generation}->{current_generation}"
                    )
                self._serve_websocket("yjs", reject_reason=reject_reason)
                return
            self._json(404, {"ok": False, "error": "websocket_route_not_found", "path": path})
            return

        if path in {"/api/ping", "/healthz"}:
            status_code, payload = _loopback_ping_payload()
            if status_code != 200:
                self.close_connection = True
            self._json(status_code, payload)
            return
        if path == "/api/node/status":
            self._json(200, _node_status())
            return
        if path == "/api/node/member/status":
            self._json(200, _member_link_snapshot())
            return
        if path == "/api/node/member/mtls/status":
            self._json(200, _member_link_mtls_status())
            return
        if path == "/api/node/member/mtls/probe":
            self._json(200, _member_link_mtls_probe())
            return
        if path == "/api/node/voice/listening":
            if _voice_policy is None:
                self._json(503, {"ok": False, "error": "voice_policy_not_ready"})
                return
            _refresh_android_stt_policy()
            self._json(
                200,
                {
                    "ok": True,
                    "policy": _voice_policy.read(),
                    "service": _voice_policy.service(),
                    "runtime": _android_voice_runtime_snapshot(),
                },
            )
            return
        if path == "/api/node/voice/stt/models":
            try:
                self._json(200, _android_stt_models_snapshot())
            except Exception as exc:
                self._json(500, {"ok": False, "error": f"{type(exc).__name__}:{exc}"})
            return
        if path == "/api/subnet/alias":
            runtime = _snapshot()
            self._json(
                200,
                {
                    "ok": True,
                    "schema": "adaos.subnet.identity.v1",
                    "subnet_id": runtime["subnet_id"],
                    "alias": "AdaOS Android PoC",
                    "assistant_name": "AdaOS Android PoC",
                },
            )
            return
        if path == "/api/browser/session/authorize":
            query = parse_qs(request.query)
            self._json(
                200,
                {
                    "ok": True,
                    "kind": "browser",
                    "device_id": str((query.get("dev") or [""])[0]),
                    "webspace_id": str((query.get("ws") or ["desktop"])[0]) or "desktop",
                    "allowed": True,
                    "reason": None,
                    "next": "continue",
                    "terminal": False,
                    "local_auth_required": False,
                    "yjs_generation": int(
                        _ystore.stats().get("generation") or 1
                    ) if _ystore is not None else 1,
                },
            )
            return
        if path == "/api/node/yjs/webspaces/desktop/materialization/snapshot":
            self._json(200, _materialization_snapshot_payload())
            return
        if path == "/api/node/yjs/webspaces/desktop/materialization":
            payload = _materialization_snapshot_payload()
            self._json(
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace_id": "desktop",
                    "materialization": payload["materialization"],
                    "rebuild": payload["rebuild"],
                },
            )
            return
        if path == "/api/node/projection-demand":
            self._json(200, _projection_snapshot())
            return
        if path in {
            "/api/node/reliability",
            "/api/node/reliability/runtime",
            "/api/node/reliability/summary",
        }:
            query = parse_qs(request.query)
            mode = str((query.get("mode") or ["runtime"])[0] or "runtime")
            self._json(200, _reliability_payload(mode=mode))
            return
        if path == "/":
            self._json(
                200,
                {
                    "ok": True,
                    "message": "AdaOS Android node",
                    "webspace_id": "desktop",
                    "scenario_id": "web_desktop",
                    "yws": "/yws/desktop",
                },
            )
            return
        self._json(404, {"ok": False, "error": "not_found", "path": path})

    def do_POST(self) -> None:  # noqa: N802 - stdlib HTTP API
        path = urlsplit(self.path).path.rstrip("/") or "/"
        body = self._read_json_body()
        if path in {
            "/api/node/projection-demand/client",
            "/api/node/projection-demand/browser-state",
        }:
            self._json(
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace_id": str(body.get("webspace_id") or "desktop"),
                    "record": body,
                    "snapshot": _projection_snapshot(),
                    "yjs": {
                        "ok": True,
                        "accepted": True,
                        "mode": "native_y_py_sqlite_ystore",
                    },
                },
            )
            return
        if path == "/api/node/ui/diagnostics":
            self._json(202, {"ok": True, "accepted": True, "stored": False})
            return
        if path == "/api/tools/call":
            tool = str(body.get("tool") or "")
            arguments = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
            try:
                if _skills is None:
                    raise AndroidSkillError("android_skills_not_ready")
                result = _skills.call_tool(
                    tool,
                    arguments,
                    idempotency_key=str(body.get("idempotency_key") or ""),
                )
            except AndroidSkillError as exc:
                self._json(400, {"ok": False, "error": str(exc), "tool": tool})
                return
            self._json(200, {"ok": True, "result": result})
            return
        if path in {
            "/api/node/member/configure",
            "/api/node/member/join",
            "/api/node/member/disconnect",
        }:
            tool = {
                "/api/node/member/configure": "web_desktop_runtime_skill.configure_member",
                "/api/node/member/join": "web_desktop_runtime_skill.join_member",
                "/api/node/member/disconnect": "web_desktop_runtime_skill.disconnect_member",
            }[path]
            try:
                if _skills is None:
                    raise AndroidSkillError("android_skills_not_ready")
                result = _skills.call_tool(tool, body)
            except AndroidSkillError as exc:
                self._json(400, {"ok": False, "error": str(exc)})
                return
            self._json(200, {"ok": True, "result": result})
            return
        if path == "/api/node/member/mtls/probe":
            self._json(200, _member_link_mtls_probe())
            return
        if path == "/api/node/yjs/webspaces/desktop/go-home":
            try:
                if _skills is None:
                    raise AndroidSkillError("android_skills_not_ready")
                result = _skills.switch_scenario("web_desktop")
            except AndroidSkillError as exc:
                self._json(409, {"ok": False, "accepted": False, "error": str(exc)})
                return
            self._json(200, {"ok": True, "accepted": True, **result})
            return
        if path == "/api/node/voice/listening":
            if _voice_policy is None:
                self._json(503, {"ok": False, "error": "voice_policy_not_ready"})
                return
            try:
                policy = _voice_policy.configure(
                    body,
                    source=str(body.get("source") or "node_api"),
                )
                policy = _refresh_android_stt_policy()
            except ValueError as exc:
                self._json(400, {"ok": False, "error": str(exc)})
                return
            _member_link_request_state_refresh()
            self._json(200, {"ok": True, "policy": policy, "service": _voice_policy.service()})
            return
        if path == "/api/node/voice/stt/models/install":
            model_id = str(body.get("model_id") or "vosk-model-small-ru-0.22").strip()
            try:
                task = _start_android_stt_model_install(model_id, body)
            except (ValueError, RuntimeError) as exc:
                self._json(409, {"ok": False, "error": str(exc)})
                return
            self._json(202, {"ok": True, "accepted": True, "install": task})
            return
        if path == "/api/node/voice/stt/models/select":
            try:
                result = _select_android_stt_model(
                    str(body.get("language") or "ru-RU"),
                    str(body.get("model_id") or ""),
                )
            except (ValueError, FileNotFoundError) as exc:
                self._json(400, {"ok": False, "error": str(exc)})
                return
            self._json(200, result)
            return
        if path == "/api/node/voice/tts/synthesize":
            text = str(body.get("text") or body.get("input") or "").strip()[:4096]
            if not text:
                self._json(400, {"ok": False, "error": "tts_text_required"})
                return
            member_link = _member_link
            if member_link is None:
                self._json(503, {"ok": False, "error": "member_link_not_ready"})
                return
            try:
                status, headers, content = member_link.root_http_post_json(
                    "/api/tts/synthesize",
                    {
                        "text": text,
                        "lang": str(body.get("lang") or "ru-RU"),
                        "voice": str(body.get("voice") or ""),
                        "response_format": "mp3",
                    },
                    accept="audio/mpeg, audio/*;q=0.9, application/json;q=0.3",
                    timeout=45.0,
                )
            except Exception as exc:
                self._json(
                    502,
                    {
                        "ok": False,
                        "error": "root_tts_request_failed",
                        "detail": f"{type(exc).__name__}:{str(exc)[:240]}",
                    },
                )
                return
            content_type = str(headers.get("content-type") or "audio/mpeg").split(";", 1)[0].strip()
            if status < 200 or status >= 300 or not content_type.startswith("audio/"):
                detail = ""
                try:
                    detail = content.decode("utf-8", "replace")[:500]
                except Exception:
                    detail = f"{len(content)} bytes"
                self._json(
                    status if 400 <= status <= 599 else 502,
                    {
                        "ok": False,
                        "error": "root_tts_failed",
                        "status": status,
                        "content_type": content_type,
                        "detail": detail,
                    },
                )
                return
            self._bytes(200, content, content_type)
            return
        if path == "/api/node/voice/native/transcript":
            if _voice_policy is None or _skills is None:
                self._json(503, {"ok": False, "accepted": False, "error": "native_voice_not_ready"})
                return
            policy = _voice_policy.read()
            listening_mode = str(policy.get("listening_mode") or "activation")
            if listening_mode not in {"activation", "continuous"}:
                self._json(
                    409,
                    {
                        "ok": True,
                        "accepted": False,
                        "state": "listening_mode_inactive",
                        "listening_mode": listening_mode,
                    },
                )
                return
            try:
                prepared = _skills.prepare_native_voice_transcript(
                    body,
                    listening_mode=listening_mode,
                )
                if not prepared.get("accepted"):
                    self._json(200, prepared)
                    return
                arbitration = _claim_voice_activation(
                    {
                        "text": str(prepared.get("arbitration_text") or body.get("text") or ""),
                        "capture_id": body.get("capture_id"),
                        "observed_at_ms": body.get("observed_at_ms"),
                        "activation_confidence": body.get("confidence"),
                        "snr_db": body.get("snr_db"),
                        "window_ms": body.get("window_ms") or 280,
                        "capture_backend": body.get("capture_backend") or "android_speech_recognizer",
                    }
                )
                if arbitration.get("admitted") is not True:
                    self._json(
                        200,
                        {
                            "ok": True,
                            "accepted": False,
                            "state": "room_microphone_suppressed",
                            "arbitration": arbitration,
                        },
                    )
                    return
                if prepared.get("state") == "address_only":
                    self._json(
                        200,
                        {
                            **prepared,
                            "response": "Слушаю.",
                            "response_source": "android_activation_control",
                            "arbitration": arbitration,
                        },
                    )
                    return
                request_payload = dict(body)
                request_payload["text"] = str(prepared.get("text") or body.get("text") or "")
                request_payload.setdefault("webspace_id", "desktop")
                meta = dict(request_payload.get("_meta") or {})
                native_node_id = str(_snapshot().get("node_id") or "android-local")
                native_owner = {
                    "kind": "android_native",
                    "endpoint_id": native_node_id,
                    "label": "Android node",
                }
                meta.update(
                    {
                        "voice_activation": bool(prepared.get("voice_activation")),
                        "voice_activation_alias": prepared.get("voice_activation_alias"),
                        "addressed_agent_id": prepared.get("addressed_agent_id"),
                        "active_agent_id": prepared.get("addressed_agent_id"),
                        "voice_activation_lease_id": arbitration.get("lease_id"),
                        "voice_activation_winner_device_id": arbitration.get("winner_device_id"),
                        "voice_listening_mode": listening_mode,
                        "capture_backend": body.get("capture_backend") or "android_speech_recognizer",
                        "voice_input_owner": native_owner,
                        "voice_output_owner": native_owner,
                    }
                )
                request_payload["_meta"] = meta
                if prepared.get("addressed_agent_id"):
                    request_payload["active_agent_id"] = prepared.get("addressed_agent_id")
                result = _skills.handle_dialog_message(request_payload)
                if str(body.get("capture_backend") or "") == "vosk_streaming":
                    result["stt_observation"] = _record_android_vosk_observation(
                        str(body.get("stt_model_id") or ""),
                        accepted=True,
                    )
                result["voice_render_here"] = (
                    str((result.get("voice_output_owner") or {}).get("kind") or "")
                    == "android_native"
                    and str((result.get("voice_output_owner") or {}).get("endpoint_id") or "")
                    == native_node_id
                )
                stop_listening = any(
                    str(item.get("type") or "") == "voice.listening.stop"
                    for item in result.get("client_directives") or []
                    if isinstance(item, dict)
                )
                if stop_listening:
                    _voice_policy.configure(
                        {"listening_mode": "off"},
                        source="native_voice_nlu",
                    )
                    _member_link_request_state_refresh()
                    result["listening_stopped"] = True
                self._json(200, {**result, "arbitration": arbitration, "prepared": prepared})
            except AndroidSkillError as exc:
                self._json(400, {"ok": False, "accepted": False, "error": str(exc)})
            return
        self._json(404, {"ok": False, "error": "not_found", "path": path})

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib HTTP API
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path.startswith("/api/node/projection-demand/client/"):
            self._json(
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "deleted": True,
                    "webspace_id": "desktop",
                    "snapshot": _projection_snapshot(),
                },
            )
            return
        self._json(404, {"ok": False, "error": "not_found", "path": path})

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = min(int(self.headers.get("Content-Length") or "0"), 1024 * 1024)
            if length <= 0:
                return {}
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            return payload if isinstance(payload, dict) else {}
        except (OSError, UnicodeDecodeError, ValueError, TypeError):
            return {}

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self._cors_headers()
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _bytes(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self._cors_headers()
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _cors_headers(self) -> None:
        origin = str(self.headers.get("Origin") or "").strip()
        if origin in self.server.allowed_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _serve_websocket(self, kind: str, *, reject_reason: str = "") -> None:
        origin = str(self.headers.get("Origin") or "").strip()
        key = str(self.headers.get("Sec-WebSocket-Key") or "").strip()
        if origin not in self.server.allowed_origins or not key:
            self._json(403, {"ok": False, "error": "websocket_origin_denied"})
            return
        accept = base64.b64encode(
            hashlib.sha1(f"{key}{_WEBSOCKET_GUID}".encode("ascii")).digest()
        ).decode("ascii")
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()

        peer = _WebSocketPeer(
            self.connection,
            kind,
            origin=origin,
            user_agent=str(self.headers.get("User-Agent") or ""),
        )
        if reject_reason:
            peer.close(1012, reject_reason)
            return
        with _yjs_lock:
            _websocket_peers.add(peer)
        if kind == "control":
            _project_browser_sessions()
        try:
            if kind == "yjs":
                with _yjs_lock:
                    state_vector = _ystore.state_vector() if _ystore is not None else b"\x00"
                peer.send(0x2, _encode_sync_message(0, state_vector))
            self._websocket_loop(peer)
        finally:
            with _yjs_lock:
                _websocket_peers.discard(peer)
            if kind == "control":
                _project_browser_sessions()
            peer.close()
            self.close_connection = True

    def _websocket_loop(self, peer: _WebSocketPeer) -> None:
        fragmented_opcode: int | None = None
        fragmented_payload = bytearray()
        while not peer.closed:
            frame = _read_websocket_frame(self.rfile)
            if frame is None:
                return
            fin, opcode, payload = frame
            if opcode == 0x8:
                peer.send(0x8, payload[:125])
                return
            if opcode == 0x9:
                peer.send(0xA, payload[:125])
                continue
            if opcode == 0xA:
                continue
            if opcode in {0x1, 0x2}:
                if fin:
                    self._dispatch_websocket_message(peer, opcode, payload)
                    continue
                fragmented_opcode = opcode
                fragmented_payload = bytearray(payload)
                continue
            if opcode == 0x0 and fragmented_opcode is not None:
                fragmented_payload.extend(payload)
                if len(fragmented_payload) > _MAX_WEBSOCKET_MESSAGE_BYTES:
                    return
                if fin:
                    self._dispatch_websocket_message(
                        peer,
                        fragmented_opcode,
                        bytes(fragmented_payload),
                    )
                    fragmented_opcode = None
                    fragmented_payload.clear()

    def _dispatch_websocket_message(
        self,
        peer: _WebSocketPeer,
        opcode: int,
        payload: bytes,
    ) -> None:
        if len(payload) > _MAX_WEBSOCKET_MESSAGE_BYTES:
            peer.close()
            return
        if peer.kind == "yjs" and opcode == 0x2:
            _handle_yjs_message(peer, payload)
            return
        if peer.kind == "control" and opcode == 0x1:
            _handle_control_message(peer, payload)


def _encode_websocket_frame(opcode: int, payload: bytes) -> bytes:
    length = len(payload)
    head = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        head.append(length)
    elif length <= 0xFFFF:
        head.append(126)
        head.extend(struct.pack("!H", length))
    else:
        head.append(127)
        head.extend(struct.pack("!Q", length))
    return bytes(head) + payload


def _read_exact(stream: Any, length: int) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < length:
        chunk = stream.read(length - len(chunks))
        if not chunk:
            return None
        chunks.extend(chunk)
    return bytes(chunks)


def _read_websocket_frame(stream: Any) -> tuple[bool, int, bytes] | None:
    head = _read_exact(stream, 2)
    if head is None:
        return None
    fin = bool(head[0] & 0x80)
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    if length == 126:
        raw = _read_exact(stream, 2)
        if raw is None:
            return None
        length = struct.unpack("!H", raw)[0]
    elif length == 127:
        raw = _read_exact(stream, 8)
        if raw is None:
            return None
        length = struct.unpack("!Q", raw)[0]
    if length > _MAX_WEBSOCKET_MESSAGE_BYTES:
        return None
    mask = _read_exact(stream, 4) if masked else None
    if masked and mask is None:
        return None
    payload = _read_exact(stream, length)
    if payload is None:
        return None
    if mask is not None:
        payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
    return fin, opcode, payload


def _encode_var_uint(value: int) -> bytes:
    number = max(0, int(value))
    encoded = bytearray()
    while number > 0x7F:
        encoded.append((number & 0x7F) | 0x80)
        number >>= 7
    encoded.append(number)
    return bytes(encoded)


def _read_var_uint(payload: bytes, offset: int = 0) -> tuple[int, int]:
    value = 0
    shift = 0
    while offset < len(payload) and shift <= 63:
        current = payload[offset]
        offset += 1
        value |= (current & 0x7F) << shift
        if not current & 0x80:
            return value, offset
        shift += 7
    raise ValueError("invalid_var_uint")


def _encode_var_bytes(payload: bytes) -> bytes:
    return _encode_var_uint(len(payload)) + payload


def _read_var_bytes(payload: bytes, offset: int) -> tuple[bytes, int]:
    length, offset = _read_var_uint(payload, offset)
    end = offset + length
    if length > _MAX_WEBSOCKET_MESSAGE_BYTES or end > len(payload):
        raise ValueError("invalid_var_bytes")
    return payload[offset:end], end


def _encode_sync_message(kind: int, payload: bytes) -> bytes:
    return _encode_var_uint(0) + _encode_var_uint(kind) + _encode_var_bytes(payload)


def _handle_yjs_message(peer: _WebSocketPeer, payload: bytes) -> None:
    try:
        message_type, offset = _read_var_uint(payload)
        if message_type == 0:
            sync_type, offset = _read_var_uint(payload, offset)
            update, _ = _read_var_bytes(payload, offset)
            if sync_type == 0:
                with _yjs_lock:
                    response = (
                        _ystore.update_for_state_vector(update)
                        if _ystore is not None
                        else (_base_yjs_update or b"\x00\x00")
                    )
                peer.send(0x2, _encode_sync_message(1, response))
                return
            if sync_type in {1, 2} and update not in {b"", b"\x00\x00"}:
                if len(update) > _MAX_INBOUND_YJS_UPDATE_BYTES:
                    peer.close(
                        1009,
                        f"inbound_yws_update_payload_blocked:{len(update)}",
                    )
                    return
                if _remember_yjs_update(update):
                    _broadcast_yjs(_encode_sync_message(2, update), exclude=peer)
                return
        if message_type == 1:
            _broadcast_yjs(payload, exclude=peer)
    except (ValueError, OSError):
        return


def _handle_control_message(peer: _WebSocketPeer, payload: bytes) -> None:
    try:
        message = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return
    if not isinstance(message, dict):
        return
    if message.get("type") == "ping":
        peer.send(0x1, json.dumps({"type": "pong"}, separators=(",", ":")).encode("utf-8"))
        return
    if message.get("ch") != "events" or message.get("t") != "cmd" or not message.get("id"):
        return
    kind = str(message.get("kind") or "")
    if kind in {"dialog.user_message", "voice.chat.user"}:
        if not _dialog_command_slot.acquire(blocking=False):
            response = {
                "ch": "events",
                "t": "ack",
                "id": str(message["id"]),
                "kind": kind,
                "data": {
                    "ok": False,
                    "accepted": False,
                    "error": "dialog_command_already_running",
                },
            }
            peer.send(
                0x1,
                json.dumps(response, separators=(",", ":")).encode("utf-8"),
            )
            return
        threading.Thread(
            target=_run_dialog_control_message,
            args=(peer, message),
            name="adaos-android-dialog",
            daemon=True,
        ).start()
        return
    _execute_control_message(peer, message)


def _run_dialog_control_message(
    peer: _WebSocketPeer,
    message: dict[str, Any],
) -> None:
    try:
        _execute_control_message(peer, message)
    finally:
        _dialog_command_slot.release()


def _execute_control_message(
    peer: _WebSocketPeer,
    message: dict[str, Any],
) -> None:
    kind = str(message.get("kind") or "")
    request_payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
    data: dict[str, Any]
    try:
        if kind == "device.register":
            peer.device_id = str(request_payload.get("device_id") or "").strip()
            peer.client_id = str(
                request_payload.get("client_id")
                or request_payload.get("session_id")
                or message.get("id")
                or ""
            ).strip()
            peer.webspace_id = str(
                request_payload.get("webspace_id") or "desktop"
            ).strip() or "desktop"
            peer.browser_family = str(
                request_payload.get("browser_family")
                or request_payload.get("browser_name")
                or "Browser"
            ).strip()
            peer.name = str(
                request_payload.get("device_name")
                or request_payload.get("name")
                or peer.browser_family
            ).strip()
            if request_payload.get("user_agent"):
                peer.user_agent = str(request_payload.get("user_agent"))[:512]
            _project_browser_sessions()
            data = {
                "ok": True,
                "accepted": True,
                "device_id": peer.device_id,
                "webspace_id": peer.webspace_id,
            }
        elif kind == "desktop.scenario.set":
            if _skills is None:
                raise AndroidSkillError("android_skills_not_ready")
            data = {"ok": True, "accepted": True}
            data.update(_skills.switch_scenario(str(request_payload.get("scenario_id") or "")))
        elif kind == "desktop.webspace.go_home":
            if _skills is None:
                raise AndroidSkillError("android_skills_not_ready")
            data = {"ok": True, "accepted": True}
            data.update(_skills.switch_scenario("web_desktop"))
        elif kind in {"dialog.user_message", "voice.chat.user"}:
            if _skills is None:
                raise AndroidSkillError("android_skills_not_ready")
            data = _skills.handle_dialog_message(request_payload)
        elif kind == "voice.activation.claim":
            data = _claim_voice_activation(request_payload)
        elif kind == "dialog.channel.select":
            if _skills is None:
                raise AndroidSkillError("android_skills_not_ready")
            data = _skills.select_dialog_channel(request_payload)
        elif kind == "dialog.agent.select":
            if _skills is None:
                raise AndroidSkillError("android_skills_not_ready")
            data = _skills.select_dialog_agent(request_payload)
        elif kind == "voice.chat.open":
            if _skills is None:
                raise AndroidSkillError("android_skills_not_ready")
            data = {
                "ok": True,
                "accepted": True,
                "snapshot": _skills.call_tool("voice_assistant.get_snapshot", {}),
            }
        elif kind == "skill.event.publish":
            if _skills is None:
                raise AndroidSkillError("android_skills_not_ready")
            event_payload = (
                request_payload.get("payload")
                if isinstance(request_payload.get("payload"), dict)
                else {}
            )
            data = {
                "ok": True,
                "accepted": True,
                "result": _skills.handle_event(
                    str(request_payload.get("event_type") or ""),
                    event_payload,
                ),
            }
        elif kind.startswith("web_desktop_runtime_skill.prepare_connection") or kind in {
            "browsers.refresh",
            "demo_metrics.host_action",
            "demo_metrics.selection.changed",
        }:
            if _skills is None:
                raise AndroidSkillError("android_skills_not_ready")
            data = {
                "ok": True,
                "accepted": True,
                "result": _skills.handle_event(kind, request_payload),
            }
        elif kind in {"webio.stream.snapshot.requested", "webio.stream.subscription.changed"}:
            receiver = str(request_payload.get("receiver") or "")
            data = {"ok": True, "accepted": True}
            if _skills is not None:
                data["snapshot"] = _skills.stream_snapshot(receiver)
        elif kind == "desktop.toggleInstall":
            data = {
                "ok": True,
                "accepted": True,
                "switch_skipped": True,
                "skip_reason": "android_poc_immutable_install",
            }
        else:
            data = {
                "ok": False,
                "accepted": False,
                "error": f"control_command_not_supported_android_poc:{kind or 'missing_kind'}",
            }
    except AndroidSkillError as exc:
        data = {"ok": False, "accepted": False, "error": str(exc)}
    response = {
        "ch": "events",
        "t": "ack",
        "id": str(message["id"]),
        "kind": kind,
        "data": data,
    }
    peer.send(0x1, json.dumps(response, separators=(",", ":")).encode("utf-8"))


def _broadcast_yjs(payload: bytes, *, exclude: _WebSocketPeer | None = None) -> None:
    with _yjs_lock:
        peers = [peer for peer in _websocket_peers if peer.kind == "yjs" and peer is not exclude]
    for peer in peers:
        peer.send(0x2, payload)


def _publish_yjs_update(update: bytes) -> None:
    if update:
        _broadcast_yjs(_encode_sync_message(2, update))
        member_link = _member_link
        if member_link is not None:
            member_link.send_node_state(reason="android_projection_changed")


def _broadcast_control_event(kind: str, payload: dict[str, Any], source: str) -> None:
    message = json.dumps(
        {
            "ch": "events",
            "t": "evt",
            "kind": kind,
            "payload": payload,
            "source": source,
            "ts": time.time(),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    with _yjs_lock:
        peers = [peer for peer in _websocket_peers if peer.kind == "control"]
    for peer in peers:
        peer.send(0x1, message)


def _active_browser_sessions() -> list[dict[str, Any]]:
    with _yjs_lock:
        peers = [
            peer
            for peer in _websocket_peers
            if peer.kind == "control" and not peer.closed
        ]
    return [
        {
            "device_id": peer.device_id,
            "client_id": peer.client_id,
            "webspace_id": peer.webspace_id,
            "browser_family": peer.browser_family,
            "name": peer.name,
            "origin": peer.origin,
            "user_agent": peer.user_agent,
            "connected_at": peer.connected_at,
        }
        for peer in peers
    ]


def _project_browser_sessions() -> None:
    skills = _skills
    if skills is not None:
        skills.project_browser_sessions(_active_browser_sessions())


def _remember_yjs_update(update: bytes) -> bool:
    with _yjs_lock:
        applied = _ystore.apply_update(update) if _ystore is not None else False
    if applied:
        member_link = _member_link
        if member_link is not None:
            member_link.send_node_state(reason="browser_projection_changed")
    return applied


def _apply_member_yjs_update(update: bytes) -> bool:
    """Apply a Hub update locally without reflecting it back to that Hub."""

    with _yjs_lock:
        applied = _ystore.apply_update(update) if _ystore is not None else False
    if applied:
        _broadcast_yjs(_encode_sync_message(2, update))
    return applied


def _member_document_snapshot() -> dict[str, Any]:
    """Return the bounded node-owned contribution consumed by the Hub."""

    runtime = _snapshot()
    with _yjs_lock:
        document = _ystore.snapshot_json() if _ystore is not None else {}
    data = document.get("data") if isinstance(document.get("data"), dict) else {}
    ui = document.get("ui") if isinstance(document.get("ui"), dict) else {}
    return {
        "schema": "adaos.android.member_contribution.v1",
        "node_id": str(runtime.get("node_id") or ""),
        "local_subnet_id": str(runtime.get("subnet_id") or ""),
        "runtime": {
            "profile": "android_poc",
            "ready": bool(runtime.get("ready")),
            "app_version": str(runtime.get("app_version") or ""),
        },
        "desktop": {
            "current_scenario": str(ui.get("current_scenario") or "web_desktop"),
            "subnet_env": copy.deepcopy(data.get("subnet_env") or {}),
            "weather": copy.deepcopy(data.get("weather") or {}),
            "notebook": copy.deepcopy((data.get("desktop") or {}).get("notebook") or {}),
        },
        "captured_at": time.time(),
    }


def _member_link_snapshot() -> dict[str, Any]:
    member_link = _member_link
    if member_link is None:
        runtime = _snapshot()
        return {
            "schema": "adaos.android.member_link.status.v1",
            "configured": False,
            "enabled": False,
            "connected": False,
            "state": "offline",
            "hub_url": "",
            "subnet_id": str(runtime.get("subnet_id") or ""),
            "token_present": False,
            "transport_security": "unconfigured",
            "last_error": "member_link_not_ready",
        }
    return member_link.snapshot()


def _member_link_mtls_status() -> dict[str, Any]:
    member_link = _member_link
    if member_link is None:
        return {"ok": False, "error": "member_link_not_ready", "configured": False}
    try:
        status = member_link.mtls_status()
        return {"ok": True, "mtls": status, **status}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}:{str(exc)[:240]}"}


def _member_link_mtls_probe() -> dict[str, Any]:
    member_link = _member_link
    if member_link is None:
        return {"ok": False, "error": "member_link_not_ready"}
    try:
        return member_link.probe_mtls()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}:{str(exc)[:240]}"}


def _member_link_request_state_refresh() -> None:
    member_link = _member_link
    if member_link is None:
        return
    member_link.send_status(reason="voice_policy_changed")
    member_link.send_node_state(reason="voice_policy_changed")


def _android_voice_runtime_snapshot() -> dict[str, Any]:
    runtime = _snapshot()
    root_text = str(runtime.get("data_root") or "").strip()
    root = Path(root_text) if root_text else None
    def _read(name: str) -> dict[str, Any]:
        if root is None:
            return {}
        try:
            value = json.loads((root / name).read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    audio = _read("voice-audio-runtime.json")
    native = _read("voice-native-runtime.json")
    vosk = _read("voice-vosk-runtime.json")
    states = [str(vosk.get("state") or ""), str(native.get("state") or ""), str(audio.get("state") or "")]
    active_state = next(
        (state for state in states if state in {"listening", "processing", "accepted", "failed"}),
        next((state for state in states if state), "not_started"),
    )
    return {
        "schema_version": "android-voice-runtime.v1",
        "state": active_state,
        "native_assistant": native,
        "vosk_assistant": vosk,
        "audio_record": audio,
    }


def _android_stt_models_root() -> Path:
    root_text = str(_snapshot().get("data_root") or "").strip()
    if not root_text:
        raise RuntimeError("android_data_root_not_ready")
    return Path(root_text) / "models" / "vosk"


def _refresh_android_stt_policy() -> dict[str, Any]:
    if _voice_policy is None:
        return {}
    from adaos.adapters.audio.stt.model_manager import recommend_model

    policy = _voice_policy.read()
    stt = dict(policy.get("stt") or {})
    mode = str(stt.get("provider_mode") or "system")
    active = "system"
    selected_model_id = str(stt.get("selected_model_id") or "").strip()
    if mode == "vosk":
        active = "vosk"
    elif mode == "auto":
        resources = _resource_sampler.sample()
        memory_mb = int((resources.get("device") or {}).get("memory_total_kib") or 0) // 1024
        recommended = recommend_model(
            str(stt.get("language") or "ru-RU"),
            _android_stt_models_root(),
            total_memory_mb=memory_mb or None,
            device_id=str(_snapshot().get("node_id") or "android-local"),
            require_verified=True,
        )
        if recommended:
            active = "vosk"
            selected_model_id = str(recommended.get("id") or selected_model_id)
    if active != stt.get("active_provider") or selected_model_id != str(stt.get("selected_model_id") or ""):
        policy = _voice_policy.configure(
            {
                "listening_mode": policy.get("listening_mode"),
                "stt": {
                    **stt,
                    "active_provider": active,
                    "selected_model_id": selected_model_id,
                },
            },
            source="stt_provider_resolver",
        )
    return policy


def _android_stt_models_snapshot() -> dict[str, Any]:
    from adaos.adapters.audio.stt.model_manager import installed_models, model_catalog

    policy = _refresh_android_stt_policy()
    with _stt_model_lock:
        install = dict(_stt_model_install)
    resources = _resource_sampler.sample()
    return {
        "ok": True,
        "schema_version": "android-stt-model-runtime.v1",
        "provider_modes": ["system", "vosk", "auto"],
        "default_provider_mode": "system",
        "auto_activation_rule": "installed_and_verified_on_this_device",
        "policy": dict(policy.get("stt") or {}),
        "catalog": model_catalog(),
        "installed": installed_models(_android_stt_models_root()),
        "install": install,
        "observation": _read_android_vosk_observation(),
        "device_memory_mb": int((resources.get("device") or {}).get("memory_total_kib") or 0) // 1024,
    }


def _android_vosk_observation_path() -> Path:
    return _android_stt_models_root().parent / "vosk-observation.json"


def _read_android_vosk_observation() -> dict[str, Any]:
    try:
        value = json.loads(_android_vosk_observation_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        value = {}
    return value if isinstance(value, dict) else {}


def _record_android_vosk_observation(model_id: str, *, accepted: bool) -> dict[str, Any]:
    from adaos.adapters.audio.stt.model_manager import mark_model_verified

    if not model_id:
        return {}
    with _stt_model_lock:
        value = _read_android_vosk_observation()
        if value.get("model_id") != model_id:
            value = {
                "schema_version": "android-vosk-observation.v1",
                "model_id": model_id,
                "accepted_commands": 0,
                "started_at": time.time(),
            }
        if accepted:
            value["accepted_commands"] = int(value.get("accepted_commands") or 0) + 1
        value["updated_at"] = time.time()
        value["verification_threshold"] = 8
        value["verified"] = bool(value.get("verified"))
        if int(value["accepted_commands"]) >= int(value["verification_threshold"]) and not value["verified"]:
            mark_model_verified(
                model_id,
                _android_stt_models_root(),
                device_id=str(_snapshot().get("node_id") or "android-local"),
                metrics={
                    "accepted_commands": int(value["accepted_commands"]),
                    "method": "native_activation_acceptance",
                },
            )
            value["verified"] = True
            value["verified_at"] = time.time()
        path = _android_vosk_observation_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
        temporary.replace(path)
    if value.get("verified"):
        _refresh_android_stt_policy()
    return value


def _start_android_stt_model_install(model_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from adaos.adapters.audio.stt.model_manager import get_model_descriptor

    descriptor = payload.get("descriptor") if isinstance(payload.get("descriptor"), dict) else None
    get_model_descriptor(model_id, descriptor)
    with _stt_model_lock:
        if _stt_model_install.get("state") in {"downloading", "installing"}:
            raise RuntimeError("stt_model_install_already_running")
        _stt_model_install.clear()
        _stt_model_install.update(
            {
                "state": "downloading",
                "model_id": model_id,
                "started_at": time.time(),
                "error": None,
            }
        )

    def _install() -> None:
        from adaos.adapters.audio.stt.model_manager import install_vosk_model

        try:
            with _stt_model_lock:
                _stt_model_install["state"] = "installing"
            path = install_vosk_model(
                model_id,
                _android_stt_models_root(),
                local_zip=payload.get("local_zip"),
                descriptor=descriptor,
                select=payload.get("select") is not False,
            )
            _select_android_stt_model(
                str((descriptor or get_model_descriptor(model_id)).get("language") or "ru-RU"),
                model_id,
            )
            with _stt_model_lock:
                _stt_model_install.update(
                    {"state": "installed", "path": str(path), "completed_at": time.time()}
                )
        except Exception as exc:
            with _stt_model_lock:
                _stt_model_install.update(
                    {
                        "state": "failed",
                        "error": f"{type(exc).__name__}:{str(exc)[:240]}",
                        "completed_at": time.time(),
                    }
                )

    threading.Thread(target=_install, name="adaos-vosk-model-install", daemon=True).start()
    with _stt_model_lock:
        return dict(_stt_model_install)


def _select_android_stt_model(language: str, model_id: str) -> dict[str, Any]:
    from adaos.adapters.audio.stt.model_manager import select_vosk_model

    if _voice_policy is None:
        raise RuntimeError("voice_policy_not_ready")
    selection = select_vosk_model(language, model_id, _android_stt_models_root())
    policy = _voice_policy.read()
    updated = _voice_policy.configure(
        {
            "listening_mode": policy.get("listening_mode"),
            "stt": {
                **dict(policy.get("stt") or {}),
                "language": language,
                "selected_model_id": model_id,
            },
        },
        source="stt_model_selection",
    )
    return {"ok": True, "selection": selection, "policy": updated.get("stt")}


def _claim_voice_activation(candidate: dict[str, Any]) -> dict[str, Any]:
    runtime = _snapshot()
    node_id = str(runtime.get("node_id") or "android-local")
    subnet_id = str(runtime.get("subnet_id") or "local")
    payload = dict(candidate or {})
    payload["device_id"] = node_id
    payload.setdefault("room_id", subnet_id)
    arbitration_text = " ".join(str(payload.get("text") or "").casefold().split())
    if not payload.get("phrase_fingerprint") and arbitration_text:
        payload["phrase_fingerprint"] = "phrase:" + hashlib.sha256(
            arbitration_text.encode("utf-8")
        ).hexdigest()[:24]
    payload.setdefault("capture_id", f"android:{uuid.uuid4().hex[:16]}")
    payload.setdefault("observed_at_ms", time.time() * 1000.0)
    payload.setdefault("window_ms", 280)
    member_link = _member_link
    if member_link is not None:
        try:
            result = member_link.call_hub_tool(
                "node.voice.activation.claim",
                payload,
                timeout=5.0,
            )
            if isinstance(result, dict):
                return result
        except Exception as exc:
            fallback_error = f"{type(exc).__name__}:{str(exc)[:160]}"
        else:
            fallback_error = "hub_activation_claim_invalid"
    else:
        fallback_error = "hub_link_unavailable"
    seed = f"{payload.get('phrase_fingerprint')}:{node_id}:{payload.get('capture_id')}"
    return {
        "ok": True,
        "admitted": True,
        "state": "local_only",
        "lease_id": "voice-local:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16],
        "winner_device_id": node_id,
        "request_device_id": node_id,
        "candidate_count": 1,
        "arbitration_scope": "local_only",
        "fallback_error": fallback_error,
    }


def _handle_member_rpc(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if tool != "node.voice.configure":
        raise PermissionError("member_rpc_tool_not_allowed_android")
    if _voice_policy is None:
        raise RuntimeError("voice_policy_not_ready")
    policy = _voice_policy.configure(
        dict(arguments or {}),
        source=str(arguments.get("source") or "device_registry"),
    )
    _member_link_request_state_refresh()
    return {"ok": True, "policy": policy, "service": _voice_policy.service()}


def _member_link_state_changed(snapshot: dict[str, Any]) -> None:
    skills = _skills
    if skills is not None:
        skills.project_member_link(snapshot)
    _broadcast_control_event(
        "android.member_link.state.changed",
        snapshot,
        "android.member_link",
    )


def _load_legacy_yjs_updates(path: Path) -> list[bytes]:
    updates: list[bytes] = []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries = raw.get("updates") if isinstance(raw, dict) else []
        for item in entries if isinstance(entries, list) else []:
            update = base64.b64decode(str(item), validate=True)
            if update and len(update) <= _MAX_WEBSOCKET_MESSAGE_BYTES:
                updates.append(update)
    except (OSError, ValueError, TypeError):
        updates = []
    return updates[-_MAX_YJS_UPDATES:]


def _load_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"bundle entry must be an object: {path.name}")
    return payload


def _load_verified_install_descriptor() -> dict[str, Any]:
    path = _BUNDLE_ROOT / "android_poc_v1.install.json"
    descriptor = _load_json(path)
    if descriptor.get("id") != "android_poc_v1":
        raise RuntimeError("android_install_descriptor_id_invalid")
    files: list[dict[str, Any]] = []
    for scenario in descriptor.get("scenarios") or []:
        if isinstance(scenario, dict):
            files.extend(item for item in scenario.get("files") or [] if isinstance(item, dict))
    for skill in descriptor.get("skills") or []:
        if isinstance(skill, dict) and skill.get("descriptor"):
            files.append({"path": skill["descriptor"], "sha256": skill.get("sha256")})
    for model in descriptor.get("models") or []:
        if isinstance(model, dict) and model.get("path"):
            files.append({"path": model["path"], "sha256": model.get("sha256")})
    # Chaquopy exposes non-Python bundle data as files, while Python modules
    # remain in its import archive. The runtime module digest is still pinned
    # for build provenance, but startup verifies the materialized data files.
    for item in files:
        relative = str(item.get("path") or "")
        expected = str(item.get("sha256") or "").lower()
        target = (_BUNDLE_ROOT / relative).resolve()
        allowed_root = _BUNDLE_ROOT.parent.resolve()
        if allowed_root not in target.parents and target != allowed_root:
            raise RuntimeError(f"android_install_artifact_path_invalid:{relative}")
        try:
            # Descriptor digests use repository-canonical LF bytes so the
            # same immutable bundle verifies on Windows and Linux builders.
            canonical = target.read_bytes()
            if target.suffix.lower() not in {".gz", ".zip", ".tar", ".whl"}:
                canonical = canonical.replace(b"\r\n", b"\n")
            actual = hashlib.sha256(canonical).hexdigest()
        except OSError as exc:
            raise RuntimeError(f"android_install_artifact_missing:{relative}") from exc
        if actual != expected:
            raise RuntimeError(f"android_install_artifact_hash_mismatch:{relative}")
    descriptor["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return descriptor


def _load_base_yjs_update() -> bytes:
    path = _BUNDLE_ROOT / "web_desktop.seed.yjs.b64"
    try:
        update = base64.b64decode(path.read_text(encoding="ascii").strip(), validate=True)
    except (OSError, ValueError, TypeError):
        return b""
    if len(update) > _MAX_WEBSOCKET_MESSAGE_BYTES:
        return b""
    return update


def _merge_by_id(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for item in items:
        token = str(item.get("id") or "").strip()
        if token:
            merged[token] = item
    return list(merged.values())


def _dedupe_text(items: list[Any]) -> list[str]:
    result: list[str] = []
    for item in items:
        token = str(item or "").strip()
        if token and token not in result:
            result.append(token)
    return result


def _set_snapshot_path(snapshot: dict[str, Any], path: str, value: Any) -> None:
    parts = [part for part in str(path or "").split("/") if part]
    if not parts or parts[0] not in {"ui", "data", "registry", "runtime"}:
        return
    target: dict[str, Any] = snapshot
    for part in parts[:-1]:
        current = target.get(part)
        if not isinstance(current, dict):
            current = {}
            target[part] = current
        target = current
    target.setdefault(parts[-1], copy.deepcopy(value))


def _build_desktop_snapshot() -> dict[str, Any]:
    seed = _load_json(_BUNDLE_ROOT / "web_desktop.seed.json")
    application = copy.deepcopy(seed["application"])
    catalog = copy.deepcopy(seed["catalog"])
    installed = copy.deepcopy(seed["installed"])
    registry = copy.deepcopy(seed["registry"])
    skill_declarations: list[tuple[str, dict[str, Any]]] = []

    for skill_name, filename in _SKILL_WEBUI_FILES:
        declaration = _load_json(_BUNDLE_ROOT / filename)
        skill_declarations.append((skill_name, declaration))
        for app in declaration.get("apps") or []:
            if isinstance(app, dict):
                item = copy.deepcopy(app)
                item.setdefault("origin", f"skill:{skill_name}")
                item.setdefault("dev", False)
                catalog["apps"].append(item)
        for widget in declaration.get("widgets") or []:
            if isinstance(widget, dict):
                item = copy.deepcopy(widget)
                item.setdefault("origin", f"skill:{skill_name}")
                item.setdefault("dev", False)
                catalog["widgets"].append(item)
        skill_registry = declaration.get("registry") if isinstance(declaration.get("registry"), dict) else {}
        modal_definitions = skill_registry.get("modals")
        if isinstance(modal_definitions, dict):
            for modal_id, modal in modal_definitions.items():
                token = str(modal_id or "").strip()
                if not token:
                    continue
                application["modals"].setdefault(token, copy.deepcopy(modal))
                registry["modals"].append(token)
        elif isinstance(modal_definitions, list):
            registry["modals"].extend(modal_definitions)
        widget_definitions = skill_registry.get("widgets")
        if isinstance(widget_definitions, dict):
            registry["widgets"].extend(widget_definitions.keys())
        elif isinstance(widget_definitions, list):
            registry["widgets"].extend(widget_definitions)
        for contribution in declaration.get("contributions") or []:
            if not isinstance(contribution, dict) or not contribution.get("autoInstall"):
                continue
            token = str(contribution.get("id") or "").strip()
            if contribution.get("extensionPoint") == "desktop.apps" and token:
                installed["apps"].append(token)
            if contribution.get("extensionPoint") == "desktop.widgets" and token:
                installed["widgets"].append(token)
        interfaces = declaration.get("interfaces")
        if isinstance(interfaces, dict):
            application.setdefault("interfaces", {}).update(copy.deepcopy(interfaces))
        interface = declaration.get("interface")
        if isinstance(interface, dict):
            application.setdefault("interfaces", {})[skill_name] = copy.deepcopy(interface)
        resources = declaration.get("resources")
        if isinstance(resources, list):
            application.setdefault("resources", []).extend(copy.deepcopy(resources))

    taiga = _load_json(_BUNDLE_ROOT / "taiga_ui_demo_scenario.scenario.json")
    catalog["apps"].append(
        {
            "id": "scenario:taiga_ui_demo_scenario",
            "title": str(taiga.get("title") or taiga.get("name") or "Taiga UI Demo"),
            "icon": "color-palette-outline",
            "scenario_id": "taiga_ui_demo_scenario",
            "origin": "scenario:taiga_ui_demo_scenario",
            "dev": False,
        }
    )

    catalog["apps"] = _merge_by_id(catalog["apps"])
    catalog["widgets"] = _merge_by_id(catalog["widgets"])
    installed["apps"] = _dedupe_text(installed["apps"])
    installed["widgets"] = _dedupe_text(installed["widgets"])
    registry["modals"] = _dedupe_text(registry["modals"])
    registry["widgets"] = _dedupe_text(registry["widgets"])
    desktop = copy.deepcopy(application.get("desktop") or {})
    desktop["installed"] = copy.deepcopy(installed)

    snapshot: dict[str, Any] = {
        "ui": {
            "current_scenario": "web_desktop",
            "application": application,
        },
        "data": {
            "catalog": catalog,
            "installed": installed,
            "desktop": desktop,
            # The desktop widget-data contract distinguishes an absent node
            # projection from an intentionally empty local projection.
            "nodes": {},
        },
        "registry": {"merged": registry},
        "runtime": {
            "environment": {
                "platform": "android",
                "runtime_profile": "android_poc",
                "materialization": {
                    "scenario_id": "web_desktop",
                    "bundle_id": "android_poc_v1",
                },
            }
        },
    }
    for _skill_name, declaration in skill_declarations:
        defaults = declaration.get("ydoc_defaults")
        if not isinstance(defaults, dict):
            continue
        for path, value in defaults.items():
            _set_snapshot_path(snapshot, str(path), value)
    return snapshot


def _materialization_diagnostics(snapshot: dict[str, Any]) -> dict[str, Any]:
    ui = snapshot.get("ui") if isinstance(snapshot.get("ui"), dict) else {}
    application = (
        ui.get("application") if isinstance(ui.get("application"), dict) else {}
    )
    desktop = (
        application.get("desktop")
        if isinstance(application.get("desktop"), dict)
        else {}
    )
    modals = (
        application.get("modals")
        if isinstance(application.get("modals"), dict)
        else {}
    )
    data = snapshot.get("data") if isinstance(snapshot.get("data"), dict) else {}
    catalog = data.get("catalog") if isinstance(data.get("catalog"), dict) else {}
    installed = (
        data.get("installed") if isinstance(data.get("installed"), dict) else {}
    )
    runtime = (
        snapshot.get("runtime") if isinstance(snapshot.get("runtime"), dict) else {}
    )
    environment = (
        runtime.get("environment")
        if isinstance(runtime.get("environment"), dict)
        else {}
    )
    materialization = (
        environment.get("materialization")
        if isinstance(environment.get("materialization"), dict)
        else {}
    )
    current_scenario = str(ui.get("current_scenario") or "web_desktop").strip()
    projection_scenario = str(materialization.get("scenario_id") or "").strip()
    scenario_consistent = not projection_scenario or current_scenario == projection_scenario
    checks = (
        ("ui.application", bool(application)),
        ("ui.application.desktop", bool(desktop)),
        ("ui.application.desktop.pageSchema", isinstance(desktop.get("pageSchema"), dict)),
        ("ui.application.modals.apps_catalog", "apps_catalog" in modals),
        ("ui.application.modals.widgets_catalog", "widgets_catalog" in modals),
        ("data.catalog.apps", isinstance(catalog.get("apps"), list)),
        ("data.catalog.widgets", isinstance(catalog.get("widgets"), list)),
        ("data.desktop", isinstance(data.get("desktop"), dict)),
        ("data.installed.apps", isinstance(installed.get("apps"), list)),
        ("data.installed.widgets", isinstance(installed.get("widgets"), list)),
        ("runtime.environment.materialization.scenario_id", scenario_consistent),
    )
    missing = [path for path, present in checks if not present]
    ready = not missing
    has_effective_data = all(
        present
        for path, present in checks
        if path in {"data.desktop", "data.installed.apps", "data.installed.widgets"}
    )
    has_page = isinstance(desktop.get("pageSchema"), dict)
    has_catalog = isinstance(catalog.get("apps"), list) and isinstance(
        catalog.get("widgets"), list
    )
    if ready:
        readiness_state = "ready"
    elif not scenario_consistent and current_scenario and has_effective_data:
        readiness_state = "hydrating"
    elif has_page and has_catalog and has_effective_data:
        readiness_state = "interactive"
    elif has_page:
        readiness_state = "hydrating"
    elif current_scenario or application or desktop:
        readiness_state = "pending_structure"
    else:
        readiness_state = "degraded"
    return {
        "ready": ready,
        "readiness_state": readiness_state,
        "missing_branches": missing,
        "current_scenario": current_scenario,
        "scenario_id": current_scenario,
        "projection_scenario": projection_scenario or None,
        "scenario_consistent": scenario_consistent,
    }


def _materialization_snapshot_payload() -> dict[str, Any]:
    with _yjs_lock:
        snapshot = (
            _ystore.snapshot_json() if _ystore is not None else copy.deepcopy(_desktop_snapshot)
        )
    now = time.time()
    diagnostics = _materialization_diagnostics(snapshot)
    ready = bool(diagnostics["ready"])
    readiness_state = str(diagnostics["readiness_state"])
    reason = "android_packaged_bundle" if ready else f"android_materialization_{readiness_state}"
    return {
        "ok": True,
        "accepted": True,
        "degraded": not ready,
        "state": readiness_state,
        "reason": reason,
        "stale": False,
        "source": "android_packaged_bundle",
        "last_good_snapshot_at": now,
        "webspace_id": "desktop",
        "snapshot_scope": "essential",
        "snapshot": snapshot,
        "materialization": {
            **diagnostics,
            "source": "android_packaged_bundle",
            "observed_at": now,
        },
        "seed_health": {
            "state": "ready" if ready else readiness_state,
            "reason": reason,
            "source": "android_packaged_bundle",
            "stale": False,
            "last_good_snapshot_at": now,
        },
        "rebuild": {
            "state": "ready" if ready else readiness_state,
            "scenario_id": diagnostics["current_scenario"],
            "bundle_id": "android_poc_v1",
        },
    }


def _projection_snapshot() -> dict[str, Any]:
    return {
        "ok": True,
        "schema": "adaos.projection-demand.snapshot.v1",
        "webspace_id": "desktop",
        "records": [],
        "registry": {"write_endpoint": "/api/node/projection-demand/client"},
    }


def _reliability_payload(*, mode: str = "runtime") -> dict[str, Any]:
    runtime = _snapshot()
    now_ms = int(time.time() * 1000)
    selected_mode = str(mode or "runtime").strip().lower() or "runtime"
    with _yjs_lock:
        update_count = int(_ystore.stats()["update_count"]) if _ystore is not None else 0
        document_snapshot = (
            _ystore.snapshot_json() if _ystore is not None else copy.deepcopy(_desktop_snapshot)
        )
        yjs_connection_count = sum(
            1 for peer in _websocket_peers if peer.kind == "yjs"
        )
    materialization = _materialization_diagnostics(document_snapshot)
    materialization_ready = bool(materialization["ready"])
    member = _member_link_snapshot()
    return {
        "ok": True,
        "available": True,
        "schema": f"adaos.reliability_summary.{selected_mode}.v1",
        "source": "api.node.reliability.summary",
        "mode": selected_mode,
        "updatedAt": now_ms,
        "webspaceId": "desktop",
        "observer": {
            "schema": "adaos.runtime_observer.v1",
            "domain": "node_browser",
            "role": "member",
            "nodeId": runtime["node_id"],
            "authority": "local_runtime_only",
            "doesNotImply": ["hub", "root"],
        },
        "connectivity": {
            "requiredUpstreamLink": {
                "kind": "local_runtime",
                "transportState": "ready",
                "transitionState": "ready",
                "plannedTransition": {"active": False, "reason": None},
                "reason": "android_loopback_ready",
                "blockers": [],
                "servedBy": "android_runtime",
            },
            "browserControlRoute": {
                "kind": "browser_control_route",
                "transportState": "ready",
                "transitionState": "ready",
                "plannedTransition": {"active": False, "reason": None},
                "reason": "android_loopback_ready",
                "blockers": [],
                "servedBy": "android_runtime",
            },
            "optionalMemberLink": {
                "kind": "member_link",
                "required": False,
                "transportState": str(member.get("state") or "offline"),
                "transitionState": str(member.get("state") or "offline"),
                "plannedTransition": {
                    "active": str(member.get("state") or "offline") == "connecting",
                    "reason": str(member.get("last_error") or "") or None,
                },
                "reason": (
                    "member_link_connected"
                    if member.get("connected")
                    else str(member.get("last_error") or "member_link_optional")
                ),
                "blockers": [],
                "servedBy": "android_member_link",
            },
        },
        "stateSync": {
            "webspaceId": "desktop",
            "transportState": "attached",
            "firstSyncState": "complete",
            "semanticState": "ready" if materialization_ready else "recovering",
            "freshnessState": "fresh",
            "lastGoodSyncAt": now_ms,
            "lastMaterializationAt": now_ms,
            "replay": {"mode": "snapshot_plus_diff", "cursor": str(update_count)},
            "fallbackMode": "off",
            "materialization": {
                "ready": materialization_ready,
                "readinessState": materialization["readiness_state"],
                "scenarioId": materialization["current_scenario"],
                "transitionExpected": not materialization["scenario_consistent"],
            },
            "blockers": list(materialization["missing_branches"]),
        },
        "webrtcYjs": {
            "state": "ready",
            "reason": "android_yws_ready",
            "activeWsConnections": 0,
            "activeYwsConnections": yjs_connection_count,
            "openYjsChannels": 0,
        },
        "sidecarEnablement": {
            "enabled": False,
            "defaultEnabled": False,
            "explicit": True,
            "source": "android_profile",
            "role": "member",
            "reason": "android_owned_lifecycle",
        },
    }


def _load_identity(data_root: Path) -> tuple[str, str]:
    identity_path = data_root / "android-node-identity.json"
    try:
        raw = json.loads(identity_path.read_text(encoding="utf-8"))
        node_id = str(raw.get("node_id") or "").strip()
        subnet_id = str(raw.get("subnet_id") or "").strip()
        if node_id and subnet_id:
            return node_id, subnet_id
    except (OSError, ValueError, TypeError):
        pass
    node_id = f"android-{uuid.uuid4().hex[:12]}"
    subnet_id = f"local-{uuid.uuid4().hex[:12]}"
    identity_path.write_text(
        json.dumps({"node_id": node_id, "subnet_id": subnet_id}, sort_keys=True),
        encoding="utf-8",
    )
    return node_id, subnet_id


def start(
    data_root: str,
    app_version: str,
    port: int = 8777,
    device_label: str = "Android phone",
    default_root_url: str = "",
    web_client_origin: str = "https://inimatic.com",
) -> str:
    """Start the loopback runtime and return a JSON lifecycle payload."""

    bootstrap_started = time.perf_counter()
    global _server, _thread, _runtime, _desktop_snapshot, _base_yjs_update, _ystore, _skills
    global _member_link, _voice_policy
    global _install_descriptor
    root = Path(data_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with _lock:
        if _server is not None:
            return json.dumps(_snapshot(), sort_keys=True)
        _resource_sampler.reset()
        normalized_device_label = str(device_label or "Android phone").strip()[:64]
        effective_default_root_url = str(
            default_root_url or _DEFAULT_MEMBER_ROOT_URL
        ).strip()
        node_id, subnet_id = _load_identity(root)
        _voice_policy = AndroidVoicePolicyStore(root)
        _install_descriptor = _load_verified_install_descriptor()
        _desktop_snapshot = _build_desktop_snapshot()
        _base_yjs_update = _load_base_yjs_update()
        legacy_updates = _load_legacy_yjs_updates(root / "android-yjs-updates.json")
        _ystore = AndroidYStore(
            root / "android-yjs.sqlite3",
            _base_yjs_update,
            legacy_updates=legacy_updates,
            max_updates=_MAX_YJS_UPDATES,
            max_update_bytes=_MAX_YJS_JOURNAL_BYTES,
        )
        _resource_sampler.sample()
        taiga = _load_json(_BUNDLE_ROOT / "taiga_ui_demo_scenario.scenario.json")
        taiga_ui = taiga.get("ui") if isinstance(taiga.get("ui"), dict) else {}
        _skills = AndroidSkillRuntime(
            root,
            _ystore,
            node_id=node_id,
            subnet_id=subnet_id,
            default_node_label=normalized_device_label,
            desktop_application=copy.deepcopy(_desktop_snapshot["ui"]["application"]),
            desktop_catalog=copy.deepcopy(_desktop_snapshot["data"]["catalog"]),
            desktop_installed=copy.deepcopy(_desktop_snapshot["data"]["installed"]),
            desktop_registry=copy.deepcopy(_desktop_snapshot["registry"]),
            taiga_application=copy.deepcopy(taiga_ui.get("application") or {}),
            publish_yjs=_publish_yjs_update,
            publish_event=_broadcast_control_event,
            default_root_url=effective_default_root_url,
        )
        activation_catalog_path = root / "voice-activation-catalog.json"
        activation_catalog_tmp = activation_catalog_path.with_suffix(".tmp")
        activation_catalog_tmp.write_text(
            json.dumps(
                _skills.native_voice_activation_catalog(),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        activation_catalog_tmp.replace(activation_catalog_path)
        _resource_sampler.sample()
        server = _LoopbackServer(("127.0.0.1", int(port)), _Handler, web_client_origin=web_client_origin)
        _resource_sampler.sample()
        actual_port = int(server.server_address[1])
        started_at = time.time()
        _runtime = {
            "ok": True,
            "ready": True,
            "runtime_profile": "android_poc",
            "implementation": "native_y_py_sqlite_ystore",
            "python_version": platform.python_version(),
            "data_root": str(root),
            "host": "127.0.0.1",
            "port": actual_port,
            "app_version": str(app_version),
            "node_id": node_id,
            "subnet_id": subnet_id,
            "device_label": normalized_device_label,
            "default_root_url": effective_default_root_url,
            "web_client_origin": web_client_origin,
            "started_at": started_at,
            "startup_duration_ms": int(
                max(0.0, time.perf_counter() - bootstrap_started) * 1000
            ),
            "bundle_id": "android_poc_v1",
        }
        marker = root / "android-node-runtime.json"
        marker.write_text(json.dumps(_runtime, indent=2, sort_keys=True), encoding="utf-8")
        thread = threading.Thread(
            target=server.serve_forever,
            name="adaos-loopback-runtime",
            daemon=True,
        )
        _server = server
        _thread = thread
        member_link = AndroidMemberLink(
            root,
            node_id=node_id,
            local_subnet_id=subnet_id,
            status_provider=_node_status,
            document_provider=_member_document_snapshot,
            apply_yjs_update=_apply_member_yjs_update,
            state_changed=_member_link_state_changed,
            rpc_handler=_handle_member_rpc,
            default_root_url=effective_default_root_url,
        )
        _member_link = member_link
        _skills.attach_member_link(member_link)
        thread.start()
        member_link.start()
        return json.dumps(_runtime, sort_keys=True)


def stop() -> str:
    """Stop the loopback runtime without terminating the embedded interpreter."""

    global _server, _thread, _runtime, _ystore, _skills, _member_link, _voice_policy
    with _lock:
        server = _server
        thread = _thread
        _server = None
        _thread = None
    with _yjs_lock:
        peers = list(_websocket_peers)
    for peer in peers:
        peer.close()
    if server is not None:
        server.shutdown()
        server.server_close()
        server.wait_for_request_threads(timeout=5.0)
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=5.0)
    member_link = _member_link
    _member_link = None
    if member_link is not None:
        member_link.stop()
    skills = _skills
    _skills = None
    if skills is not None:
        skills.close()
    _voice_policy = None
    with _yjs_lock:
        store = _ystore
        _ystore = None
        if store is not None:
            store.close()
    with _lock:
        previous = dict(_runtime)
        _runtime = {}
    return json.dumps({"ok": True, "stopped": True, "previous": previous}, sort_keys=True)


def status() -> str:
    return json.dumps(_snapshot(), sort_keys=True)


def _snapshot() -> dict[str, Any]:
    with _lock:
        return dict(_runtime)


def _loopback_ping_payload() -> tuple[int, dict[str, Any]]:
    runtime = _snapshot()
    if not runtime:
        return 503, {
            "ok": False,
            "node_id": "",
            "subnet_id": "",
            "node_state": "stopped",
            "runtime_profile": "android_poc",
            "runtime": {"transition_role": "stopped"},
            "environment": {
                "platform": "android",
                "local_api": False,
                "local_auth_required": False,
            },
        }
    return 200, {
        "ok": True,
        "node_id": runtime["node_id"],
        "subnet_id": runtime["subnet_id"],
        "runtime_profile": "android_poc",
        "runtime": {"transition_role": "active"},
        "environment": {
            "platform": "android",
            "local_api": True,
            "local_auth_required": False,
            "voice": {
                "stt": "browser_speech_recognition",
                "tts": "browser_speech_synthesis",
                "assistant": "android_local",
                "listening": _voice_policy.service() if _voice_policy is not None else {},
            },
        },
    }


def _node_status() -> dict[str, Any]:
    runtime = _snapshot()
    if not runtime:
        return {
            "node_id": "",
            "subnet_id": "",
            "role": "member",
            "node_names": ["Android phone"],
            "primary_node_name": "Android phone",
            "node_label": "Android phone",
            "node_compact_label": "Phone",
            "ready": False,
            "node_state": "stopped",
            "draining": False,
            "route_mode": "loopback",
            "connected_to_subnet": False,
            "connected_to_hub": False,
            "runtime": {
                "profile": "android_poc",
                "transition_role": "stopped",
                "yjs_ready": False,
                "nlu": {
                    "status": "stopped",
                    "provider": "rasa",
                    "mode": "always",
                    "training": "off_device",
                },
                "resources": _resource_sampler.sample(),
            },
            "environment": {
                "platform": "android",
                "local_api": False,
                "local_auth_required": False,
                "webspace_id": "desktop",
                "scenario_id": "web_desktop",
                "voice": {
                    "stt": "browser_speech_recognition",
                    "tts": "browser_speech_synthesis",
                    "assistant": "android_local",
                    "listening": _voice_policy.service() if _voice_policy is not None else {},
                },
            },
        }
    with _yjs_lock:
        yjs_clients = sum(1 for peer in _websocket_peers if peer.kind == "yjs")
        control_clients = sum(1 for peer in _websocket_peers if peer.kind == "control")
        store_stats = _ystore.stats() if _ystore is not None else {}
    skills = _skills
    skill_status = skills.status() if skills is not None else {}
    resources = _resource_sampler.sample()
    server = _server
    loopback_bounds = (
        server.resource_snapshot()
        if isinstance(server, _LoopbackServer)
        else {
            "active_request_threads": 0,
            "peak_request_threads": 0,
            "request_thread_limit": _MAX_LOOPBACK_REQUEST_THREADS,
            "rejected_requests": 0,
            "accept_backlog_limit": _LOOPBACK_ACCEPT_BACKLOG,
        }
    )
    member = _member_link_snapshot()
    connected = bool(member.get("connected"))
    effective_subnet_id = str(member.get("subnet_id") or runtime["subnet_id"])
    node_label = str(runtime.get("device_label") or "Android phone")
    if skills is not None:
        try:
            node_label = str(
                skills.call_tool("subnet_env.get_snapshot", {}).get("node_label")
                or node_label
            )
        except AndroidSkillError:
            pass
    return {
        "node_id": runtime["node_id"],
        "subnet_id": effective_subnet_id,
        "role": "member",
        "node_names": [node_label],
        "primary_node_name": node_label,
        "node_label": node_label,
        "node_compact_label": "Phone",
        "ready": True,
        "node_state": "ready",
        "draining": False,
        "route_mode": "member_link_ws" if connected else "loopback",
        "connected_to_subnet": connected,
        "connected_to_hub": connected,
        "runtime": {
            "profile": runtime["runtime_profile"],
            "implementation": runtime["implementation"],
            "python_version": runtime["python_version"],
            "app_version": runtime["app_version"],
            "web_client_origin": runtime["web_client_origin"],
            "transition_role": "active",
            "started_at": float(runtime.get("started_at") or 0.0),
            "startup_duration_ms": int(runtime.get("startup_duration_ms") or 0),
            "yjs_ready": True,
            "yjs_mode": "native_y_py_sqlite_ystore",
            "yjs_seed_ready": bool(_base_yjs_update),
            "yjs_clients": yjs_clients,
            "yjs_update_count": int(store_stats.get("update_count") or 0),
            "yjs_revision": int(store_stats.get("revision") or 0),
            "yjs_generation": int(store_stats.get("generation") or 1),
            "yjs_snapshot_bytes": int(store_stats.get("snapshot_bytes") or 0),
            "yjs_snapshot_limit_bytes": int(
                store_stats.get("snapshot_limit_bytes") or 0
            ),
            "yjs_snapshot_pressure": str(
                store_stats.get("snapshot_pressure") or "unknown"
            ),
            "yjs_compacted_on_startup": bool(
                store_stats.get("compacted_on_startup")
            ),
            "yjs_compaction_total": int(store_stats.get("compaction_total") or 0),
            "yjs_compaction_source_bytes": int(
                store_stats.get("last_compaction_source_bytes") or 0
            ),
            "yjs_compaction_result_bytes": int(
                store_stats.get("last_compaction_result_bytes") or 0
            ),
            "ystore_backend": str(store_stats.get("backend") or "unavailable"),
            "ystore_state_vector_bytes": int(store_stats.get("state_vector_bytes") or 0),
            "ystore_task_queue_depth": int(
                store_stats.get("task_queue_depth") or 0
            ),
            "ystore_task_queue_limit": int(
                store_stats.get("task_queue_limit") or 0
            ),
            "ystore_task_queue_peak": int(
                store_stats.get("task_queue_peak") or 0
            ),
            "ystore_task_queue_rejected": int(
                store_stats.get("task_queue_rejected") or 0
            ),
            "control_clients": control_clients,
            "skills_ready": bool(skill_status.get("ready")),
            "skill_descriptors_ready": True,
            "skill_execution": str(skill_status.get("execution") or "unavailable"),
            "install_profile": str(skill_status.get("profile") or "unavailable"),
            "active_skills": list(skill_status.get("skills") or []),
            "nlu": dict(skill_status.get("nlu") or {}),
            "notebook_note_count": int(skill_status.get("note_count") or 0),
            "resources": resources,
            "resource_bounds": {
                "loopback": loopback_bounds,
                "ystore": {
                    "task_queue_depth": int(
                        store_stats.get("task_queue_depth") or 0
                    ),
                    "task_queue_limit": int(
                        store_stats.get("task_queue_limit") or 0
                    ),
                    "task_queue_peak": int(
                        store_stats.get("task_queue_peak") or 0
                    ),
                    "task_queue_rejected": int(
                        store_stats.get("task_queue_rejected") or 0
                    ),
                    "update_count_limit": _MAX_YJS_UPDATES,
                    "update_bytes_limit": _MAX_YJS_JOURNAL_BYTES,
                    "inbound_update_bytes_limit": _MAX_INBOUND_YJS_UPDATE_BYTES,
                },
                "skills": dict(skill_status.get("resource_bounds") or {}),
                "member_link": {
                    "queued_messages": int(member.get("queued_messages") or 0),
                    "queue_limit": 128,
                    "yjs_update_bytes_limit": 512 * 1024,
                    "dropped_messages": int(member.get("dropped_messages") or 0),
                },
            },
            "install_descriptor_sha256": str(_install_descriptor.get("sha256") or ""),
            "bundle_id": runtime["bundle_id"],
            "member_link": member,
            "services": {
                "voice_listening": _voice_policy.service() if _voice_policy is not None else {},
            },
        },
        "services": {
            "voice_listening": _voice_policy.service() if _voice_policy is not None else {},
        },
        "environment": {
            "platform": "android",
            "local_api": True,
            "local_auth_required": False,
            "webspace_id": "desktop",
            "scenario_id": "web_desktop",
            "nlu": dict(skill_status.get("nlu") or {}),
            "voice": {
                "stt": "browser_speech_recognition",
                "tts": "browser_speech_synthesis",
                "assistant": "android_local",
                "listening": _voice_policy.service() if _voice_policy is not None else {},
                "audio_processing": _android_voice_runtime_snapshot(),
            },
        },
    }
