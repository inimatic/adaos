"""Local, versioned sidecar storage ownership and typed operation-index IPC.

The selected backend is durable. A missing owner or an invalid receipt is a
temporary failure, never permission to resume writing the legacy SQLite index.
No caller supplies a database path, SQL statement or network destination.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx

ENDPOINT_SCHEMA = "adaos.storage.owner.endpoint.v1"
BACKEND_SCHEMA = "adaos.operations.storage-binding.v1"
MAX_MESSAGE_BYTES = 1024 * 1024
ENABLE_ENV = "ADAOS_STORAGE_OWNER_ENABLED"
STATE_ENV = "ADAOS_STORAGE_OWNER_STATE_DIR"
OPERATIONS_PATH = "/v1/storage-owner/operations"
HEALTH_PATH = "/v1/storage-owner/health"
OWNER_BUSY_EXIT = 75


class _QuietSuccessfulStorageIPC(logging.Filter):
    def filter(self, record):
        # Keep failures and unrelated HTTP client logs. Routine local index
        # polling must not turn into a disk/log workload on the Core owner.
        message = record.getMessage()
        return not (record.levelno == logging.INFO
                    and ("http://127.0.0.1:" in message)
                    and any(path + ' "HTTP/1.1 200 ' in message for path in (OPERATIONS_PATH, HEALTH_PATH)))


_SUCCESS_FILTER = _QuietSuccessfulStorageIPC()


def quiet_successful_ipc_logs():
    logging.getLogger("httpx").addFilter(_SUCCESS_FILTER)


class StorageOwnerUnavailable(RuntimeError):
    """The selected index owner could not serve this operation."""


class ReceiptReadGate:
    """Bound short receipt reads; never cache or extend their authority.

    Windows' ordinary file opens can obstruct an atomic replacement. Give
    the writer a handle-free interval between concurrent storage readers.
    This gate protects only receipt I/O, not database transactions.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._next_read = 0.0

    def read(self, reader):
        if not self._lock.acquire(timeout=0.1):
            raise StorageOwnerUnavailable("storage_owner_receipt_read_busy")
        try:
            if os.name == "nt":
                remaining = self._next_read - time.perf_counter()
                if remaining > 0:
                    time.sleep(remaining)
            return reader()
        finally:
            self._next_read = time.perf_counter() + 0.001
            self._lock.release()


def enabled() -> bool:
    return str(os.getenv(ENABLE_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}


def registry_stem(subnet_id: str) -> str:
    return hashlib.sha256(subnet_id.encode()).hexdigest()


def binding_path(state: Path, subnet_id: str) -> Path:
    return Path(state) / "operation_registry" / (registry_stem(subnet_id) + ".backend.json")


def endpoint_path(state: Path) -> Path:
    return Path(state) / "storage_owner" / "endpoint.json"


def index_path(state: Path, subnet_id: str) -> Path:
    return Path(state) / "storage_owner" / (registry_stem(subnet_id) + ".operations.duckdb")


def selected(state: Path, subnet_id: str) -> bool:
    # A malformed or unreadable existing marker must not re-enable SQLite.
    for path in (binding_path(state, subnet_id), index_path(state, subnet_id)):
        try:
            path.stat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.prepare")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(8):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                # Windows receipt readers can briefly prevent replacement.
                if attempt == 7:
                    raise
                time.sleep(min(0.005 * 2**attempt, 0.1))
        if os.name != "nt":
            # Persist the directory entry as well as the receipt contents.
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def read_endpoint(state: Path, *, node_id: str, subnet_id: str) -> dict[str, Any]:
    try:
        with endpoint_path(state).open("rb") as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError("endpoint_too_large")
        value = json.loads(raw)
        if (
            not isinstance(value, dict)
            or value.get("schema") != ENDPOINT_SCHEMA
            or value.get("node_id") != node_id
            or value.get("subnet_id") != subnet_id
            or type(value.get("port")) is not int
            or not 1 <= value["port"] <= 65535
            or type(value.get("pid")) is not int
            or value["pid"] <= 0
            or not isinstance(value.get("generation"), str)
            or not re.fullmatch("[0-9a-f]{32}", value["generation"])
        ):
            raise ValueError("endpoint_identity_mismatch")
        return value
    except (OSError, TypeError, ValueError) as exc:
        raise StorageOwnerUnavailable("storage_owner_endpoint_unavailable") from exc


class StorageOperationRegistry:
    """Core-side facade; one complete domain operation per bounded IPC call."""

    def __init__(self, state: Path, subnet_id: str, node_id: str, *, token: str, instance: str) -> None:
        if not token or not instance:
            raise StorageOwnerUnavailable("storage_owner_client_identity_unavailable")
        self.state = Path(state).resolve()
        self.subnet_id = subnet_id
        self.node_id = node_id
        self._token = token
        self._instance = instance
        self._endpoint_reads = ReceiptReadGate()
        quiet_successful_ipc_logs()
        # One shared, bounded pool per Core identity. No proxy, redirects or
        # automatic transaction retry after an ambiguous transport failure.
        self._http = httpx.Client(
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(2.0, connect=0.5, pool=0.5),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=3.0),
        )
        self._closed = False
        self._close_lock = threading.Lock()

    def close(self) -> None:
        with self._close_lock:
            if not self._closed:
                self._closed = True
                self._http.close()

    def _call(self, operation: str, **arguments: Any) -> Any:
        if self._closed:
            raise StorageOwnerUnavailable("storage_owner_client_closed")
        receipt = self._endpoint_reads.read(
            lambda: read_endpoint(self.state, node_id=self.node_id, subnet_id=self.subnet_id)
        )
        url = f"http://127.0.0.1:{receipt['port']}{OPERATIONS_PATH}"
        try:
            with self._http.stream(
                "POST", url,
                headers={"X-AdaOS-Token": self._token,
                         "X-AdaOS-Runtime-Instance": self._instance,
                         "X-AdaOS-Storage-Generation": receipt["generation"]},
                json={"operation": operation, "arguments": arguments},
            ) as response:
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > MAX_MESSAGE_BYTES:
                        raise StorageOwnerUnavailable("storage_owner_response_too_large")
                data = json.loads(raw)
                if not isinstance(data, dict) or data.get("generation") != receipt["generation"]:
                    raise StorageOwnerUnavailable("storage_owner_generation_mismatch")
                if response.status_code == 400 and data.get("error") == "invalid_operation_metadata":
                    raise ValueError("Invalid operation metadata")
                if response.status_code != 200 or data.get("ok") is not True or "result" not in data:
                    raise StorageOwnerUnavailable(str(data.get("error") or "storage_owner_unavailable"))
                return data["result"]
        except StorageOwnerUnavailable:
            raise
        except (httpx.HTTPError, OSError, json.JSONDecodeError, TypeError, RuntimeError) as exc:
            raise StorageOwnerUnavailable("storage_owner_transport_unavailable:" + type(exc).__name__) from exc

    def snapshot(self, *, webspace_id=None, limit=50):
        return self._call("snapshot", webspace_id=webspace_id, limit=limit)

    def history(self, node_id, operation_id, *, webspace_id=None, after_revision=-1, limit=50):
        return self._call("history", node_id=node_id, operation_id=operation_id,
                          webspace_id=webspace_id, after_revision=after_revision, limit=limit)

    def project_application_events(self, limit=64):
        return self._call("project_applications", limit=limit)

    def project_continuation_events(self, path, limit=64):
        if Path(path).resolve() != (self.state / "tool-continuations.sqlite3").resolve():
            raise StorageOwnerUnavailable("storage_owner_continuation_scope_mismatch")
        return self._call("project_continuations", limit=limit)

    def project_core_update_events(self, last_write):
        return tuple(self._call("project_supervisor", last_write=last_write))

    def request(self, hub):
        return self._call("request", hub=hub)

    def respond(self, peer, request):
        return self._call("respond", peer=peer, request=request)

    def acknowledge(self, hub, response):
        return self._call("acknowledge", hub=hub, response=response)


_CLIENTS = OrderedDict()
_CLIENT_LOCK = threading.Lock()


def _client(state: str, subnet_id: str, node_id: str, token: str, instance: str) -> StorageOperationRegistry:
    key = (state, subnet_id, node_id, token, instance)
    with _CLIENT_LOCK:
        client = _CLIENTS.get(key)
        if client is None or client._closed:
            client = StorageOperationRegistry(Path(state), subnet_id, node_id, token=token, instance=instance)
            _CLIENTS[key] = client
        _CLIENTS.move_to_end(key)
        if len(_CLIENTS) > 8:
            _, retired = _CLIENTS.popitem(last=False)
            retired.close()
        return client


def registry_for_context(state: Path, subnet_id: str, node_id: str) -> StorageOperationRegistry | None:
    state = Path(state).resolve()
    configured = os.getenv(STATE_ENV)
    if enabled() and not configured:
        raise StorageOwnerUnavailable("storage_owner_supervisor_scope_unavailable")
    # A private isolated Trial state is not implicitly rebound to the node.
    configured_scope = bool(configured and Path(configured).resolve() == state)
    durable = selected(state, subnet_id)
    if not configured_scope and durable:
        raise StorageOwnerUnavailable("storage_owner_selected_but_not_configured")
    if not configured_scope:
        return None
    if not durable:
        raise StorageOwnerUnavailable("storage_owner_binding_not_selected")
    return _client(str(state), subnet_id, node_id, str(os.getenv("ADAOS_TOKEN") or ""),
                   str(os.getenv("ADAOS_RUNTIME_INSTANCE_ID") or ""))
