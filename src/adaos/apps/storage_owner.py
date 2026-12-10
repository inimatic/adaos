"""Supervisor-owned local storage plane, independent of the transport sidecar.

Only complete typed index operations cross this boundary. The native database
and its cursors never leave the process, and Core never opens the selected file.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, suppress
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import socket
import sys
import threading
import time
import uuid

from adaos.services.operation_registry import PAGE_SIZE, _count, _identifier
from adaos.services.realtime_runtime_binding import read_active_binding
from adaos.services.storage.duckdb_operation_registry import DuckDBOperationRegistry, write_authority
from adaos.services.storage.owner_protocol import (
    ENDPOINT_SCHEMA, MAX_MESSAGE_BYTES, OPERATIONS_PATH, HEALTH_PATH, OWNER_BUSY_EXIT,
    ReceiptReadGate, StorageOwnerUnavailable, atomic_json, endpoint_path,
    read_endpoint,
)

_LOG = logging.getLogger(__name__)


@contextmanager
def exclusive_owner(state: Path):
    path = state / "storage_owner" / "owner.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    # The file is never removed: the OS lock, not file existence or a PID
    # recorded by a previous owner, decides whether this process may start.
    with path.open("a+b") as lock:
        if os.fstat(lock.fileno()).st_size == 0:
            lock.write(b"1")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise StorageOwnerUnavailable("storage_owner_already_running") from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise StorageOwnerUnavailable("storage_owner_already_running") from exc
        yield


def offline_import_admitted(state: Path, node_id: str, subnet_id: str) -> bool:
    """A positive full-node stop, not lack of a response from an old Core."""
    try:
        with (state / "supervisor" / "operator-stop.json").open("rb") as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            return False
        stop = json.loads(raw)
        return (
            isinstance(stop, dict)
            and stop.get("schema") == "adaos.supervisor.operator_stop.v1"
            and stop.get("state") == "confirmed"
            and stop.get("base_dir") == str(state.parent.resolve())
            and stop.get("node_id") == node_id and stop.get("subnet_id") == subnet_id
            and read_active_binding(state / "supervisor" / "realtime-binding.json") is None
        )
    except (OSError, ValueError):
        return False


def _dispatch(registry, operation, arguments):
    """Explicit domain contract; no dynamic method dispatch or query endpoint."""
    if not isinstance(arguments, dict):
        raise ValueError("invalid_arguments")

    def keys(*names):
        if set(arguments) != set(names):
            raise ValueError("invalid_arguments")

    def identity(name):
        value = arguments[name]
        if not _identifier(value):
            raise ValueError("invalid_identity")
        return value

    def limit(maximum):
        value = arguments["limit"]
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError("invalid_limit")
        return value

    def webspace():
        return None if arguments["webspace_id"] is None else identity("webspace_id")

    if operation == "snapshot":
        keys("webspace_id", "limit")
        return registry.snapshot(webspace_id=webspace(), limit=limit(200))
    if operation == "history":
        keys("node_id", "operation_id", "webspace_id", "after_revision", "limit")
        after = arguments["after_revision"]
        if type(after) is not int or not -1 <= after < 2**63 - 1:
            raise ValueError("invalid_revision")
        return registry.history(identity("node_id"), identity("operation_id"),
                                webspace_id=webspace(), after_revision=after, limit=limit(200))
    if operation == "project_applications":
        keys("limit")
        return registry.project_application_events(limit=limit(PAGE_SIZE))
    if operation == "project_continuations":
        keys("limit")
        return registry.project_continuation_events(registry.state / "tool-continuations.sqlite3", limit(PAGE_SIZE))
    if operation == "project_supervisor":
        keys("last_write")
        stamp = arguments["last_write"]
        if stamp is not None and not _count(stamp):
            raise ValueError("invalid_stamp")
        return registry.project_core_update_events(stamp)
    if operation == "request":
        keys("hub")
        return registry.request(identity("hub"))
    if operation == "respond":
        keys("peer", "request")
        if not isinstance(arguments["request"], dict):
            raise ValueError("invalid_page")
        return registry.respond(identity("peer"), arguments["request"])
    if operation == "acknowledge":
        keys("hub", "response")
        if not isinstance(arguments["response"], dict):
            raise ValueError("invalid_page")
        return registry.acknowledge(identity("hub"), arguments["response"])
    raise ValueError("unknown_operation")


class OwnerServer(ThreadingHTTPServer):
    daemon_threads = False
    request_queue_size = 16
    allow_reuse_address = False

    def __init__(self, registry, token: str, generation: str):
        self.registry = registry
        self.token = token
        self.generation = generation
        self._slots = threading.BoundedSemaphore(16)
        self._binding_reads = ReceiptReadGate()
        self._metrics_lock = threading.Lock()
        self._metrics = {"active_connections": 0, "connection_rejections": 0, "operations": 0,
                         "completed": 0, "unavailable": 0, "rejected": 0, "last_error": None,
                         "last_success_at": None, "last_duration_ms": None,
                         "duration_buckets_ms": {str(n): 0 for n in (5, 10, 25, 50, 100, 250, 500, 1000, 2000)}}
        self._metrics["duration_buckets_ms"]["overflow"] = 0
        super().__init__(("127.0.0.1", 0), OwnerHandler)

    def diagnostics(self):
        with self._metrics_lock:
            return {**self._metrics, "duration_buckets_ms": dict(self._metrics["duration_buckets_ms"])}

    def record_operation(self, duration, status, error):
        with self._metrics_lock:
            m = self._metrics
            m["operations"] += 1
            m["last_duration_ms"] = round(duration, 3)
            bucket = next((str(n) for n in (5, 10, 25, 50, 100, 250, 500, 1000, 2000) if duration <= n), "overflow")
            m["duration_buckets_ms"][bucket] += 1
            if status == 200:
                m["completed"] += 1
                m["last_success_at"] = time.time()
                m["last_error"] = None
            else:
                m["unavailable" if status >= 500 else "rejected"] += 1
                m["last_error"] = error

    def process_request(self, request, address):
        if not self._slots.acquire(blocking=False):
            with self._metrics_lock:
                self._metrics["connection_rejections"] += 1
            self.shutdown_request(request)
            return
        with self._metrics_lock:
            self._metrics["active_connections"] += 1
        try:
            super().process_request(request, address)
        except BaseException:
            with self._metrics_lock:
                self._metrics["active_connections"] -= 1
            self._slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            with self._metrics_lock:
                self._metrics["active_connections"] -= 1
            self._slots.release()

    def handle_error(self, request, client_address):
        # Core retirement closes pooled sockets; that is not a storage
        # incident and must not generate lengthy per-connection tracebacks.
        error = sys.exc_info()[1]
        if not isinstance(error, (ConnectionError, TimeoutError)):
            _LOG.warning("Storage IPC connection ended: %s", type(error).__name__)

    def require_runtime(self, instance: str | None):
        if instance:
            path = self.registry.state / "supervisor" / "realtime-binding.json"
            # An atomic replacement may briefly be inaccessible. Re-read only
            # the authority receipt, not the database transaction. Never use
            # a cached admission or retry a different admitted instance.
            for delay in (0, 0.002, 0.005, 0.01):
                if delay:
                    time.sleep(delay)
                current = self._binding_reads.read(lambda: read_active_binding(path))
                if current is not None:
                    if current["runtime_instance_id"] == instance:
                        return
                    break
        raise StorageOwnerUnavailable("storage_owner_runtime_not_admitted")


class OwnerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AdaOSStorage/1"
    sys_version = ""

    def setup(self):
        self.request.settimeout(3.0)
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        super().setup()

    def log_message(self, format, *args):
        # No access-log paths, credentials or operation metadata.
        pass

    def _reply(self, status, *, result=None, error=None):
        value = {"generation": self.server.generation, "ok": error is None}
        value.update({"result": result} if error is None else {"error": error})
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_MESSAGE_BYTES:
            raw = json.dumps({"generation": self.server.generation, "ok": False,
                              "error": "storage_owner_response_too_large"}).encode()
            status = 503
            error = "storage_owner_response_too_large"
        if self.command == "POST" and self.path == OPERATIONS_PATH:
            self.server.record_operation((time.perf_counter() - self._operation_started) * 1000, status, error)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self):
        values = self.headers.get_all("X-AdaOS-Token", [])
        generations = self.headers.get_all("X-AdaOS-Storage-Generation", [])
        if (len(values) != 1 or not hmac.compare_digest(values[0].encode(), self.server.token.encode())
                or generations != [self.server.generation]):
            self.close_connection = True
            self._reply(403, error="storage_owner_not_admitted")
            return False
        return True

    def do_GET(self):
        self.close_connection = True
        if self._authorized():
            if self.path == HEALTH_PATH:
                self._reply(200, result={"schema": ENDPOINT_SCHEMA, "pid": os.getpid(), "ready": True,
                                         "diagnostics": self.server.diagnostics()})
            else:
                self._reply(404, error="storage_owner_unknown_endpoint")

    def do_POST(self):
        self._operation_started = time.perf_counter()
        if not self._authorized():
            return
        if self.path != OPERATIONS_PATH:
            self.close_connection = True
            self._reply(404, error="storage_owner_unknown_endpoint")
            return
        lengths = self.headers.get_all("Content-Length", [])
        try:
            if len(lengths) != 1 or self.headers.get("Transfer-Encoding") is not None:
                raise ValueError("invalid_length")
            length = int(lengths[0])
            if not 0 < length <= MAX_MESSAGE_BYTES:
                raise ValueError("invalid_length")
        except ValueError:
            self.close_connection = True
            self._reply(400, error="invalid_operation_metadata")
            return
        instances = self.headers.get_all("X-AdaOS-Runtime-Instance", [])
        instance = instances[0] if len(instances) == 1 else None
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                self.close_connection = True
                raise ValueError("incomplete_message")
            value = json.loads(raw)
            if not isinstance(value, dict) or set(value) != {"operation", "arguments"}:
                raise ValueError("invalid_message")
            def guard():
                self.server.require_runtime(instance)
            guard()
            with write_authority(guard):
                result = _dispatch(self.server.registry, value["operation"], value["arguments"])
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            self._reply(400, error="invalid_operation_metadata")
        except StorageOwnerUnavailable as exc:
            self._reply(503, error=str(exc))
        except OSError:
            self.close_connection = True
            self._reply(503, error="storage_owner_io_unavailable")
        except Exception as exc:
            _LOG.warning("Storage operation failed: %s", type(exc).__name__)
            self._reply(503, error="storage_owner_operation_unavailable")
        else:
            self._reply(200, result=result)


def serve(state: Path, node_id: str, subnet_id: str, token: str, *, allow_legacy_import: bool):
    with exclusive_owner(state):
        # No HTTP endpoint can change the binding or migrate an existing file.
        admitted = allow_legacy_import and offline_import_admitted(state, node_id, subnet_id)
        registry = DuckDBOperationRegistry(state, subnet_id, node_id, allow_legacy_import=admitted)
        try:
            generation = uuid.uuid4().hex
            with OwnerServer(registry, token, generation) as server:
                receipt = {"schema": ENDPOINT_SCHEMA, "node_id": node_id, "subnet_id": subnet_id,
                           "pid": os.getpid(), "port": server.server_port, "generation": generation}
                atomic_json(endpoint_path(state), receipt)

                def parent_lifetime():
                    # The unique parent write end is not inherited by other
                    # children. EOF also disarms the owner after a parent crash.
                    with suppress(OSError):
                        sys.stdin.buffer.read(1)
                    server.shutdown()

                threading.Thread(target=parent_lifetime, name="storage-parent-lifetime", daemon=True).start()
                try:
                    server.serve_forever(poll_interval=0.1)
                finally:
                    with suppress(OSError, StorageOwnerUnavailable):
                        if read_endpoint(state, node_id=node_id, subnet_id=subnet_id)["generation"] == generation:
                            endpoint_path(state).unlink(missing_ok=True)
        finally:
            registry.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--node-id", required=True)
    parser.add_argument("--subnet-id", required=True)
    parser.add_argument("--allow-legacy-import", action="store_true")
    args = parser.parse_args()
    token = str(os.getenv("ADAOS_TOKEN") or "")
    if not token or not _identifier(args.node_id) or not _identifier(args.subnet_id):
        parser.error("Storage owner requires its Supervisor's node identity and token")
    try:
        serve(args.state_dir.resolve(), args.node_id, args.subnet_id, token,
              allow_legacy_import=args.allow_legacy_import)
    except StorageOwnerUnavailable as exc:
        _LOG.error("Storage owner refused: %s", exc)
        return OWNER_BUSY_EXIT if str(exc) == "storage_owner_already_running" else 1
    except Exception as exc:
        _LOG.error("Storage owner startup failed: %s", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
