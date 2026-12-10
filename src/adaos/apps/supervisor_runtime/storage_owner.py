"""Process lifetime of the storage plane, separate from Core and WS/YWS/RTC."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx
import psutil

from adaos.services.storage.owner_protocol import (
    ENABLE_ENV, ENDPOINT_SCHEMA, HEALTH_PATH, OWNER_BUSY_EXIT, STATE_ENV, StorageOwnerUnavailable, enabled,
    quiet_successful_ipc_logs,
    read_endpoint, selected,
)

_LOG = logging.getLogger(__name__)


class StorageOwnerController:
    def __init__(self, state, node_id, subnet_id, token, *, python=None, source_root=None):
        self.state = Path(state).resolve()
        self.node_id = node_id
        self.subnet_id = subnet_id
        self.token = token
        self.python = str(python or sys.executable)
        self.source_root = Path(source_root or Path(__file__).resolve().parents[4]).resolve()
        self.configured = enabled() or bool(subnet_id and selected(self.state, subnet_id))
        self._proc = None
        self._owner_process = None
        self._receipt = None
        self._desired = False
        self._ready = False
        self._last_error = None
        self._observed_at = None
        self._restart_count = 0
        self._diagnostics = {}
        self._lock = asyncio.Lock()
        self._monitor = None
        self._wake = asyncio.Event()

    def runtime_environment(self, env):
        if self.configured:
            env[ENABLE_ENV] = "1"
            env[STATE_ENV] = str(self.state)
        else:
            env.pop(ENABLE_ENV, None)
            env.pop(STATE_ENV, None)

    def status(self):
        receipt = self._receipt or {}
        alive = self._proc is not None and self._proc.poll() is None
        fresh = self._observed_at is not None and time.time() - self._observed_at < 6
        return {"enabled": self.configured, "desired_running": self._desired,
                "ready": bool(alive and self._ready and fresh), "pid": receipt.get("pid") if alive else None,
                "generation": receipt.get("generation") if alive else None,
                "observed_at": self._observed_at,
                "restart_count": self._restart_count, "last_error": self._last_error,
                "diagnostics": self._diagnostics,
                "backend": "duckdb" if self.configured else None}

    def _probe_sync(self):
        if self._proc is None or self._proc.poll() is not None:
            raise StorageOwnerUnavailable("storage_owner_process_exited")
        receipt = read_endpoint(self.state, node_id=self.node_id, subnet_id=self.subnet_id)
        # Windows venv Python is a launcher; the listener may be its child.
        # Never adopt an unrelated owner merely because its receipt is valid.
        pid = receipt["pid"]
        if pid != self._proc.pid:
            try:
                if pid not in {p.pid for p in psutil.Process(self._proc.pid).children(recursive=True)}:
                    raise StorageOwnerUnavailable("storage_owner_process_mismatch")
            except psutil.Error as exc:
                raise StorageOwnerUnavailable("storage_owner_process_unverified") from exc
        if self._receipt and receipt != self._receipt:
            raise StorageOwnerUnavailable("storage_owner_generation_changed")
        try:
            quiet_successful_ipc_logs()
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=0.5) as client:
                response = client.get(f"http://127.0.0.1:{receipt['port']}{HEALTH_PATH}", headers={
                    "X-AdaOS-Token": self.token,
                    "X-AdaOS-Storage-Generation": receipt["generation"],
                })
                value = response.json()
            expected = {"schema": ENDPOINT_SCHEMA, "pid": pid, "ready": True}
            result = value.get("result") or {}
            if (response.status_code != 200 or value.get("ok") is not True
                    or value.get("generation") != receipt["generation"]
                    or any(result.get(key) != val for key, val in expected.items())
                    or not isinstance(result.get("diagnostics"), dict)):
                raise StorageOwnerUnavailable("storage_owner_health_unavailable")
            self._owner_process = psutil.Process(pid)
            self._diagnostics = {**result["diagnostics"], "rss_bytes": self._owner_process.memory_info().rss}
        except (OSError, ValueError, AttributeError, httpx.HTTPError, psutil.Error) as exc:
            raise StorageOwnerUnavailable("storage_owner_health_unavailable") from exc
        self._receipt = receipt
        self._ready = True
        self._last_error = None
        self._observed_at = time.time()

    def _stop_sync(self):
        self._ready = False
        self._diagnostics = {}
        proc, owner = self._proc, self._owner_process
        if proc is None:
            return
        family = []
        with suppress(psutil.Error):
            if proc.poll() is None:
                family = psutil.Process(proc.pid).children(recursive=True)
        if owner is not None and owner not in family and owner.pid != proc.pid:
            family.append(owner)
        if proc.stdin is not None:
            with suppress(OSError):
                proc.stdin.close()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            # Only the exact process that was launched (and its verified
            # descendants) may be retired. Never kill a receipt PID alone.
            for child in reversed(family):
                with suppress(psutil.NoSuchProcess):
                    child.terminate()
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        for child in family:
            try:
                child.wait(timeout=3)
            except psutil.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)
            except psutil.NoSuchProcess:
                pass
        self._proc = self._owner_process = self._receipt = None

    def _launch_sync(self, *, allow_legacy_import=False):
        self._ready = False
        self._receipt = self._owner_process = None
        env = dict(os.environ)
        self.runtime_environment(env)
        env["ADAOS_TOKEN"] = str(self.token or "")
        # Always load the qualified checkout's own owner entry point. The
        # Supervisor does not re-exec a mutable active A/B slot's interpreter.
        if not (self.source_root / "src" / "adaos" / "apps" / "storage_owner.py").is_file():
            raise StorageOwnerUnavailable("storage_owner_source_unavailable")
        env["PYTHONPATH"] = str(self.source_root / "src")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        argv = [self.python, "-m", "adaos.apps.storage_owner", "--state-dir", str(self.state),
                "--node-id", self.node_id, "--subnet-id", self.subnet_id]
        if allow_legacy_import:
            argv.append("--allow-legacy-import")
        self._proc = subprocess.Popen(
            argv, cwd=self.source_root, env=env, stdin=subprocess.PIPE, close_fds=True,
            start_new_session=os.name != "nt",
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0,
        )
        try:
            deadline = time.monotonic() + (30 if allow_legacy_import else 12)
            while time.monotonic() < deadline:
                exit_code = self._proc.poll()
                if exit_code is not None:
                    reason = ("storage_owner_predecessor_draining" if exit_code == OWNER_BUSY_EXIT
                              else "storage_owner_start_failed")
                    raise StorageOwnerUnavailable(reason)
                try:
                    self._probe_sync()
                    return
                except StorageOwnerUnavailable:
                    time.sleep(0.1)
            raise StorageOwnerUnavailable("storage_owner_start_timeout")
        except BaseException:
            self._stop_sync()
            raise

    @staticmethod
    async def _worker(fn, *args, **kwargs):
        # Cancellation must not discard a still-running Popen/stop thread.
        task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            with suppress(Exception):
                await task
            raise

    async def start(self, *, allow_legacy_import=False, handoff_wait_s=0.0):
        if not self.configured:
            return False
        if not self.node_id or not self.subnet_id or not self.token:
            raise StorageOwnerUnavailable("storage_owner_supervisor_identity_unavailable")
        async with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return False
            self._desired = True
            try:
                deadline = time.monotonic() + min(10.0, max(0.0, handoff_wait_s))
                while True:
                    try:
                        await self._worker(self._launch_sync, allow_legacy_import=allow_legacy_import)
                        break
                    except StorageOwnerUnavailable as exc:
                        if str(exc) != "storage_owner_predecessor_draining" or time.monotonic() >= deadline:
                            raise
                        # Wait for the previous parent-pipe owner to drain.
                        # No PID-based takeover, signal, or database reopen.
                        await asyncio.sleep(0.2)
            except BaseException as exc:
                self._last_error = str(exc) if isinstance(exc, StorageOwnerUnavailable) else type(exc).__name__
                self._desired = False
                await self._worker(self._stop_sync)
                raise
            if self._monitor is None or self._monitor.done():
                self._wake.clear()
                self._monitor = asyncio.create_task(self._monitor_forever(), name="storage-owner-monitor")
            return True

    async def _monitor_forever(self):
        delay = 2.0
        while self._desired:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            async with self._lock:
                if not self._desired:
                    return
                try:
                    if self._proc is None or self._proc.poll() is not None:
                        await self._worker(self._stop_sync)
                        self._restart_count += 1
                        # A crashed storage process can only reopen its
                        # selected durable index, never redo a live import.
                        if not selected(self.state, self.subnet_id):
                            raise StorageOwnerUnavailable("storage_owner_binding_lost")
                        await self._worker(self._launch_sync)
                    else:
                        await self._worker(self._probe_sync)
                    delay = 2.0
                except Exception as exc:
                    self._ready = False
                    self._last_error = str(exc) if isinstance(exc, StorageOwnerUnavailable) else type(exc).__name__
                    self._observed_at = time.time()
                    _LOG.warning("Storage owner unavailable: %s", self._last_error)
                    # A busy but live owner is not automatically killed; an
                    # ambiguous commit is never replayed by recovery.
                    delay = min(delay * 2, 30.0)

    async def stop(self):
        self._desired = False
        self._wake.set()
        if self._monitor is not None:
            await self._monitor
            self._monitor = None
        async with self._lock:
            await self._worker(self._stop_sync)
